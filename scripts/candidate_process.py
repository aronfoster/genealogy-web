"""Isolate Linux candidate commands and probe loopback responses."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

NO_STORE = {"private", "no-store", "max-age=0"}


class CandidateError(Exception):
    """Only fixed diagnostic text; never child output, DSNs or response bodies."""


def environment() -> dict[str, str]:
    # In particular, no PG*, PYTHONPATH, credentials, proxies, auth bypasses or
    # production GENEALOGY_* settings reach a candidate subprocess.
    return {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}


def owned_command(command: list[str], death_signal: int = signal.SIGKILL) -> list[str]:
    return [
        sys.executable,
        "-I",
        str(Path(__file__).with_name("candidate_child.py")),
        str(os.getpid()),
        str(int(death_signal)),
        *command,
    ]


def require_main_thread() -> None:
    # Linux PDEATHSIG follows the thread that created the child, not all threads
    # in its process. A completed worker must not silently kill a prepared cluster.
    if threading.current_thread() is not threading.main_thread():
        raise CandidateError("candidate lifecycle requires the main thread")


def execute(
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 120,
    phase: str,
    stderr_log: Path | None = None,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    require_main_thread()
    try:
        with contextlib.ExitStack() as stack:
            diagnostic = (
                stack.enter_context(
                    open(stderr_log, "xb", opener=lambda p, f: os.open(p, f, 0o600))
                )
                if stderr_log is not None
                else subprocess.DEVNULL
            )
            process = stack.enter_context(
                subprocess.Popen(
                    owned_command(command),
                    cwd=cwd,
                    env=env or environment(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=diagnostic,
                    start_new_session=True,
                    pass_fds=pass_fds,
                )
            )
            try:
                output, _ = process.communicate(timeout=timeout)
                if process.returncode:
                    raise CandidateError(f"candidate {phase} failed")
                return output
            finally:
                # Reap descendants too: a timeout must not leave an importer alive.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
    except (OSError, subprocess.TimeoutExpired):
        raise CandidateError(f"candidate {phase} failed or timed out") from None


def write_private(path: Path, value: dict[str, Any]) -> None:
    with open(path, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        try:
            stream.write(json.dumps(value, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            # Remove only the file this exclusive open created, never an older receipt.
            path.unlink(missing_ok=True)
            raise


def probe(port: int, *, seconds: float = 35) -> None:
    """One bounded pass over real dynamic/static routes; never retries a hang."""
    if not 1024 <= port <= 65535 or seconds <= 0:
        raise CandidateError("invalid candidate probe budget or port")
    deadline = time.monotonic() + seconds
    for path in ("/", "/api/people", "/robots.txt", "/static/site.css"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CandidateError("candidate HTTP deadline expired")
        headers = execute(
            [
                "curl",
                "-q",
                "--noproxy",
                "*",
                "--silent",
                "--fail",
                "--max-time",
                str(remaining),
                "--dump-header",
                "-",
                "--output",
                "/dev/null",
                "--header",
                "Host: candidate.invalid",
                "http://127.0.0.1:" + str(port) + path,
            ],
            timeout=remaining,
            phase="HTTP " + path,
        ).decode("ascii", errors="replace")
        lines = headers.replace("\r\n", "\n").strip().split("\n\n")[-1].splitlines()
        status = lines[0].split() if lines else []
        directives = {
            item.strip().lower()
            for line in lines[1:]
            if line.partition(":")[0].lower() == "cache-control"
            for item in line.partition(":")[2].split(",")
        }
        expected_cache = {"public", "max-age=3600"} if path.startswith("/static/") else NO_STORE
        if len(status) < 2 or status[1] != "200" or directives != expected_cache:
            raise CandidateError("candidate HTTP " + path + " rejected status or cache policy")
