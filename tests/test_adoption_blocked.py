"""A blocked or expired adoption must have a command that serves again."""

import hashlib
import json
import sys
import time

import combined_adoption as adoption
import httpx
import pytest
import site_update as updater
from operation_files import Stop, atomic, read_json, write_json
from test_adoption_launcher import host as host
from test_adoption_launcher import release_dependencies, signed_policy, use_test_group
from test_adoption_recovery import Interrupted, withdraw
from test_combined_adoption import (
    CORPUS_COMMIT,
    FAMILY,
    ITEMS,
    OLD_COMMIT,
    PRIMARY_COMMIT,
    RECOVERY_COMMIT,
    Harness,
    _package_backup,
)
from test_combined_adoption import gateway_servers as gateway_servers
from test_listing import readers as readers

from genealogy.model import canonical_bytes
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore

ITEM = "/" + ITEMS[0]


def successor(h, previous, *, denied=(), until=None, **changes):
    """The policy issuer's next release policy, keeping every earlier restriction."""
    state = json.loads(previous)["state"]
    state.update(
        previous=hashlib.sha256(previous).hexdigest(),
        sequence=state["sequence"] + 1,
        epoch=state["epoch"] + bool(denied),
        targets=h.policy_state["targets"],
        proof="4" * 64,
        **changes,
    )
    for grants in [state["permissions"], *state["generations"].values()]:
        grants["public"]["denied"] = sorted({*grants["public"]["denied"], *denied})
        if until is not None:
            grants["public"]["deadlines"] = {ITEMS[0]: until}
    return signed_policy(h, state)


def plan_for(h, raw):
    state = json.loads(raw)["state"]
    h.write_plan(
        dict(
            h.statement,
            policy_epoch=state["epoch"],
            policy_deadline=state["deadline"],
            proof=state["proof"],
        ),
        raw,
    )


def replace_initial_policy(h, *, deadline=None, denied=(), item_deadlines=None):
    state = h.policy_state
    if deadline:
        state["deadline"] = deadline
    for grants in [state["permissions"], *state["generations"].values()]:
        grants["family"]["denied"] = list(denied)
        if item_deadlines is not None:
            grants["family"]["deadlines"] = dict(item_deadlines)
    h.initial_policy_raw = signed_policy(h, state)
    h.write_plan(dict(h.statement, policy_deadline=state["deadline"]), h.initial_policy_raw)


def deliver(h, raw):
    return adoption.publish_policy(h.root, h.updates / "split-authority", raw)


def unconfirmed(h, raw):
    with pytest.raises(adoption.PolicyPending):
        deliver(h, raw)
    assert (h.updates / "split-authority/policy-ack").read_bytes() != raw


@pytest.fixture
def live(host):
    """Run the unmodified launcher and worker against a listener that is really serving.

    Only the service manager, database command and database driver are inert.
    """
    h, launch = host
    atomic(h.assets / "slip.txt", b"slip")
    h.predecessor["previous_assets"]["assets/slip.txt"]["byte_size"] = 4
    packages = release_dependencies(h)
    use_test_group(h)
    tables = set(h.live_authz["tables"])
    files = {
        "genealogy/auth/operator.py": f"""REVIEWED_INVENTORIES = [{tables!r}]
def run(db, args):
    args.output.write_text({json.dumps(h.live_authz)!r})
""",
        "psycopg/rows.py": "dict_row = None\n",
        "psycopg/__init__.py": """from contextlib import contextmanager
@contextmanager
def connect(*args, **kwargs):
    class Connection:
        def execute(self, *args):
            pass
    yield Connection()
""",
    }
    for name, text in files.items():
        (packages / name).parent.mkdir(mode=0o750, exist_ok=True)
        atomic(packages / name, text.encode(), 0o640)
    atomic(
        h.tmp_path / "tools/psql",
        f"""#!/bin/sh
case "$*" in
  *current_user*) echo "genealogy_deploy|genealogy" ;;
  *) echo "combined-gen-1|{CORPUS_COMMIT}|480" ;;
esac
""".encode(),
        0o700,
    )
    atomic(
        h.operator / "pg_service.conf",
        f"[genealogy_import]\nhost={h.site.pg_host}\ndbname=genealogy\n".encode(),
    )
    h.statement["backup_sha256"] = _package_backup(
        h.tmp_path / "live-backup", h.backup_path, h.predecessor, h.live_authz
    )
    h.write_plan(h.statement, h.initial_policy_raw)
    with httpx.Client(base_url=h.listen(), trust_env=False) as client:
        yield h, launch, client


def broken(h, commit):
    return h.tmp_path / ("broken-" + commit)


def actions(h):
    path = h.tmp_path / "actions"
    return path.read_text().split() if path.exists() else []


