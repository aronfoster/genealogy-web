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


def enroll(issuer, proof=None):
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
    if proof is not None:
        state["proof"] = w.digest(canonical_bytes(proof))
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
    import os

    import route_review
    import split_routes
    from browser_scenarios.records import identifier
    from route_dependencies import dependencies
    from test_route_dependencies import independent_story
    from test_stories import STORIES, stage

    from genealogy.model import read_records
    from genealogy.web.app import create_app
    from genealogy.web.repository import PostgresStore

    monkeypatch.chdir(tmp_path)
    # Both the CLI and receiver run in fresh interpreters with network
    # connections disabled. PostgreSQL remains local to the test harness.
    offline = tmp_path / "offline"
    offline.mkdir()
    (offline / "sitecustomize.py").write_text("""
import sys
def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise PermissionError("offline withdrawal")
sys.addaudithook(offline)
""")
    original_path = os.environ.get("PYTHONPATH", "")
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
    records = {r["id"]: r for _, r in read_records(tmp_path / "corpus")}
    tokens = {
        scope: TestClient(app)
        .get("/api/people", headers=family if scope == "family" else {})
        .json()["token"]
        for scope in documents
    }

    def measure(recovery):
        pin = dict(recovery=recovery, projection_profile=STORIES, epoch=5)
        generation = GENERATIONS[int(recovery)]
        reviews = {}
        for scope, doc in documents.items():
            # Only these two inventoried controls have been reviewed for isolation.
            paths_for_scope = dependencies(doc, scope)
            selected = paths_for_scope.get(
                "/stories/" + other["id"], frozenset()
            ) | paths_for_scope.get(
                "/api/sources/" + identifier("source", 3, historical=True), frozenset()
            )
            reviews[scope] = route_review.prepare(
                generation, scope, doc, pin, records, reviewed=selected, extra_links=()
            )
        measured = dict(inventory, generation=generation, route_reviews=reviews)
        apps = {scope: (app, {}) for scope in documents}
        # The test owns these invented decisions. A real worker must retrieve
        # the independently accepted digests outside the candidate.
        approvals = {scope: r["binding"] for scope, r in reviews.items()}
        result = asyncio.run(
            split_routes.measure_reader(
                apps, tokens, documents, measured, pin, accepted_reviews=approvals
            )
        )
        return dict(result, epoch=5)

    coverage, original = measure(False), measure(True)
    assert all(set(original[a]["results"].values()) == {"audience"} for a in documents)
    # A real pre-withdrawal database dump. The host authority is separate.
    archive = tmp_path / "before.dump"
    # libpq omits the password from info.dsn. Keep it out of tool arguments.
    from psycopg.conninfo import conninfo_to_dict

    password = conninfo_to_dict(os.environ["TEST_DATABASE_URL"]).get("password")
    if password:
        monkeypatch.setenv("PGPASSWORD", password)
    subprocess.run(["pg_dump", "-Fc", "-f", str(archive), admin.info.dsn], check=True)
    proof = {
        role: dict(generation=g, coverage=w.digest(canonical_bytes(row)))
        for role, g, row in (
            ("primary", GENERATIONS[0], coverage),
            ("recovery", GENERATIONS[1], original),
        )
    }
    signing = Ed25519PrivateKey.generate()
    # Disposable measurement signature only. This is not release admission.
    signature = signing.sign(canonical_bytes(proof))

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
        root, host, state = enroll(issuer, proof)

        def switch_guard(primary=coverage):
            with locked(host / "policy.lock"):
                signing.public_key().verify(signature, canonical_bytes(proof))
                for role, row in (("primary", primary), ("recovery", original)):
                    if w.digest(canonical_bytes(row)) != proof[role]["coverage"]:
                        raise ValueError("coverage differs from signed measurement")
                p.require_current(
                    root,
                    host,
                    dict(policy_epoch=5, policy=state["policy"], policy_deadline=state["deadline"]),
                    dict(
                        data=dict(commit=state["head"]),
                        recovery=dict(proof=w.digest(canonical_bytes(proof))),
                    ),
                    proof,
                )

        switch_guard()
        with pytest.raises(ValueError, match="coverage differs"):
            switch_guard(coverage | dict(epoch=6))
        decision = json.loads(w.private(issuer / "withdraw.json"))
        decision["denied"] = {a: [item] if a == audience else [] for a in documents}
        store(issuer, "withdraw.json", decision)

        def client(baseline=False, coarse=False):
            measured = original if coarse or baseline else coverage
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
        monkeypatch.setenv("PYTHONPATH", str(offline) + os.pathsep + original_path)
        if item == asset["id"]:
            # Interrupt a real portrait send after headers, while admission
            # remains pinned. No success may be returned while bytes drain.
            async def during_download(scope, receive, send):
                async def pause(message):
                    if message["type"] == "http.response.body" and message.get("body"):
                        assert run(issuer).returncode
                        assert live.get(photo).status_code == 404
                    await send(message)

                await live.app(scope, receive, pause)

            assert TestClient(during_download, headers=headers).get(photo).status_code == 200
        with locked(case / "operation.lock"):
            assert run(issuer).returncode
            with pytest.raises(p.Pending):
                switch_guard()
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
            switch_guard()
        assert run(issuer).returncode == 0
        with pytest.raises(p.Superseded):
            switch_guard()
        if item == asset["id"]:
            monkeypatch.setenv("PYTHONPATH", original_path)
            restored_restart(
                admin, dsns, archive, root, coverage, original, headers, photo, control
            )
            with pytest.raises(p.Superseded):
                switch_guard()


def restored_restart(admin, dsns, archive, root, coverage, original, headers, photo, control):
    """Restore into a new disposable database and start both gateways from disk."""
    import uuid

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    name = "restored_" + uuid.uuid4().hex
    with psycopg.connect(admin.info.dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            dest = make_conninfo(admin.info.dsn, dbname=name)
            subprocess.run(["pg_restore", "--exit-on-error", "-d", dest, str(archive)], check=True)
            config = dict(
                dsns=[make_conninfo(d, dbname=name) for d in dsns],
                root=str(root),
                rows=[coverage, original],
                headers=headers,
                photo=photo,
                control=control,
            )
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    """
import json,sys
from pathlib import Path
from withdraw_consumer import GENERATIONS, ReleaseGateway, TestClient
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore
c=json.load(sys.stdin)
for i,row in enumerate(c["rows"]):
    app=create_app(store=PostgresStore(*c["dsns"]),authorize_family=lambda req: bool(req.cookies.get("session")),portrait_root=Path.cwd()/"portraits")
    client=TestClient(ReleaseGateway(app,Path(c["root"])/"policy.json",row,GENERATIONS[i],baseline=bool(i)),headers=c["headers"])
    assert client.get(c["photo"]).status_code==404
    assert client.get(c["control"]).status_code==(404 if i else 200)
    assert client.get("/static/site.css").status_code==200
""",
                ],
                input=canonical_bytes(config),
                check=True,
                timeout=30,
            )
        finally:
            db.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


def test_unknown_generation_item(issuer):
    # Also catches accidentally installing an older eligibility helper.
    root, _, _ = enroll(issuer)
    decision = json.loads(w.private(issuer / "withdraw.json"))
    decision["denied"]["family"] = ["unknown"]
    store(issuer, "withdraw.json", decision)
    assert run(issuer).returncode == 0
    assert reader(root).get("/other", headers=family).status_code == 404
