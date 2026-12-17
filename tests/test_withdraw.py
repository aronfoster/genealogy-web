"""Disposable issuer and transport. No network or application credentials."""

import fcntl
import json
import subprocess
import sys
import time

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from genealogy import withdraw as w
from genealogy.model import canonical_bytes

GENERATIONS = ["a" * 64, "b" * 64, "c" * 64]
ITEMS = ["ast_example", "nar_example", "per_example", "src_example"]


def store(root, name, data):
    path = root / name
    path.write_bytes(data if isinstance(data, bytes) else canonical_bytes(data))
    path.chmod(0o600)


def transport(root, body):
    store(root, "receive", ("#!/bin/sh\n" + body + "\n").encode())
    (root / "receive").chmod(0o700)


def run(root):
    return subprocess.run(
        [sys.executable, "-m", "genealogy.withdraw", "--issuer", str(root)],
        capture_output=True,
        timeout=15,
    )


@pytest.fixture(name="issuer")
def issuer_fixture(tmp_path):
    return make_issuer(tmp_path)


def make_issuer(tmp_path):
    root = tmp_path / "issuer"
    root.mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate()
    store(root, "policy.key", key.private_bytes_raw())
    store(
        root, "enrollment.json", dict(installation="demo", owner_key="1" * 64, issuer_key="2" * 64)
    )
    auth = dict(
        data="f" * 40,
        policy="e" * 64,
        policy_epoch=5,
        policy_deadline=int(time.time()) + 900,
        processed_head=True,
        recovery_issuer="d" * 64,
    )
    store(root, "authority.json", auth)
    permissions = dict(
        public=dict(denied=[], deadlines={}),
        family=dict(denied=["old"], deadlines={"soon": auth["policy_deadline"] - 5}),
    )
    state = dict(
        installation="demo",
        sequence=3,
        previous="4" * 64,
        head=auth["data"],
        processed_head=True,
        epoch=5,
        policy=auth["policy"],
        deadline=auth["policy_deadline"],
        permissions=permissions,
        generations=dict.fromkeys(GENERATIONS, permissions),
        targets=dict(primary=GENERATIONS[0], recovery=GENERATIONS[1]),
        proof="3" * 64,
        clean={},
    )
    prior = canonical_bytes(
        dict(state=state, signature=key.sign(w.DOMAIN + canonical_bytes(state)).hex())
    )
    store(root, "previous.json", prior)
    store(
        root,
        "withdraw.json",
        dict(
            previous=w.digest(prior),
            authority=w.digest(canonical_bytes(auth)),
            denied=dict(public=[], family=ITEMS),
        ),
    )
    transport(root, "sha256sum | cut -d ' ' -f 1")
    return root


def test_command_retries_identical_signed_denials(issuer):
    prior = w.private(issuer / "previous.json")
    path = issuer / ("withdraw-" + w.digest(prior) + ".json")
    transport(issuer, 'cat > "$0.sent"; exit 1')
    result = run(issuer)
    assert result.returncode and not result.stdout and b"unconfirmed" in result.stderr
    raw = w.private(path)
    assert raw == (issuer / "receive.sent").read_bytes()
    assert not path.with_suffix(".ack").exists()
    envelope = json.loads(raw)
    key = Ed25519PrivateKey.from_private_bytes(w.private(issuer / "policy.key"))
    state = envelope["state"]
    key.public_key().verify(bytes.fromhex(envelope["signature"]), w.DOMAIN + canonical_bytes(state))
    assert state["epoch"] == 6 and state["sequence"] == 4 and state["previous"] == w.digest(prior)
    assert json.loads(w.private(issuer / "authority.json"))["policy_epoch"] == 6
    assert state["targets"] == state["clean"] == {} and state["proof"] is None
    assert set(state["generations"]) == set(GENERATIONS)
    before = json.loads(prior)["state"]["permissions"]
    for grants in [state["permissions"], *state["generations"].values()]:
        assert grants["public"] == before["public"]
        assert grants["family"]["deadlines"] == before["family"]["deadlines"]
        assert grants["family"]["denied"] == sorted([*ITEMS, "old"])
    transport(issuer, "echo wrong")
    assert run(issuer).returncode and not path.with_suffix(".ack").exists()
    transport(issuer, "sha256sum | cut -d ' ' -f 1")
    assert run(issuer).stdout == (w.digest(raw) + "\n").encode()
    assert w.private(path.with_suffix(".ack")) == raw
    transport(issuer, "exit 1")
    assert run(issuer).returncode  # never report an archived ACK as live
    decision = json.loads(w.private(issuer / "withdraw.json"))
    decision["denied"]["family"] = ["another"]
    store(issuer, "withdraw.json", decision)
    with pytest.raises(ValueError):
        w.withdraw(issuer)
    assert w.private(path) == raw


