import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import candidate_process as candidate
import pytest


def test_command_diagnostics_are_private_exclusive_and_survive_timeout(tmp_path, capfd):
    log = tmp_path / "phase.stderr"
    with pytest.raises(candidate.CandidateError, match="failed or timed out"):
        candidate.execute(
            [
                sys.executable,
                "-c",
                "import sys,time; print('synthetic secret', file=sys.stderr, flush=True); time.sleep(30)",
            ],
            phase="timeout fixture",
            timeout=2,
            stderr_log=log,
        )
    assert log.stat().st_mode & 0o777 == 0o600
    assert log.read_text() == "synthetic secret\n"
    assert "synthetic secret" not in str(capfd.readouterr())
    marker = tmp_path / "must-not-run"
    with pytest.raises(candidate.CandidateError):
        candidate.execute(
            [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            phase="existing log fixture",
            stderr_log=log,
        )
    assert not marker.exists()
    assert log.read_text() == "synthetic secret\n"


def test_private_receipt_removes_partial_file_after_fsync_failure(tmp_path, monkeypatch):
    path = tmp_path / "prepared.json"

    def fail_sync(fd):
        raise OSError("synthetic disk failure")

    monkeypatch.setattr(candidate.os, "fsync", fail_sync)
    with pytest.raises(OSError):
        candidate.write_private(path, {"status": "prepared"})
    assert not path.exists()


@pytest.mark.parametrize(
    "status,cache",
    [
        (302, "private, no-store, max-age=0"),
        (503, "private, no-store, max-age=0"),
        (200, "public, max-age=3600"),
        (200, "private, no-store, max-age=0, public"),
    ],
)
def test_native_http_refuses_redirects_errors_and_cache_leaks(status, cache):
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(status)
            self.send_header("Cache-Control", cache)
            self.send_header("Location", "/must-not-follow")
            self.end_headers()
            self.wfile.write(b"synthetic private body")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        with pytest.raises(candidate.CandidateError) as error:
            candidate.probe(server.server_port)
        assert "synthetic private body" not in str(error.value)
        assert paths == ["/"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_worker_cannot_start_candidate(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    marker = tmp_path / "must-not-run"
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(candidate.execute, ["touch", str(marker)], phase="worker")
        with pytest.raises(candidate.CandidateError, match="main thread"):
            result.result(timeout=5)
    assert not marker.exists()


def test_candidate_probe_checks_all_routes_on_success():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers["Host"]))
            self.send_response(200)
            cache = (
                "public, max-age=3600"
                if self.path == "/static/site.css"
                else "private, no-store, max-age=0"
            )
            self.send_header("Cache-Control", cache)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            candidate.probe(server.server_port)
        finally:
            server.shutdown()
            thread.join()
    assert requests == [
        (path, "candidate.invalid")
        for path in ("/", "/api/people", "/robots.txt", "/static/site.css")
    ]


def test_command_drops_inherited_configuration(monkeypatch):
    import json
    import os

    for key in ("PGHOST", "PGPASSWORD", "PYTHONPATH", "HTTPS_PROXY", "GENEALOGY_TEST"):
        monkeypatch.setenv(key, "synthetic")
    result = candidate.execute(
        [
            sys.executable,
            "-I",
            "-c",
            "import json,os,sys; assert not sys.stdin.read(); print(json.dumps(dict(os.environ)))",
        ],
        phase="environment",
    )
    assert json.loads(result) == {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Linux parent-death signal")
def test_owner_death_closes_live_child_pipe():
    import contextlib
    import os
    import select
    import signal
    import subprocess
    from pathlib import Path

    # Only the exec'd child holds the pipe open after its owner dies. It must
    # exit promptly even if the owner has no opportunity to run cleanup.
    owner = """
import subprocess, sys
from candidate_process import owned_command
child = "import time; print('ready', flush=True); time.sleep(20)"
subprocess.Popen(owned_command([sys.executable, '-I', '-c', child]))
sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-c", owner],
        cwd=Path(candidate.__file__).parent,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.readline() == b"ready\n"
            assert process.poll() is None
            process.kill()
            assert select.select([process.stdout], [], [], 5)[0]
            assert process.stdout.read(1) == b""
        finally:
            # Keep the group leader unreaped until cleanup so its PID cannot
            # be reused. A broken parent-death signal must leave no sleeper.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
