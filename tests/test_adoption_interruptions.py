"""Fault boundaries around the final preflight, service stop and recovery."""

import json
import time

import combined_adoption as adoption
import pytest
import site_update as updater
import withdrawal_alerts as alerts
from operation_files import Stop, atomic, locked, read_json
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
from test_adoption_owner import operator, retry
from test_adoption_policy_recovery import digest, edited
from test_adoption_recovery import Interrupted, interrupt, withdraw
from test_combined_adoption import (
    FAMILY,
    ITEMS,
    OLD_COMMIT,
    PRIMARY_COMMIT,
    RECOVERY_COMMIT,
    Harness,
)
from test_combined_adoption import gateway_servers as gateway_servers


def cut(*args, **kwargs):
    raise Interrupted


def extend(h, until):
    state = json.loads(successor(h, h.initial_policy_raw))["state"]
    for grants in [state["permissions"], *state["generations"].values()]:
        grants["family"]["deadlines"] = {ITEMS[0]: until}
    return signed_policy(h, state)


@pytest.mark.parametrize("first", [True, False])
def test_failed_stop_without_links_still_alerts(live, first):
    h, launch, client = live
    if first:
        replace_initial_policy(h, denied=["unrelated"])
    else:
        fail_first_adoption(h, launch, client)
        broken(h, PRIMARY_COMMIT).unlink()
    (h.tmp_path / "serving").write_text(h.old_rel.name)
    control = h.tmp_path / "tools/systemctl"
    good = control.read_text()
    control.write_text(good.replace("stop) :", "stop) exit 1; :"))
    authority = h.updates / "split-authority"
    with operator(h) as messages:
        if not first:
            earlier = successor(h, h.initial_policy_raw, denied=["unrelated"])
            unconfirmed(h, earlier)
        assert launch("adopt" if first else "rollback").returncode
        assert not (h.root / "current").is_symlink()
        assert h.serving() == h.old_rel.name
        before = actions(h)
        if first:
            assert read_json(h.updates / "split-pending.json")["phase"] == "aborting"
            issuer = h.make_withdraw_issuer()
            raw = withdraw(issuer, confirmed=False)
            assert withdraw(issuer, confirmed=False) == raw
            assert not (authority / "policy-ack").exists()
        else:
            raw = successor(h, earlier, denied=ITEMS)
            unconfirmed(h, raw)
            unconfirmed(h, raw)
        assert (authority / "policy.json").read_bytes() == raw
        assert (authority / alerts.QUEUE / digest(raw)).read_bytes() == alerts.NOTIFIED
        assert retry(authority).returncode == 0
        assert messages() == [alerts.MESSAGE] * (1 if first else 2)
        for headers in ({}, FAMILY):
            assert client.get(ITEM, headers=headers).text == ITEM
        control.write_text(good)
        # A stale or forged plan cannot complete the abort as a side effect.
        assert launch("adopt").returncode
        atomic(h.plan_path, b"{}")
        assert launch("adopt").returncode
        assert actions(h) == before and h.serving() == h.old_rel.name
        plan_for(h, successor(h, raw))
        assert launch("adopt").returncode == 0
        assert_split(h, client, PRIMARY_COMMIT, denied=True)