def assert_split(h, client, commit, *, denied):
    assert h.serving() == commit
    for name in ("current", "split-current"):
        assert (h.root / name).resolve().name == commit
    assert client.get(ITEM, headers=FAMILY).status_code == (404 if denied else 200)
    assert client.get("/static/site.css").status_code == 200
    assert not (h.updates / "split-pending.json").exists()
    assert not (h.updates / "split-aborted.json").exists()


def fail_first_adoption(h, launch, client):
    broken(h, PRIMARY_COMMIT).touch()
    result = launch("adopt")
    assert result.returncode and b"Combined predecessor ready" in result.stdout, result.stderr
    assert h.serving() == h.old_rel.name
    assert client.get(ITEM, headers=FAMILY).status_code == 200


def test_renewal_keeps_combined_and_new_plan_adopts(live):
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    renewed = successor(h, h.initial_policy_raw)
    unconfirmed(h, renewed)
    before = actions(h)
    # Nothing is restricted, so neither command may stop the healthy reader.
    assert launch("rollback").stderr.strip() == b"No previous release"
    result = launch("adopt")
    assert result.returncode and b"Pending policy update" in result.stderr, result.stderr
    assert actions(h) == before
    assert client.get(ITEM, headers=FAMILY).status_code == 200
    broken(h, PRIMARY_COMMIT).unlink()
    plan_for(h, renewed)
    result = launch("adopt")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, PRIMARY_COMMIT, denied=False)
    assert (h.updates / "split-authority/policy-ack").read_bytes() == renewed
    assert deliver(h, renewed) == hashlib.sha256(renewed).hexdigest()
    result = launch("rollback")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, RECOVERY_COMMIT, denied=False)


def test_withdrawal_during_switch_recovers_split_only(live):
    h, launch, client = live
    issuer = h.make_withdraw_issuer()
    path = ":".join(p for p in sys.path if p)
    hook = h.tmp_path / "on-start"
    hook.write_text(
        f'PYTHONPATH="{path}" "{sys.executable}" -m genealogy.withdraw --issuer "{issuer}"'
        ' >/dev/null 2>&1 || touch "$HOME/unconfirmed"\n'
    )
    result = launch("adopt")
    hook.unlink()
    assert result.returncode and b"Adopt with a current plan" in result.stdout, result.stderr
    assert (h.tmp_path / "unconfirmed").exists() and not list(issuer.glob("*.ack"))
    withdrawn = next(issuer.glob("withdraw-*.json")).read_bytes()

    def assert_off():
        assert h.serving() is None and client.get(ITEM, headers=FAMILY).status_code == 503
        assert not any((h.root / name).is_symlink() for name in ("current", "split-current"))
        assert not (h.updates / "split-pending.json").exists()

    assert_off()
    for command in ("rollback", "adopt"):  # The old plan is stale.
        assert launch(command).returncode
        assert_off()
    plan_for(h, successor(h, withdrawn))
    broken(h, PRIMARY_COMMIT).touch()
    result = launch("adopt")
    assert result.returncode and b"Combined predecessor ready" not in result.stdout
    assert_off()
    # The same plan may retry: its policy is already the live one.
    broken(h, PRIMARY_COMMIT).unlink()
    result = launch("adopt")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, PRIMARY_COMMIT, denied=True)
    result = launch("rollback")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, RECOVERY_COMMIT, denied=True)


@pytest.mark.parametrize("kind", ["withdrawn", "expired"])
@pytest.mark.parametrize("earlier_setup", [False, True])
def test_restrictions_before_first_adoption(live, kind, earlier_setup):
    h, launch, client = live
    if earlier_setup:
        # A setup cancelled before any policy landed is still a first adoption.
        authority = h.updates / "split-authority"
        authority.mkdir(mode=0o700)
        write_json(
            h.updates / "split-aborted.json", dict(operation="adopt", phase="aborted", identity={})
        )
    if kind == "withdrawn":
        replace_initial_policy(h, denied=ITEMS)
    else:
        replace_initial_policy(h, item_deadlines={ITEMS[0]: int(time.time()) - 1})
    for command, slot in (("adopt", PRIMARY_COMMIT), ("rollback", RECOVERY_COMMIT)):
        result = launch(command)
        assert result.returncode == 0, result.stderr
        assert_split(h, client, slot, denied=True)
        assert client.get(ITEM).text == ITEM
        assert client.get(ITEM, headers=FAMILY).content == b""
        assert (h.updates / "split-authority/policy-ack").read_bytes() == h.initial_policy_raw


