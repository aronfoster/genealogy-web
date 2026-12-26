"""Disposable combined site. Replace systemd, peer login and Firebase identity only."""

import argparse
import grp
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import backup_archive
import httpx
import psycopg
import pytest
import site_update as updater
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize
from combined_adoption import load_trust, verify_adoption_plan
from combined_preflight import compare_backup
from operation_files import Stop, read_json, write_json
from psycopg.rows import dict_row
from test_first_switch import export, git, postgres_cluster, seed
from test_projection_contract import png, samples

from genealogy.database import migrate_database
from genealogy.importer import import_corpus
from genealogy.input_options import load_publication_inputs
from genealogy.model import read_records, write_record

SERVER = """
import os,sys,uvicorn
from genealogy.auth.database import AuthzStore
from genealogy.auth.identity import Identity
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore
access=AuthzStore(sys.argv[4])
def allowed(request):
    uid=request.cookies.get("fixture")
    if not uid: return False
    email=uid+"@example.org"
    return access.allowed(Identity("demo",uid,email,email))
app=create_app(store=PostgresStore(*sys.argv[2:4]),authorize_family=allowed)
uvicorn.run(app,host="127.0.0.1",port=int(sys.argv[1]),access_log=False)
"""


def commit(path):
    git(path, "add", ".")
    git(
        path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "fixture",
    )
    return git(path, "rev-parse", "HEAD")


def test_site_commands(tmp_path, monkeypatch, capsys, migrations_through_009):
    binaries = os.getenv("FIRST_SWITCH_PG16", "/usr/lib/postgresql/16/bin")
    monkeypatch.setenv("PATH", binaries + ":" + os.environ["PATH"])
    with ExitStack() as stack:
        with migrations_through_009:
            dsn, _, secret, connect = stack.enter_context(
                postgres_cluster(("combined",), ("public_ro", "family_ro", "authz_runtime"))
            )
        with connect("combined", autocommit=True, row_factory=dict_row) as db:
            exercise(tmp_path, monkeypatch, db, dsn, secret, capsys)


def verify_deployed_backup(site, data, h):
    scratch = h.tmp_path
    software = read_json(site.journal)["runtime_commit"]
    corpus = git(data, "rev-parse", "HEAD")
    assert software != corpus
    source = site.measure_predecessor(software)
    assert source["previous"]["commit"] == software
    assert source["previous"]["corpus_commit"] == corpus
    folder = scratch / "snapshot"
    folder.mkdir(mode=0o700)
    write_json(folder / "source-manifest.json", source)
    live = site.export_live_authz(scratch)
    write_json(folder / "authz.json", live)
    with (folder / "authz.dump").open("xb") as stream:
        updater.run("pg_dump", "-Fc", "--schema=authz", "-d", site.service, output=stream)
    backup_archive.package(folder, source["previous"], backup_archive.metadata(live))
    archive = folder / "backup.tar"
    statement = dict(h.statement, predecessor=source, backup_sha256=backup_archive.digest(archive))
    plan = verify_adoption_plan(
        h.write_plan(statement, h.initial_policy_raw), load_trust(h.trust_path)
    )
    assert plan.predecessor_commit == software
    assert plan.predecessor == site.measure_predecessor(software)
    compare_backup(archive, plan.backup_sha256, plan.predecessor, site.export_live_authz(folder))
    for field, swapped in (("corpus_commit", software), ("commit", corpus)):
        mismatch = dict(source, previous=dict(source["previous"], **{field: swapped}))
        with pytest.raises(Stop, match="Inconsistent"):
            compare_backup(archive, plan.backup_sha256, mismatch, live)