def test_interruption_before_authority_rename(issuer, monkeypatch):
    persist = w.persist

    def interrupted(path, data):
        if path.name == "authority.json":
            raise OSError
        persist(path, data)

    monkeypatch.setattr(w, "persist", interrupted)
    with pytest.raises(OSError):
        w.withdraw(issuer)
    raw = next(issuer.glob("withdraw-*.json")).read_bytes()
    monkeypatch.setattr(w, "persist", persist)
    assert w.withdraw(issuer) == w.digest(raw)


@pytest.mark.parametrize(
    "change", ["altered", "foreign", "ambiguous", "duplicate", "empty", "stale", "linked", "key"]
)
def test_reject_inconsistent_inputs(issuer, change):
    decision = json.loads(w.private(issuer / "withdraw.json"))
    if change == "altered":
        prior = json.loads(w.private(issuer / "previous.json"))
        prior["state"]["epoch"] += 1
        store(issuer, "previous.json", prior)
        decision["previous"] = w.digest(canonical_bytes(prior))
    elif change == "foreign":
        store(issuer, "policy.key", Ed25519PrivateKey.generate().private_bytes_raw())
    elif change == "ambiguous":
        del decision["denied"]["public"]
    elif change == "duplicate":
        decision["denied"]["family"] = ["x", "x"]
    elif change == "empty":
        decision["denied"]["family"] = ["old"]
    elif change == "stale":
        decision["authority"] = "0" * 64
    elif change == "linked":
        (issuer / "alias").symlink_to(issuer / "policy.key")
        (issuer / "policy.key").rename(issuer / "real")
        (issuer / "policy.key").symlink_to(issuer / "real")
    else:
        enrollment = json.loads(w.private(issuer / "enrollment.json"))
        key = Ed25519PrivateKey.from_private_bytes(w.private(issuer / "policy.key"))
        enrollment["owner_key"] = key.public_key().public_bytes_raw().hex()
        store(issuer, "enrollment.json", enrollment)
    store(issuer, "withdraw.json", decision)
    with pytest.raises((OSError, ValueError, InvalidSignature)):
        w.withdraw(issuer)
    assert not list(issuer.glob("withdraw-*"))


@pytest.mark.parametrize("lock", ["policy.lock", "issuer.lock"])
def test_concurrent_writer(issuer, lock):
    with (issuer / lock).open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            w.withdraw(issuer)
    assert not list(issuer.glob("withdraw-*"))


def test_public_and_family_together(issuer):
    decision = json.loads(w.private(issuer / "withdraw.json"))
    decision["denied"]["public"] = ITEMS
    store(issuer, "withdraw.json", decision)
    w.withdraw(issuer)
    state = json.loads(next(issuer.glob("withdraw-*.ack")).read_bytes())["state"]
    for grants in state["generations"].values():
        assert grants["public"]["denied"] == ITEMS
        assert set(ITEMS) <= set(grants["family"]["denied"])


def test_preflight_transport(issuer):
    (issuer / "receive").chmod(0o755)
    with pytest.raises(ValueError):
        w.withdraw(issuer)
    assert not list(issuer.glob("withdraw-*"))
    assert json.loads(w.private(issuer / "authority.json"))["policy_epoch"] == 5


def test_deadline_at_reply(issuer, monkeypatch):
    real_run = subprocess.run
    deadline = json.loads(w.private(issuer / "authority.json"))["policy_deadline"]

    def late(*args, **kwargs):
        result = real_run(*args, **kwargs)
        monkeypatch.setattr(time, "time", lambda: deadline)
        return result

    monkeypatch.setattr(subprocess, "run", late)
    with pytest.raises(ValueError):
        w.withdraw(issuer)
    assert not list(issuer.glob("*.ack"))


@pytest.mark.parametrize("dangling", [True, False])
def test_refuse_linked_outbox_before_epoch_change(issuer, dangling):
    previous = w.private(issuer / "previous.json")
    path = issuer / ("withdraw-" + w.digest(previous) + ".json")
    path.symlink_to("missing" if dangling else "previous.json")
    authority = w.private(issuer / "authority.json")
    with pytest.raises(OSError):
        w.withdraw(issuer)
    assert path.is_symlink()
    assert w.private(issuer / "authority.json") == authority
    assert not path.with_suffix(".ack").exists()
