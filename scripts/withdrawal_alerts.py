"""Retry local owner notifications for unconfirmed legacy withdrawals."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
from pathlib import Path

from asset_transfer import sync_directory
from combined_preflight import check_authority_dir
from operation_files import Stop, atomic, locked, private_dir, private_read

QUEUE = "withdrawal-alerts"
ROUTE = "notify-owner"
PENDING = b"withdrawal unconfirmed; owner notification pending\n"
NOTIFIED = b"withdrawal unconfirmed; owner notification accepted\n"
MESSAGE = json.dumps(
    {
        "checks": {"withdrawal_unconfirmed": "critical"},
        "action": (
            "The combined reader may still expose restricted material. Check protected policy "
            "state now. Have the authorized updater isolate access or adopt with a current "
            "signed plan. Verify both audiences and reconcile the issuer receipt."
        ),
    }
).encode()


def _notify(updates: Path) -> bool:
    """Only a fixed local operator endpoint can accept the fixed message."""
    try:
        check_authority_dir(updates)
        hook = updates.absolute() / ROUTE
        info = hook.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or info.st_nlink != 1
        ):
            return False
        # Match the health monitor's stdin and exit status convention. Leave
        # time for policy publication within the issuer's 30 second timeout.
        subprocess.run(
            [hook],
            input=MESSAGE,
            cwd="/",
            env={"PATH": os.defpath},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
        )
        return True
    except (OSError, Stop, subprocess.SubprocessError):
        return False


def queue_alert(authority: Path, digest: str) -> None:
    """Called under policy.lock only for a verified new restriction."""
    queue = authority / QUEUE
    private_dir(queue)
    sync_directory(authority)
    path = queue / digest
    if not os.path.lexists(path):
        atomic(path, PENDING)


def retry_alerts(authority: Path, digest: str | None = None) -> None:
    """Replay even expired or superseded events without needing the decision again."""
    check_authority_dir(authority)
    queue = authority / QUEUE
    if not os.path.lexists(queue):
        return
    check_authority_dir(queue)
    with locked(queue / "delivery.lock"):
        paths = [queue / digest] if digest else queue.iterdir()
        for path in paths:
            if not re.fullmatch("[0-9a-f]{64}", path.name) or not os.path.lexists(path):
                continue
            status = private_read(path, max_bytes=128)
            if status == NOTIFIED:
                continue
            if status != PENDING or not _notify(authority.parent):
                raise Stop("Withdrawal unconfirmed; owner alert pending. Check route and retry.")
            atomic(path, NOTIFIED)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("authority", type=Path)
    args = parser.parse_args()
    try:
        retry_alerts(args.authority)
    except (Stop, OSError):
        raise SystemExit("Check protected withdrawal alerts and owner route; retry.") from None
