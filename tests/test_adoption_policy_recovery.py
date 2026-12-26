"""Restrictions and serving must both survive interrupted policy and rollback steps."""

import fcntl
import hashlib
import json
import time

import combined_adoption as adoption
import httpx
import pytest
from operation_files import Stop, read_json, write_json
from test_adoption_blocked import (
    ITEM,
    actions,
    assert_split,
    broken,
    deliver,
    fail_first_adoption,
    plan_for,
    successor,
    unconfirmed,
)
from test_adoption_blocked import live as live
from test_adoption_launcher import host as host
from test_adoption_launcher import signed_policy
from test_adoption_recovery import Interrupted, interrupt, withdraw
from test_combined_adoption import (
    FAMILY,
    ITEMS,
    OLD_COMMIT,
    PRIMARY_COMMIT,
    PRIMARY_GEN,
    RECOVERY_COMMIT,
    RECOVERY_GEN,
    Harness,
)
from test_combined_adoption import gateway_servers as gateway_servers


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def edited(h, previous, *, omit=(), restore=None, audience=None, denied=()):
    """A correctly signed next policy with a deliberate change to its grants."""
    state = json.loads(successor(h, previous))["state"]
    for generation in omit:
        del state["generations"][generation]
        state.update(targets={}, proof=None)
    if restore:
        state["generations"][restore] = h.policy_state["generations"][restore]
    if audience:
        for grants in [state["permissions"], *state["generations"].values()]:
            grants[audience]["denied"] = list(denied)
    return signed_policy(h, state)


@pytest.mark.parametrize("audience", ["public", "family"])
def test_installed_generation_cannot_be_retired_or_reset(live, audience):
    h, launch, client = live
    assert launch("adopt").returncode == 0
    withdrawn = edited(h, h.initial_policy_raw, audience=audience, denied=ITEMS)
    assert deliver(h, withdrawn) == digest(withdrawn)
    expected = [404 if audience == "public" else 200, 404]

    def sample():
        return [client.get(ITEM, headers=headers).status_code for headers in ({}, FAMILY)]

    policy = h.updates / "split-authority/policy.json"
    for generation in (RECOVERY_GEN, PRIMARY_GEN):
        with pytest.raises(Stop, match="omits an installed generation"):
            deliver(h, edited(h, withdrawn, omit=[generation]))
        with pytest.raises(Stop, match="dropped generation denial"):
            deliver(h, edited(h, withdrawn, restore=generation))
        assert policy.read_bytes() == withdrawn and sample() == expected
    # A refusal costs nothing: the next honest policy and rollback still work.
    renewed = successor(h, withdrawn)
    assert deliver(h, renewed) == digest(renewed)
    assert sample() == expected and client.get("/other").status_code == 200
    result = launch("rollback")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, RECOVERY_COMMIT, denied=True)
    assert sample() == expected
    # Recovery closes a whole affected audience; the other one stays available.
    assert client.get("/other").status_code == (404 if audience == "public" else 200)


def test_denials_outlive_an_omission_before_adoption(live):
    """No slot is installed yet, so omission is allowed but never forgets."""
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    broken(h, PRIMARY_COMMIT).unlink()
    withdrawn = withdraw(h.make_withdraw_issuer(), confirmed=False)
    omitted = edited(h, withdrawn, omit=[PRIMARY_GEN])
    unconfirmed(h, omitted)
    with pytest.raises(Stop, match="dropped generation denial"):
        deliver(h, edited(h, omitted, restore=PRIMARY_GEN))
    plan_for(h, edited(h, omitted, restore=PRIMARY_GEN))
    before = actions(h)
    result = launch("adopt")
    assert result.returncode and b"dropped generation denial" in result.stderr
    assert h.serving() == h.old_rel.name and actions(h) == before
    state = json.loads(edited(h, omitted, restore=PRIMARY_GEN))["state"]
    state["generations"][PRIMARY_GEN]["family"]["denied"] = ITEMS
    plan_for(h, signed_policy(h, state))
    result = launch("adopt")
    assert result.returncode == 0, result.stderr
    assert_split(h, client, PRIMARY_COMMIT, denied=True)


