"""Synthetic combined-host adoption tests via normal launcher and host dispatcher.

Exercises absent split installation selection, absent split pointer and stage
inventory, verified pre-switch backup checks, legacy journal preservation,
pre/post-switch interruption and retry, offline rollback, and late-withdrawal
refusal with baseline denial. No production host, keys or private data.
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import backup_archive as archive
import pytest
import site_update as updater
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from operation_files import Stop, atomic, read_json, write_json
from psycopg.conninfo import make_conninfo
from split_gateway import ReleaseGateway, result_id
from starlette.responses import Response
from starlette.testclient import TestClient
from test_site_update import commit, git, layout

from genealogy import withdraw as w
from genealogy.auth.operator import FEEDBACK_TABLES
from genealogy.model import canonical_bytes

OLD_COMMIT = "1" * 40
CORPUS_COMMIT = "4" * 40
PRIMARY_COMMIT = "2" * 40
RECOVERY_COMMIT = "3" * 40
DATA_COMMIT = "f" * 40
PRIMARY_GEN = "a" * 64
RECOVERY_GEN = "b" * 64
ITEMS = ["ast_example", "nar_example", "per_example", "src_example"]
FAMILY = {"cookie": "session=sample"}


def _store(path: Path, value: Any) -> Path:
    data = value if isinstance(value, bytes) else canonical_bytes(value)
    atomic(path, data)
    return path


def _make_release(root: Path, release_commit: str) -> Path:
    rel = root / "releases" / release_commit
    uvicorn = rel / "checkout" / ".venv" / "bin" / "uvicorn"
    uvicorn.parent.mkdir(parents=True, exist_ok=True)
    uvicorn.write_text("#!/bin/sh\nexit 0\n")
    uvicorn.chmod(0o755)
    for directory in (uvicorn.parent, *uvicorn.parents[1:5]):
        directory.chmod(0o750)
    if release_commit == OLD_COMMIT:
        (rel / "installed").touch(mode=0o600)
    else:
        generation = PRIMARY_GEN if release_commit == PRIMARY_COMMIT else RECOVERY_GEN
        write_json(rel / "installed", dict(commit=release_commit, generation=generation))
    return rel


def _authz_export(
    *, feedback_state: str = "prepared", member_status: str = "approved"
) -> dict[str, Any]:
    tables: dict[str, list[dict[str, Any]]] = {table: [] for table in FEEDBACK_TABLES}
    tables["member"] = [{"id": "mem_1", "status": member_status}]
    tables["decision"] = [
        {"id": "dec_1", "member_id": "mem_1", "occurred_at": "2026-12-20T12:00:00+00:00"}
    ]
    tables["feedback_receipt"] = [{"id": "fb_1", "state": feedback_state}]
    return {"format": "genealogy-authz-v1", "tables": tables}


def _package_backup(
    staging: Path,
    copy_path: Path,
    predecessor: dict[str, Any],
    authz_payload: dict[str, Any],
) -> str:
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(staging / "authz.json", json.dumps(authz_payload, sort_keys=True).encode())
    atomic(staging / "authz.dump", b"PGDMPsynthetic-combined-backup")
    atomic(staging / "source-manifest.json", json.dumps(predecessor, sort_keys=True).encode())
    archive.package(staging, predecessor["previous"], archive.metadata(authz_payload))
    shutil.copyfile(staging / "backup.tar", copy_path)
    copy_path.chmod(0o600)
    return archive.digest(copy_path)


def _page(path: str, *, readable: bool = True) -> Response:
    """The synthetic reader: only record listings depend on its database."""
    if path != "/api/people":
        return Response(path)
    if not readable:
        return Response("unavailable", status_code=503)
    return Response(
        json.dumps(dict(audience="public", token="public:" + "7" * 64, people=["invented name"]))
    )


def _gateway_client(
    root: Path,
    *,
    baseline: bool,
    readable: Callable[[], bool] = lambda: True,
    reader: Any = None,
) -> TestClient:
    results: dict[str, Any] = {}
    for path, ids in [
        ("/", "audience"),
        ("/api/people", "audience"),
        ("/robots.txt", []),
        ("/other", ["unrelated"]),
        ("/search", ITEMS),
        *[(f"/{item}", [item]) for item in ITEMS],
    ]:
        scope = dict(method="GET", raw_path=path.encode(), query_string=b"", headers=[])
        response = _page(path)
        key = result_id(scope, 200, w.digest(response.body), response.raw_headers)
        results[key] = ids

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await _page(scope["path"], readable=readable())(scope, receive, send)

    membership = dict(
        results=results, items=[*ITEMS, "unrelated"], item_free_routes=["GET /static/site.css"]
    )
    return TestClient(
        ReleaseGateway(
            reader or app,
            root / "policy.json",
            dict(epoch=5, public=membership, family=membership),
            RECOVERY_GEN if baseline else PRIMARY_GEN,
            baseline=baseline,
        )
    )


@contextmanager
def serve(h):
    # The listener independently follows the service actually started by
    # control(), including an unfenced combined reader and a stopped service.
    gateways = {
        commit: _gateway_client(
            h.root,
            baseline=baseline,
            readable=lambda c=commit: c not in h.unreadable,
            reader=h.readers.get(commit),
        ).app
        for commit, baseline in ((PRIMARY_COMMIT, False), (RECOVERY_COMMIT, True))
    }

    async def app(scope, receive, send):
        active = h.serving()
        if active is None:
            await Response(status_code=503)(scope, receive, send)
        elif active in gateways:
            await gateways[active](scope, receive, send)
        else:
            await _page(scope["path"])(scope, receive, send)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        config = uvicorn.Config(app, lifespan="off", access_log=False, log_level="error", ws="none")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture(autouse=True)
def gateway_servers(monkeypatch):
    with ExitStack() as stack:

        def listen(h):
            if not hasattr(h, "listener"):
                h.listener = stack.enter_context(serve(h))
                monkeypatch.setattr(updater.Site, "address", h.listener)
            return h.listener

        monkeypatch.setattr(Harness, "listen", listen, raising=False)
        yield


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        from combined_adoption import POLICY_DOMAIN

        self.tmp_path = tmp_path
        self.root = tmp_path / "site"
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o750)
        self.operator = tmp_path / "op"
        self.updates = self.operator / "provision" / "updates"
        self.updates.mkdir(parents=True, mode=0o700)
        self.assets = tmp_path / "assets"
        self.assets.mkdir(mode=0o700)
        self.data = tmp_path / "data"
        self.data.mkdir(mode=0o700)

        # Legacy journals that MUST survive adoption untouched (same inodes & bytes).
        write_json(self.updates / "pending.json", dict(phase="completed"))
        write_json(self.updates / "receipt.json", dict(history="legacy-host-journal-v1"))
        write_json(
            self.operator / "config.json",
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

        # Existing combined release + staged split primary & recovery releases.
        self.old_rel = _make_release(self.root, OLD_COMMIT)
        self.primary_rel = _make_release(self.root, PRIMARY_COMMIT)
        self.recovery_rel = _make_release(self.root, RECOVERY_COMMIT)
        (self.root / "current").symlink_to(self.old_rel)
        write_json(
            self.root / "operation.json",
            dict(runtime_commit=OLD_COMMIT, phase=updater.READY),
        )

        self.legacy_snapshot = self._snapshot_legacy()

        self.predecessor: dict[str, Any] = {
            "previous": {
                "commit": OLD_COMMIT,
                "corpus_commit": CORPUS_COMMIT,
                "generation": "combined-gen-1",
                "rows": 480,
            },
            "previous_assets": {
                "assets/slip.txt": {"byte_size": 26, "sha256": hashlib.sha256(b"slip").hexdigest()}
            },
        }
        self.live_predecessor = deepcopy(self.predecessor)
        self.live_authz = _authz_export()

        self.backup_path = tmp_path / "verified-copy.tar"
        self.backup_sha256 = _package_backup(
            tmp_path / "backup-stage",
            self.backup_path,
            self.predecessor,
            self.live_authz,
        )

        # Separate Ed25519 keys for owner, adoption issuer, and policy authority.
        self.owner_key = Ed25519PrivateKey.generate()
        self.adoption_key = Ed25519PrivateKey.generate()
        self.policy_key = Ed25519PrivateKey.generate()

        self.trust_path = _store(
            tmp_path / "adoption-trust.json",
            dict(
                installation="demo",
                owner_key=self.owner_key.public_key().public_bytes_raw().hex(),
                adoption_key=self.adoption_key.public_key().public_bytes_raw().hex(),
                policy_key=self.policy_key.public_key().public_bytes_raw().hex(),
            ),
        )

        deadline = int(time.time()) + 900
        permissions = dict(
            public=dict(denied=[], deadlines={}),
            family=dict(denied=[], deadlines={"soon": deadline - 5}),
        )
        policy_state = dict(
            installation="demo",
            sequence=1,
            previous="0" * 64,
            head=DATA_COMMIT,
            processed_head=True,
            epoch=5,
            policy="e" * 64,
            deadline=deadline,
            permissions=permissions,
            generations={PRIMARY_GEN: deepcopy(permissions), RECOVERY_GEN: deepcopy(permissions)},
            targets=dict(primary=PRIMARY_GEN, recovery=RECOVERY_GEN),
            proof="3" * 64,
            clean={},
        )
        self.policy_state = policy_state
        self.initial_policy_raw = canonical_bytes(
            dict(
                state=policy_state,
                signature=self.policy_key.sign(POLICY_DOMAIN + canonical_bytes(policy_state)).hex(),
            )
        )

        self.statement: dict[str, Any] = dict(
            version=1,
            installation="demo",
            predecessor=self.predecessor,
            backup_sha256=self.backup_sha256,
            primary=dict(commit=PRIMARY_COMMIT, generation=PRIMARY_GEN),
            recovery=dict(commit=RECOVERY_COMMIT, generation=RECOVERY_GEN),
            data_commit=DATA_COMMIT,
            policy_epoch=5,
            policy="e" * 64,
            policy_deadline=deadline,
            proof="3" * 64,
        )
        self.plan_path = self.write_plan(self.statement, self.initial_policy_raw)
        self.unreadable: set[str] = set()
        self.readers: dict[str, Any] = {}
        self.settings = layout(tmp_path, self.root, self.operator, self.assets, self.data)
        self.site = self._make_site()

    def write_plan(
        self,
        statement: dict[str, Any],
        policy_raw: bytes,
        *,
        signer: Ed25519PrivateKey | None = None,
        name: str = "adoption-plan.json",
    ) -> Path:
        from combined_adoption import ADOPTION_DOMAIN

        key = signer or self.adoption_key
        sig = key.sign(ADOPTION_DOMAIN + canonical_bytes(statement)).hex()
        payload = dict(
            statement=statement,
            signature=sig,
            policy_envelope=json.loads(policy_raw.decode()),
        )
        return _store(self.tmp_path / name, payload)

    def _snapshot_legacy(self) -> dict[str, tuple[int, bytes]]:
        files = [
            self.updates / "pending.json",
            self.updates / "receipt.json",
            self.root / "operation.json",
        ]
        return {str(p): (p.stat().st_ino, p.read_bytes()) for p in files}

    def assert_legacy_preserved(self) -> None:
        assert self._snapshot_legacy() == self.legacy_snapshot

    def _make_site(self) -> Any:
        harness = self

        class SyntheticSite(updater.Site):
            group = grp.getgrgid(os.getgid()).gr_name
            _run_adoption = updater.Site._adopt_locked
            active_target: str | None = OLD_COMMIT
            running: bool = True
            actions: list[tuple[str, str | None]] = []
            fail_start_for: str | None = None
            crash_on_start: bool = False
            before_switch_hook: Any = None

            def database(self) -> None:
                return None

            def measure_predecessor(self, active_commit: str) -> dict[str, Any]:
                assert active_commit == OLD_COMMIT
                return deepcopy(harness.live_predecessor)

            def export_live_authz(self, work: Path) -> dict[str, Any]:
                return deepcopy(harness.live_authz)

            def control(self, action: str) -> None:
                if action == "stop":
                    if self.before_switch_hook is not None:
                        hook = self.before_switch_hook
                        self.before_switch_hook = None
                        hook()
                    self.running = False
                    self.actions.append(("stop", self.active_target))
                elif action == "start":
                    current = (harness.root / "current").resolve().name
                    self.active_target = current
                    self.actions.append(("start", current))
                    if self.crash_on_start and current == PRIMARY_COMMIT:
                        self.crash_on_start = False
                        raise RuntimeError("simulated post-switch interruption")
                    if self.fail_start_for == current:
                        raise RuntimeError("simulated startup failure")
                    self.running = True
                elif action == "is-active":
                    if not self.running:
                        raise subprocess.CalledProcessError(3, "systemctl")
                else:
                    raise AssertionError(action)

            def probe(self, *, split=False) -> None:
                assert self.running
                self.actions.append(("probe", self.active_target))

            def measure_serving(self, role, slot):
                assert self.active_target == slot["commit"]
                assert harness.statement[role] == slot

            def await_database(self, role, slot):
                assert self.active_target not in harness.unreadable

        site = SyntheticSite(self.settings)
        site.actions = []
        return site

    def serving(self) -> str | None:
        return self.site.active_target if self.site.running else None

    def use_real_checks(self) -> str:
        """Bind the updater's own HTTP checks to the listener for the active slot."""
        address = self.listen()
        for name in ("probe", "measure_serving", "await_database"):
            setattr(self.site, name, getattr(updater.Site, name).__get__(self.site))
        self.site.database_wait = 0
        return address

    def adopt(self):
        self.site.adopt(self.plan_path, self.trust_path, self.backup_path)

    def make_withdraw_issuer(self, *, operation_lock: bool = True) -> Path:
        address = self.listen()
        issuer = self.tmp_path / "withdraw-issuer"
        issuer.mkdir(mode=0o700, exist_ok=True)
        _store(issuer / "policy.key", self.policy_key.private_bytes_raw())
        _store(
            issuer / "enrollment.json",
            dict(
                installation="demo",
                owner_key=self.owner_key.public_key().public_bytes_raw().hex(),
                issuer_key=self.adoption_key.public_key().public_bytes_raw().hex(),
            ),
        )
        auth = dict(
            data=DATA_COMMIT,
            policy="e" * 64,
            policy_epoch=5,
            policy_deadline=self.policy_state["deadline"],
            processed_head=True,
            recovery_issuer="d" * 64,
        )
        _store(issuer / "authority.json", auth)
        _store(issuer / "previous.json", self.initial_policy_raw)
        _store(
            issuer / "withdraw.json",
            dict(
                previous=w.digest(self.initial_policy_raw),
                authority=w.digest(canonical_bytes(auth)),
                denied=dict(public=[], family=ITEMS),
            ),
        )
        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        op_lock_arg = (
            repr(str(self.operator / "provision" / "operation.lock")) if operation_lock else "None"
        )
        receive = issuer / "receive"
        receive.write_text(
            f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(scripts_dir)!r})