def exercise(tmp_path, monkeypatch, db, dsn, secret, capsys):
    root = tmp_path / "site"
    operator = tmp_path / "op"
    updates = operator / "provision/updates"
    updates.mkdir(parents=True, mode=0o700)
    write_json(updates / "pending.json", dict(phase="completed"))
    write_json(
        operator / "config.json",
        dict(
            domain="test.example.org",
            project="test-project",
            region="us-central1",
            zone="us-central1-a",
            instance="demo",
            runtime_sa="test@test-project.iam.gserviceaccount.com",
            build_year=2026,
        ),
    )
    combined = tmp_path / "combined"
    combined.mkdir()
    document = materialize(combined, historical=False)
    inputs = load_publication_inputs(argparse.Namespace(inputs=document))
    data = tmp_path / "data"
    data.mkdir()
    git(data, "init", "-qb", "main")
    shutil.copytree(combined / "corpus", data / "corpus")
    paths = json.loads(document.read_bytes())
    for field, dest in (
        ("family_roots", "private_inputs/family-roots.json"),
        ("name_policy", "scripts/canonical-shared-names.json"),
        ("historical_name_rules", "private_inputs/historical-names.json"),
        ("reviewed_name_contexts", "private_inputs/reviewed-name-contexts.json"),
    ):
        (data / dest).parent.mkdir(exist_ok=True)
        shutil.copy(combined / paths[field], data / dest)
    icon = data / "src/genealogy/web/static/favicon-32.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(png(size=32))
    commit(data)
    git(data, "remote", "add", "origin", data.as_uri())
    git(combined, "init", "-qb", "main")
    shutil.copytree(updater.WEB / "src", combined / "src")
    old = commit(combined)
    assets = tmp_path / "assets"
    shutil.copytree(combined / "assets", assets)
    assets.chmod(0o700)
    (assets / "slip.txt").chmod(0o600)
    import_corpus(
        combined / "corpus",
        db,
        old,
        asset_root=assets,
        build_year=2026,
        publication_inputs=inputs,
        name_policy=inputs.name_policy,
    )
    # Exercise the installed reader, separate private archive and real updater.
    example = tmp_path / "portrait-fixture"
    example.mkdir()
    _, _, portrait = samples(example, "public")
    name = next(
        r
        for _, r in read_records(data / "corpus")
        if r.get("assertion_type") == "person.name" and r["subject_id"] == identifier("person", 1)
    )
    for _, item in read_records(example / "corpus"):
        if item["id"] not in {
            identifier(k, n, historical=True)
            for k, n in [
                ("assertion", 601),
                ("asset", 600),
                ("source", 600),
                ("citation", 600),
                ("consent", 600),
                ("consent", 601),
            ]
        }:
            continue
        if item["type"] == "assertion":
            item["dependencies"] = [name["id"]]
            item["subject_id"] = identifier("person", 1)
        if item["type"] == "consent":
            item["person_id"] = identifier(
                "person", 1 if item["person_id"] == identifier("person", 1, historical=True) else 2
            )
        if item["type"] == "asset":
            item["portrait"]["depicted_people"] = [identifier("person", i) for i in (1, 2)]
        write_record(data / "corpus", item)
    file = assets / portrait["sha256"]
    file.write_bytes(png())
    file.chmod(0o600)
    commit(data)
    seed(db)
    repo = root / "releases" / old / "checkout"
    repo.parent.mkdir(parents=True)
    combined.rename(repo)
    (repo / ".venv").symlink_to(Path(sys.executable).parents[1])
    (root / "current").symlink_to(repo.parent)
    write_json(root / "operation.json", dict(runtime_commit=old, phase=updater.READY))
    web = tmp_path / "software"
    subprocess.run(["git", "clone", "-q", updater.WEB, web], check=True)
    git(web, "checkout", "-B", "main")
    new = git(web, "rev-parse", "HEAD")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    class Local(updater.Site):
        group = grp.getgrgid(os.getgid()).gr_name
        interpreter = sys.executable
        service = dsn("combined")
        address = f"http://127.0.0.1:{port}"
        profile = "synthetic"
        proc = None
        fail_backup = False
        fail_start = False

        def database(self):
            monkeypatch.setenv("PGPASSWORD", db.info.password)

        def dump(self, stream):
            if self.fail_backup:
                raise RuntimeError("backup")
            updater.run("pg_dump", "-Fc", "-d", self.service, output=stream)

        def statistics(self):
            db.execute(updater.STATISTICS_SQL)

        def control(self, action):
            if action == "stop":
                if self.proc:
                    self.proc.terminate()
                    self.proc.wait(timeout=10)
                    self.proc = None
            elif action == "start":
                current = (root / "current").resolve()
                receipt = read_json(root / "operation.json")
                assert current.name == receipt["runtime_commit"]
                if receipt["phase"] == "starting":
                    assert self.journal.exists()
                else:
                    assert receipt["phase"] == updater.READY
                env = dict(PATH=os.environ["PATH"], PGPASSWORD=secret)
                if current.name == old:
                    env["PYTHONPATH"] = str(repo / "src")
                self.proc = subprocess.Popen(
                    [
                        current / "checkout/.venv/bin/python",
                        "-B",
                        "-c",
                        "raise SystemExit(1)"
                        if self.fail_start and current.name == new
                        else SERVER,
                        str(port),
                        *(
                            dsn("combined", "reader_" + role)
                            for role in ("public_ro", "family_ro", "authz_runtime")
                        ),
                    ],
                    env=env,
                    cwd=current,
                )
                if self.fail_start and current.name == new:
                    assert self.proc.wait(timeout=10) == 1
                    raise RuntimeError("startup")
            else:
                assert action == "is-active" and self.proc.poll() is None

    settings = layout(tmp_path, root, operator, assets, data)
    site = Local(settings)
    monkeypatch.setattr(updater, "ADMIN", [])
    site.db_args = ["-d", site.service]
    site.web = web
    site.units = ["genealogy.service"]
    site.config = read_json(operator / "config.json")
    from test_combined_adoption import Harness

    snapshot = tmp_path / "adoption-snapshot"
    snapshot.mkdir(mode=0o700)
    signing = Harness(snapshot)
    monkeypatch.setattr(updater, "Site", lambda: site)
    for key in list(os.environ):
        if key.startswith(("PG", "PYTHON", "UV_")):
            monkeypatch.delenv(key)

    def command(action):
        monkeypatch.setattr(sys, "argv", ["site_update.py", action])
        updater.main()

    person = identifier("person", 92)

    def check(public):
        for who in (None, "reader", "denied", "waiting"):
            with httpx.Client(
                base_url=site.address, trust_env=False, cookies={"fixture": who} if who else {}
            ) as client:
                family = who == "reader"
                for prefix in ("", "/api"):
                    for rid, visible in (
                        (person, public or family),
                        (identifier("person", 95), family),
                    ):
                        assert client.get(prefix + "/people/" + rid).status_code == (
                            200 if visible else 404
                        )
                    for name, visible in (
                        ("Umber Hinge", public or family),
                        ("Violet Candlewick", family),
                    ):
                        result = client.get(prefix + "/people", params=dict(scope="all", q=name))
                        assert result.status_code == 200
                        assert (
                            result.json()["total"] == 1
                            if prefix
                            else (
                                name
                                in result.text.split("<main")[-1]
                                .split("</main>")[0]
                                .split("</form>")[-1]
                            )
                        ) == visible
                aid = identifier("asset", 1)
                for path in (
                    "/assets/" + aid,
                    "/portraits/family/" + aid,
                    "/portraits/public/" + aid + "/thumbnail",
                ):
                    assert client.get(path).status_code == 404

    hangup = signal.getsignal(signal.SIGHUP)
    mask = os.umask(0o077)
    try:
        site.control("start")
        site.probe()
        check(True)
        (root / "releases" / new / "checkout").mkdir(parents=True)
        site.fail_backup = True
        original = site.proc
        with pytest.raises(SystemExit):
            command("deploy")
        assert original is site.proc and list((root / "backups").glob("*.partial"))
        site.fail_backup = False
        command("deploy")
        assert (root / "current").resolve().name == new
        verify_deployed_backup(site, data, signing)
        assert not list((root / "backups").glob("*.partial"))
        assert list((root / "releases").glob(".incomplete-*"))
        with httpx.Client(base_url=site.address, trust_env=False) as client:
            assert client.get("/favicon.ico").content == icon.read_bytes()
            url = "/portraits/public/" + portrait["id"]
            assert client.get(url).content == png()
            assert client.get(url + "/thumbnail").content == png()
            assert url in client.get("/people/" + identifier("person", 1)).text
        check(True)
        # The first deployment worked on 009. Now one unrelated unpublished
        # record would prevent the withdrawal from importing on that schema.
        write_record(
            data / "corpus",
            dict(
                id=identifier("place", 990),
                type="place",
                schema_version=1,
                visibility="unpublished",
                retired=False,
                label="Private workshop",
            ),
        )
        for _, row in read_records(data / "corpus"):
            if row["id"] == identifier("consent", 600, historical=True):
                row["decision"] = "withdraw"
                write_record(data / "corpus", row)
            if (
                row["id"] in (person, identifier("narrative", 92))
                or row.get("subject_id") == person
            ):
                row["visibility"] = "family"
                write_record(data / "corpus", row)
        commit(data)
        running = site.proc
        journal = site.journal.read_bytes()
        with pytest.raises(SystemExit, match="migration 010.*withdrawals have not taken effect"):
            command("deploy")
        assert site.proc is running and running.poll() is None
        assert site.journal.read_bytes() == journal
        assert len(list((root / "backups").glob("*.dump"))) == 1
        assert httpx.get(site.address + url, trust_env=False).status_code == 200
        with psycopg.connect(site.service, password=db.info.password) as operator_db:
            assert migrate_database(operator_db)[0] == "010_unpublished_visibility.sql"
        command("deploy")
        check(False)
        assert not (root / "reader-portraits" / portrait["sha256"]).exists()
        assert httpx.get(site.address + url, trust_env=False).status_code == 404
        db.execute("SELECT authz.submit_request('demo','waiting','waiting@example.org','updated')")
        saved = export(db, tmp_path / "before.json")
        assert len(list((root / "backups").glob("*.dump"))) == 2
        offline = tmp_path / "offline"
        data.rename(offline)
        command("rollback")
        assert (root / "current").resolve().name == old
        check(False)
        assert httpx.get(site.address + url, trust_env=False).status_code == 404
        assert export(db, tmp_path / "after.json")["tables"] == saved["tables"]
        running = site.proc
        with pytest.raises(SystemExit, match="No previous release"):
            command("rollback")
        assert site.proc is running and (root / "current").resolve().name == old
        offline.rename(data)
        site.fail_start = True

        class Disconnected:
            def write(self, message):
                raise BrokenPipeError

        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", Disconnected())
            with pytest.raises(SystemExit):
                command("deploy")
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        assert read_json(site.journal)["phase"] == updater.READY
        assert site.proc and (root / "current").resolve().name == old
        check(False)
        assert len(list((root / "backups").glob("*.dump"))) == 3
        db.execute(
            "SELECT authz.transition(member_id,2,'revoke','operator','test') FROM authz.email_identity WHERE normalized_email='reader@example.org'"
        )
        # The rollback had switched to old but had not yet confirmed readiness.
        site.fail_start = False
        site.control("stop")
        write_json(
            root / "operation.json",
            dict(
                phase="starting",
                runtime_commit=old,
                recovery=dict(runtime_commit=new, previous_commit=old),
            ),
        )
        capsys.readouterr()
        command("rollback")
        output = capsys.readouterr().out
        assert new[:12] + " is serving" in output and "run rollback again" in output
        assert (root / "current").resolve().name == new
        command("rollback")
        assert (root / "current").resolve().name == old
        assert read_json(site.journal)["previous_commit"] is None
        with httpx.Client(
            base_url=site.address, trust_env=False, cookies={"fixture": "reader"}
        ) as revoked:
            assert revoked.get("/api/people/" + person).status_code == 404
    finally:
        site.control("stop")
        os.umask(mask)
        signal.signal(signal.SIGHUP, hangup)


