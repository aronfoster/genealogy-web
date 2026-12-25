"""Crash boundaries and policy races from the combined-host review."""

import fcntl
import os
import stat
import subprocess
import sys
from pathlib import Path

import combined_adoption as adoption
import httpx
import pytest
import site_update as updater
from combined_preflight import legacy_state, read_private_json
from operation_files import Stop, read_json, write_json
from test_combined_adoption import (
    FAMILY,
    ITEMS,
    OLD_COMMIT,
    PRIMARY_COMMIT,
    RECOVERY_COMMIT,
    RECOVERY_GEN,
    Harness,
    _gateway_client,
)
from test_combined_adoption import (
    gateway_servers as gateway_servers,
)


class Interrupted(BaseException):
    pass


def interrupt(monkeypatch, name, module=updater):
    write, unlink = module.write_json, Path.unlink

    def before_write(path, document):
        if path.name == name:
            raise Interrupted
        write(path, document)

    def before_unlink(path, *args, **kwargs):
        if name == "unlink" and path.name == "split-pending.json":
            raise Interrupted
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(module, "write_json", before_write)
    monkeypatch.setattr(Path, "unlink", before_unlink)


def withdraw(issuer, *, confirmed):
    result = subprocess.run(
        [sys.executable, "-m", "genealogy.withdraw", "--issuer", issuer],
        capture_output=True,
        timeout=15,
    )
    assert (result.returncode == 0) is confirmed
    assert bool(list(issuer.glob("*.ack"))) is confirmed
    return next(issuer.glob("withdraw-*.json")).read_bytes()


def assert_denied(h, envelope):
    assert (h.updates / "split-authority/policy.json").read_bytes() == envelope
    for baseline in (False, True):
        client = _gateway_client(h.root, baseline=baseline)
        assert client.get("/" + ITEMS[0], headers=FAMILY).status_code == 404
        assert client.get("/other").text == "/other"


@pytest.mark.parametrize("before", ["split-installation.json", "split-receipt.json", "unlink"])
@pytest.mark.parametrize("command", ["adopt", "rollback"])
def test_finalize_after_interruption_and_new_withdrawal(tmp_path, monkeypatch, before, command):
    h = Harness(tmp_path)
    with monkeypatch.context() as m:
        interrupt(m, before)
        with pytest.raises(Interrupted):
            h.adopt()
    pending = read_json(h.updates / "split-pending.json")
    assert pending["phase"] == "finalizing"
    envelope = withdraw(h.make_withdraw_issuer(), confirmed=True)
    if command == "adopt":
        h.adopt()
        assert read_json(h.updates / "split-receipt.json") == pending["receipt"]
    else:
        h.site.update("rollback")
        assert (h.root / "current").resolve() == h.recovery_rel
    assert read_json(h.updates / "split-installation.json") == pending["installation"]
    assert not (h.updates / "split-pending.json").exists()
    assert_denied(h, envelope)
    h.assert_legacy_preserved()