@pytest.mark.parametrize("fault", ["omit", "restore"])
def test_inconsistent_live_grants_are_not_confirmed_or_selected(tmp_path, monkeypatch, fault):
    """Second line of defence, should an inconsistent policy ever be live."""
    h = Harness(tmp_path)
    h.use_real_checks()
    h.adopt()
    withdrawn = withdraw(h.make_withdraw_issuer(), confirmed=True)
    change = dict(omit=[RECOVERY_GEN]) if fault == "omit" else dict(restore=RECOVERY_GEN)
    raw = edited(h, withdrawn, **change)
    with monkeypatch.context() as m:
        m.setattr(adoption, "_check_successor", lambda *args: None)
        if fault == "omit":
            write = adoption._install_successor
            with adoption.locked(h.updates / "split-authority/policy.lock"):
                key = read_json(h.updates / "split-authority/installation.json")["policy_key"]
                state = json.loads(raw)["state"]
                write(h.root, h.updates / "split-authority", raw, state, key, group=None)
        with pytest.raises(Stop, match="installed generation"):
            deliver(h, raw)
    assert (h.updates / "split-authority/policy-ack").read_bytes() == withdrawn
    h.site.actions.clear()
    with pytest.raises(Stop, match="installed generation"):
        h.site.update("rollback")
    assert h.site.actions == [] and h.serving() == PRIMARY_COMMIT


STEPS = ["policy.json", "policy-next", "denial-history.json"]


@pytest.mark.parametrize("renamed", [False, True])
@pytest.mark.parametrize("crash", [None, *STEPS])
def test_expired_reservation_advances_without_reopening(tmp_path, monkeypatch, renamed, crash):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    h.adopt()
    authority, pin = h.updates / "split-authority", h.root / "policy.lock"
    until = int(time.time()) + 60
    reserved = successor(h, h.initial_policy_raw, denied=ITEMS, deadline=until)
    write, write_document = adoption.atomic, adoption.write_json

    def crash_before(name):
        def stop(function):
            def checked(path, *args, **kwargs):
                if path.name == name:
                    raise Interrupted
                function(path, *args, **kwargs)

            return checked

        monkeypatch.setattr(adoption, "atomic", stop(write))
        monkeypatch.setattr(adoption, "write_json", stop(write_document))

    def restore():
        monkeypatch.setattr(adoption, "atomic", write)
        monkeypatch.setattr(adoption, "write_json", write_document)

    if renamed:
        with pin.open("rb") as reader, monkeypatch.context() as m:
            m.setattr(adoption, "DRAIN_SECONDS", 0)
            fcntl.flock(reader, fcntl.LOCK_SH)
            with pytest.raises(Stop, match="timed out"):
                deliver(h, reserved)
    else:
        crash_before("policy.json")
        with pytest.raises(Interrupted):
            deliver(h, reserved)
        restore()
    assert (authority / "policy-next").read_bytes() == reserved
    assert (authority / "policy.json").read_bytes() == (
        reserved if renamed else h.initial_policy_raw
    )
    following = successor(h, reserved, deadline=until + 600)
    with httpx.Client(base_url=address, trust_env=False) as client:

        def assert_closed():
            assert pin.read_bytes() == b""
            assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw
            for path in ("/static/site.css", "/other", ITEM):
                assert client.get(path).status_code == 404

        monkeypatch.setattr(time, "time", lambda: until + 1)
        with pytest.raises(Stop, match="expired"):
            deliver(h, reserved)
        with pytest.raises(Stop, match="signed successor after expiry"):
            h.site.update("rollback")
        # Neither an unrelated policy nor a forgetful successor may advance.
        with pytest.raises(adoption.PolicyPending):
            deliver(h, successor(h, h.initial_policy_raw, deadline=until + 600))
        forgetful = json.loads(following)["state"]
        for grants in [forgetful["permissions"], *forgetful["generations"].values()]:
            grants["public"]["denied"] = []
        with pytest.raises(Stop, match="dropped"):
            deliver(h, signed_policy(h, forgetful))
        assert_closed()
        if crash:
            crash_before(crash)
            with pytest.raises(Interrupted):
                deliver(h, following)
            restore()
            assert_closed()
            # Expiry can strike again, whichever of the two is now reserved.
            if (authority / "policy-next").read_bytes() == following:
                monkeypatch.setattr(time, "time", lambda: until + 601)
                following = successor(h, following, deadline=until + 1200)
        assert deliver(h, following) == digest(following)
        assert not (authority / "policy-next").exists()
        for commit in (PRIMARY_COMMIT, RECOVERY_COMMIT):
            if commit == RECOVERY_COMMIT:
                h.site.update("rollback")
            assert h.serving() == commit
            assert client.get(ITEM).status_code == 404
            assert client.get("/static/site.css").status_code == 200
        assert (authority / "policy-ack").read_bytes() == following


def test_expired_reservation_before_adoption_accepts_a_plan(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    until = int(time.time()) + 60
    reserved = successor(h, h.initial_policy_raw, denied=ITEMS, deadline=until)
    with monkeypatch.context() as m:
        m.setattr(adoption, "DRAIN_SECONDS", 0)
        with (h.root / "policy.lock").open("rb") as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)
            with pytest.raises(Stop, match="timed out"):
                deliver(h, reserved)
    monkeypatch.setattr(time, "time", lambda: until + 1)
    plan_for(h, successor(h, reserved, deadline=until + 600))
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT
    assert httpx.get(address + ITEM, trust_env=False).status_code == 404