@pytest.mark.parametrize("kind", ["item", "policy"])
def test_expiry_after_failed_adoption_recovers(live, kind):
    h, launch, client = live
    until = int(time.time()) + 12
    if kind == "item":
        replace_initial_policy(h, item_deadlines={ITEMS[0]: until})
    else:
        replace_initial_policy(h, deadline=until, item_deadlines={})
    fail_first_adoption(h, launch, client)
    broken(h, PRIMARY_COMMIT).unlink()
    before = actions(h)
    assert time.time() < until
    time.sleep(until - time.time() + 0.1)
    plan_for(h, successor(h, h.initial_policy_raw, deadline=until + 900))
    result = launch("adopt")
    assert result.returncode == 0, result.stderr
    # The combined reader stayed up until this one planned switch.
    assert [a for a in actions(h)[len(before) :] if a != "is-active"] == [
        "stop",
        "reset-failed",
        "start",
    ]
    assert_split(h, client, PRIMARY_COMMIT, denied=kind == "item")


def test_only_an_authenticated_plan_can_unblock(live):
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    broken(h, PRIMARY_COMMIT).unlink()
    withdrawn = successor(h, h.initial_policy_raw, denied=ITEMS)
    unconfirmed(h, withdrawn)
    before = actions(h)
    state = json.loads(withdrawn)["state"]
    plan_for(h, withdrawn)
    good = h.plan_path.read_bytes()
    # A forged signature changes nothing at all.
    doc = json.loads(good)
    doc["signature"] = "0" * 128
    atomic(h.plan_path, canonical_bytes(doc))
    assert b"Invalid adoption signature" in launch("adopt").stderr
    assert actions(h) == before
    # A signed fork of the restricted policy cannot replace it.
    for change in (dict(previous="0" * 64), dict(sequence=9)):
        fork = signed_policy(h, state | change | dict(proof="5" * 64))
        plan_for(h, fork)
        assert launch("adopt").returncode
        assert (h.updates / "split-authority/policy.json").read_bytes() == withdrawn
        assert h.serving() == h.old_rel.name and actions(h) == before
    # Neither can a direct successor that drops the restriction.
    dropped = json.loads(successor(h, withdrawn))["state"]
    for grants in [dropped["permissions"], *dropped["generations"].values()]:
        grants["public"]["denied"] = []
    plan_for(h, signed_policy(h, dropped))
    assert b"dropped" in launch("adopt").stderr
    assert (h.updates / "split-authority/policy.json").read_bytes() == withdrawn
    assert h.serving() == h.old_rel.name and actions(h) == before
    atomic(h.plan_path, good)
    result = launch("adopt")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, PRIMARY_COMMIT, denied=True)