def test_launcher_refresh_and_offline_rollback(tmp_path):
    source = tmp_path / "origin"
    scripts = source / "scripts"
    scripts.mkdir(parents=True)
    git(source, "init", "-qb", "main")
    shutil.copy(updater.WEB / "scripts/site.sh", scripts)
    entry = scripts / "site_update.py"
    entry.write_text("raise SystemExit(1)")
    commit(source)
    clone = tmp_path / "host"
    subprocess.run(["git", "clone", "-q", source, clone], check=True)
    entry.write_text("import sys\nprint(sys.argv[1])\n")
    commit(source)
    launcher = ["sh", clone / "scripts/site.sh"]
    assert subprocess.check_output([*launcher, "deploy"]) == b"deploy\n"
    (clone / "dirty").touch()
    dirty = subprocess.run([*launcher, "deploy"], capture_output=True)
    assert dirty.returncode and b"local changes" in dirty.stderr
    source.rename(tmp_path / "offline")
    assert subprocess.check_output([*launcher, "rollback"]) == b"rollback\n"


def layout(tmp_path, root, operator, assets, data):
    settings = tmp_path / "site.json"
    write_json(
        settings,
        dict(
            release_root=str(root),
            operator_dir=str(operator),
            asset_root=str(assets),
            private_clone=str(data),
            owner_unit=str(tmp_path / "owner.service"),
            owner_socket=str(tmp_path / "http.sock"),
            pg_host=str(tmp_path / "pg"),
            reader_account="workshop-reader",
            reader_role="workshopReader",
            asset_mount=str(next(p for p in assets.parents if p.is_mount())),
            data_mount=str(tmp_path / "storage"),
        ),
    )
    return settings


