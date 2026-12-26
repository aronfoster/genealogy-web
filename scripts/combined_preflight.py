"""Read-only checks before staging a first split release on Linux.

Call on each side of the normal updater under its own locks. These checks
neither enroll an installation nor authorize activation. An authenticated
controller must supply the expected archive digest and release independently.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from operation_files import Stop, no_links, private_read, read_json

SPLIT_INSTALLATION = "split-installation.json"
SPLIT_PENDING = "split-pending.json"
SPLIT_RECEIPT = "split-receipt.json"
SPLIT_AUTHORITY = "split-authority"
SPLIT_DELIVERIES = "split-deliveries"
SPLIT_ABORTED = "split-aborted.json"
DENIAL_HISTORY = "denial-history.json"
SPLIT_ONLY = "split-only"
COMBINED_STOPPED = "combined-stopped"
MAX_INPUT_BYTES = 4 * 1024 * 1024
PUBLICATION_PENDING = (
    "Interrupted policy publication; retry the same update, or its signed successor after expiry"
)

SPLIT_STATE_NAMES = (
    SPLIT_INSTALLATION,
    SPLIT_AUTHORITY,
    SPLIT_PENDING,
    SPLIT_RECEIPT,
    SPLIT_DELIVERIES,
    SPLIT_ABORTED,
)


class PolicyPending(Stop):
    """The combined reader cannot enforce a pending split restriction."""


def strict_json(raw: bytes) -> Any:
    """Same strict input rules on system Python, including duplicate keys."""
    if not raw or len(raw) > MAX_INPUT_BYTES:
        raise ValueError

    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        if len(result) != len(items):
            raise ValueError
        return result

    def finite(text: str) -> float:
        number = float(text)
        if not math.isfinite(number):
            raise ValueError
        return number

    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique,
            parse_float=finite,
            parse_constant=finite,
        )
    except RecursionError:
        raise ValueError from None


def read_private_json(path: Path) -> dict[str, Any]:
    try:
        value = strict_json(private_read(path, max_bytes=MAX_INPUT_BYTES))
    except ValueError:
        raise Stop("Invalid protected JSON document") from None
    if not isinstance(value, dict):
        raise Stop("Invalid updater state; expected a protected JSON object")
    return value


def held_lock(path: Path, fd: int) -> None:
    """Require the inherited open file description to already own the lock.

    Taking flock here could silently repair a gap in exclusion. A second open
    testing contention alone would accept a lock held by a different updater.
    """
    no_links(path)
    info = os.fstat(fd)
    if (
        not os.path.samestat(info, path.lstat())
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise Stop("Invalid updater lock")
    lines = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
    if not any(
        line.split()[2:5] == ["FLOCK", "ADVISORY", "WRITE"]
        for line in lines
        if line.startswith("lock:")
    ):
        raise Stop("Expected inherited exclusive updater lock")


def validate_legacy_journals(state: Path, *, host: bool = True) -> None:
    no_links(state)
    info = state.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Stop("Unsafe updater state")
    pending = state / "pending.json"
    if os.path.lexists(pending) and (
        not host or read_private_json(pending).get("phase") != "completed"
    ):
        raise Stop("Unfinished legacy operation")
    if host and os.path.lexists(state / "receipt.json"):
        read_private_json(state / "receipt.json")
    for name in SPLIT_STATE_NAMES:
        if (state / name).is_symlink():
            raise Stop("Symlink in split updater state")


def check_authority_dir(authority: Path) -> None:
    no_links(authority)
    info = authority.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Stop("Unsafe split authority directory")


def authority_identity(authority: Path) -> dict[str, Any]:
    """Bind a completed abort to its retained keys, independent of policy advances."""
    check_authority_dir(authority)
    inst = read_private_json(authority / "installation.json")
    key = read_private_json(authority / "verification-key.json")
    live = read_private_json(authority / "policy.json")
    if (
        not isinstance(inst.get("id"), str)
        or not inst["id"]
        or not re.fullmatch("[0-9a-f]{64}", inst.get("policy_key", ""))
        or not re.fullmatch("[0-9a-f]{64}", key.get("public_key", ""))
        or key["public_key"] == inst["policy_key"]
        or live["state"]["installation"] != inst["id"]
    ):
        raise Stop("Invalid retained split authority")
    return dict(installation=inst, verification=key)


def active_restrictions(raw: bytes, *, now: int | None = None) -> bool:
    """Whether an already verified policy withholds anything at this moment."""
    state = strict_json(raw)["state"]
    current = time.time() if now is None else now
    return any(
        row["denied"] or any(t <= current for t in row["deadlines"].values())
        for grants in [state["permissions"], *state["generations"].values()]
        for row in grants.values()
    )


def check_grants(authority: Path, generation: str) -> None:
    """Refuse a slot whose live grant is missing or forgot an earlier denial."""
    grants = read_private_json(authority / "policy.json")["state"]["generations"].get(generation)
    if grants is None:
        raise Stop("Current policy omits an installed generation")
    history = authority / DENIAL_HISTORY
    if os.path.lexists(history):
        for audience, denied in read_json(history).get(generation, {}).items():
            if not set(denied) <= set(grants[audience]["denied"]):
                raise Stop("Current policy dropped an installed generation denial")


def combined_identity(authority: Path) -> dict[str, Any]:
    """A combined reader can resume only while no known policy restricts anything.

    A renewal that withholds nothing leaves an existing reader as safe as before.
    An interrupted publication counts as known: its successor is already signed.
    """
    check_authority_dir(authority)
    policy = authority / "policy.json"
    if not os.path.lexists(policy):
        # Incomplete setup can be cancelled without expiring signatures.
        # Preserve the exact partial identity. Never treat missing live state
        # following publication as a fresh installation.
        if any(
            p.name
            not in {"policy.lock", "installation.json", "verification-key.json", "initial-policy"}
            and not p.name.startswith(".provision-")
            for p in authority.iterdir()
        ):
            raise Stop("Unexpected partial split authority")
        return {
            name: read_private_json(authority / name)
            for name in ("installation.json", "verification-key.json")
            if os.path.lexists(authority / name)
        }
    history = authority / DENIAL_HISTORY
    if (
        os.path.lexists(authority / SPLIT_ONLY)
        or (
            os.path.lexists(history)
            and any(any(row.values()) for row in read_json(history).values())
        )
        or any(
            active_restrictions(private_read(path, max_bytes=MAX_INPUT_BYTES))
            for path in (policy, authority / "policy-next")
            if os.path.lexists(path)
        )
    ):
        raise PolicyPending(
            "Active restrictions block combined serving; "
            "adopt the split reader with a plan signed for the current policy"
        )
    return authority_identity(authority)


def legacy_state(state: Path, *, host: bool) -> None:
    """Only a completed abort leaves the combined updater in charge."""
    validate_legacy_journals(state, host=host)
    present = {name for name in SPLIT_STATE_NAMES if os.path.lexists(state / name)}
    if not present:
        return
    if host and present == {SPLIT_ABORTED, SPLIT_AUTHORITY}:
        authority = state / SPLIT_AUTHORITY
        if read_private_json(state / SPLIT_ABORTED) == {
            "operation": "adopt",
            "phase": "aborted",
            "identity": combined_identity(authority),
        }:
            return
    if host and {SPLIT_INSTALLATION, SPLIT_RECEIPT} <= present:
        raise Stop("Existing split state: use the split release controller or local rollback")
    raise Stop("Existing split state requires reconciliation")


def rows(payload: dict[str, Any]) -> dict[str, list[str]]:
    import backup_archive

    backup_archive.metadata(payload)
    return {
        table: sorted(json.dumps(row, sort_keys=True, allow_nan=False) for row in values)
        for table, values in payload["tables"].items()
    }


def compare_backup(
    copy: Path,
    digest: str,
    measured: dict[str, Any],
    live: dict[str, Any],
) -> None:
    """Compare a previously restore-tested copy with fresh live measurements."""
    import backup_archive

    backup_archive.verify_copy(copy, digest)
    manifest, files = backup_archive.read_archive(copy)
    if (
        manifest["release"] != measured["previous"]
        or json.loads(files["source-manifest.json"]) != measured
        or rows(json.loads(files["authz.json"])) != rows(live)
        or backup_archive.digest(copy) != digest
    ):
        raise Stop("Inconsistent combined predecessor")
