"""Resource evidence must account for unlinked files without reading their bytes."""

import errno
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import check_browser_suite
import ci_resources as resources
import pytest


def test_snapshot_marks_timed_out_scan_and_continues_with_other_roots(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def scan(command, **kwargs):
        assert command[:5] == ["du", "-x", "-a", "-B1", "--max-depth=1"]
        assert kwargs["timeout"] == 30
        root = command[-1]
        if root == str(tmp_path):
            raise subprocess.TimeoutExpired(command, 30, output=b"incomplete scan")
        return subprocess.CompletedProcess(command, 0, stdout=f"4096\t{root}\n")

    monkeypatch.setattr(resources.subprocess, "run", scan)
    usage = resources.snapshot("timeout")["usage"]
    current = usage[str(tmp_path)]
    assert current["du_status"] == "timeout"
    assert current["largest_entries"] == []
    assert isinstance(current["free_bytes"], int)
    assert isinstance(current["free_inodes"], int)
    assert usage["/tmp"]["du_status"] == 0
    assert usage["/tmp"]["largest_entries"] == [(4096, "/tmp")]


def test_snapshot_retains_nonzero_scan_status_and_partial_entries(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        resources.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, stdout=f"4096\t{command[-1]}\n"
        ),
    )
    current = resources.snapshot("partial")["usage"][str(tmp_path)]
    assert current["du_status"] == 1
    assert current["largest_entries"] == [(4096, str(tmp_path))]


def test_sample_counts_real_unlinked_allocation_once_across_duplicate_fds(tmp_path):
    proc = tmp_path / "proc"
    browser = proc / "100"
    fds = browser / "fd"
    fds.mkdir(parents=True)
    (browser / "comm").write_text("chromium\n")
    (browser / "status").write_text("VmRSS:\t16 kB\n")
    scratch = tmp_path / "synthetic-scratch"
    with scratch.open("w+b") as original:
        original.write(b"x" * 8192)
        original.flush()
        duplicate = os.dup(original.fileno())
        try:
            for index, fd in enumerate([original.fileno(), duplicate]):
                (fds / str(index)).symlink_to(f"/proc/self/fd/{fd}")
            (fds / "gone").symlink_to("/nonexistent-fd")
            # Linked files are ordinary directory allocations, not hidden scratch.
            assert resources.browser_sample(proc, tmp_path)["unlinked_bytes"] == 0
            scratch.unlink()
            result = resources.browser_sample(proc, tmp_path)
            assert result["unlinked_bytes"] == os.fstat(original.fileno()).st_blocks * 512
            assert result["unlinked_files"] == 1
            assert result["browser_rss_bytes"] == 16384
            assert result["browser_processes"] == 1
        finally:
            os.close(duplicate)
    assert resources.browser_sample(proc, tmp_path)["unlinked_files"] == 0


def test_sample_ignores_nonbrowser_and_disappearing_processes(tmp_path):
    (tmp_path / "10").mkdir()
    other = tmp_path / "20"
    other.mkdir()
    (other / "comm").write_text("unrelated-process\n")
    assert resources.browser_sample(tmp_path, tmp_path)["browser_processes"] == 0


@pytest.mark.parametrize("fails", [False, True])
def test_monitor_finishes_and_retains_numeric_evidence_on_success_or_failure(tmp_path, fails):
    path = tmp_path / "resources" / "samples.jsonl"
    if fails:
        with pytest.raises(RuntimeError, match="synthetic acceptance failure"):
            with resources.monitor_browser(path, interval=60):
                raise RuntimeError("synthetic acceptance failure")
    else:
        with resources.monitor_browser(path, interval=60):
            pass
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 2
    assert all(isinstance(value, (int, float)) for row in rows for value in row.values())
    assert rows[-1]["elapsed_seconds"] < 5  # stopping never waits for the sample interval


@pytest.mark.parametrize("suite_status", [0, 1])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_browser_cli_monitors_suite_and_preserves_failure(
    tmp_path, monkeypatch, suite_status, cleanup_fails
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["check_browser_suite.py", "--workers", "2", "--variant", "public"]
    )
    log = Path("test-results/resources/browser.jsonl")
    sample = resources.browser_sample(tmp_path, tmp_path)
    extracted = finished = False

    def observe():
        if finished and cleanup_fails:
            raise OSError(errno.ENOSPC, "synthetic cleanup failure")
        return {**sample, "browser_processes": int(finished)}

    def run(command, **kwargs):
        nonlocal extracted, finished
        if command[0] == "node":  # Chromium extraction, before any sampling
            assert kwargs.get("check") is True
            assert not log.exists()
            extracted = True
            return subprocess.CompletedProcess(command, 0)
        assert extracted
        assert command == check_browser_suite.VARIANTS["public"]
        assert json.loads(log.read_text().splitlines()[0])["browser_processes"] == 0
        finished = True
        return subprocess.CompletedProcess(command, suite_status)

    monkeypatch.setattr(resources, "browser_sample", observe)
    monkeypatch.setattr(subprocess, "run", run)
    if cleanup_fails and not suite_status:
        with pytest.raises(RuntimeError, match="Browser resource sampling failed") as caught:
            check_browser_suite.main()
        assert isinstance(caught.value.__cause__, OSError)
    else:
        with pytest.raises(SystemExit) as exit_info:
            check_browser_suite.main()
        assert exit_info.value.code == suite_status
        if cleanup_fails:
            assert any("sampling also failed" in note for note in exit_info.value.__notes__)
        else:
            assert json.loads(log.read_text().splitlines()[-1])["browser_processes"] == 1
    assert not any(thread.name == "browser-resource-samples" for thread in threading.enumerate())


