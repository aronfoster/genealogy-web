"""Run explicitly with an installed split consumer on the disposable test path.

The website wheel alone does not include a privileged host or its receiver.
"""

import json
import subprocess
import sys

import pytest
import split_policy as p
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provisioning.core import Stop, locked
from split_gateway import ReleaseGateway, result_id, serving_policy
from starlette.responses import Response
from starlette.testclient import TestClient
from test_withdraw import GENERATIONS, ITEMS, issuer_fixture, make_issuer, run, store  # noqa: F401

from genealogy import withdraw as w
from genealogy.model import canonical_bytes


def enroll(issuer):
    root = issuer.parent / "split"
    root.mkdir()
    host = issuer.parent / "updates" / "split-authority"
    host.mkdir(mode=0o700, parents=True)
    key = Ed25519PrivateKey.from_private_bytes(w.private(issuer / "policy.key"))
    store(
        host,
        "installation.json",
        dict(id="demo", policy_key=key.public_key().public_bytes_raw().hex()),
    )
    store(host, "verification-key.json", dict(public_key="2" * 64))
    state = json.loads(w.private(issuer / "previous.json"))["state"]
    state.update(sequence=1, previous="0" * 64)
    state["generations"].pop(GENERATIONS[-1])
    for row in [state["permissions"], *state["generations"].values()]:
        row["family"]["denied"] = []
    prior = canonical_bytes(
        dict(state=state, signature=key.sign(p.DOMAIN + canonical_bytes(state)).hex())
    )
    store(issuer, "previous.json", prior)
    decision = json.loads(w.private(issuer / "withdraw.json"))
    store(issuer, "withdraw.json", decision | dict(previous=w.digest(prior)))
    p.publish(root, host, prior)
    store(
        issuer,
        "receive",
        f'''#!{sys.executable}
from pathlib import Path
import split_policy as p,sys
print(p.publish(Path("{root}"),Path("{host}"),sys.stdin.buffer.read()))
'''.encode(),
    )
    (issuer / "receive").chmod(0o700)
    return root, host, state


def reader(root, baseline=False, callback=None, coarse=False):
    results = {}
    for path, ids in [
        ("/other", ["unrelated"]),
        ("/search", ITEMS),
        ("/count", ITEMS),
        ("/link", ITEMS),
        *[(f"/{item}", [item]) for item in ITEMS],
    ]:
        scope = dict(method="GET", raw_path=path.encode(), query_string=b"", headers=[])
        response = Response(path)
        k = result_id(scope, 200, w.digest(response.body), response.raw_headers)
        results[k] = "audience" if coarse else ids

    async def app(scope, receive, send):
        if callback:
            callback()
        await Response(scope["path"])(scope, receive, send)

    membership = dict(results=results, items=ITEMS + ["unrelated"])
    return TestClient(
        ReleaseGateway(
            app,
            root / "policy.json",
            dict(epoch=5, public=membership, family=membership),
            GENERATIONS[int(baseline)],
            baseline=baseline,
        )
    )


family = {"cookie": "session=sample"}


def test_end_to_end(issuer):
    root, host, state = enroll(issuer)
    client = reader(root)
    for item in ITEMS:
        assert client.get("/" + item, headers=family).status_code == 200
    control = dict(policy_epoch=5, policy=state["policy"], policy_deadline=state["deadline"])
    pins = dict(data=dict(commit=state["head"]), recovery=dict(proof=state["proof"]))
    proof = {role: dict(generation=g) for role, g in state["targets"].items()}
    p.require_current(root, host, control, pins, proof)
    # Synthetic editorial update is not authority.
    store(issuer, "unverified.json", dict(head="0" * 40))
    assert client.get("/other", headers=family).status_code == 200
    # Simulate preparation by holding the updater's actual operation lock.
    with locked(issuer.parent / "operation.lock"):

        def fire():
            assert run(issuer).returncode

        assert reader(root, callback=fire).get("/" + ITEMS[0], headers=family).status_code == 404
        assert client.get("/other", headers=family).status_code == 200
        with pytest.raises(p.Pending):
            p.require_current(root, host, control, pins, proof)
    raw = w.private(host / "policy.json")
    assert run(issuer).stdout == (w.digest(raw) + "\n").encode()
    assert w.private(host / "policy-ack") == raw
    with pytest.raises(p.Superseded):
        p.require_current(root, host, control, pins, proof)
    with pytest.raises(Stop):
        p.publish(root, host, w.private(issuer / "previous.json"))
    for baseline in [True, False]:
        r = reader(root, baseline)
        assert r.get("/other").status_code == 200
        assert r.get("/other", headers=family).status_code == (404 if baseline else 200)
        for path in [*ITEMS, "search", "count", "link"]:
            for headers in [
                family,
                family | {"range": "bytes=1-2"},
                family | {"if-none-match": "*"},
            ]:
                response = r.get("/" + path, headers=headers)
                assert response.status_code == 404 and response.content == b""
                assert "no-store" in response.headers["cache-control"]
            assert r.head("/" + path, headers=family).status_code == 404
    assert reader(root, coarse=True).get("/other", headers=family).status_code == 404
    (root / "policy.json").unlink()
    assert reader(root).get("/other", headers=family).status_code == 404
    assert run(issuer).returncode == 0
    assert reader(root).get("/" + ITEMS[1], headers=family).status_code == 404
    # Fresh interpreter, no in-memory permissions or fixtures.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys
