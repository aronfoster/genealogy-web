"""Linux / native PostgreSQL 16. No external database or serving target.

FIRST_SWITCH_PG16=/usr/lib/postgresql/16/bin python -m pytest -qs tests/test_first_switch.py

This exercises a locally assembled combined installation and offline staging.
The signatures cover disposable admission inputs. The withdrawal transport
acknowledges a digest only. No native updater journal, ingress or switch is exercised.
"""

import argparse
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import asset_transfer
import backup_archive as archive
import httpx
import psycopg
import pytest
from check_synthetic_browser import materialize
from check_web import serialized_migration
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from operation_files import Stop, write_json
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from test_release_admission import (
    JOBS,
    controller,
    sample,  # noqa: F401
)
from test_withdraw import ITEMS
from test_withdraw import issuer_fixture as policy_issuer  # noqa: F401

import genealogy
from genealogy import withdraw
from genealogy.auth import operator
from genealogy.importer import import_corpus
from genealogy.input_options import load_publication_inputs
from genealogy.model import canonical_bytes


@contextmanager
def phase(name):
    start = time.monotonic()
    try:
        yield
    finally:
        print(name, round(time.monotonic() - start, 3), "s")


@pytest.fixture
def cluster(monkeypatch):
    location = os.environ.get("FIRST_SWITCH_PG16", "/usr/lib/postgresql/16/bin")
    if "FIRST_SWITCH_PG16" not in os.environ and not Path(location, "postgres").exists():
        pytest.skip("set FIRST_SWITCH_PG16 to the native PostgreSQL 16 bin directory")
    for key in list(os.environ):
        if key.startswith("PG"):
            monkeypatch.delenv(key)
    binaries = Path(location).resolve(strict=True)

    def run(name, *args):
        subprocess.run([binaries / name, *args], check=True, timeout=60, stdout=subprocess.DEVNULL)

    for name in ("postgres", "pg_dump", "pg_restore"):
        assert b"(PostgreSQL) 16." in subprocess.check_output([binaries / name, "--version"])
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        data = Path(home) / "db"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = Path(home) / "password"
        password.write_text(os.urandom(32).hex())
        monkeypatch.setenv("PGPASSWORD", password.read_text())
        run(
            "initdb",
            "--pwfile",
            password,
            "-D",
            data,
            "-U",
            "postgres",
            "--no-locale",
            "-E",
            "UTF8",
            "-A",
            "scram-sha-256",
        )
        run(
            "pg_ctl",
            "-D",
            data,
            "-l",
            Path(home) / "log",
            "-o",
            f"-k '' -h 127.0.0.1 -p {port}",
            "-w",
            "start",
        )
        try:

            def dsn(db, user="postgres"):
                return make_conninfo(host="127.0.0.1", user=user, dbname=db, port=port)

            with psycopg.connect(dsn("postgres"), autocommit=True) as admin:
                assert admin.execute("SHOW data_directory").fetchone() == (str(data),)
                for name in ("combined", "restore_check", "candidate"):
                    admin.execute("CREATE DATABASE " + name)
                for name in ("combined", "candidate"):
                    with psycopg.connect(dsn(name), autocommit=True) as db:
                        serialized_migration(admin, db)
                reader_secret = os.urandom(24).hex()
                for audience in ("public", "family"):
                    admin.execute(
                        f"CREATE ROLE reader_{audience} LOGIN PASSWORD '{reader_secret}' IN ROLE genealogy_{audience}_ro"
                    )
            yield dsn, run, reader_secret
        finally:
            run("pg_ctl", "-D", data, "-m", "immediate", "-w", "stop")