def test_core_inventory_counts_allocated_files_without_following_links(tmp_path):
    core = tmp_path / "core.123.chromium"
    core.write_bytes(b"synthetic crash memory" * 1024)
    (tmp_path / "core.symlink").symlink_to(core)
    (tmp_path / "core.directory").mkdir()
    result = resources.browser_sample(tmp_path, tmp_path)
    assert result["core_files"] == 1
    assert result["core_bytes"] == core.stat().st_blocks * 512


def test_background_sampling_failure_cannot_report_success(tmp_path, monkeypatch):
    called = threading.Event()
    count = 0
    sample = resources.browser_sample

    def failing_sample():
        nonlocal count
        count += 1
        if count == 2:
            called.set()
            raise OSError("synthetic sampler failure")
        return sample()

    monkeypatch.setattr(resources, "browser_sample", failing_sample)
    with pytest.raises(RuntimeError, match="resource sampling failed"):
        with resources.monitor_browser(tmp_path / "sample.jsonl", interval=0.01):
            assert called.wait(timeout=5)


@pytest.mark.parametrize("stage", ["background", "final", "close"])
@pytest.mark.parametrize("exception_type", [ValueError, SystemExit])
def test_telemetry_cleanup_preserves_original_failure(tmp_path, monkeypatch, stage, exception_type):
    primary = exception_type(9)
    path = tmp_path / "sample.jsonl"
    real_sample = resources.browser_sample
    called = threading.Event()
    count = 0

    def sample():
        nonlocal count
        count += 1
        if count == 2 and stage != "close":
            called.set()
            raise OSError(errno.ENOSPC, "synthetic sampler failure")
        return real_sample()

    monkeypatch.setattr(resources, "browser_sample", sample)
    if stage == "close":
        log = path.open("w")

        class CloseFailure:
            write = log.write
            flush = log.flush

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

            def close(self):
                log.close()
                raise OSError(errno.ENOSPC, "synthetic close failure")

        original_open = Path.open
        monkeypatch.setattr(
            Path,
            "open",
            lambda self, *args, **kwargs: (
                CloseFailure() if self == path else original_open(self, *args, **kwargs)
            ),
        )
    with pytest.raises(type(primary)) as caught:
        with resources.monitor_browser(path, interval=0.01 if stage == "background" else 60):
            if stage == "background":
                assert called.wait(timeout=5)
            raise primary
    assert caught.value is primary
    assert primary.__notes__ == ["Browser resource sampling also failed (OSError)"]
    assert not any(thread.name == "browser-resource-samples" for thread in threading.enumerate())


@pytest.mark.parametrize("stage", ["final", "close"])
def test_cleanup_failure_after_success_still_fails_closed(tmp_path, monkeypatch, stage):
    path = tmp_path / "sample.jsonl"
    sample = resources.browser_sample()
    count = 0

    def final_failure():
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("synthetic final sample failure")
        return sample

    if stage == "final":
        monkeypatch.setattr(resources, "browser_sample", final_failure)
    else:
        log = path.open("w")

        class CloseFailure:
            write = log.write
            flush = log.flush

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

            def close(self):
                log.close()
                raise OSError("synthetic close failure")

        original_open = Path.open
        monkeypatch.setattr(
            Path,
            "open",
            lambda self, *args, **kwargs: (
                CloseFailure() if self == path else original_open(self, *args, **kwargs)
            ),
        )
        monkeypatch.setattr(resources, "browser_sample", lambda: sample)
    with pytest.raises(RuntimeError, match="Browser resource sampling failed") as caught:
        with resources.monitor_browser(path, interval=60):
            pass
    assert isinstance(caught.value.__cause__, OSError)


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="requires Linux ENOSPC device")
def test_full_disk_keeps_numeric_observation_in_stdout(tmp_path, capsys):
    path = tmp_path / "full.jsonl"
    path.symlink_to("/dev/full")
    with pytest.raises(OSError) as caught:
        with resources.monitor_browser(path):
            pytest.fail("cannot start a monitored run without initial evidence")
    assert caught.value.errno == errno.ENOSPC
    lines = capsys.readouterr().out.splitlines()
    record = json.loads(lines[0].split(": ", 1)[1])
    assert "free_bytes" in record and "unlinked_bytes" in record
    assert lines[1].startswith("Browser resources: ")


def test_snapshot_is_printed_even_if_disk_cannot_save_artifact(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ci_resources.py", "disk-full"])
    monkeypatch.setattr(resources, "snapshot", lambda label: {"label": label, "free_bytes": 0})

    def fail_write(self, *args, **kwargs):
        raise OSError(errno.ENOSPC, "synthetic full disk")

    monkeypatch.setattr(Path, "write_text", fail_write)
    with pytest.raises(OSError):
        resources.main()
    assert json.loads(capsys.readouterr().out) == {"label": "disk-full", "free_bytes": 0}