from withdraw_consumer import reader, family, ITEMS
for recovery in (True, False):
    client = reader(Path(sys.argv[1]), recovery)
    assert client.get('/'+ITEMS[1], headers=family).status_code == 404
    assert client.get('/other').status_code == 200
""",
            str(root),
        ],
        check=True,
        timeout=15,
    )


def test_switch_lock(issuer):
    root, host, state = enroll(issuer)
    with locked(host / "policy.lock"):
        assert run(issuer).returncode
        assert p.acknowledged(root, host) == state
    assert run(issuer).returncode == 0
    assert p.acknowledged(root, host)["epoch"] == 6


def test_active_download(issuer):
    root, host, state = enroll(issuer)
    with serving_policy(root / "policy.json"):
        result = run(issuer)
        assert result.returncode
        assert reader(root).get("/other", headers=family).status_code == 404
    assert run(issuer).returncode == 0
    assert reader(root).get("/other", headers=family).status_code == 200


def test_stale_host(issuer):
    # A concurrent staged successor can share the epoch. Reconcile forward
    # with the actual host head and the advanced authority, never a rollback.
    root, host, state = enroll(issuer)
    key = Ed25519PrivateKey.from_private_bytes(w.private(issuer / "policy.key"))
    state.update(sequence=2, previous=w.digest(w.private(issuer / "previous.json")))
    current = canonical_bytes(
        dict(state=state, signature=key.sign(p.DOMAIN + canonical_bytes(state)).hex())
    )
    p.publish(root, host, current)
    assert run(issuer).returncode
    assert not list(issuer.glob("*.ack"))
    assert p.acknowledged(root, host) == state
    restrictions = p.empty()
    restrictions["family"]["denied"] = ITEMS
    recovery = p.issue(
        key,
        json.loads(w.private(issuer / "enrollment.json")),
        json.loads(w.private(issuer / "authority.json")),
        restrictions,
        current,
    )
    assert p.publish(root, host, recovery) == w.digest(recovery)
    assert reader(root).get("/" + ITEMS[0], headers=family).status_code == 404


@pytest.mark.parametrize("audience", ["public", "family"])
def test_native_withdrawal(tmp_path, database, monkeypatch, audience):
    import asyncio

    import route_dependencies
    import split_routes
    from browser_scenarios.records import identifier
    from test_route_dependencies import independent_story
    from test_stories import STORIES, stage

    from genealogy.web.app import create_app
    from genealogy.web.repository import PostgresStore

    monkeypatch.chdir(tmp_path)
    inputs, story, asset, other = independent_story(tmp_path, audience)
    admin, dsns = database
    documents = {doc["audience"]: doc for doc in stage(tmp_path, inputs, admin, STORIES)}
    (tmp_path / "portraits").symlink_to(tmp_path / "assets")
    app = create_app(
        store=PostgresStore(*dsns),
        authorize_family=lambda request: bool(request.cookies.get("session")),
        portrait_root=tmp_path / "portraits",
    )
    headers = family if audience == "family" else {}
    inventory = {"assets": [asset["id"]], "stories": [story["id"], other["id"]]}
    coverage = {"epoch": 5}
    original = coverage.copy()
    for scope in documents:
        token = (
            TestClient(app)
            .get("/api/people", headers=family if scope == "family" else {})
            .json()["token"]
        )
        pin = dict(recovery=False, projection_profile=STORIES)
        original[scope] = asyncio.run(
            split_routes.probe(app, {}, scope, token, documents, inventory, pin)
        )
        coverage[scope] = asyncio.run(
            route_dependencies.refine(
                split_routes,
                original[scope],
                app,
                {},
                scope,
                documents,
                pin,
                reviewed=set(original[scope]["items"]),
            )
        )

    unrelated = "/stories/" + other["id"]
    control = "/api/sources/" + identifier("source", 3, historical=True)
    subject = story["subjects"][0]
    citation = story["story"]["figures"][0]["citation_id"]
    photo = f"/portraits/{audience}/" + asset["id"]
    source = "/sources/" + asset["source_id"]
    paths = [
        "/people/" + subject,
        "/family/" + subject,
        "/api/people/" + subject,
        "/stories/" + story["id"],
        "/stories",
        source,
        "/api" + source,
        "/api/people",
        "/api/sources",
        "/api/sources?q=Painted",
        "/people?q=Workshop",
        photo,
        photo + "/thumbnail",
    ]
    for item in (subject, citation, story["id"], asset["id"], asset["source_id"]):
        case = tmp_path / item
        case.mkdir()
        issuer = make_issuer(case)
        root, host, state = enroll(issuer)
        decision = json.loads(w.private(issuer / "withdraw.json"))
        decision["denied"] = {a: [item] if a == audience else [] for a in documents}
        store(issuer, "withdraw.json", decision)

        def client(baseline=False, coarse=False):
            measured = original if coarse else coverage
            return TestClient(
                ReleaseGateway(
                    app,
                    root / "policy.json",
                    measured,
                    GENERATIONS[int(baseline)],
                    baseline=baseline,
                ),
                headers=headers,
            )

        live = client()
        html = live.get(unrelated)
        assert html.status_code == 200 and other["title"] in html.text
        before = live.get(control)
        assert before.status_code == 200 and "Harbor inventory" in before.text
        for path in paths:
            assert live.get(path).status_code == 200, path
        assert live.get(photo, headers={"Range": "bytes=0-0"}).status_code == 206
        with locked(case / "operation.lock"):
            assert run(issuer).returncode
            assert live.get(photo).status_code == 404
            assert live.get(unrelated).content == html.content
        assert run(issuer).returncode == 0
        if audience == "public":
            assert live.get(photo, headers=family).status_code == 404
            assert live.get("/stories/" + story["id"], headers=family).status_code == 404
        assert client(coarse=True).get(unrelated).status_code == 404
        assert client(coarse=True).get(control).status_code == 404
        for reader_client in [live, client(), client(True)]:
            for path in paths:
                denied = reader_client.get(path)
                assert denied.status_code == 404 and not denied.content, path
                assert "no-store" in denied.headers["cache-control"]
            for path in (photo, photo + "/thumbnail"):
                for method, variant in split_routes.VARIANTS:
                    denied = reader_client.request(method, path, headers=dict(variant))
                    assert denied.status_code == 404 and not denied.content
                    assert not {"etag", "last-modified", "content-range"} & set(denied.headers)
        for active in (live, client()):
            assert active.get(unrelated).content == html.content
            assert active.get(unrelated + "?unknown=1").status_code == 404
            result = active.get(control)
            assert result.status_code == 200 and result.content == before.content
            assert "no-store" in result.headers["cache-control"]
        assert client(True).get(unrelated).status_code == 404
        assert client(True).get(control).status_code == 404
        with pytest.raises(p.Superseded):
            p.require_current(
                root,
                host,
                dict(policy_epoch=5, policy=state["policy"], policy_deadline=state["deadline"]),
                dict(data=dict(commit=state["head"]), recovery=dict(proof=state["proof"])),
                {role: dict(generation=g) for role, g in state["targets"].items()},
            )


def test_unknown_generation_item(issuer):
    # Also catches accidentally installing an older eligibility helper.
    root, _, _ = enroll(issuer)
    decision = json.loads(w.private(issuer / "withdraw.json"))
    decision["denied"]["family"] = ["unknown"]
    store(issuer, "withdraw.json", decision)
    assert run(issuer).returncode == 0
    assert reader(root).get("/other", headers=family).status_code == 404