def seed(db):
    for uid, action in (("reader", "approve"), ("waiting", None), ("denied", "revoke")):
        email = uid + "@example.org"
        db.execute("SELECT authz.register_verified('demo',%s,%s,%s)", (uid, email, email))
        db.execute("SELECT authz.submit_request('demo',%s,%s,'example')", (uid, email))
        if action:
            db.execute(
                "SELECT authz.transition(member_id,1,%s,'operator','test') FROM authz.email_identity WHERE normalized_email=%s",
                (action, email),
            )
    db.execute("SELECT authz.owner_add('demo','operator','operator@example.org','bootstrap','')")
    db.execute(
        "INSERT INTO authz.owner_operation SELECT id,gen_random_uuid(),'{}',1,now() FROM authz.owner_binding"
    )
    db.execute(
        "SELECT authz.feedback_claim(gen_random_uuid(),repeat('a',32),repeat('b',64),repeat('c',64))"
    )


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def measure(root, db):
    commit = git(root, "rev-parse", "HEAD")
    generation, revision, count = db.execute(
        "SELECT generation,corpus_commit,row_count FROM genealogy.active_generation JOIN operations.import_run USING(generation)"
    ).fetchone()
    if revision != commit or git(root, "status", "--porcelain"):
        raise Stop("combined checkout differs")
    assets = {}
    for path in (root / "assets").rglob("*"):
        if path.is_file():
            row = dict(byte_size=path.stat().st_size, sha256=archive.digest(path))
            with asset_transfer.open_verified(path, row):
                assets[str(path.relative_to(root))] = row
    assert assets
    return dict(
        previous=dict(commit=commit, generation=generation, rows=count), previous_assets=assets
    )


@contextmanager
def locked(path):
    with path.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with path.open("rb") as competing, pytest.raises(BlockingIOError):
            fcntl.flock(competing, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield


def export(db, path):
    db.execute("SET LOCAL timezone='UTC'")
    operator.run(db, argparse.Namespace(command="export", output=path))
    return json.loads(path.read_bytes())


def normalized(payload):
    return {
        table: sorted(json.dumps(row, sort_keys=True) for row in rows)
        for table, rows in payload["tables"].items()
    }


def capture(cluster, folder, source):
    dsn, run, _ = cluster
    folder.mkdir()
    write_json(folder / "source-manifest.json", source)
    with psycopg.connect(dsn("combined"), row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL ROLE genealogy_authz_operator")
        snapshot = db.execute("SELECT pg_export_snapshot() AS id").fetchone()["id"]
        payload = export(db, folder / "authz.json")
        run(
            "pg_dump",
            "--dbname",
            dsn("combined"),
            "--role=genealogy_authz_operator",
            "--snapshot",
            snapshot,
            "--schema=authz",
            "--strict-names",
            "--format=custom",
            "--no-acl",
            "--file",
            folder / "authz.dump",
        )
    archive.package(folder, source["previous"], archive.metadata(payload))
    return archive.digest(folder / "backup.tar"), normalized(payload)


def check(copy, digest, source, expected):
    archive.verify_copy(copy, digest)
    manifest, files = archive.read_archive(copy)
    if (
        manifest["release"] != source["previous"]
        or json.loads(files["source-manifest.json"]) != source
        or normalized(json.loads(files["authz.json"])) != expected
    ):
        raise Stop("inconsistent predecessor")


def restore(cluster, folder, copy, digest, source, expected):
    dsn, run, _ = cluster
    check(copy, digest, source, expected)
    archive.unpack(copy, folder)
    run(
        "pg_restore",
        "--dbname",
        dsn("restore_check"),
        "--no-owner",
        "--no-acl",
        "--single-transaction",
        "--exit-on-error",
        folder / "authz.dump",
    )
    with psycopg.connect(dsn("restore_check"), row_factory=dict_row) as db:
        assert normalized(export(db, folder / "restored.json")) == expected
        assert db.execute(
            "SELECT uid,authz.family_allowed(project,uid,normalized_email) AS allowed FROM authz.provider_binding JOIN authz.email_identity e ON e.id=identity_id ORDER BY uid"
        ).fetchall() == [
            dict(uid=u, allowed=u == "reader") for u in ("denied", "reader", "waiting")
        ]
        assert db.execute(
            "SELECT uid FROM authz.family_request WHERE decided_at IS NULL"
        ).fetchall() == [dict(uid="waiting")]


@contextmanager
def serving(root, dsn, reader_secret):
    # Import the reader from the invented combined checkout in a separate process.
    with socket.socket() as listener, httpx.Client(trust_env=False, timeout=2) as client:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/api/people"
        child = """
import socket, sys, uvicorn
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore
app=create_app(store=PostgresStore(*sys.argv[2:]))
uvicorn.Server(uvicorn.Config(app,log_level='warning')).run(sockets=[socket.socket(fileno=int(sys.argv[1]))])
"""
        fd = listener.fileno()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                child,
                str(fd),
                dsn("combined", "reader_public"),
                dsn("combined", "reader_family"),
            ],
            cwd=root,
            pass_fds=(fd,),
            env={"PGPASSWORD": reader_secret, "PATH": os.environ["PATH"]},
        )
        stop = threading.Event()
        results = []

        def probe():
            while not stop.wait(0.025):
                try:
                    results.append(client.get(url).raise_for_status().json() == baseline)
                except Exception:
                    results.append(False)

        worker = threading.Thread(target=probe)
        try:
            with phase("cold reader"):
                for _ in range(200):
                    assert proc.poll() is None
                    try:
                        baseline = client.get(url).raise_for_status().json()
                        break
                    except httpx.ConnectError:
                        time.sleep(0.05)
                else:
                    pytest.fail("reader startup timeout")
                assert baseline["total"] > 0
            worker.start()
            yield
            assert client.get(url).raise_for_status().json() == baseline
        finally:
            stop.set()
            if worker.ident:
                worker.join()
            proc.terminate()
            proc.wait(timeout=10)
        print("loopback successful/total", sum(results), len(results))
        assert results and all(results)


