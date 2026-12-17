"""Linux exec wrapper: terminate only this rehearsal's child if its owner dies."""

from __future__ import annotations

import ctypes
import os
import signal
import sys


def main() -> None:
    # Setting prctl after a fresh Python exec avoids preexec_fn's thread/fork
    # deadlock hazards. exec preserves the parent-death signal and PID.
    parent, death_signal = int(sys.argv[1]), int(sys.argv[2])
    if sys.platform != "linux" or death_signal not in {signal.SIGINT, signal.SIGKILL}:
        raise SystemExit("candidate child requires the Linux lifecycle contract")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, death_signal, 0, 0, 0) != 0:
        raise SystemExit("candidate child could not bind its lifetime")
    # Covers the race in which the parent exited before prctl was installed.
    if os.getppid() != parent:
        raise SystemExit("candidate owner already exited")
    os.execvpe(sys.argv[3], sys.argv[3:], os.environ)


if __name__ == "__main__":
    main()
