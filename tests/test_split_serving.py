"""Invented G1 results, controller state and keys. No live adapter."""

from dataclasses import replace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from split_serving import Policy, PublicSnapshot, RouteResult, eligible


def test_live_generation_withdrawal_expiry_and_recovery():
    clean = RouteResult("G1", "family", "unrelated page", frozenset({"unrelated"}))
    affected = [
        RouteResult("G1", "family", route, frozenset({"group portrait", route}))
        for route in (
            "profile",
            "catalog",
            "json",
            "list",
            "count",
            "bytes",
            "thumbnail",
            "range",
            "conditional",
        )
    ]
    original = Policy("G1", 4, frozenset(), (("group portrait", 80),))
    restricted = Policy("G1", 5, frozenset({"group portrait"}), original.deadlines)

    def can(r, policy=original, now=70, **options):
        return eligible(
            r, current=policy, now=now, approved_family=True, known_epoch=policy.epoch, **options
        )

    assert all(can(r) for r in [clean, *affected])
    stale = replace(clean, generation="G0")
    assert not can(stale)
    assert not can(stale, baseline=True, gateway_covers_all=True, audience_items=clean.items)
    for policy, now in ((restricted, 70), (original, 80)):
        assert all(not can(r, policy, now) for r in affected)
        assert can(clean, policy, now)
        all_items = frozenset.union(clean.items, *(r.items for r in affected))
        assert all(
            not can(
                r, policy, now, baseline=True, gateway_covers_all=True, audience_items=all_items
            )
            for r in [clean, *affected]
        )
    # An ordinary editorial head with the same established local policy needs no fence.
    assert can(clean) and can(affected[0])
    assert not can(clean, replace(original, processed_head=False))
    assert not can(clean, baseline=True, gateway_covers_all=False)
    assert not eligible(clean, current=None, now=70, approved_family=True, known_epoch=4)


def test_local_authority_loss_exact_public_result_restart_and_deadlines():
    private = Ed25519PrivateKey.generate()
    route = RouteResult("G1", "public", "exact result for query A", frozenset({"historical"}), True)
    snap = PublicSnapshot("G1", route.result, 5, 100, 123, 120)
    controls = dict(
        current=None,
        approved_family=False,
        known_epoch=5,
        maximum_age=12,
        snapshot=snap,
        signature=private.sign(snap.message()),
        key=private.public_key(),
    )

    def can(now, result=route, **changes):
        return eligible(result, now=now, **(controls | changes))

    assert can(100) and can(111)
    assert not can(112) and not can(112, snapshot=replace(snap))
    assert not can(120, maximum_age=200)
    assert not can(123, maximum_age=200)
    for changes in (
        {"maximum_age": None},
        {"signature": b""},
        {"key": Ed25519PrivateKey.generate().public_key()},
        {"known_epoch": 6},
        {"snapshot": replace(snap, issued=110)},
    ):
        assert not can(111, **changes)
    for result in (
        replace(route, result="query B"),
        replace(route, generation="G2"),
        replace(route, eligible_without_authority=False),
        replace(route, audience="family"),
    ):
        assert not can(111, result)
    assert not can(None)


def test_fenced_baseline_reader_and_asset_delivery():
    from contextlib import contextmanager

    from starlette.applications import Starlette
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import Response
    from starlette.routing import Mount, Route
    from starlette.testclient import TestClient

    from genealogy.web.app import create_app

    photo = "ast_01711111-1111-7000-8000-000000000011"
    asset_path = "/assets/" + photo
    original = Policy("G1", 4, frozenset(), ((photo, 100),))
    policy = original
    now = 70
    calls = []

    class Store:
        @contextmanager
        def open(self, audience):
            assert audience == "family"
            yield self

        def has_stories(self):
            return False

        def get(self, rid, categories):
            calls.append(rid)
            if rid == photo and categories == ["assets"]:
                return {"id": photo, "bytes_available": True}
            return None

    async def derivative(request):
        calls.append(request.url.path)
        return Response(b"invented pixels", media_type="image/png")

    reader = create_app(
        store=Store(),
        authorize_family=lambda _: True,
        asset_url=lambda *_: "https://testserver/derivative",
    )
    root = Starlette(routes=[Route("/derivative", derivative), Mount("/", app=reader)])
    membership = frozenset({"about", photo})
    observations = {
        "/about": frozenset({"about"}),
        asset_path: frozenset({photo}),
        "/derivative": frozenset({photo}),
    }

    async def fence(request, call_next):
        path = request.url.path
        if path in observations and eligible(
            RouteResult("G1", "family", path, observations[path]),
            current=policy,
            now=now,
            approved_family=True,
            known_epoch=policy.epoch,
            baseline=True,
            gateway_covers_all=True,
            audience_items=membership,
        ):
            return await call_next(request)
        return Response(
            status_code=404, headers={"Cache-Control": "private, no-store", "Vary": "Cookie"}
        )

    root.add_middleware(BaseHTTPMiddleware, dispatch=fence)
    client = TestClient(root, base_url="https://testserver")
    assert client.get("/about").status_code == 200
    assert client.get(asset_path).content == b"invented pixels"
    assert calls == [photo, "/derivative"]
    for policy, now in (
        (replace(original, epoch=5, denied=frozenset({photo})), 70),
        (original, 100),
    ):
        for path in ("/about", asset_path, "/derivative", "/derivative/thumbnail"):
            for method, headers in (
                ("GET", {}),
                ("HEAD", {}),
                ("GET", {"Range": "bytes=0-1"}),
                ("GET", {"If-None-Match": "*"}),
            ):
                response = client.request(method, path, headers=headers)
                assert response.status_code == 404 and response.content == b""
                assert "location" not in response.headers
        assert calls == [photo, "/derivative"]


def test_complete_gateway_rejects_unknown_restrictions():
    result = RouteResult("G1", "public", "measured", frozenset({"known"}))
    policy = Policy("G1", 1, frozenset(), (("missing", 80),))
    options = dict(
        approved_family=False, known_epoch=1, gateway_covers_all=True, audience_items=result.items
    )
    for route in (result, replace(result, items=frozenset())):
        for baseline in (False, True):
            assert eligible(route, current=policy, now=79, baseline=baseline, **options)
            assert not eligible(route, current=policy, now=80, baseline=baseline, **options)
            assert not eligible(
                route,
                current=replace(policy, denied=frozenset({"missing"})),
                now=79,
                baseline=baseline,
                **options,
            )