def test_interrupted_rollback_never_rolls_forward(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.adopt()
    with monkeypatch.context() as m:
        interrupt(m, "unlink")
        with pytest.raises(Interrupted):
            h.site.update("rollback")
    receipt = read_json(h.updates / "split-receipt.json")
    assert receipt["active_role"] == "recovery"
    h.site.actions.clear()
    h.site.update("rollback")
    assert h.site.actions == [("probe", RECOVERY_COMMIT)]
    assert (h.root / "current").resolve() == h.recovery_rel
    assert read_json(h.updates / "split-receipt.json") == receipt
    assert not (h.updates / "split-pending.json").exists()


def test_failed_recovery_restarts_primary_with_latest_policy(tmp_path):
    h = Harness(tmp_path)
    h.adopt()
    envelope = withdraw(h.make_withdraw_issuer(), confirmed=True)
    h.site.fail_start_for = RECOVERY_COMMIT
    with pytest.raises(RuntimeError):
        h.site.update("rollback")
    assert h.site.running and h.site.active_target == PRIMARY_COMMIT
    assert not (h.updates / "split-pending.json").exists()
    assert_denied(h, envelope)
    h.site.fail_start_for = None
    h.site.update("rollback")
    assert h.site.active_target == RECOVERY_COMMIT
    assert_denied(h, envelope)


@pytest.mark.parametrize("interrupt_finalization", [False, True])
def test_public_withdrawal_with_running_gateway(tmp_path, monkeypatch, interrupt_finalization):
    h = Harness(tmp_path)
    address = h.listen()
    # Exercise both real curl calls, including the independent slot proof.
    h.site.probe = updater.Site.probe.__get__(h.site)
    h.site.measure_serving = updater.Site.measure_serving.__get__(h.site)
    if interrupt_finalization:
        with monkeypatch.context() as m:
            interrupt(m, "split-receipt.json")
            with pytest.raises(Interrupted):
                h.adopt()
    else:
        h.adopt()
    issuer = h.make_withdraw_issuer()
    request = read_json(issuer / "withdraw.json")
    request["denied"]["public"] = ITEMS
    write_json(issuer / "withdraw.json", request)
    with httpx.Client(base_url=address, trust_env=False) as client:
        assert client.get("/").text == "/"
        assert client.get("/" + ITEMS[0], headers=FAMILY).text == "/" + ITEMS[0]
        envelope = withdraw(issuer, confirmed=True)
        if interrupt_finalization:
            h.adopt()
        for role in ("primary", "recovery"):
            if role == "recovery":
                h.site.update("rollback")
            assert read_json(h.updates / "split-receipt.json")["active_role"] == role
            for headers in ({}, FAMILY):
                for path in ("/", "/api/people", "/" + ITEMS[0]):
                    response = client.get(path, headers=headers)
                    assert (response.status_code, response.content) == (404, b"")
                assert client.get("/static/site.css", headers=headers).text == "/static/site.css"
            assert (h.updates / "split-authority/policy.json").read_bytes() == envelope
            assert not (h.updates / "split-pending.json").exists()


def test_combined_cannot_confirm_a_split_withdrawal(tmp_path):
    h = Harness(tmp_path)
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    issuer = h.make_withdraw_issuer(operation_lock=False)
    with httpx.Client(base_url=h.listen(), trust_env=False) as client:
        assert h.site.active_target == OLD_COMMIT
        assert client.get("/" + ITEMS[0], headers=FAMILY).status_code == 200
        envelope = withdraw(issuer, confirmed=False)
        assert (h.updates / "split-authority/policy-ack").read_bytes() == h.initial_policy_raw
        assert (h.updates / "split-authority/policy.json").read_bytes() == envelope
        # An authorized updater can stop the legacy service, never restart
        # it or issue a receipt for a withdrawal the reader cannot enforce.
        for command in ("rollback", "deploy"):
            with pytest.raises(adoption.PolicyPending):
                h.site.update(command)
            assert client.get("/" + ITEMS[0], headers=FAMILY).status_code == 503
            assert not (h.root / "current").is_symlink()
        assert withdraw(issuer, confirmed=False) == envelope


def test_live_reader_must_agree_with_ready_receipt_before_ack(tmp_path):
    h = Harness(tmp_path)
    h.adopt()
    issuer = h.make_withdraw_issuer()
    h.site.active_target = OLD_COMMIT
    envelope = withdraw(issuer, confirmed=False)
    assert (h.updates / "split-authority/policy-ack").read_bytes() == h.initial_policy_raw
    h.site.active_target = PRIMARY_COMMIT
    assert withdraw(issuer, confirmed=True) == envelope
    with httpx.Client(base_url=h.listen(), trust_env=False) as client:
        assert client.get("/" + ITEMS[0], headers=FAMILY).status_code == 404


def test_interrupt_aborting_retries_predecessor(tmp_path):
    h = Harness(tmp_path)
    h.site.crash_on_start = True
    h.site.fail_start_for = OLD_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    assert read_json(h.updates / "split-pending.json")["phase"] == "aborting"
    envelope = withdraw(h.make_withdraw_issuer(), confirmed=False)
    h.site.fail_start_for = None
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not h.site.running
    assert (h.updates / "split-authority/policy.json").read_bytes() == envelope


@pytest.mark.parametrize("refuse", [False, True])
@pytest.mark.parametrize("command", ["deploy", "rollback"])
def test_abort_retains_authority_and_combined_commands(tmp_path, monkeypatch, refuse, command):
    h = Harness(tmp_path)
    write_json(
        h.root / "operation.json",
        dict(runtime_commit=OLD_COMMIT, previous_commit=RECOVERY_COMMIT, phase=updater.READY),
    )

    def superseded(*args, **kwargs):
        raise adoption.PolicySuperseded("Refused before switch")

    with monkeypatch.context() as m:
        if refuse:
            m.setattr(adoption, "check_current_policy", superseded)
        else:
            h.site.fail_start_for = PRIMARY_COMMIT
        with pytest.raises(adoption.PolicySuperseded if refuse else RuntimeError):
            h.adopt()
    assert (h.root / "current").resolve() == h.old_rel
    if refuse:
        assert not h.site.actions
    legacy_state(h.updates, host=True)
    h.site.fail_start_for = None
    if command == "deploy":
        monkeypatch.setattr(updater, "git", lambda *args: RECOVERY_COMMIT)
        monkeypatch.setattr(h.site, "prepare", lambda *args: ["/bin/true"])
        monkeypatch.setattr(h.site, "backup", lambda: None)
        monkeypatch.setattr(h.site, "install_portraits", lambda path: [])
        monkeypatch.setattr(h.site, "prune_portraits", lambda paths: None)
        monkeypatch.setattr(h.site, "statistics", lambda: None)
    h.site.update(command)
    assert (h.root / "current").resolve() == h.recovery_rel
    assert (h.updates / "split-authority/policy.json").read_bytes() == h.initial_policy_raw
    (h.updates / "split-aborted.json").unlink()
    with pytest.raises(Stop, match="reconciliation"):
        legacy_state(h.updates, host=True)


@pytest.mark.parametrize("before", ["verification-key.json", "policy-ack"])
def test_authority_bootstrap_interruption(tmp_path, monkeypatch, before):
    h = Harness(tmp_path)
    atomic = adoption.atomic

    def before_atomic(path, *args, **kwargs):
        if path.name == before:
            raise Interrupted
        atomic(path, *args, **kwargs)

    with monkeypatch.context() as m:
        interrupt(m, before, adoption)
        m.setattr(adoption, "atomic", before_atomic)
        with pytest.raises(Interrupted):
            h.adopt()
    assert h.site.actions == []
    h.adopt()
    assert (h.updates / "split-authority/policy-ack").read_bytes() == h.initial_policy_raw


def test_withdrawal_during_start_and_retry(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    issuer = h.make_withdraw_issuer()
    control = h.site.control
    authority = h.updates / "split-authority"

    def start(action):
        control(action)
        if action == "start" and h.site.active_target == PRIMARY_COMMIT:
            withdraw(issuer, confirmed=False)

    monkeypatch.setattr(h.site, "control", start)
    with pytest.raises(adoption.PolicyPending):
        h.adopt()
    assert not h.site.running
    assert ("start", OLD_COMMIT) not in h.site.actions
    assert not (h.updates / "split-receipt.json").exists()
    assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw
    # Even a missing acknowledgement cannot turn a withdrawal into bootstrap.
    (authority / "policy-ack").unlink()
    with pytest.raises(adoption.PolicyPending):
        h.adopt()
    assert not (authority / "policy-ack").exists()
    envelope = withdraw(issuer, confirmed=False)
    with pytest.raises(adoption.PolicyPending):
        h.site.update("rollback")
    assert not h.site.running
    assert (authority / "policy.json").read_bytes() == envelope


def test_group_repair_and_publication(tmp_path):
    h = Harness(tmp_path)
    h.listen()
    h.adopt()
    paths = [h.root / name for name in ("policy.json", "policy.lock")]

    def check():
        for path in paths:
            assert (stat.S_IMODE(path.stat().st_mode), path.stat().st_gid) == (0o640, os.getgid())

    check()
    for path in paths:
        path.chmod(0o600)
    authority = h.updates / "split-authority"
    adoption.publish_policy(h.root, authority, h.initial_policy_raw)
    check()
    withdraw(h.make_withdraw_issuer(), confirmed=True)
    check()
    with pytest.raises(Stop, match="reader group"):
        adoption.publish_policy(h.root, authority, h.initial_policy_raw, group=os.getgid() + 1)


def test_drain_timeout_fences_before_committing_and_retries(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.adopt()
    authority = h.updates / "split-authority"
    issuer = h.make_withdraw_issuer()
    # Generate the real signed successor without delivering it yet.
    (issuer / "receive").write_text("#!/bin/sh\nexit 1\n")
    envelope = withdraw(issuer, confirmed=False)
    pin = h.root / "policy.lock"
    atomic = adoption.atomic

    def observe(path, *args, **kwargs):
        if path == authority / "policy.json":
            assert pin.read_bytes() == b""
        atomic(path, *args, **kwargs)

    monkeypatch.setattr(adoption, "atomic", observe)
    monkeypatch.setattr(adoption, "DRAIN_SECONDS", 0)
    with pin.open("rb") as reader:
        fcntl.flock(reader, fcntl.LOCK_SH)
        with pytest.raises(Stop, match="timed out"):
            adoption.publish_policy(h.root, authority, envelope)
        assert pin.read_bytes() == b""
        assert (authority / "policy.json").read_bytes() == envelope
        assert (authority / "policy-ack").read_bytes() == h.initial_policy_raw
        assert _gateway_client(h.root, baseline=False).get("/other").status_code == 404
        with pytest.raises(Stop, match="Interrupted policy"):
            h.site.update("rollback")
        assert (h.root / "current").resolve() == h.primary_rel
    adoption.publish_policy(h.root, authority, envelope)
    assert (authority / "policy-ack").read_bytes() == envelope
    assert_denied(h, envelope)


def test_crash_after_fence_cannot_reopen_predecessor_policy(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    authority = h.updates / "split-authority"
    h.site.fail_start_for = PRIMARY_COMMIT
    with pytest.raises(RuntimeError):
        h.adopt()
    h.site.fail_start_for = None
    issuer = h.make_withdraw_issuer()
    (issuer / "receive").write_text("#!/bin/sh\nexit 1\n")
    envelope = withdraw(issuer, confirmed=False)
    atomic = adoption.atomic

    def interrupt_live_rename(path, *args, **kwargs):
        if path == authority / "policy.json":
            raise Interrupted
        atomic(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(adoption, "atomic", interrupt_live_rename)
        with pytest.raises(Interrupted):
            adoption.publish_policy(h.root, authority, envelope)
    assert (authority / "policy-next").read_bytes() == envelope
    with pytest.raises(adoption.PolicyPending):
        h.adopt()
    with pytest.raises(adoption.PolicyPending):
        adoption.publish_policy(h.root, authority, h.initial_policy_raw)
    assert (h.root / "policy.lock").read_bytes() == b""
    with pytest.raises(adoption.PolicyPending):
        adoption.publish_policy(h.root, authority, envelope)
    assert not (authority / "policy-next").exists()
    assert_denied(h, envelope)


def test_reader_group_needs_directory_search_permission(tmp_path):
    h = Harness(tmp_path)
    h.root.chmod(0o700)
    with pytest.raises(Stop, match="traversable"):
        h.adopt()
    assert not h.site.actions
    assert not (h.updates / "split-pending.json").exists()


@pytest.mark.parametrize("role", ["primary", "recovery"])
@pytest.mark.parametrize("field", ["commit", "generation"])
def test_mismatched_release_record(tmp_path, role, field):
    h = Harness(tmp_path)
    path = getattr(h, role + "_rel") / "installed"
    row = read_json(path)
    row[field] = "0" * len(row[field])
    write_json(path, row)
    with pytest.raises(Stop, match="commit and generation"):
        h.adopt()
    assert h.site.actions == []


def test_served_generation_measured_from_gateway(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    h.adopt()
    h.site.config = read_json(h.operator / "config.json")
    client = _gateway_client(h.root, baseline=False)

    def probe(*args, **kwargs):
        nonce = next(a for a in args if a.startswith("X-Genealogy-Probe: ")).split()[-1]
        result = client.get("/static/site.css", headers={"X-Genealogy-Probe": nonce})
        assert result.text == "/static/site.css"
        return f"{result.status_code}:{result.headers['x-genealogy-slot']}".encode()

    monkeypatch.setattr(updater, "run", probe)
    measure = updater.Site.measure_serving
    measure(h.site, "primary", h.statement["primary"])
    with pytest.raises(Stop, match="serving generation"):
        measure(h.site, "primary", {"generation": RECOVERY_GEN})
    with pytest.raises(Stop, match="serving generation"):
        measure(h.site, "recovery", h.statement["primary"])


def test_wrong_generation_is_not_finalized(tmp_path, monkeypatch):
    h = Harness(tmp_path)
    monkeypatch.setattr(h.site, "measure_serving", updater.Site.measure_serving.__get__(h.site))
    monkeypatch.setattr(updater, "run", lambda *args, **kwargs: b"200:" + b"0" * 64)
    with pytest.raises(Stop, match="serving generation"):
        h.adopt()
    assert (h.root / "current").resolve() == h.old_rel
    assert not (h.updates / "split-installation.json").exists()


@pytest.mark.parametrize("raw", [b'{"k":1,"k":2}', b'{"k":NaN}', b'{"k":1e400}'])
def test_system_journal_parser_stays_strict(tmp_path, raw):
    file = tmp_path / "test.json"
    file.write_bytes(raw)
    file.chmod(0o600)
    with pytest.raises(Stop):
        read_private_json(file)