@pytest.mark.parametrize("before", ["split-receipt.json", "unlink"])
@pytest.mark.parametrize("stopped", [False, True])
def test_interrupted_rollback_keeps_proven_recovery(tmp_path, monkeypatch, before, stopped):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    h.adopt()
    withdraw(h.make_withdraw_issuer(), confirmed=True)
    h.unreadable.add(PRIMARY_COMMIT)
    with monkeypatch.context() as m:
        interrupt(m, before)
        with pytest.raises(Interrupted):
            h.site.update("rollback")
    assert h.serving() == RECOVERY_COMMIT
    if stopped:
        h.site.running = False  # For example, a power loss after the same write.
    h.site.actions.clear()
    h.site.update("rollback")
    if not stopped:
        assert h.site.actions == []
    if before == "unlink":  # Recovery was recorded. Primary must not return.
        assert ("start", PRIMARY_COMMIT) not in h.site.actions
    assert h.serving() == RECOVERY_COMMIT
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "recovery"
    assert not (h.updates / "split-pending.json").exists()
    with httpx.Client(base_url=address, trust_env=False) as client:
        assert client.get(ITEM).status_code == client.get("/api/people").status_code == 200
        assert client.get(ITEM, headers=FAMILY).status_code == 404
    h.unreadable.clear()
    with pytest.raises(Stop, match="No previous release"):
        h.site.update("rollback")
    assert h.serving() == RECOVERY_COMMIT


def test_interrupted_restore_keeps_proven_primary(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.use_real_checks()
    h.adopt()
    h.unreadable.add(RECOVERY_COMMIT)
    with monkeypatch.context() as m:
        interrupt(m, "unlink")
        with pytest.raises(Interrupted):
            h.site.update("rollback")
    h.site.actions.clear()
    h.site.update("rollback")
    assert h.site.actions == [] and h.serving() == PRIMARY_COMMIT
    assert not (h.updates / "split-pending.json").exists()


@pytest.mark.parametrize("running", [True, False])
def test_launcher_finishes_rollback_past_broken_primary(live, running):
    h, launch, client = live
    assert launch("adopt").returncode == 0
    receipt = read_json(h.updates / "split-receipt.json")
    broken(h, PRIMARY_COMMIT).touch()
    assert launch("rollback").returncode == 0
    # Rebuild the files as they were just before the recovery receipt.
    write_json(h.updates / "split-receipt.json", receipt)
    recovery = {k: receipt[k] for k in ("active_role", "active_commit", "active_generation")}
    write_json(
        h.updates / "split-pending.json",
        dict(operation="rollback", phase="starting", recovery=recovery),
    )
    if not running:
        (h.tmp_path / "serving").write_text("")
    before = actions(h)
    result = launch("rollback")
    assert result.returncode == 0, result.stderr
    assert b"Confirmed split recovery reader" in result.stdout
    if running:
        assert set(actions(h)[len(before) :]) == {"is-active"}
    assert_split(h, client, RECOVERY_COMMIT, denied=False)
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "recovery"
    assert launch("rollback").stderr.strip() == b"No previous release"


def test_late_write_invalidates_backup_before_switch(tmp_path):
    h = Harness(tmp_path)
    h.use_real_checks()

    def late_write():
        h.live_authz["tables"]["member"][0]["status"] = "revoked"

    h.site.before_switch_hook = late_write
    with pytest.raises(Stop, match="Inconsistent combined predecessor"):
        h.adopt()
    assert h.serving() == OLD_COMMIT
    assert ("start", PRIMARY_COMMIT) not in h.site.actions
    assert not (h.updates / "split-pending.json").exists()


def test_superseded_withdrawal_is_reconciled_by_its_successor(live):
    """The issuer confirms the policy that carries the decision, never the old one."""
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    broken(h, PRIMARY_COMMIT).unlink()
    issuer = h.make_withdraw_issuer()
    withdrawn = withdraw(issuer, confirmed=False)
    current = successor(h, withdrawn)
    plan_for(h, current)
    assert launch("adopt").returncode == 0
    for command in (None, "rollback"):
        if command:
            assert launch(command).returncode == 0
        # The stale decision stays unconfirmed, and the retry changes nothing.
        assert withdraw(issuer, confirmed=False) == withdrawn
        with pytest.raises(Stop, match="Stale"):
            deliver(h, withdrawn)
        # Redelivering the current policy proves enforcement afresh. It keeps
        # every denial, so this receipt settles the earlier decision.
        assert deliver(h, current) == digest(current)
        state = json.loads(current)["state"]
        for grants in [state["permissions"], *state["generations"].values()]:
            assert set(ITEMS) <= set(grants["family"]["denied"])
        assert client.get(ITEM, headers=FAMILY).status_code == 404