def sign_rehearsal(evidence, issuer, source, digest):
    # The API responses and enrollment are fixtures. Bind the actual local
    # predecessor and copied archive into a test-only owner statement.
    original, owner, signer = evidence
    proposal = controller(original)()
    for fault in ("direct", "missing", "stale-base"):
        values = deepcopy(original)
        config, _, website, records, _ = values
        merges = config["admission"]["software"]["merges"]
        if fault == "direct":
            merges.pop()
        elif fault == "missing":
            records[JOBS]["jobs"].clear()
        else:
            website["git/commits/" + merges[1]["commit"]]["parents"][0]["sha"] = "d" * 40
        with pytest.raises((ValueError, InvalidSignature, KeyError)):
            controller(values)()

    prior = json.loads((issuer / "previous.json").read_bytes())["state"]

    def statement(epoch):
        return canonical_bytes(
            dict(proposal=proposal.hex(), source=source, archive=digest, epoch=epoch)
        )

    approved = statement(prior["epoch"])
    signature = owner.sign(approved)
    assert controller(original)() == proposal
    owner.public_key().verify(signature, approved)
    issued = signer.sign(approved)

    token = withdraw.withdraw(issuer)

    def reject_stale():
        assert withdraw.withdraw(issuer) == token
        raw = next(issuer.glob("withdraw-*.ack")).read_bytes()
        assert withdraw.digest(raw) == token
        envelope = json.loads(raw)
        state = envelope["state"]
        key = Ed25519PrivateKey.from_private_bytes((issuer / "policy.key").read_bytes())
        key.public_key().verify(
            bytes.fromhex(envelope["signature"]), withdraw.DOMAIN + canonical_bytes(state)
        )
        assert state["epoch"] == prior["epoch"] + 1 and not state["targets"]
        with pytest.raises(InvalidSignature):
            signer.public_key().verify(issued, statement(state["epoch"]))
        for permissions in state["generations"].values():
            assert set(ITEMS) <= set(permissions["family"]["denied"])

    reject_stale()
    return reject_stale


