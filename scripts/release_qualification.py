"""Installed, conservative Packet C policy and isolated executor client."""

from __future__ import annotations

import re
import socket
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

import release_integration as integration
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from operation_files import no_links
from operator_settings import absolute_path
from release_admission import (
    API,
    DOMAIN,
    Doc,
    encode,
    identity,
    number,
    oid,
    profile,
    require,
    workflow_blob,
)
from release_documents import document
from release_integration import Route, ScopeReviewRequired, digest

from genealogy.publication_inputs import MAX_INPUT_BYTES


def paths(values: list[str]) -> set[str]:
    require(type(values) is list and len(values) == len(set(values)))
    for name in values:
        require(not {"", ".", ".."}.intersection(name.split("/")))
    return set(values)


def dependency_paths(values: list[str]) -> set[str]:
    # Names are literal. A wildcard would match nothing and silently assert independence.
    names = paths(values)
    require(not any(set("*?[").intersection(name) for name in names))
    return names


def overlaps(a: set[str], b: set[str]) -> bool:
    # A dependency on a directory covers its children, and replacing a
    # directory with a file can invalidate a dependency below it.
    for group, other in ((a, b), (b, a)):
        for name in group:
            while name:
                if name in other:
                    return True
                name = name.rpartition("/")[0]
    return False