def test_unloaded_unit_can_start_but_start_failure_propagates(monkeypatch, tmp_path):
    calls = []
    site = updater.Site(
        layout(
            tmp_path,
            tmp_path / "releases",
            tmp_path / "operator",
            tmp_path / "assets",
            tmp_path / "data",
        )
    )
    site.units = ["reader.service", "owner.service"]

    def systemctl(tool, action, *units, timeout):
        assert tool == "systemctl"
        calls.append((action, units))
        if action == "reset-failed" or (action == "start" and fail):
            raise subprocess.CalledProcessError(1, tool)

    monkeypatch.setattr(updater, "run", systemctl)
    fail = False
    site.control("start")
    site.control("is-active")
    assert calls == [
        ("reset-failed", tuple(site.units)),
        ("start", tuple(site.units)),
        ("is-active", ("reader.service",)),
        ("is-active", ("owner.service",)),
    ]
    fail = True
    with pytest.raises(subprocess.CalledProcessError):
        site.control("start")


def test_backup_and_import_share_endpoint(tmp_path, monkeypatch):
    operator = tmp_path / "operator"
    operator.mkdir()
    site = updater.Site(
        layout(tmp_path, tmp_path / "release", operator, tmp_path / "assets", tmp_path / "source")
    )
    alias = tmp_path / "alias"
    alias.symlink_to(site.pg_host)
    service = operator / "pg_service.conf"
    service.write_text(f"[genealogy_import]\nhost={alias}\ndbname=genealogy\n")
    service.chmod(0o600)
    monkeypatch.setenv("PGSERVICEFILE", "")
    monkeypatch.setattr(updater, "run", lambda *a, **kw: b"genealogy_deploy|genealogy")
    site.database()
    assert os.environ["PGSERVICEFILE"] == str(service)
    service.write_text(f"[genealogy_import]\nhost={alias}\nport=9876\ndbname=genealogy\n")
    with pytest.raises(updater.Stop):
        site.database()