def test_first_switch(cluster, tmp_path, request, issuer):
    dsn, _, reader_secret = cluster
    root = tmp_path / "site"
    root.mkdir()
    inputs = load_publication_inputs(argparse.Namespace(inputs=materialize(root, historical=False)))
    shutil.copytree(
        Path(genealogy.__file__).parent,
        root / "genealogy",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (root / "assets/slip.txt").chmod(0o600)
    git(root, "init", "-q")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Workshop",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "combined",
    )
    commit = git(root, "rev-parse", "HEAD")
    lock = tmp_path / "deploy.lock"
    lock.touch(mode=0o600)

    def install(db):
        import_corpus(
            root / "corpus",
            db,
            commit,
            asset_root=root / "assets",
            build_year=inputs.build_year,
            publication_inputs=inputs,
            name_policy=inputs.name_policy,
        )

    with psycopg.connect(dsn("combined"), autocommit=True) as db:
        with phase("combined import"):
            install(db)
            seed(db)
        with serving(root, dsn, reader_secret):
            with locked(lock), phase("backup"):
                source = measure(root, db)
                print(source)
                folder = tmp_path / "snapshot"
                digest, expected = capture(cluster, folder, source)
                copy = tmp_path / "copy.tar"
                with pytest.raises(FileNotFoundError):
                    check(copy, digest, source, expected)
                copy.write_bytes(b"broken")
                with pytest.raises(Stop):
                    check(copy, digest, source, expected)
                shutil.copyfile(folder / "backup.tar", copy)
                with pytest.raises(Stop, match="inconsistent"):
                    check(copy, digest, dict(source, previous_assets={}), expected)
            with locked(lock), phase("restore"):
                restore(cluster, tmp_path / "unpacked", copy, digest, measure(root, db), expected)
            reject_stale = sign_rehearsal(request.getfixturevalue("sample"), issuer, source, digest)

            def preflight():
                # Staging can proceed offline. The signed candidate cannot serve.
                reject_stale()
                with psycopg.connect(dsn("combined"), row_factory=dict_row) as live:
                    current = normalized(export(live, tmp_path / str(time.monotonic_ns())))
                check(copy, digest, measure(root, db), current)

            with locked(lock):
                db.execute("UPDATE authz.feedback_receipt SET state='pending'")
                with pytest.raises(Stop, match="inconsistent"):
                    preflight()
                db.execute("UPDATE authz.feedback_receipt SET state='prepared'")

            with psycopg.connect(dsn("candidate"), autocommit=True) as target:
                with locked(lock), phase("failed import"):
                    preflight()
                    target.execute(
                        "ALTER TABLE genealogy.projection_stage ADD CONSTRAINT reject_import CHECK(false)"
                    )
                    with pytest.raises(psycopg.errors.CheckViolation):
                        install(target)
                    target.execute(
                        "ALTER TABLE genealogy.projection_stage DROP CONSTRAINT reject_import"
                    )
                    assert not target.execute("SELECT * FROM operations.import_event").fetchall()
                with (
                    locked(lock),
                    phase("interrupted retry"),
                    psycopg.connect(dsn("candidate")) as interrupted,
                    pytest.raises(psycopg.OperationalError),
                    interrupted.transaction(),
                ):
                    preflight()
                    install(interrupted)
                    assert interrupted.execute(
                        "SELECT count(*) FROM operations.import_event"
                    ).fetchone() == (1,)
                    pid = interrupted.info.backend_pid
                    assert db.execute(
                        "SELECT pg_terminate_backend(%s,5000)", (pid,)
                    ).fetchone() == (True,)
                    interrupted.execute("SELECT 1")
                with locked(lock), phase("retry"):
                    assert not target.execute("SELECT * FROM operations.import_event").fetchall()
                    preflight()
                    install(target)
                    assert target.execute(
                        "SELECT count(*) FROM operations.import_event"
                    ).fetchone() == (1,)
                    assert measure(root, target) == source
                    assert measure(root, db) == source
                    with psycopg.connect(dsn("combined"), row_factory=dict_row) as live:
                        assert normalized(export(live, tmp_path / "final.json")) == expected