class Qualification:
    """Only the independently installed register supplies authority and dependencies."""

    def __init__(self, anchor: Doc):
        self.anchor = anchor
        self.objects = absolute_path(anchor["objects"])
        no_links(self.objects)
        require(self.objects.is_dir())
        self.policy = anchor["qualification"]
        self.pin = digest(self.policy)
        require(self.pin == anchor["policy_sha256"])
        require(self.policy["classifier"] == "exact-paths-v1")
        require(bool(re.fullmatch("[0-9a-f]{64}", self.policy["dependencies_sha256"])))
        self.final = self.policy["final_checks"]
        require(type(self.final) is list and bool(self.final))
        require(len(self.final) == len(set(self.final)))
        require(all(re.fullmatch("[0-9a-f]{64}", check) for check in self.final))
        self.scopes: dict[str, tuple[set[str], set[str]]] = {}
        self.prior: tuple[str, ...] = ()

    def retained_prefix(self, key: Ed25519PublicKey) -> tuple[str, ...]:
        """Replay the protected suffix of already accepted decisions, never candidate history."""
        if "retained" not in self.policy:
            return ()
        retained = self.policy["retained"]
        require(type(retained["outstanding"]) is list and bool(retained["outstanding"]))
        require(type(retained["merges"]) is list and bool(retained["merges"]))
        cursor = oid(self.anchor["commit"])
        prior = []
        for row in reversed(retained["merges"]):
            change = row["change"]
            signed = change["original"]
            key.verify(bytes.fromhex(change["signature"]), DOMAIN + encode(signed))
            require(signed["repository"] == identity(self.anchor) and change["commit"] == cursor)
            parent = oid(change["parent"])
            writes: list[str] = []
            tested, actual = integration.replay(
                self.objects, signed["base"], signed["head"], parent, cursor, paths=writes
            )
            require(tested == signed["tree"] and actual == change["tree"])
            require(bool(writes) and writes == change["paths"])
            self.scopes[cursor] = paths(writes), dependency_paths(row["dependencies"])
            prior.append(parent)
            cursor = parent
        return tuple(reversed(prior))

    def classify(self, change: Doc) -> Route:
        # The index is built by the independent authority for the original signed
        # change. A new first parent cannot add authority, paths or equivalences.
        review = digest(change["original"])
        if self.anchor["commit"] in change["intervening"]:
            require(review in self.policy["retained"]["outstanding"])
        scope = self.policy["reviews"].get(review)
        if not scope:
            raise ScopeReviewRequired("missing current review scope")
        writes = paths(change["paths"])
        dependencies = dependency_paths(scope["dependencies"])
        if not writes or writes != paths(scope["paths"]):
            raise ScopeReviewRequired("changed review scope")
        for commit in change["intervening"]:
            earlier, inputs = self.scopes[commit]
            if overlaps(earlier, writes | dependencies) or overlaps(writes, inputs):
                raise ScopeReviewRequired("interacting changes")
        self.scopes[change["commit"]] = writes, dependencies
        original = profile(scope["matrix"])
        selected = scope.get("parallel", scope) if change["intervening"] else scope
        matrix = selected["matrix"]
        require(original in self.anchor["profiles"] and profile(matrix) in self.anchor["profiles"])
        require(
            all(
                "run" not in check and "attempt" not in check
                for check in matrix["checks"] + matrix["pushes"]
            )
        )
        pairs = selected["equivalents"]
        equivalents = {i: j for i, j in pairs}
        require(len(equivalents) == len(pairs))
        return Route(original, matrix, self.pin, True, equivalents)

    def plan(self, api: API, revision: Doc, source: Doc, key: Ed25519PublicKey) -> Doc:
        self.prior = self.retained_prefix(key)
        return integration.history_plan(
            api,
            revision,
            source,
            key,
            self.anchor,
            self.objects,
            self.classify,
            inspect_paths=True,
            retained=self.prior,
        )

    def preview(
        self, api: API, source: Doc, entry: Doc, key: Ed25519PublicKey, test: str
    ) -> tuple[Doc, list[Doc], list[str]]:
        prefix = [*self.prior, source["accepted"], *(m["commit"] for m in source["merges"])]
        changed: list[str] = []
        names: set[str] = set()
        change = integration.verify_change(
            api,
            source,
            dict(entry, commit=oid(test)),
            key,
            prefix,
            self.objects,
            preview=True,
            paths=changed,
            names=names,
        )
        route = self.classify(dict(change, paths=changed))
        integration.check_route(route)
        require(profile(entry) == route.original_profile)
        require(
            profile(dict(checks=entry["checks"], pushes=entry["original_pushes"]))
            == route.original_profile
        )
        for check in route.integrated["checks"] + route.integrated["pushes"]:
            revision = prefix[-1] if check["event"] == "pull_request_target" else test
            require(bool(re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", check["path"])))
            require(workflow_blob(api, revision, check["path"]) == oid(check["blob"]))
        original: Doc = change["original"]
        # Planned or already deleted paths are valid, so report these without refusing them.
        _, dependencies = self.scopes[change["commit"]]
        return original, route.integrated["pushes"], sorted(dependencies - names)


_deadline: ContextVar[float | None] = ContextVar("runner_deadline", default=None)


def remaining() -> float:
    deadline = _deadline.get()
    assert deadline is not None
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("runner deadline exceeded")
    return seconds


@contextmanager
def runner_budget() -> Iterator[None]:
    """Nested validations share one wall-clock budget across both repositories."""
    deadline = _deadline.get()
    token = _deadline.set(monotonic() + 120 if deadline is None else deadline)
    try:
        remaining()
        yield
        remaining()
    finally:
        _deadline.reset(token)


@runner_budget()
def runner(anchor: Doc, request: Doc, *, lookup: bool) -> Doc:
    """Talk only to the independently provisioned Linux runner service."""
    address = absolute_path(anchor["runner_socket"])
    no_links(address)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(remaining())
        client.connect(str(address))
        credentials = struct.Struct("iII")  # Linux ucred: pid_t, uid_t, gid_t
        peer = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
        _, uid, _ = credentials.unpack(peer)
        require(uid == number(anchor["runner_uid"]))
        message = encode(dict(operation="current" if lookup else "execute", request=request))
        client.settimeout(remaining())
        client.sendall(message)
        client.shutdown(socket.SHUT_WR)
        raw = bytearray()
        while True:
            client.settimeout(remaining())
            chunk = client.recv(65536)
            if not chunk:
                break
            raw.extend(chunk)
            require(len(raw) <= MAX_INPUT_BYTES)
    receipt = document(bytes(raw))
    require(set(receipt) == {"request", "run", "attempt", "conclusion"})
    return receipt


@runner_budget()
def qualify(
    policy: Doc,
    sources: Doc,
    anchors: Doc,
    apis: dict[str, API],
    key: Ed25519PublicKey,
    candidate: str,
    *,
    lookup: bool,
) -> Doc:
    installed = {role: Qualification(anchors[role]) for role in apis}
    plans = {
        role: installed[role].plan(api, sources[role], policy[role], key)
        for role, api in apis.items()
    }
    # Verify both complete histories before asking for any candidate work.
    decisions: Doc = {}
    for role, plan in plans.items():
        plan["target"]["candidate"] = candidate

        def execute(request: Doc, anchor: Doc = anchors[role]) -> Doc:
            return runner(anchor, request, lookup=lookup)

        decisions[role] = integration.execute_plan(plan, execute, installed[role].final)

    # A second source can take time. Reject supersession during either lane.
    for role, decision in decisions.items():
        for group in [*(m["integration"] for m in decision["merges"]), decision["final"]]:
            for receipt in group:
                latest = runner(anchors[role], receipt["request"], lookup=True)
                require(encode(latest) == encode(receipt))
    for role, api in apis.items():
        integration.recheck(api, policy[role], plans[role]["target"], anchors[role])
    return decisions
