"""Owner decisions for restricted cutover and unconfirmed legacy withdrawals."""

import json
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import combined_adoption as adoption
import httpx
import pytest
import withdrawal_alerts as alerts
from operation_files import Stop, atomic, locked, read_json, write_json
from test_adoption_blocked import (
    ITEM,
    actions,
    assert_split,
    broken,
    deliver,
    fail_first_adoption,
    plan_for,
    replace_initial_policy,
    successor,
    unconfirmed,
)
from test_adoption_blocked import live as live
from test_adoption_launcher import host as host
from test_adoption_launcher import signed_policy
from test_adoption_policy_recovery import digest, edited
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

from genealogy.model import canonical_bytes


@contextmanager
def operator(h, *, status=0):
    """Inert health hook: record stdin locally and return a synthetic status."""
    route = h.updates / alerts.ROUTE
    log = h.tmp_path / "notifications"
    atomic(log, b"")
    hook = f"""#!{sys.executable} -I
import json, os, sys
assert sys.argv == [{str(route)!r}] and os.getcwd() == "/"
assert not any(k in os.environ for k in ("HOME", "PGPASSWORD", "PYTHONPATH"))
payload = sys.stdin.buffer.read()
with open({str(log)!r}, "ab") as output:
    output.write(payload + b"\\n")
assert json.loads(payload)["checks"] == {{"withdrawal_unconfirmed": "critical"}}
print("synthetic hook output", file=sys.stderr)
sys.exit({status})
"""
    atomic(route, hook.encode(), 0o700)
    try:
        yield lambda: log.read_bytes().splitlines()
    finally:
        route.unlink()


def retry(authority):
    return subprocess.run(
        [sys.executable, "-BEs", Path(alerts.__file__), authority],
        timeout=5,
        capture_output=True,
    )


