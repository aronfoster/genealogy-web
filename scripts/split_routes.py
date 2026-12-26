"""Measure installed responses inside the disposable reader, without exporting content."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import split_gateway
import split_serving
from split_gateway import ITEM_FREE_ROUTES, ReleaseGateway, result_id

# Even access and feedback HTML can include a navigation hint from the story catalogue.
INDEPENDENT = sorted(ITEM_FREE_ROUTES)
AUDIENCES = ("public", "family")
Document = dict[str, Any]
Headers = tuple[tuple[bytes, bytes], ...]
VARIANTS: tuple[tuple[str, Headers], ...] = (
    ("GET", ()),
    ("HEAD", ()),
    ("GET", ((b"range", b"bytes=0-0"),)),
    ("GET", ((b"if-none-match", b"*"),)),
    ("GET", ((b"if-modified-since", b"Fri, 01 Jan 2100 00:00:00 GMT"),)),
)


async def request(
    app: Any,
    path: str,
    state: Mapping[str, Any],
    *,
    family: bool = False,
    method: str = "GET",
    headers: Headers = (),
) -> tuple[int, bytes, str, Headers]:
    """Capture the same pre-gateway ASGI representation that result_id authenticates."""
    messages: list[Document] = []
    pending = True

    async def receive() -> Document:
        nonlocal pending
        if pending:
            pending = False
            return {"type": "http.request", "body": b""}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(message: Document) -> None:
        messages.append(message)

    scope: Document = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"testserver"), *headers],
        "state": dict(state),
        "client": ("127.0.0.1", 0),
    }
    if family:
        scope["headers"].append((b"cookie", b"session=probe"))
    await app(scope, receive, send)
    start, *body = messages
    if (
        start["type"] != "http.response.start"
        or not body
        or body[-1].get("more_body")
        or any(m.get("more_body") is not True for m in body[:-1])
        or any(m["type"] != "http.response.body" for m in body)
    ):
        raise ValueError("installed reader did not render the audience")
    raw = b"".join(m.get("body", b"") for m in body)
    status = int(start["status"])
    response = tuple(sorted((k.lower(), v) for k, v in start.get("headers", [])))
    return (
        status,
        raw,
        result_id(scope, status, hashlib.sha256(raw).hexdigest(), start.get("headers", [])),
        response,
    )


def check_private_headers(headers: Headers) -> None:
    def tokens(field: bytes) -> set[bytes]:
        return {
            token.strip().lower()
            for name, value in headers
            if name == field
            for token in value.split(b",")
        }

    if b"no-store" not in tokens(b"cache-control") or not {
        b"cookie",
        b"authorization",
    } <= tokens(b"vary"):
        raise ValueError("unsafe cache policy")


def denial(result: tuple[int, bytes, str, Headers]) -> tuple[bytes, Headers]:
    status, raw, _, headers = result
    check_private_headers(headers)
    if status != 404 or any(
        name in {b"etag", b"last-modified", b"content-range", b"location", b"set-cookie"}
        for name, _ in headers
    ):
        raise ValueError("unsafe denied response")
    return raw, headers


def routes(doc: Document, stories: bool) -> set[str]:
    paths = {"/", "/about", "/robots.txt", "/static/site.css"}
    if stories:
        paths.add("/stories")
        paths.update("/stories/" + row["id"] for row in doc["narratives"] if "story" in row)
    for prefix in ("", "/api"):
        paths.update([prefix + "/people", prefix + "/sources"])
        for category, route in (
            ("people", "people"),
            ("people", "family"),
            ("personas", "records"),
            ("sources", "sources"),
            ("assertions", "assertions"),
            ("alternatives", "assertions"),
            ("history", "assertions"),
        ):
            paths.update(f"{prefix}/{route}/" + row["id"] for row in doc[category])
    return paths


async def probe(
    app: Any,
    state: Mapping[str, Any],
    audience: str,
    token: str,
    documents: dict[str, Document],
    inventory: Document,
    pin: Document,
    *,
    accepted_review: str | None = None,
) -> Document:
    family = audience == "family"
    doc = documents[audience]
    items = sorted(
        {
            row["id"]
            for rows in doc.values()
            if isinstance(rows, list)
            for row in rows
            if isinstance(row, dict) and "id" in row
        }
    )
    # A compact upper bound for dependencies. A path or an ID appearing in the
    # body cannot prove the absence of dependencies in counts, navigation or SQL.
    results: dict[str, str] = {}
    denied = []
    has_stories = any(r.path == "/stories" for r in app.routes)
    if pin["projection_profile"] == "stories-v1" and not has_stories:
        raise ValueError("reader lacks the story catalogue")
    for path in sorted(routes(doc, has_stories)):
        status, raw, key, response_headers = await request(app, path, state, family=family)
        if status != 200 or not raw:
            raise ValueError("missing installed route")
        if path in ("/api/people", "/api/sources"):
            listing = json.loads(raw)
            if listing["audience"] != audience or listing["token"] != token:
                raise ValueError("reader selected the wrong projection")
        if "GET " + path not in INDEPENDENT:
            check_private_headers(response_headers)
            results[key] = "audience"

    # Identical status alone cannot rule out leaked bytes, metadata or redirects.
    missing = {
        (method, headers): denial(
            await request(
                app, "/assets/missing", state, family=family, method=method, headers=headers
            )
        )
        for method, headers in VARIANTS
    }

    # Probe both scopes, including absent and withdrawn derivatives. No original
    # download is served by this installation. Do not export even hidden IDs.
    visible = {
        (scope, row["id"]): row["sha256"]
        for scope in AUDIENCES
        if family or scope == "public"
        for row in documents[scope]["assets"]
        if row.get("portrait_attribution") and row["bytes_available"]
    }
    for aid in inventory["assets"]:
        paths = {"/assets/" + aid: None}
        for scope in AUDIENCES:
            for suffix in ("", "/thumbnail"):
                paths[f"/portraits/{scope}/{aid}{suffix}"] = visible.get((scope, aid))
        for path, checksum in paths.items():
            for method, headers in VARIANTS:
                response = await request(
                    app, path, state, family=family, method=method, headers=headers
                )
                status, raw, key, _ = response
                if checksum is None:
                    if denial(response) != missing[method, headers]:
                        raise ValueError("reader exposed an unavailable asset")
                    denied.append(key)
                    continue
                check_private_headers(response[3])
                partial = bool(headers and headers[0][0] == b"range")
                data = (Path("portraits") / checksum).read_bytes()
                expected = b"" if method == "HEAD" else data[:1] if partial else data
                if status != (206 if partial else 200) or raw != expected:
                    raise ValueError("reader failed to serve the verified derivative")
                results[key] = "audience"
    for story in inventory["stories"]:
        if not any(row["id"] == story and "story" in row for row in doc["narratives"]):
            response = await request(app, "/stories/" + story, state, family=family)
            if denial(response) != missing["GET", ()]:
                raise ValueError("reader exposed an unavailable story")
            denied.append(response[2])

    coverage: Document = dict(items=items, results=results, item_free_routes=INDEPENDENT)
    coverage.update(
        {
            "denials": hashlib.sha256(json.dumps(sorted(denied)).encode()).hexdigest(),
            "denied_count": len(denied),
        }
    )
    review = inventory.get("route_reviews", {}).get(audience)
    if review is None and accepted_review is None:
        return coverage
    if (
        not isinstance(review, dict)
        or not accepted_review
        or review.get("binding") != accepted_review
    ):
        raise ValueError("unapproved or missing route review")
    # Older readers do not ship the stories contract. Check the inventory
    # binding for both roles before loading any profile-specific code.
    from route_review import checked

    reviewed, links = checked(review, inventory["generation"], audience, doc, pin, items)
    if pin["recovery"] or pin["projection_profile"] != "stories-v1":
        return coverage
    from route_dependencies import refine

    return await refine(
        sys.modules[__name__],
        coverage,
        app,
        state,
        audience,
        documents,
        pin,
        reviewed=reviewed,
        links=links,
    )


async def verify_gateway(
    app: Any,
    state: Mapping[str, Any],
    audience: str,
    coverage: Document,
    doc: Document,
    generation: str,
    pin: Document,
) -> None:
    # Exercise the same two inventories and cookie-dependent audience selection
    # as the installed slot. The disposable fence is never published.
    with TemporaryDirectory(dir=".") as directory:
        await _verify_fence(
            app, state, audience, coverage, doc, generation, pin, Path(directory) / "fence.json"
        )


async def _verify_fence(
    app: Any,
    state: Mapping[str, Any],
    audience: str,
    coverage: Document,
    doc: Document,
    generation: str,
    pin: Document,
    fence: Path,
) -> None:
    epoch = pin["epoch"]
    gateway = ReleaseGateway(
        app, fence, coverage | {"epoch": epoch}, generation, baseline=pin["recovery"]
    )
    family = audience == "family"
    images = [
        row["id"]
        for row in doc["assets"]
        if row.get("portrait_attribution") and row["bytes_available"]
    ]
    items = images or coverage[audience]["items"] or ["unknown"]
    for blocked in (None, "family", "public", "unknown", "unprocessed"):
        grants: Document = {
            a: dict(denied=items[:1] if a == blocked else [], deadlines={}) for a in AUDIENCES
        }
        if blocked == "unknown":
            grants[audience]["denied"] = ["unknown"]
        raw = json.dumps(
            dict(
                epoch=epoch,
                deadline=2**63 - 1,
                clean={},
                processed_head=blocked != "unprocessed",
                generations={generation: grants},
            )
        ).encode()
        fence.write_bytes(raw)
        fence.with_suffix(".lock").write_text(hashlib.sha256(raw).hexdigest())
        allowed = blocked is None or (blocked == "family" and not family)
        code, body, _, _ = await request(gateway, "/api/people", state, family=family)
        if code != (200 if allowed else 404) or (not allowed and body):
            raise ValueError("gateway failed the restriction probe")
        code, body, _, _ = await request(gateway, "/static/site.css", state, family=family)
        if (code, bool(body)) != ((404, False) if blocked == "unprocessed" else (200, True)):
            raise ValueError("gateway failed the independent resource probe")
        if images:
            for suffix in ("", "/thumbnail"):
                for method, headers in VARIANTS:
                    code, body, _, response_headers = await request(
                        gateway,
                        f"/portraits/{audience}/{images[0]}{suffix}",
                        state,
                        family=family,
                        method=method,
                        headers=headers,
                    )
                    check_private_headers(response_headers)
                    expected = 206 if headers and headers[0][0] == b"range" else 200
                    if code != (expected if allowed else 404) or (not allowed and body):
                        raise ValueError("gateway failed the derivative restriction probe")


def check_pair(accepted: Mapping[str, str]) -> None:
    """Compare the installed worker modules with an independently pinned pair."""
    installed = {
        module.__name__ + ".py": hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
        for module in (split_gateway, split_serving)
        if module.__file__
    }
    if (
        len(installed) != 2
        or installed != accepted
        or ReleaseGateway is not split_gateway.ReleaseGateway
        or any(
            vars(split_gateway).get(name) is not getattr(split_serving, name)
            for name in ("Policy", "RouteResult", "eligible")
        )
    ):
        raise ValueError("unapproved serving pair")


async def measure_reader(
    apps: Mapping[str, tuple[Any, Mapping[str, Any]]],
    tokens: Mapping[str, str],
    documents: dict[str, Document],
    inventory: Document,
    pin: Document,
    *,
    accepted_reviews: Mapping[str, str],
    accepted_pair: Mapping[str, str],
) -> Document:
    """Worker boundary. Take approvals from protected inputs independently of the candidate.

    Use the same read-only transactions for the whole sweep. Never return a
    partial pair or export the review material in the signed inventory.
    """
    check_pair(accepted_pair)
    if not set(accepted_reviews) <= set(AUDIENCES) or set(
        inventory.get("route_reviews", {})
    ) != set(accepted_reviews):
        raise ValueError("route review scopes differ")
    coverage: Document = {}
    for audience in AUDIENCES:
        app, state = apps[audience]
        coverage[audience] = await probe(
            app,
            state,
            audience,
            tokens[audience],
            documents,
            inventory,
            pin,
            accepted_review=accepted_reviews.get(audience),
        )
    for audience in AUDIENCES:
        app, state = apps[audience]
        await verify_gateway(
            app, state, audience, coverage, documents[audience], inventory["generation"], pin
        )
    check_pair(accepted_pair)
    return coverage
