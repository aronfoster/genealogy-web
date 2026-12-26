"""Explicit installed-wheel rehearsal. Only the queue and receiver are test doubles."""

import asyncio
import fcntl
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
import split_routes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from psycopg.conninfo import conninfo_to_dict
from route_review import binding, prepare
from split_gateway import ReleaseGateway, serving_policy
from starlette.testclient import TestClient
from test_route_dependencies import fixture_pair, independent_story, rid
from test_stories import STORIES, stage
from test_withdraw import GENERATIONS, make_issuer, run, store
from withdrawal_restart import restored_restart

from genealogy import withdraw as w
from genealogy.model import canonical_bytes, read_records
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore


def receive(root, public, previous):
    """One synthetic successor, sharing the serving fence with queued activation."""
    raw = sys.stdin.buffer.read()
    envelope = json.loads(raw)
    state = envelope["state"]
    Ed25519PublicKey.from_public_bytes(public).verify(
        bytes.fromhex(envelope["signature"]), w.DOMAIN + canonical_bytes(state)
    )
    assert state["previous"] == previous and state["epoch"] == 6
    with (root / "policy.lock").open("r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        store(root, "policy.json", state)
        lock.write(w.digest(canonical_bytes(state)).encode())
    print(w.digest(raw))


def queued_activation(root, contend=None):
    with serving_policy(root / "policy.json") as current:
        candidate = (root / "queued").read_text()
        if candidate != w.digest(canonical_bytes(current)):
            raise ValueError("superseded queue")
        if contend:
            contend()
        (root / "queued").replace(root / "active")


@pytest.mark.parametrize("audience", ["public", "family"])
def test_withdraw_wheel(tmp_path, database, monkeypatch, audience):
    assert Path(w.__file__).resolve().is_relative_to(sysconfig.get_path("purelib"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(split_routes.__file__).resolve().parent))
    admin, dsns = database
    inputs, story, asset, other = independent_story(tmp_path, "public")
    docs = {d["audience"]: d for d in stage(tmp_path, inputs, admin, STORIES)}
    records = {r["id"]: r for _, r in read_records(tmp_path / "corpus")}
    portraits = tmp_path / "portraits"
    portraits.symlink_to(tmp_path / "assets")
    app = create_app(
        store=PostgresStore(*dsns),
        authorize_family=lambda req: bool(req.cookies.get("session")),
        portrait_root=portraits,
    )
    family = {"cookie": "session=probe"}
    headers = family if audience == "family" else {}
    tokens = {
        a: TestClient(app)
        .get("/api/people", headers=family if a == "family" else {})
        .json()["token"]
        for a in docs
    }
    control_id = rid("source", 3)
    control = "/api/sources/" + control_id
    photo = "/portraits/public/" + asset["id"]
    joined = "/stories/" + other["id"]
    pair = fixture_pair()

    def measure(recovery):
        generation = GENERATIONS[int(recovery)]
        pin = dict(recovery=recovery, epoch=5, projection_profile=STORIES)
        link = (other["subjects"][0], asset["id"])

        def review(a, ids, links):
            return prepare(generation, a, docs[a], pin, records, reviewed=ids, extra_links=links)

        # Spell out the fixture decisions independently of producer extraction.
        links = sorted(
            [
                list(link),
                *[[asset["id"], rid("person", n)] for n in (1, 2)],
                *[[rid("assertion", n), rid("assertion", 900)] for n in (901, 902)],
                *[[rid("assertion", n), rid("assertion", 1)] for n in range(1001, 1018)],
            ]
        )
        accepted = {a: binding(generation, a, docs[a], pin, [control_id], links) for a in docs}
        rows = {a: review(a, {control_id}, (link,)) for a in docs}
        inventory = dict(
            generation=generation,
            assets=[asset["id"]],
            stories=[story["id"], other["id"]],
            route_reviews=rows,
        )

        def sweep():
            return asyncio.run(
                split_routes.measure_reader(
                    {a: (app, {}) for a in docs},
                    tokens,
                    docs,
                    inventory,
                    pin,
                    accepted_reviews=accepted,
                    accepted_pair=pair,
                )
            )

        # Recompute valid candidate bindings after each omission.
        for a in docs:
            original = rows[a]
            for altered in (review(a, set(), (link,)), review(a, {control_id}, ())):
                rows[a] = altered
                with pytest.raises(ValueError, match="unapproved"):
                    sweep()
            rows[a] = original
        result = sweep()
        for a in docs:
            for path, expected in [
                (joined, "audience"),
                (control, "audience" if recovery else [control_id]),
            ]:
                _, _, key, _ = asyncio.run(
                    split_routes.request(app, path, {}, family=a == "family")
                )
                assert result[a]["results"][key] == expected
        return dict(result, epoch=5)

    rows = [measure(False), measure(True)]
    archive = tmp_path / "before.dump"
    password = conninfo_to_dict(os.environ["TEST_DATABASE_URL"]).get("password")
    if password:
        monkeypatch.setenv("PGPASSWORD", password)
    subprocess.run(["pg_dump", "-Fc", "-f", str(archive), admin.info.dsn], check=True)
    issuer = make_issuer(tmp_path)
    key = Ed25519PrivateKey.from_private_bytes(w.private(issuer / "policy.key"))
    state = json.loads(w.private(issuer / "previous.json"))["state"]
    for grants in [state["permissions"], *state["generations"].values()]:
        grants["family"]["denied"] = []
    state["proof"] = w.digest(canonical_bytes([pair, rows]))
    prior = canonical_bytes(
        dict(state=state, signature=key.sign(w.DOMAIN + canonical_bytes(state)).hex())
    )
    store(issuer, "previous.json", prior)
    decision = json.loads(w.private(issuer / "withdraw.json"))
    decision.update(
        previous=w.digest(prior), denied={a: [asset["id"]] if a == audience else [] for a in docs}
    )
    store(issuer, "withdraw.json", decision)
    public = key.public_key().public_bytes_raw()
    store(
        issuer,
        "receive",
        f"""#!{sys.executable}
import sys
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from withdraw_wheel import receive, Path
receive(Path({str(tmp_path)!r}), {public!r}, {w.digest(prior)!r})
""".encode(),
    )
    (issuer / "receive").chmod(0o700)
    fence = tmp_path / "policy.json"
    store(tmp_path, "policy.json", state)
    token = w.digest(canonical_bytes(state))
    fence.with_suffix(".lock").write_text(token)
    queue = tmp_path / "queued"
    queue.write_text(token)

    def client(i, reader=app):
        return TestClient(
            ReleaseGateway(reader, fence, rows[i], GENERATIONS[i], baseline=bool(i)),
            headers=headers,
        )

    for i in range(2):
        assert client(i).get(photo).status_code == 200

    def contend():
        assert run(issuer).returncode != 0
        assert not list(issuer.glob("*.ack"))
        assert list(issuer.glob("withdraw-*.json"))

    queued_activation(tmp_path, contend)
    assert (tmp_path / "active").read_text() == token
    queue.write_text(token)

    async def interrupt(scope, receive, send):
        async def withdraw_before_delivery(message):
            if message["type"] == "http.response.start":
                assert message["status"] == 200
                assert run(issuer).returncode == 0
            await send(message)

        await app(scope, receive, withdraw_before_delivery)

    response = client(0, interrupt).get(photo)
    assert response.status_code == 404 and not response.content
    with serving_policy(fence) as current:
        assert current["epoch"] == 6 and not current["targets"]
        for generation in GENERATIONS[:2]:
            assert current["generations"][generation][audience]["denied"] == [asset["id"]]
    with pytest.raises(ValueError, match="superseded"):
        queued_activation(tmp_path)
    assert queue.exists()
    for i in range(2):
        reader = client(i)
        assert reader.get(photo).status_code == reader.get(joined).status_code == 404
        assert reader.get(control).status_code == (404 if i else 200)
        if audience == "family":
            assert TestClient(reader.app).get(photo).status_code == 200
    restored_restart(admin, dsns, archive, tmp_path, *rows, headers, photo, control)
    with pytest.raises(ValueError, match="superseded"):
        queued_activation(tmp_path)