from combined_adoption import publish_policy
from site_update import Site
Site.address = {address!r}
op = {op_lock_arg}
print(publish_policy(Path({str(self.root)!r}), Path({str(self.updates / "split-authority")!r}), sys.stdin.buffer.read(), operation_lock=Path(op) if op else None))
"""
        )
        receive.chmod(0o700)
        return issuer


def test_launcher_dispatches_adopt_offline_and_rejects_dirty(tmp_path: Path) -> None:
    source = tmp_path / "origin"
    scripts = source / "scripts"
    scripts.mkdir(parents=True)
    git(source, "init", "-qb", "main")
    shutil.copy(updater.WEB / "scripts/site.sh", scripts)
    (scripts / "site_update.py").write_text("import sys\nprint(' '.join(sys.argv[1:]))\n")
    commit(source)

    clone = tmp_path / "host"
    subprocess.run(["git", "clone", "-q", source, clone], check=True)
    source.rename(tmp_path / "offline")
    launcher = ["sh", clone / "scripts/site.sh"]

    # adopt must work offline without touching origin and forward arguments intact.
    result = subprocess.run(
        [*launcher, "adopt", "--plan", "/tmp/p", "--trust", "/tmp/t", "--backup", "/tmp/b"],
        capture_output=True,
        check=True,
    )
    assert result.stdout == b"adopt --plan /tmp/p --trust /tmp/t --backup /tmp/b\n"

    # adopt must reject a dirty checkout.
    (clone / "dirty").touch()
    dirty = subprocess.run([*launcher, "adopt"], capture_output=True)
    assert dirty.returncode != 0 and b"local changes" in dirty.stderr


def test_authenticated_adoption_and_offline_recovery_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = Harness(tmp_path)
    monkeypatch.setattr(updater, "Site", lambda: h.site)

    # Absent split installation, split pointer, and stage inventory before adoption.
    assert not (h.updates / "split-installation.json").exists()
    assert not (h.root / "split-current").exists()
    assert not (h.root / "stage-inventory.json").exists()

    # Unauthenticated / forged signature is rejected before interrupting combined reader.
    forged = h.write_plan(
        h.statement,
        h.initial_policy_raw,
        signer=Ed25519PrivateKey.generate(),
        name="forged.json",
    )
    with pytest.raises(Stop):
        h.site.adopt(forged, h.trust_path, h.backup_path)
    assert (h.root / "current").resolve() == h.old_rel
    assert h.site.actions == []
    h.assert_legacy_preserved()

    # Dispatch through site_update.main() with adopt arguments.
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "site_update.py",
            "adopt",
            "--plan",
            str(h.plan_path),
            "--trust",
            str(h.trust_path),
            "--backup",
            str(h.backup_path),
        ],
    )
    updater.main()

    assert (h.root / "current").resolve() == h.primary_rel
    assert (h.root / "split-current").resolve() == h.primary_rel
    assert (h.root / "stage-inventory.json").is_file()
    assert (h.updates / "split-installation.json").is_file()
    assert not (h.updates / "split-pending.json").exists()
    receipt = read_json(h.updates / "split-receipt.json")
    assert receipt["active_role"] == "primary"
    assert receipt["active_commit"] == PRIMARY_COMMIT
    assert receipt["recovery"]["commit"] == RECOVERY_COMMIT
    h.assert_legacy_preserved()

    # Re-running adopt or legacy deploy is refused once adopted.
    with pytest.raises(Stop, match="already adopted"):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    with pytest.raises(Stop, match="Existing split state"):
        h.site.update("deploy")

    # Offline rollback switches to recovery baseline and consumes rollback target.
    monkeypatch.setattr(sys, "argv", ["site_update.py", "rollback"])
    updater.main()
    assert (h.root / "current").resolve() == h.recovery_rel
    assert (h.root / "split-current").resolve() == h.recovery_rel
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "recovery"
    h.assert_legacy_preserved()

    # A second rollback must never roll forward.
    with pytest.raises(Stop, match="No previous release"):
        h.site.update("rollback")
    assert (h.root / "current").resolve() == h.recovery_rel


@pytest.mark.parametrize("fault", ["missing", "corrupt", "asset_drift", "authz_drift", "revoked"])
def test_pre_switch_backup_verification_refuses_before_stopping(tmp_path: Path, fault: str) -> None:
    h = Harness(tmp_path)
    if fault == "missing":
        h.backup_path.unlink()
    elif fault == "corrupt":
        h.backup_path.write_bytes(b"corrupted-archive")
    elif fault == "asset_drift":
        h.live_predecessor["previous_assets"] = {}
    elif fault == "authz_drift":
        h.live_authz["tables"]["feedback_receipt"][0]["state"] = "pending"
    elif fault == "revoked":
        h.live_authz["tables"]["member"][0]["status"] = "revoked"

    with pytest.raises((Stop, FileNotFoundError)):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)

    # Combined reader was never stopped and no split pointer was created.
    assert h.site.actions == []
    assert (h.root / "current").resolve() == h.old_rel
    assert not (h.root / "split-current").exists()
    assert not (h.updates / "split-installation.json").exists()
    h.assert_legacy_preserved()


def test_measured_predecessor_and_read_only_authorization_export(tmp_path, database):
    db, _ = database
    h = Harness(tmp_path)
    db.execute(
        "INSERT INTO operations.import_run (generation,corpus_commit,schema_version,row_count) "
        "VALUES ('combined-gen-1', %s, 1, 480)",
        (CORPUS_COMMIT,),
    )
    db.execute("INSERT INTO genealogy.active_generation (generation) VALUES ('combined-gen-1')")
    atomic(h.assets / "slip.txt", b"slip")
    h.predecessor["previous_assets"]["assets/slip.txt"]["byte_size"] = 4
    # Use only the disposable fixture's connection and existing roles.
    h.site.service = make_conninfo(db.info.dsn, password=db.info.password)
    h.site.measure_predecessor = updater.Site.measure_predecessor.__get__(h.site)
    h.site.export_live_authz = updater.Site.export_live_authz.__get__(h.site)
    assert h.site.measure_predecessor(OLD_COMMIT) == h.predecessor
    exported = h.site.export_live_authz(tmp_path)
    assert set(exported["tables"]) == set(FEEDBACK_TABLES)
    h.statement["backup_sha256"] = _package_backup(
        tmp_path / "fresh-stage", h.backup_path, h.predecessor, exported
    )
    h.write_plan(h.statement, h.initial_policy_raw)
    h.adopt()
    assert (h.root / "current").resolve() == h.primary_rel


def test_pre_switch_interruption_retry_and_drift_refusal(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    # Simulate interruption right after staging, before stopping combined reader.
    def interrupt_before_stop() -> None:
        raise KeyboardInterrupt("simulated pre-switch crash")

    h.site.before_switch_hook = interrupt_before_stop
    with pytest.raises(KeyboardInterrupt):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)

    # Automatic recovery restored/kept combined serving, no split-installation written.
    assert (h.root / "current").resolve() == h.old_rel
    assert not (h.updates / "split-installation.json").exists()
    h.assert_legacy_preserved()

    # Also test a hard crash (SIGKILL-like) that leaves split-pending.json in phase="staged".
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="adopt",
            phase="staged",
            adoption_sha256=hashlib.sha256(canonical_bytes(h.statement)).hexdigest(),
            predecessor_commit=OLD_COMMIT,
            backup_sha256=h.backup_sha256,
            primary=h.statement["primary"],
            recovery=h.statement["recovery"],
            policy_epoch=5,
        ),
    )

    # Conflicting adoption plan must be refused while split-pending exists.
    other_stmt = deepcopy(h.statement)
    other_stmt["proof"] = "9" * 64
    other_plan = h.write_plan(other_stmt, h.initial_policy_raw, name="other.json")
    with pytest.raises(Stop):
        h.site.adopt(other_plan, h.trust_path, h.backup_path)

    # Operational drift before retry must be refused.
    h.live_authz["tables"]["feedback_receipt"][0]["state"] = "pending"
    with pytest.raises(Stop, match="Inconsistent"):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    h.live_authz["tables"]["feedback_receipt"][0]["state"] = "prepared"

    # Retrying with the identical authenticated plan succeeds cleanly.
    h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert (h.root / "current").resolve() == h.primary_rel
    assert (h.updates / "split-installation.json").is_file()
    assert not (h.updates / "split-pending.json").exists()
    h.assert_legacy_preserved()


def test_post_switch_interruption_retry_and_rollback_safety(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    # Case 1: Startup failure during cutover automatically restores combined predecessor.
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError, match="simulated startup failure"):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert (h.root / "current").resolve() == h.old_rel
    assert not (h.root / "split-current").exists()
    assert not (h.updates / "split-installation.json").exists()
    h.assert_legacy_preserved()
    h.site.fail_start_for = None

    # Case 2: Simulate a hard crash AFTER switching current -> primary, leaving
    # split-pending.json in phase="starting" without split-installation.json.
    (h.root / "current").unlink()
    (h.root / "current").symlink_to(h.primary_rel)
    (h.root / "split-current").symlink_to(h.primary_rel)
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="adopt",
            phase="starting",
            adoption_sha256=hashlib.sha256(canonical_bytes(h.statement)).hexdigest(),
            predecessor_commit=OLD_COMMIT,
            backup_sha256=h.backup_sha256,
            primary=h.statement["primary"],
            recovery=h.statement["recovery"],
            policy_epoch=5,
        ),
    )

    # Retrying adopt resumes cleanly and finalizes without restoring backup or touching legacy journals.
    h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert (h.root / "current").resolve() == h.primary_rel
    assert (h.root / "split-current").resolve() == h.primary_rel
    assert (h.updates / "split-installation.json").is_file()
    assert not (h.updates / "split-pending.json").exists()
    h.assert_legacy_preserved()


def test_post_switch_interruption_offline_rollback_recovers_predecessor(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    # Initialize authority first so rollback must preserve it.
    from combined_adoption import bootstrap_authority, load_trust

    bootstrap_authority(
        h.root, h.updates / "split-authority", load_trust(h.trust_path), h.initial_policy_raw
    )
    (h.root / "current").unlink()
    (h.root / "current").symlink_to(h.primary_rel)
    (h.root / "split-current").symlink_to(h.primary_rel)
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="adopt",
            phase="starting",
            adoption_sha256=hashlib.sha256(canonical_bytes(h.statement)).hexdigest(),
            predecessor_commit=OLD_COMMIT,
            backup_sha256=h.backup_sha256,
            primary=h.statement["primary"],
            recovery=h.statement["recovery"],
            policy_epoch=5,
        ),
    )

    h.site.update("rollback")
    assert (h.root / "current").resolve() == h.old_rel
    assert not (h.root / "split-current").exists()
    assert not (h.updates / "split-pending.json").exists()
    assert (h.updates / "split-authority" / "policy.json").is_file()
    h.assert_legacy_preserved()


def test_late_withdrawal_refusal_and_baseline_denial_never_restores_access(
    tmp_path: Path,
) -> None:
    from combined_adoption import (
        PolicyPending,
        bootstrap_authority,
        load_trust,
    )

    h = Harness(tmp_path)
    authority = h.updates / "split-authority"
    trust = load_trust(h.trust_path)
    bootstrap_authority(h.root, authority, trust, h.initial_policy_raw)
    issuer = h.make_withdraw_issuer(operation_lock=True)

    # Before withdrawal, both primary and baseline allow ITEMS for family.
    for baseline in (False, True):
        assert (
            _gateway_client(h.root, baseline=baseline)
            .get("/" + ITEMS[0], headers=FAMILY)
            .status_code
            == 200
        )

    # Fire withdrawal while updater holds operation.lock right before cutover.
    def withdraw_under_lock() -> None:
        result = subprocess.run(
            [sys.executable, "-m", "genealogy.withdraw", "--issuer", str(issuer)],
            capture_output=True,
            timeout=15,
        )
        # Fence lands on host even though operation.lock delays acknowledgment.
        assert result.returncode != 0
        assert not list(issuer.glob("*.ack"))

    h.site.before_switch_hook = withdraw_under_lock
    with pytest.raises(PolicyPending):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)

    # No combined boot target remains after the in-flight restriction.
    assert not (h.root / "current").is_symlink()
    assert not (h.updates / "split-installation.json").exists()
    for baseline in (False, True):
        client = _gateway_client(h.root, baseline=baseline)
        for item in ITEMS:
            assert client.get("/" + item, headers=FAMILY).status_code == 404
        assert client.get("/other", headers=FAMILY).status_code == (404 if baseline else 200)
        assert client.get("/other").status_code == 200

    # Locks alone are insufficient: the combined reader cannot enforce this.
    ack = subprocess.run(
        [sys.executable, "-m", "genealogy.withdraw", "--issuer", str(issuer)],
        capture_output=True,
        timeout=15,
    )
    assert ack.returncode != 0
    assert not list(issuer.glob("*.ack"))
    assert not h.site.running

    # Retrying the stale plan cannot restart combined or downgrade authority.
    with pytest.raises(PolicyPending):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert not (h.root / "current").is_symlink()
    assert not (h.updates / "split-installation.json").exists()
    assert json.loads((authority / "policy.json").read_bytes())["state"]["epoch"] == 6
    h.assert_legacy_preserved()

    # Even if a crash happened post-switch before finalization, retry MUST still refuse after withdrawal.
    (h.root / "current").symlink_to(h.primary_rel)
    (h.root / "split-current").symlink_to(h.primary_rel)
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="adopt",
            phase="starting",
            adoption_sha256=hashlib.sha256(canonical_bytes(h.statement)).hexdigest(),
            predecessor_commit=OLD_COMMIT,
            backup_sha256=h.backup_sha256,
            primary=h.statement["primary"],
            recovery=h.statement["recovery"],
            policy_epoch=5,
        ),
    )
    with pytest.raises(PolicyPending):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert json.loads((authority / "policy.json").read_bytes())["state"]["epoch"] == 6

    # Rollback keeps epoch 6 intact and never restores withdrawn access.
    with pytest.raises(PolicyPending):
        h.site.update("rollback")
    assert not h.site.running
    assert json.loads((authority / "policy.json").read_bytes())["state"]["epoch"] == 6
    for baseline in (False, True):
        client = _gateway_client(h.root, baseline=baseline)
        for item in ITEMS:
            assert client.get("/" + item, headers=FAMILY).status_code == 404


def test_post_adoption_withdrawal_survives_rollback_to_recovery_baseline(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    assert (h.root / "current").resolve() == h.primary_rel

    issuer = h.make_withdraw_issuer(operation_lock=True)
    ack = subprocess.run(
        [sys.executable, "-m", "genealogy.withdraw", "--issuer", str(issuer)],
        capture_output=True,
        timeout=15,
    )
    assert ack.returncode == 0

    # Primary denies withdrawn items while keeping unrelated family & public routes up.
    primary_client = _gateway_client(h.root, baseline=False)
    for item in ITEMS:
        assert primary_client.get("/" + item, headers=FAMILY).status_code == 404
    assert primary_client.get("/other", headers=FAMILY).status_code == 200

    # Rollback to recovery baseline preserves epoch 6 and enforces baseline denial.
    h.site.update("rollback")
    assert (h.root / "current").resolve() == h.recovery_rel
    assert (h.root / "split-current").resolve() == h.recovery_rel
    assert (
        json.loads((h.updates / "split-authority" / "policy.json").read_bytes())["state"]["epoch"]
        == 6
    )
    recovery_client = _gateway_client(h.root, baseline=True)
    for item in ITEMS:
        assert recovery_client.get("/" + item, headers=FAMILY).status_code == 404
    assert recovery_client.get("/other", headers=FAMILY).status_code == 404
    assert recovery_client.get("/other").status_code == 200
    h.assert_legacy_preserved()


def test_trust_separation_policy_replay_and_symlink_defenses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from combined_adoption import load_trust, publish_policy

    h = Harness(tmp_path)

    # Reused key between adoption and policy must be rejected.
    reused = _store(
        tmp_path / "reused-trust.json",
        dict(
            installation="demo",
            adoption_key=h.policy_key.public_key().public_bytes_raw().hex(),
            policy_key=h.policy_key.public_key().public_bytes_raw().hex(),
        ),
    )
    with pytest.raises(Stop, match="distinct"):
        load_trust(reused)

    # Symlinked split-pending.json must be refused before any service change.
    (h.updates / "split-pending.json").symlink_to("missing")
    with pytest.raises(Stop, match="Symlink"):
        h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    (h.updates / "split-pending.json").unlink()

    # Complete adoption, publish withdrawal, then verify replay of older envelope is refused.
    h.site.adopt(h.plan_path, h.trust_path, h.backup_path)
    issuer = h.make_withdraw_issuer(operation_lock=True)
    assert (
        subprocess.run(
            [sys.executable, "-m", "genealogy.withdraw", "--issuer", str(issuer)],
            capture_output=True,
            timeout=15,
        ).returncode
        == 0
    )
    with pytest.raises(Stop, match="Stale or non-sequential"):
        publish_policy(h.root, h.updates / "split-authority", h.initial_policy_raw)

    # Interrupted split rollback recovers last working split reader cleanly.
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="rollback",
            phase="starting",
            recovery=dict(
                active_role="primary",
                active_commit=PRIMARY_COMMIT,
                active_generation=PRIMARY_GEN,
            ),
        ),
    )
    (h.root / "current").unlink()
    (h.root / "current").symlink_to(h.recovery_rel)
    h.site.update("rollback")
    assert (h.root / "current").resolve() == h.primary_rel
    assert (h.root / "split-current").resolve() == h.primary_rel
    assert not (h.updates / "split-pending.json").exists()
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "primary"

    # CLI argument guards reject missing adopt options and reject adopt options on deploy/rollback.
    monkeypatch.setattr(sys, "argv", ["site_update.py", "adopt"])
    with pytest.raises(SystemExit, match="requires --plan"):
        updater.main()
    monkeypatch.setattr(sys, "argv", ["site_update.py", "deploy", "--plan", str(h.plan_path)])
    with pytest.raises(SystemExit, match="only valid with adopt"):
        updater.main()
