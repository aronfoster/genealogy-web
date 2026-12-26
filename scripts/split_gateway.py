"""Enforce VM-local admission for the existing ASGI reader and its byte routes."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any, Literal

from split_serving import Policy, RouteResult, eligible
from starlette.responses import Response

from genealogy.model import canonical_bytes
from genealogy.publication_inputs import strict_json

CONDITIONAL = {b"range", b"if-range", b"if-none-match", b"if-modified-since"}


# A release may attest these exact handlers as independent of publication data.
# Both the installed gateway and signed per-audience inventory must agree.
ITEM_FREE_ROUTES = frozenset(
    (
        "GET /api/access/bootstrap",
        "GET /api/access/status",
        "POST /api/access/exchange",
        "POST /api/access/request",
        "POST /api/access/logout",
        "POST /api/feedback",
        "GET /static/access.js",
        "GET /static/navigation.js",
        "GET /static/family-session.js",
        "GET /static/feedback.js",
        "GET /static/site.css",
    )
)


def result_id(scope: dict[str, Any], status: int, body_digest: str, headers: list[Any]) -> str:
    """Bind the bytes actually selected, retaining validators on partial or empty responses."""
    response_names = {k.lower() for k, _ in headers}
    variant = set(CONDITIONAL)
    if scope["method"] == "GET" and status == 200 and b"content-range" not in response_names:
        variant.clear()  # A complete representation was returned even if a client sent a validator.
    if b"content-encoding" in response_names or status == 304 or scope["method"] == "HEAD":
        variant.add(b"accept-encoding")
    signature = (
        scope["method"],
        scope["raw_path"].hex(),
        scope["query_string"].hex(),
        [(k.hex(), v.hex()) for k, v in scope["headers"] if k.lower() in variant],
        status,
        # Cache-Control is replaced before sending. Bind every other application
        # header, including redirects, encodings, cookies and personalized metadata.
        [
            (k.lower().hex(), v.hex())
            for k, v in sorted(headers, key=lambda h: h[0].lower())
            if k.lower() != b"cache-control"
        ],
        body_digest,
    )
    return hashlib.sha256(canonical_bytes(signature)).hexdigest()


@contextmanager
def serving_policy(path: Path) -> Iterator[dict[str, Any]]:
    # Shared through the last ASGI send. Never block the event loop behind a
    # publisher waiting for another response on this very same loop.
    with path.with_suffix(".lock").open("rb") as pin:
        # A closing writer has truncated this stable inode. Don't join the
        # drain, even on systems that grant shared locks ahead of a waiter.
        if os.fstat(pin.fileno()).st_size != 64:
            raise ValueError("serving policy closing")
        fcntl.flock(pin, fcntl.LOCK_SH | fcntl.LOCK_NB)
        raw = path.read_bytes()
        if pin.read() != hashlib.sha256(raw).hexdigest().encode():
            raise ValueError("incomplete serving policy")
        state = strict_json(raw)
        if (
            not isinstance(state, dict)
            or state["processed_head"] is not True
            or type(state["deadline"]) is not int
            or int(time.time()) >= state["deadline"]
        ):
            raise ValueError("serving policy unavailable")
        yield state


class ReleaseGateway:
    def __init__(
        self,
        app: Any,
        authority: Path,
        coverage: dict[str, Any],
        generation: str,
        *,
        baseline: bool,
    ) -> None:
        self.app, self.authority, self.coverage = app, authority, coverage
        self.generation, self.baseline = generation, baseline

    async def database_ready(self, scope: dict[str, Any]) -> bool:
        """Read this reader's own public projection and discard the result.

        A withdrawal correctly closes every content route to callers, so ask
        the application behind the gateway. Only the verdict leaves this call.
        """
        status = 0
        body = bytearray()
        pending = True

        async def receive() -> Any:
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()

        async def send(message: Any) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                body.extend(message.get("body", b""))

        try:
            await self.app(
                {
                    **scope,
                    "path": "/api/people",
                    "raw_path": b"/api/people",
                    "query_string": b"",
                    # Never borrow the caller's session or request variants.
                    "headers": [(k, v) for k, v in scope["headers"] if k.lower() == b"host"],
                    "state": dict(scope.get("state", {})),
                },
                receive,
                send,
            )
            listing = strict_json(bytes(body))
            return (
                status == 200
                and listing["audience"] == "public"
                and listing["token"].startswith("public:")
            )
        except Exception:
            return False  # Any failure to read is the answer, never a detail.

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("client") is None:
            # Uvicorn supplies no peer address on the nginx-owned Unix socket.
            # Preserve the existing trusted loopback proxy and per-IP rate limits.
            scope = {**scope, "client": ("127.0.0.1", 0)}
        denial = Response(
            status_code=404,
            headers={"Cache-Control": "private, no-store", "Vary": "Cookie, Authorization"},
        )

        # Read-only local state is pushed before accepting any policy restriction.
        # The app still performs its own current session authorization on every route.
        def policy(state: dict[str, Any], audience: str) -> Policy:
            grants = state["generations"][self.generation][audience]
            return Policy(
                self.generation,
                state["epoch"],
                frozenset(grants["denied"]),
                tuple(grants["deadlines"].items()),
                state["processed_head"] is True,
            )

        # The reader resolves authorization. An authenticated request may select
        # either projection (e.g. an explicit public photo); both fences apply.
        audiences: list[Literal["public", "family"]] = ["public"]
        if any(k.lower() in {b"cookie", b"authorization"} for k, _ in scope["headers"]):
            audiences.append("family")
        headers: list[tuple[bytes, bytes]] = []
        status = 0
        digest = hashlib.sha256()

        route = scope["method"] + " " + scope["path"]
        operational = (
            not scope.get("root_path")
            and not scope.get("query_string")
            and route in ITEM_FREE_ROUTES
            and scope["raw_path"] == scope["path"].encode()
        )

        requested = {k.lower(): v for k, v in scope["headers"]}
        nonce = requested.get(b"x-genealogy-probe", b"")
        probing = len(nonce) == 64 and operational and route == "GET /static/site.css"
        readable = False

        def permitted(snapshot: dict[str, Any], key: str) -> bool | None:
            now = int(time.time())
            # Even an unaffected projection must attest the shared handler.
            item_free = operational and all(
                isinstance(declared := self.coverage[a].get("item_free_routes"), list)
                and route in declared
                and key not in self.coverage[a]["results"]
                for a in audiences
            )
            for audience in audiences:
                state = policy(snapshot, audience)
                expired = any(now >= t for _, t in state.deadlines)
                affected = state.denied or expired
                membership = self.coverage[audience]
                items = membership["results"].get(key)
                # Compact whole-projection dependencies include implicit joins,
                # counts and permission changes without copying every ID per URL.
                if items == "audience":
                    if affected:
                        # Both measurements must match the exact complete result.
                        # A new expiry invalidates the counterfactual measurement.
                        clean = snapshot["clean"].get(audience)
                        if (
                            self.baseline
                            or expired
                            or status != 200
                            or scope["method"] != "GET"
                            or any(k.lower() == b"content-range" for k, _ in headers)
                            or not state.denied.issubset(membership["items"])
                            or not clean
                            or now >= clean["until"]
                            or key not in clean["results"]
                        ):
                            return False
                        items = []
                    else:
                        items = membership["items"]
                if affected and self.baseline and not item_free:
                    return False
                if affected and items is None and not item_free:
                    return None
                if not eligible(
                    RouteResult(self.generation, audience, key, frozenset(items or ())),
                    current=state,
                    now=now,
                    approved_family=True,
                    known_epoch=self.coverage["epoch"],
                    baseline=self.baseline and not item_free,
                    gateway_covers_all=True,
                    independent_handler=item_free,
                    audience_items=frozenset(membership["items"]),
                ):
                    return False
            return True

        # Starlette mutates the request scope and caches membership in request.state.
        # A second read must pass through the application with fresh request state.
        original = {**scope, "state": dict(scope.get("state", {}))}
        retry_full = False
        checking_full = False
        with SpooledTemporaryFile(max_size=1024 * 1024) as body:

            async def guarded(message: Any) -> None:
                nonlocal status, headers
                if message["type"] == "http.response.start":
                    status, headers = message["status"], message.get("headers", [])
                elif message["type"] == "http.response.body":
                    chunk = message.get("body", b"")
                    body.write(chunk)
                    digest.update(chunk)
                    if message.get("more_body"):
                        return
                    if checking_full and (
                        status != 200 or any(k.lower() == b"content-range" for k, _ in headers)
                    ):
                        await denial(scope, receive, send)
                        return
                    with serving_policy(self.authority) as snapshot:
                        await deliver(snapshot)

            async def deliver(snapshot: dict[str, Any]) -> None:
                nonlocal retry_full
                key = result_id(scope, status, digest.hexdigest(), headers)
                allowed = permitted(snapshot, key)
                if any(
                    k.lower() == b"location"
                    and not (
                        v.startswith(b"/") and not v.startswith((b"//", b"/\\")) and b"\\" not in v
                    )
                    for k, v in headers
                ):
                    await denial(scope, receive, send)
                    return
                if (
                    allowed is None
                    and status in (206, 304)
                    and scope["method"] == "GET"
                    and not self.baseline
                ):
                    request_headers = {k.lower(): v for k, v in scope["headers"]}
                    retry_full = bool(CONDITIONAL.intersection(request_headers)) and (
                        request_headers.get(b"content-length", b"0") == b"0"
                        and b"transfer-encoding" not in request_headers
                    )
                    if retry_full:
                        return
                if not allowed:
                    await denial(scope, receive, send)
                    return
                filtered = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
                filtered += [
                    (b"cache-control", b"private, no-store"),
                    (b"vary", b"Cookie, Authorization"),
                ]
                # Only attest a normally authorized, independently reviewed
                # static response. Content routes may correctly be closed.
                if (
                    probing
                    and status == 200
                    and all(
                        isinstance(declared := self.coverage[a].get("item_free_routes"), list)
                        and route in declared
                        and key not in self.coverage[a]["results"]
                        for a in ("public", "family")
                    )
                ):
                    role = "recovery" if self.baseline else "primary"
                    pin = hashlib.sha256(canonical_bytes(snapshot)).hexdigest()
                    claim = nonce + f":{role}:{self.generation}:{pin}".encode()
                    proof = hashlib.sha256(claim).hexdigest().encode()
                    filtered.append((b"x-genealogy-slot", proof))
                    if readable:
                        proof = hashlib.sha256(claim + b":database").hexdigest().encode()
                        filtered.append((b"x-genealogy-database", proof))
                await send({"type": "http.response.start", "status": status, "headers": filtered})
                body.seek(0)
                while chunk := body.read(65536):
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b""})

            try:
                with serving_policy(self.authority) as snapshot:
                    for aud in audiences:
                        if policy(snapshot, aud).epoch < self.coverage["epoch"]:
                            raise ValueError("stale serving policy")
                # Outside the shared policy lock: a slow database must never
                # delay a withdrawal waiting for readers to drain.
                if probing and requested.get(b"x-genealogy-check") == b"database":
                    readable = await self.database_ready(scope)
                await self.app(scope, receive, guarded)
                if retry_full:
                    # An unknown partial/304 cannot inherit a full response's proof.
                    # Request a complete representation from the same authenticated
                    # route and apply the gateway again before returning any bytes.
                    scope = {
                        **original,
                        "headers": [
                            (k, v) for k, v in original["headers"] if k.lower() not in CONDITIONAL
                        ],
                    }
                    pending = True

                    async def full_receive() -> Any:
                        nonlocal pending
                        if pending:
                            pending = False
                            return {"type": "http.request", "body": b"", "more_body": False}
                        return await receive()

                    checking_full = True
                    body.seek(0)
                    body.truncate()
                    digest = hashlib.sha256()
                    await self.app(scope, full_receive, guarded)
            except (
                KeyError,
                TypeError,
                ValueError,
                FileNotFoundError,
                PermissionError,
                BlockingIOError,
            ):
                await denial(scope, receive, send)