@pytest.mark.parametrize("restrictive", [False, True])
def test_interrupted_publication_then_plan(tmp_path, monkeypatch, restrictive):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    raw = successor(h, h.initial_policy_raw, denied=ITEMS if restrictive else ())
    write = adoption.atomic

    def stop(path, *args, **kwargs):
        if path.name == "policy.json":
            raise Interrupted
        write(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(adoption, "atomic", stop)
        with pytest.raises(Interrupted):
            deliver(h, raw)
    assert (h.updates / "split-authority/policy-next").read_bytes() == raw
    with pytest.raises(adoption.PolicyPending if restrictive else Stop):
        h.site.update("rollback")
    assert h.site.running is not restrictive
    plan_for(h, raw)
    h.adopt()
    assert h.site.active_target == PRIMARY_COMMIT and h.site.running
    assert not (h.updates / "split-authority/policy-next").exists()
    with httpx.Client(base_url=h.listen(), trust_env=False) as client:
        assert client.get(ITEM).status_code == (404 if restrictive else 200)


def test_crash_while_aborting_continues_to_split(tmp_path):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.site.crash_on_start = True
    h.site.fail_start_for = OLD_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    assert read_json(h.updates / "split-pending.json")["phase"] == "aborting"
    raw = successor(h, h.initial_policy_raw, denied=ITEMS)
    unconfirmed(h, raw)
    h.site.actions.clear()
    plan_for(h, raw)
    h.adopt()
    assert ("start", OLD_COMMIT) not in h.site.actions
    assert h.site.active_target == PRIMARY_COMMIT and h.site.running


def test_withdrawal_during_deploy_leaves_an_adoption_path(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    raw = successor(h, h.initial_policy_raw, denied=ITEMS)
    target = "6" * 40
    updated = h.root / "releases" / target
    monkeypatch.setattr(updater, "git", lambda *args: target)
    monkeypatch.setattr(h.site, "prepare", lambda *args: h.old_rel.rename(updated) and ["true"])
    monkeypatch.setattr(h.site, "backup", lambda: updated.rename(h.old_rel))
    monkeypatch.setattr(h.site, "install_portraits", lambda path: [])
    monkeypatch.setattr(h.site, "prune_portraits", lambda paths: None)
    monkeypatch.setattr(h.site, "statistics", lambda: unconfirmed(h, raw))
    with pytest.raises(adoption.PolicyPending):
        h.site.update("deploy")
    assert not h.site.running and not (h.root / "current").is_symlink()
    journal = read_json(h.root / "operation.json")
    assert (journal["runtime_commit"], journal["phase"]) == (OLD_COMMIT, updater.READY)
    plan_for(h, raw)
    h.adopt()
    assert h.site.active_target == PRIMARY_COMMIT and h.site.running


@pytest.mark.parametrize("restricted", [False, True])
def test_unreadable_database_is_never_ready(tmp_path, restricted):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    h.unreadable.add(PRIMARY_COMMIT)
    with httpx.Client(base_url=address, trust_env=False) as client:
        with pytest.raises(Stop, match="cannot read its database"):
            h.adopt()
        assert h.site.active_target == OLD_COMMIT and client.get("/").status_code == 200
        raw = h.initial_policy_raw
        if restricted:
            raw = successor(h, raw, denied=ITEMS)
            unconfirmed(h, raw)
            plan_for(h, raw)
            with pytest.raises(Stop, match="cannot read its database"):
                h.adopt()
            assert not h.site.running
            # An installed policy stays unconfirmed until a reader is proven.
            assert (h.updates / "split-authority/policy-ack").read_bytes() != raw
        h.unreadable = {RECOVERY_COMMIT}
        h.adopt()
        # An equally broken recovery reader must not consume the rollback target.
        with pytest.raises(Stop, match="cannot read its database"):
            h.site.update("rollback")
        assert h.site.active_target == PRIMARY_COMMIT
        assert read_json(h.updates / "split-receipt.json")["active_role"] == "primary"
        assert client.get("/api/people").status_code == (404 if restricted else 200)
        h.unreadable = set()
        h.site.update("rollback")
        assert h.site.active_target == RECOVERY_COMMIT


def test_database_outage_does_not_delay_withdrawal_confirmation(tmp_path):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.adopt()
    h.unreadable = {PRIMARY_COMMIT}
    withdraw(h.make_withdraw_issuer(), confirmed=True)


def test_real_reader_and_database(tmp_path, readers):
    """The packaged web app, PostgreSQL, both gateways and curl."""
    (tmp_path / "host").mkdir()
    h = Harness(tmp_path / "host")
    missing = f"host={tmp_path} dbname=absent user=absent connect_timeout=1"
    healthy = readers[0].app
    dead = create_app(store=PostgresStore(missing, missing))
    selected = {PRIMARY_COMMIT: dead, RECOVERY_COMMIT: dead}

    def switchable(commit):
        async def app(scope, receive, send):
            await selected[commit](scope, receive, send)

        return app

    h.readers = {commit: switchable(commit) for commit in selected}
    address = h.use_real_checks()
    with httpx.Client(base_url=address, trust_env=False) as client:
        with pytest.raises(Stop, match="cannot read its database"):
            h.adopt()
        assert h.site.active_target == OLD_COMMIT and h.site.running
        selected[PRIMARY_COMMIT] = healthy
        h.adopt()
        deliver(h, successor(h, h.initial_policy_raw, denied=["per_example"]))
        with pytest.raises(Stop, match="cannot read its database"):
            h.site.update("rollback")
        assert h.site.active_target == PRIMARY_COMMIT
        selected[RECOVERY_COMMIT] = healthy
        h.site.update("rollback")
        assert h.site.active_target == RECOVERY_COMMIT
        # The readiness request returns the stylesheet and digests, never records.
        listing = readers[0].get("/api/people").json()
        assert listing["people"] and client.get("/api/people").status_code == 404
        plain = client.get("/static/site.css")
        assert not any(k.startswith("x-genealogy") for k in plain.headers)
        probe = {"X-Genealogy-Probe": "a" * 64, "X-Genealogy-Check": "database"}
        reply = client.get("/static/site.css", headers=probe)
        assert reply.content == plain.content == readers[0].get("/static/site.css").content
        extra = {k: v for k, v in reply.headers.items() if k.startswith("x-genealogy")}
        assert set(extra) == {"x-genealogy-slot", "x-genealogy-database"}
        assert all(len(v) == 64 and int(v, 16) >= 0 for v in extra.values())
        assert listing["token"] not in str(reply.headers)
        for path in ("/api/people", "/robots.txt"):
            assert client.get(path, headers=probe).content == b""


def test_signed_extension_cannot_undo_a_restricted_stop(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None

    expired = successor(h, h.initial_policy_raw, until=1)
    unconfirmed(h, expired)
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not h.site.running
    # A signed renewal moves the date. Then an attempt stops hard while staged.
    plan_for(h, successor(h, expired, until=2**40))
    with monkeypatch.context() as m:

        def stop(*args):
            raise Interrupted

        m.setattr(adoption, "check_current_policy", stop)
        with pytest.raises(Interrupted):
            h.adopt()
    assert read_json(h.updates / "split-pending.json")["phase"] == "staged"
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not h.site.running and not (h.root / "current").is_symlink()
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT
