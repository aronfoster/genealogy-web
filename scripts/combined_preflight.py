"""Read-only checks before staging a first split release on Linux.

Call on each side of the normal updater under its own locks. These checks
neither enroll an installation nor authorize activation. An authenticated
controller must supply the expected archive digest and release independently.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from operation_files import Stop, no_links, read_json

SPLIT_STATE_NAMES = (
    "split-installation.json",
    "split-authority",
    "split-pending.json",
    "split-receipt.json",
    "split-deliveries",
)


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


def legacy_state(state: Path, *, host: bool) -> None:
    """Inspect existing protected state in place. Never create or migrate it."""
    no_links(state)
    info = state.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise Stop("Unsafe updater state")
    for name in SPLIT_STATE_NAMES:
        if os.path.lexists(state / name):
            raise Stop("Existing split state requires reconciliation")
    pending = state / "pending.json"
    if os.path.lexists(pending) and (not host or read_json(pending).get("phase") != "completed"):
        raise Stop("Unfinished legacy operation")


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