@pytest.mark.parametrize("audience", ["public", "family"])
def test_launcher_legacy_withdrawal_alert_is_not_an_ack(live, audience):
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    before = actions(h)
    authority = h.updates / "split-authority"
    issuer = h.make_withdraw_issuer()
    decision = read_json(issuer / "withdraw.json")
    decision["denied"] = {a: ITEMS if a == audience else [] for a in ("public", "family")}
    write_json(issuer / "withdraw.json", decision)
    with operator(h) as messages:
        with locked(h.operator / "provision/operation.lock"):
            raw = withdraw(issuer, confirmed=False)
            assert messages() == [alerts.MESSAGE]
        record = authority / alerts.QUEUE / digest(raw)
        assert stat.S_IMODE(record.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(record.stat().st_mode) == 0o600
        assert record.read_bytes() == alerts.NOTIFIED
        assert withdraw(issuer, confirmed=False) == raw
        assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw
        assert (authority / "policy.json").read_bytes() == raw
        renewed = successor(h, raw)
        unconfirmed(h, renewed)
        assert messages() == [alerts.MESSAGE]
        second = successor(h, renewed, denied=["invented; $(false)"])
        unconfirmed(h, second)
        assert messages() == [alerts.MESSAGE] * 2
        assert actions(h) == before
        assert h.serving() == h.old_rel.name
        for headers in ({}, FAMILY):
            assert client.get(ITEM, headers=headers).text == ITEM
        assert b"unconfirmed" in messages()[0] and b"authorized updater" in messages()[0]
        for secret in [*ITEMS, "demo", "invented", digest(raw), PRIMARY_GEN, str(h.tmp_path)]:
            assert secret.encode() not in messages()[0] + record.read_bytes()
        broken(h, PRIMARY_COMMIT).unlink()
        plan_for(h, second)
        assert launch("adopt").returncode == 0
        assert_split(h, client, PRIMARY_COMMIT, denied=True)
        assert deliver(h, second) == digest(second)
        assert not list(issuer.glob("*.ack"))
        assert retry(authority).returncode == 0
        assert messages() == [alerts.MESSAGE] * 2


def test_route_failure_retries_after_policy_advances(live):
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    before = actions(h)
    authority = h.updates / "split-authority"
    issuer = h.make_withdraw_issuer()
    raw = withdraw(issuer, confirmed=False)
    record = authority / alerts.QUEUE / digest(raw)
    assert record.read_bytes() == alerts.PENDING
    with operator(h, status=1) as messages:
        assert withdraw(issuer, confirmed=False) == raw
        assert messages() == [alerts.MESSAGE]
        assert record.read_bytes() == alerts.PENDING
    unconfirmed(h, successor(h, raw))
    failure = retry(authority)
    assert failure.returncode and not failure.stdout and digest(raw).encode() not in failure.stderr
    with operator(h) as messages:
        assert retry(authority).returncode == 0
        assert retry(authority).returncode == 0
        assert messages() == [alerts.MESSAGE]
        assert record.read_bytes() == alerts.NOTIFIED
    assert actions(h) == before and client.get(ITEM, headers=FAMILY).text == ITEM
    assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw


def test_no_untrusted_or_unnecessary_alerts(live):
    h, launch, client = live
    fail_first_adoption(h, launch, client)
    before = actions(h)
    previous = h.initial_policy_raw
    raw = successor(h, previous, denied=ITEMS)
    state = json.loads(raw)["state"]
    with operator(h) as messages:
        for change in (
            {"sequence": 8},
            {"installation": "another"},
            {"deadline": 1},
            {"previous": "0" * 64},
        ):
            with pytest.raises(Stop):
                deliver(h, signed_policy(h, state | change))
        for invalid in (b"not JSON", canonical_bytes(dict(state=state, signature="1" * 128))):
            with pytest.raises(Stop):
                deliver(h, invalid)
        plan_for(h, raw)
        forged = read_json(h.plan_path)
        forged["signature"] = "1" * 128
        atomic(h.plan_path, canonical_bytes(forged))
        assert launch("adopt").returncode
        unconfirmed(h, successor(h, previous))
        with pytest.raises(Stop):
            deliver(h, raw)
        assert actions(h) == before
        assert not (h.updates / "split-authority" / alerts.QUEUE).exists()
        assert not messages()
        broken(h, PRIMARY_COMMIT).unlink()
        plan_for(h, successor(h, previous))
        assert launch("adopt").returncode == 0
        current = successor(h, successor(h, previous), denied=ITEMS)
        assert deliver(h, current) == digest(current)
        assert not messages()


@pytest.mark.parametrize("fault", ["symlink", "writable", "timeout", "locked"])
def test_unusable_route_keeps_retryable_status(tmp_path, monkeypatch, fault):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    authority = h.updates / "split-authority"
    raw = successor(h, h.initial_policy_raw, denied=ITEMS)
    record = authority / alerts.QUEUE / digest(raw)
    with operator(h) as messages:
        hook = h.updates / alerts.ROUTE
        with monkeypatch.context() as m:
            if fault == "symlink":
                target = hook.rename(h.tmp_path / "target")
                hook.symlink_to(target)
            elif fault == "writable":
                hook.chmod(0o770)
            elif fault == "timeout":

                def timeout(*args, **kwargs):
                    assert 0 < kwargs["timeout"] < 30
                    raise subprocess.TimeoutExpired("synthetic", 5)

                m.setattr(alerts.subprocess, "run", timeout)
            if fault == "locked":
                record.parent.mkdir(mode=0o700)
                with locked(record.parent / "delivery.lock"):
                    unconfirmed(h, raw)
            else:
                unconfirmed(h, raw)
            assert not messages() and record.read_bytes() == alerts.PENDING
            assert h.serving() == OLD_COMMIT
    with operator(h) as messages:
        unconfirmed(h, raw)
        unconfirmed(h, raw)
        assert messages() == [alerts.MESSAGE]
        assert record.read_bytes() == alerts.NOTIFIED


def test_alarm_survives_interrupted_publication_and_expiry(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    before = list(h.site.actions)
    until = int(time.time()) + 60
    raw = successor(h, h.initial_policy_raw, denied=ITEMS, deadline=until)
    authority = h.updates / "split-authority"
    with operator(h) as messages:
        with monkeypatch.context() as m:
            interrupt(m, "denial-history.json", adoption)
            with pytest.raises(Interrupted):
                deliver(h, raw)
        assert messages() == [alerts.MESSAGE]
        assert (authority / "policy-next").read_bytes() == raw
        monkeypatch.setattr(time, "time", lambda: until + 1)
        unconfirmed(h, successor(h, raw, deadline=until + 600))
        assert messages() == [alerts.MESSAGE]
        assert h.site.actions == before and h.serving() == OLD_COMMIT


@pytest.mark.parametrize("generation", [PRIMARY_GEN, RECOVERY_GEN])
@pytest.mark.parametrize("restriction", ["denied", "deadlines"])
def test_initial_policy_must_cover_both_slots(tmp_path, generation, restriction):
    h = Harness(tmp_path)
    replace_initial_policy(
        h, denied=ITEMS if restriction == "denied" else (), item_deadlines={ITEMS[0]: 1}
    )
    state = h.policy_state
    row = state["generations"][generation]["family"]
    row[restriction] = [] if restriction == "denied" else {}
    plan_for(h, signed_policy(h, state))
    with pytest.raises(Stop, match="required by permissions"):
        h.adopt()
    assert not h.site.actions and h.serving() == OLD_COMMIT
    assert not (h.updates / "split-authority/policy-ack").exists()


def test_recovery_history_checked_before_downtime(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    replace_initial_policy(h, denied=ITEMS)
    authority = h.updates / "split-authority"
    bootstrap = adoption.bootstrap_authority

    def inconsistency(*args, **kwargs):
        bootstrap(*args, **kwargs)
        history = read_json(authority / "denial-history.json")
        history[RECOVERY_GEN]["public"] = ITEMS
        write_json(authority / "denial-history.json", history)

    monkeypatch.setattr(adoption, "bootstrap_authority", inconsistency)
    for _ in range(2):
        with pytest.raises(Stop, match="dropped an installed generation denial"):
            h.adopt()
    assert not h.site.actions and h.serving() == OLD_COMMIT
    assert not (authority / "policy-ack").exists()
    assert not (h.updates / "split-receipt.json").exists()


def test_restricted_rollback_renews_before_stopping(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    until = int(time.time()) + 60
    replace_initial_policy(h, deadline=until, denied=ITEMS)
    h.adopt()
    before = list(h.site.actions)
    monkeypatch.setattr(time, "time", lambda: until + 1)
    with pytest.raises(Stop, match="expired"):
        h.site.update("rollback")
    assert h.site.actions == before and not (h.updates / "split-pending.json").exists()
    with httpx.Client(base_url=address, trust_env=False) as client:
        assert client.get(ITEM).status_code == 404
        renewed = successor(h, h.initial_policy_raw, deadline=until + 600)
        assert deliver(h, renewed) == digest(renewed)
        h.site.update("rollback")
        assert_split(h, client, RECOVERY_COMMIT, denied=True)
        assert client.get(ITEM).text == ITEM


@pytest.mark.parametrize("audience", ["public", "family"])
def test_restricted_first_failure_stays_off_through_retry(live, audience):
    h, launch, client = live
    initial = edited(h, h.initial_policy_raw, audience=audience, denied=ITEMS)
    plan_for(h, initial)
    authority = h.updates / "split-authority"
    original = h.backup_path.read_bytes()
    atomic(h.backup_path, b"damaged")
    assert launch("adopt").returncode and not actions(h)
    assert not authority.exists() and client.get(ITEM, headers=FAMILY).text == ITEM
    atomic(h.backup_path, original)
    broken(h, PRIMARY_COMMIT).touch()
    with operator(h) as messages:
        result = launch("adopt")
        assert result.returncode and b"keeping the combined reader off" in result.stdout
        assert not (authority / "policy-ack").exists()
        assert not (authority / alerts.QUEUE).exists()
        assert not messages()
        for command in ("rollback", "adopt"):
            assert launch(command).returncode
            assert h.serving() is None
            assert not any((h.root / name).is_symlink() for name in ("current", "split-current"))
            assert not (authority / "policy-ack").exists()
        advanced = edited(h, initial, audience=audience, denied=sorted([*ITEMS, "unrelated"]))
        with pytest.raises(adoption.PolicyPending):
            deliver(h, advanced)
        assert not messages()
    broken(h, PRIMARY_COMMIT).unlink()
    plan_for(h, advanced)
    for command, slot in (("adopt", PRIMARY_COMMIT), ("rollback", RECOVERY_COMMIT)):
        assert launch(command).returncode == 0
        assert_split(h, client, slot, denied=True)
        assert client.get(ITEM).status_code == (404 if audience == "public" else 200)


@pytest.mark.parametrize("resume", ["adopt", "rollback"])
def test_power_loss_after_restricted_stop(tmp_path, monkeypatch, resume):
    h = Harness(tmp_path)
    h.use_real_checks()
    replace_initial_policy(h, item_deadlines={ITEMS[0]: 1})
    original = h.site.control

    def power_loss(action):
        original(action)
        if action == "stop":
            assert not (h.root / "current").is_symlink()
            raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(h.site, "control", power_loss)
        m.setattr(h.site, "_abort_adoption", lambda *a, **k: None)
        with pytest.raises(Interrupted):
            h.adopt()
    assert read_json(h.updates / "split-pending.json")["phase"] == "switching"
    assert not h.site.running
    if resume == "rollback":
        # Even a newly signed extension of this date cannot re-enable combined.
        state = json.loads(successor(h, h.initial_policy_raw))["state"]
        for grants in [state["permissions"], *state["generations"].values()]:
            grants["family"]["deadlines"] = {}
        renewed = signed_policy(h, state)
        with pytest.raises(adoption.PolicyPending):
            deliver(h, renewed)
        with pytest.raises(adoption.PolicyPending):
            h.site.update("rollback")
        assert not h.site.running
        plan_for(h, renewed)
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT
    assert ("start", OLD_COMMIT) not in h.site.actions


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("audience", ["public", "family"])
def test_denial_outlives_repeated_crash_expiry_omission(tmp_path, monkeypatch, initial, audience):
    h = Harness(tmp_path)
    address = h.use_real_checks()
    authority = h.updates / "split-authority"
    until = int(time.time()) + 60
    withdrawn = edited(h, h.initial_policy_raw, audience=audience, denied=ITEMS)
    state = json.loads(withdrawn)["state"] | {"deadline": until}
    # Only the per-generation record can catch a later omission and restoration.
    state["permissions"][audience]["denied"] = []
    withdrawn = signed_policy(h, state)
    if initial:
        plan_for(h, withdrawn)
        with monkeypatch.context() as m:
            interrupt(m, "denial-history.json", adoption)
            with pytest.raises(Interrupted):
                h.adopt()
        assert (authority / "policy.json").read_bytes() == withdrawn
        assert not (authority / "policy-ack").exists()
        with pytest.raises(adoption.PolicyPending):
            h.site.update("rollback")
    else:
        h.site.fail_start_for = PRIMARY_COMMIT
        with pytest.raises(RuntimeError):
            h.adopt()
        h.site.fail_start_for = None
        with monkeypatch.context() as m:
            interrupt(m, "denial-history.json", adoption)
            with pytest.raises(Interrupted):
                deliver(h, withdrawn)
    monkeypatch.setattr(time, "time", lambda: until + 1)
    omitted = edited(h, withdrawn, omit=[RECOVERY_GEN])
    omitted = signed_policy(h, json.loads(omitted)["state"] | {"deadline": until + 60})
    # Lose power just before history for the omission is persisted.
    with monkeypatch.context() as m:
        interrupt(m, "denial-history.json", adoption)
        with pytest.raises(Interrupted):
            deliver(h, omitted)
    if (authority / "policy-next").read_bytes() != omitted:
        # The ancestor must be recorded before advancing the reservation.
        assert (authority / "policy-next").read_bytes() == withdrawn
        write = adoption.atomic

        def crash(path, data, **kwargs):
            write(path, data, **kwargs)
            if path.name == "policy-next":
                raise Interrupted

        with monkeypatch.context() as m:
            m.setattr(adoption, "atomic", crash)
            with pytest.raises(Interrupted):
                deliver(h, omitted)
    monkeypatch.setattr(time, "time", lambda: until + 61)
    restored = edited(h, omitted, restore=RECOVERY_GEN)
    state = json.loads(restored)["state"] | {"deadline": until + 600}
    bad = signed_policy(h, state)
    with pytest.raises(Stop, match="dropped generation denial"):
        deliver(h, bad)
    plan_for(h, bad)
    before = list(h.site.actions)
    with pytest.raises(Stop, match="dropped generation denial"):
        h.adopt()
    assert h.site.actions == before
    assert h.serving() == (None if initial else OLD_COMMIT)
    state["generations"][RECOVERY_GEN][audience]["denied"] = ITEMS
    plan_for(h, signed_policy(h, state))
    h.adopt()
    with httpx.Client(base_url=address, trust_env=False) as client:
        assert_split(h, client, PRIMARY_COMMIT, denied=True)
        h.site.update("rollback")
        assert_split(h, client, RECOVERY_COMMIT, denied=True)
        assert client.get(ITEM).status_code == (404 if audience == "public" else 200)