def test_verified_portrait_union_and_withdrawal(tmp_path):
    import hashlib

    from genealogy.portrait import stage_portraits

    root = tmp_path / "site"
    root.mkdir()
    site = object.__new__(updater.Site)
    site.root = root
    site.group = grp.getgrgid(os.getgid()).gr_name
    archive = tmp_path / "private"
    archive.mkdir()
    records = []
    for i in range(3):
        data = png(size=i + 1)
        digest = hashlib.sha256(data).hexdigest()
        (archive / digest).write_bytes(data)
        records.append(dict(id=str(i), sha256=digest, storage_key=digest, portrait={}))

    def doc(*indices):
        return {
            "assets": [
                dict(
                    id=str(i),
                    sha256=records[i]["sha256"],
                    portrait_attribution="Album",
                    bytes_available=True,
                )
                for i in indices
            ]
        }

    staged = tmp_path / "first"
    alias = tmp_path / "archive-link"
    alias.symlink_to(archive, target_is_directory=True)
    records.append(dict(records[0], id="3"))
    stage_portraits(staged, alias, records, doc(0), doc(0, 1, 3))
    assert len(list(staged.iterdir())) == 2
    with pytest.raises(ValueError, match="invalid portrait"):
        stage_portraits(
            tmp_path / "mismatch",
            alias,
            records[:3] + [dict(records[3], storage_key=records[2]["sha256"])],
            doc(0, 3),
        )
    site.prune_portraits(site.install_portraits(staged))
    folder = root / "reader-portraits"
    assert {p.name for p in folder.iterdir()} == {r["sha256"] for r in records[:2]}
    for path in folder.iterdir():
        assert path.stat().st_mode & 0o777 == 0o640
        assert path.read_bytes() == (archive / path.name).read_bytes()
    second = tmp_path / "second"
    stage_portraits(second, archive, records, doc(), doc(1))
    # Simulate an interrupted import. The first set must still be complete.
    pending = site.install_portraits(second)
    assert len(pending) == 1 and pending[0].is_file()
    site.prune_portraits(site.install_portraits(second))
    assert {p.name for p in folder.iterdir()} == {records[1]["sha256"]}
    source = archive / records[1]["sha256"]
    source.write_bytes(b"bad")
    with pytest.raises(ValueError, match="invalid portrait"):
        stage_portraits(tmp_path / "third", archive, records, doc(1))
    source.unlink()
    source.symlink_to(archive / records[0]["sha256"])
    with pytest.raises(ValueError, match="unsafe portrait"):
        stage_portraits(tmp_path / "fourth", archive, records, doc(1))
    assert (folder / source.name).read_bytes() == png(size=2)
    empty = tmp_path / "empty"
    stage_portraits(empty, archive, records, doc(), doc())
    site.prune_portraits(site.install_portraits(empty))
    assert not list(folder.iterdir())