def test_plan_preserves_unqueued_withdrawal_without_running_hook(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    raw = successor(h, h.initial_policy_raw, denied=ITEMS)
    authority = h.updates / "split-authority"
    with operator(h) as messages:
        with monkeypatch.context() as m:
            m.setattr(adoption, "queue_alert", cut)
            with pytest.raises(Interrupted):
                deliver(h, raw)
        assert (authority / "policy-next").read_bytes() == raw
        plan_for(h, successor(h, raw))
        with monkeypatch.context() as m:
            interrupt(m, "stage-inventory.json")
            with pytest.raises(Interrupted):
                h.adopt()
        assert h.serving() == OLD_COMMIT and not messages()
        record = authority / alerts.QUEUE / digest(raw)
        assert record.read_bytes() == alerts.PENDING
        assert retry(authority).returncode == 0
        assert record.read_bytes() == alerts.NOTIFIED and messages() == [alerts.MESSAGE]
        assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw
        h.adopt()
        assert h.serving() == PRIMARY_COMMIT and messages() == [alerts.MESSAGE]


def test_power_loss_between_links_and_legacy_reboot(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    link = h.site.switch_link

    def crash(name, target):
        link(name, target)
        if name == "split-current":
            raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(h.site, "switch_link", crash)
        m.setattr(h.site, "_abort_adoption", lambda *a, **k: None)
        with pytest.raises(Interrupted):
            h.adopt()
    assert not (h.root / "current").is_symlink()
    assert (h.root / "split-current").resolve() == h.primary_rel
    # Emulate a reboot from an interrupted older launcher with both links.
    link("current", h.old_rel)
    h.site.control("start")
    with operator(h) as messages:
        issuer = h.make_withdraw_issuer()
        raw = withdraw(issuer, confirmed=False)
        assert h.serving() == OLD_COMMIT and messages() == [alerts.MESSAGE]
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert h.serving() is None
    plan_for(h, successor(h, raw))
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT


@pytest.mark.parametrize("restricted", [True, False])
def test_abort_fences_before_first_stop(tmp_path, monkeypatch, restricted):
    h = Harness(tmp_path)
    if restricted:
        replace_initial_policy(h, denied=ITEMS)
    with monkeypatch.context() as m:
        m.setattr(h.site, "_remove_boot_links", cut)
        with pytest.raises(Interrupted):
            h.adopt()
    pending = h.updates / "split-pending.json"
    assert read_json(pending)["phase"] == "switching"
    assert (h.root / "current").resolve() == h.old_rel
    if not restricted:
        unconfirmed(h, successor(h, h.initial_policy_raw, denied=ITEMS))
    original = h.site.control

    def stop(action):
        assert action == "stop"
        assert (h.updates / "split-authority/split-only").exists()
        assert not (h.root / "current").is_symlink()
        original(action)
        raise Interrupted

    with monkeypatch.context() as m:
        m.setattr(h.site, "control", stop)
        with pytest.raises(Interrupted):
            h.site.update("rollback")
    assert read_json(pending)["phase"] == "aborting"
    assert not h.site.running
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not pending.exists() and not h.site.running


@pytest.mark.parametrize("during", ["staging", "rollback"])
def test_expiry_at_stop_survives_renewal_and_second_crash(tmp_path, monkeypatch, during):
    h = Harness(tmp_path)
    until = int(time.time()) + 60
    replace_initial_policy(h, item_deadlines={ITEMS[0]: until})
    if during == "rollback":
        with monkeypatch.context() as m:
            interrupt(m, "stage-inventory.json")
            with pytest.raises(Interrupted):
                h.adopt()
        monkeypatch.setattr(time, "time", lambda: until + 1)
        with monkeypatch.context() as m:
            interrupt(m, "split-aborted.json")
            with pytest.raises(Interrupted):
                h.site.update("rollback")
        assert read_json(h.updates / "split-pending.json")["phase"] == "aborting"
    else:
        write, control = updater.write_json, h.site.control

        def tick(path, data):
            write(path, data)
            if path.name == "stage-inventory.json":
                monkeypatch.setattr(time, "time", lambda: until + 1)

        def stop(action):
            control(action)
            assert action == "stop"
            raise Interrupted

        with monkeypatch.context() as m:
            m.setattr(updater, "write_json", tick)
            m.setattr(h.site, "control", stop)
            m.setattr(h.site, "_abort_adoption", lambda *a, **k: None)
            with pytest.raises(Interrupted):
                h.adopt()
    assert not h.site.running and not (h.root / "current").is_symlink()
    assert (h.updates / "split-authority/split-only").exists()
    renewed = extend(h, until + 600)
    unconfirmed(h, renewed)
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not h.site.running
    plan_for(h, renewed)
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT and ("start", OLD_COMMIT) not in h.site.actions


def test_denial_history_alone_fences_before_stop(tmp_path):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    extra = "9" * 64
    state = json.loads(successor(h, h.initial_policy_raw))["state"]
    state["generations"][extra] = {
        a: dict(grants, denied=ITEMS) for a, grants in state["permissions"].items()
    }
    restricted = signed_policy(h, state)
    unconfirmed(h, restricted)
    current = edited(h, restricted, omit=[extra])
    current = signed_policy(
        h, json.loads(current)["state"] | {"targets": h.policy_state["targets"], "proof": "4" * 64}
    )
    unconfirmed(h, current)
    plan_for(h, current)

    def at_stop():
        assert not (h.root / "current").is_symlink()
        assert (h.updates / "split-authority/split-only").exists()

    h.site.before_switch_hook = at_stop
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT


def test_rejected_staging_and_held_lock_leave_old_reader_until_valid_plan(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    until = int(time.time()) + 60
    replace_initial_policy(h, denied=ITEMS, deadline=until)
    with monkeypatch.context() as m:

        def refuse(slot):
            raise Stop("Temporary refusal")

        m.setattr(h.site, "_check_grants", refuse)
        with pytest.raises(Stop, match="Temporary refusal"):
            h.adopt()
    monkeypatch.setattr(time, "time", lambda: until + 1)
    with pytest.raises(Stop, match="expired"):
        h.adopt()
    plan_for(h, successor(h, h.initial_policy_raw, deadline=until + 900))
    with locked(h.updates / "split-authority/policy.lock"):
        with pytest.raises(Stop, match="holds the lock"):
            h.adopt()
    assert not h.site.actions and h.serving() == OLD_COMMIT
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT


@pytest.mark.parametrize("running", [True, False])
def test_missing_primary_cannot_strand_interrupted_rollback(tmp_path, monkeypatch, running):
    h = Harness(tmp_path)
    h.adopt()
    with monkeypatch.context() as m:
        interrupt(m, "split-receipt.json")
        with pytest.raises(Interrupted):
            h.site.update("rollback")
    assert h.serving() == RECOVERY_COMMIT
    h.site.running = running
    (h.primary_rel / "checkout/.venv/bin/uvicorn").unlink()
    h.site.actions.clear()
    h.site.update("rollback")
    assert h.serving() == RECOVERY_COMMIT
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "recovery"
    if running:
        assert h.site.actions == [("probe", RECOVERY_COMMIT)]


def test_missing_primary_allows_verified_recovery_only(tmp_path):
    h = Harness(tmp_path)
    h.adopt()
    (h.primary_rel / "checkout/.venv/bin/uvicorn").unlink()
    h.site.actions.clear()
    authority = h.updates / "split-authority"
    valid = (authority / "installation.json").read_bytes()
    atomic(authority / "installation.json", b"{}")
    with pytest.raises(Stop, match="Invalid retained split authority"):
        h.site.update("rollback")
    assert not h.site.actions
    atomic(authority / "installation.json", valid)
    h.site.update("rollback")
    assert h.serving() == RECOVERY_COMMIT


def test_authenticated_restriction_during_legacy_preparation(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    monkeypatch.setattr(updater, "git", lambda *args: RECOVERY_COMMIT)
    monkeypatch.setattr(h.site, "prepare", lambda *args: ["/bin/true"])
    raw = successor(h, h.initial_policy_raw, denied=ITEMS)
    monkeypatch.setattr(h.site, "backup", lambda: unconfirmed(h, raw))

    def at_stop():
        assert not (h.root / "current").is_symlink()
        assert (h.updates / "split-authority/split-only").exists()

    h.site.before_switch_hook = at_stop
    with operator(h) as messages:
        with pytest.raises(adoption.PolicyPending):
            h.site.update("deploy")
        assert messages() == [alerts.MESSAGE]
    assert not h.site.running
    plan_for(h, raw)
    h.adopt()
    assert h.serving() == PRIMARY_COMMIT


def test_deadlines_and_busy_receiver_have_distinct_retry_rules(tmp_path):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    now = int(time.time())
    authority = h.updates / "split-authority"
    future = successor(h, h.initial_policy_raw, until=now + 60)
    with operator(h) as messages:
        unconfirmed(h, future)
        renewal = successor(h, future)
        with pytest.raises(adoption.PolicyPending):
            adoption.publish_policy(h.root, authority, renewal, now=now + 61)
        assert not messages()
        withdrawal = successor(h, renewal, denied=ITEMS)
        with locked(authority / "policy.lock"):
            with pytest.raises(Stop, match="holds the lock"):
                deliver(h, withdrawal)
        assert not messages() and (authority / "policy.json").read_bytes() == renewal
        unconfirmed(h, withdrawal)
        assert messages() == [alerts.MESSAGE] and h.serving() == OLD_COMMIT


def test_newly_elapsed_deadline_uses_receiver_time(tmp_path):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    now = int(time.time()) + 60
    raw = successor(h, h.initial_policy_raw, until=now)
    with operator(h) as messages:
        with pytest.raises(adoption.PolicyPending):
            adoption.publish_policy(h.root, h.updates / "split-authority", raw, now=now)
        assert messages() == [alerts.MESSAGE] and h.serving() == OLD_COMMIT
