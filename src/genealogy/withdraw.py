"""Publish an immediate, denial-only successor to an enrolled split policy."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .model import canonical_bytes
from .publication_inputs import MAX_INPUT_BYTES, strict_json

DOMAIN = b"genealogy/split-policy/v1\0"
AUDIENCES = ("public", "family")
Document = dict[str, Any]


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("inconsistent withdrawal inputs")


def private(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1
            and info.st_size <= MAX_INPUT_BYTES
        )
        data = stream.read(MAX_INPUT_BYTES + 1)
        require(len(data) == info.st_size)
        return data


def persist(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        require(private(path) == data)
    finally:
        Path(name).unlink(missing_ok=True)


def successor(
    key: Ed25519PrivateKey,
    enrollment: Document,
    authority: Document,
    previous: bytes,
    denied: Document,
) -> bytes:
    """Keep the accepted data, policy digest and deadline. Never authorize a switch."""
    envelope = strict_json(previous)
    state = envelope["state"]
    public = key.public_key()
    signature = bytes.fromhex(envelope["signature"])
    public.verify(signature, DOMAIN + canonical_bytes(state))
    require(previous == canonical_bytes(dict(state=state, signature=signature.hex())))
    pin = public.public_bytes_raw()
    require(
        pin not in (bytes.fromhex(enrollment["owner_key"]), bytes.fromhex(enrollment["issuer_key"]))
        and digest(pin) != bytes.fromhex(authority["recovery_issuer"]).hex()
    )
    require(
        state["installation"] == enrollment["installation"]
        and state["processed_head"] is authority["processed_head"] is True
        and state["head"] == authority["data"]
        and state["policy"] == authority["policy"]
        and type(authority["policy_deadline"]) is int
        and state["deadline"] == authority["policy_deadline"] > time.time()
        and type(authority["policy_epoch"]) is int
        and state["epoch"] == authority["policy_epoch"]
        and bool(state["generations"])
    )
    require(isinstance(denied, dict) and denied.keys() == set(AUDIENCES))
    changed = False
    for audience in AUDIENCES:
        ids = denied[audience]
        require(
            isinstance(ids, list)
            and all(isinstance(i, str) and i and i == i.strip() for i in ids)
            and ids == sorted(set(ids))
        )
        delta = set(ids) - set(state["permissions"][audience]["denied"])
        if delta:
            changed = True
            for grants in [state["permissions"], *state["generations"].values()]:
                row = grants[audience]
                row["denied"] = sorted(delta.union(row["denied"]))
    require(changed)
    state.update(
        previous=digest(previous),
        sequence=state["sequence"] + 1,
        epoch=state["epoch"] + 1,
        targets={},
        proof=None,
        clean={},
    )
    raw = canonical_bytes(
        dict(state=state, signature=key.sign(DOMAIN + canonical_bytes(state)).hex())
    )
    require(len(raw) <= MAX_INPUT_BYTES)
    return raw


def withdraw(root: Path) -> str:
    """Serialize with release registration and policy issuance, including retries."""
    info = root.stat()
    require(
        root.is_absolute()
        and root.resolve() == root
        and stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.geteuid()
    )
    with ExitStack() as stack:
        for name in ("issuer.lock", "policy.lock"):
            fd = os.open(root / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        transport = root / "receive"
        mode = transport.lstat()
        require(
            stat.S_ISREG(mode.st_mode)
            and mode.st_uid == os.geteuid()
            and stat.S_IMODE(mode.st_mode) == 0o700
            and mode.st_nlink == 1
        )
        decision = strict_json(private(root / "withdraw.json"))
        require(
            isinstance(decision, dict) and decision.keys() == {"previous", "authority", "denied"}
        )
        previous = private(root / "previous.json")
        require(decision["previous"] == digest(previous))
        authority_file = root / "authority.json"
        authority = strict_json(private(authority_file))
        require(type(authority["policy_epoch"]) is int)
        outbox = root / ("withdraw-" + digest(previous) + ".json")
        # A single immutable successor per predecessor. A crash may leave either
        # side of the authority rename. Reconstruct and compare the exact intent.
        original = dict(authority)
        # Only a missing directory entry permits creation. Never follow or
        # replace a dangling link in the retry journal.
        try:
            saved = private(outbox)
        except FileNotFoundError:
            saved = None
        if saved is not None:
            original["policy_epoch"] = strict_json(previous)["state"]["epoch"]
        require(digest(canonical_bytes(original)) == decision["authority"])
        advanced = original | {"policy_epoch": original["policy_epoch"] + 1}
        require(
            canonical_bytes(authority) in (canonical_bytes(original), canonical_bytes(advanced))
        )
        raw = successor(
            Ed25519PrivateKey.from_private_bytes(private(root / "policy.key")),
            strict_json(private(root / "enrollment.json")),
            original,
            previous,
            decision["denied"],
        )
        if saved is None:
            persist(outbox, raw)
        else:
            require(saved == raw)
        if authority != advanced:
            persist(authority_file, canonical_bytes(advanced))
        reply = subprocess.run(
            [str(transport)],
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
        token = digest(raw)
        require(
            reply.stdout == (token + "\n").encode()
            and canonical_bytes(strict_json(private(authority_file))) == canonical_bytes(advanced)
            and time.time() < advanced["policy_deadline"]
        )
        persist(outbox.with_suffix(".ack"), raw)
        return token


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issuer", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(withdraw(args.issuer))
    except (
        InvalidSignature,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        raise SystemExit(
            "Withdrawal unconfirmed. Check protected state and retry the same decision."
        ) from None


if __name__ == "__main__":
    main()
