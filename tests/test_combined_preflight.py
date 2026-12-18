"""First adoption must not initialize or overwrite an existing operation."""

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest
from combined_preflight import held_lock, legacy_state
from operation_files import Stop, locked, write_json


def test_lock_description(tmp_path):
    path = tmp_path / "deploy.lock"
    with locked(path) as fd, path.open("rb") as other:
        held_lock(path, fd)
        with pytest.raises(Stop):
            held_lock(path, other.fileno())
        with pytest.raises(Stop):
            with locked(path):
                pytest.fail("competing deployment")
        with locked(tmp_path / "different") as wrong, pytest.raises(Stop):
            held_lock(path, wrong)
        path.rename(tmp_path / "old")
        path.touch(mode=0o600)
        with pytest.raises(Stop):
            held_lock(path, fd)
    with path.open("rb") as unlocked:
        with pytest.raises(Stop):
            held_lock(path, unlocked.fileno())
        fcntl.flock(unlocked, fcntl.LOCK_SH)
        with pytest.raises(Stop):
            held_lock(path, unlocked.fileno())


def inherited_check(path, fd, *, interrupt=False):
    child = """
import os, sys
from pathlib import Path
from combined_preflight import held_lock
held_lock(Path(sys.argv[1]), int(sys.argv[2]))
if sys.argv[3] == "True":
    os._exit(73)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, path, str(fd), str(interrupt)],
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "scripts")
            + os.pathsep
            + os.environ.get("PYTHONPATH", ""),
        },
        pass_fds=(fd,),
        timeout=15,
    )
    assert result.returncode == (73 if interrupt else 0)


def test_unfinished_or_enrolled(tmp_path):
    tmp_path.chmod(0o700)
    pending = tmp_path / "pending.json"
    write_json(pending, dict(phase="import"))
    for host in (True, False):
        with pytest.raises(Stop):
            legacy_state(tmp_path, host=host)
    write_json(pending, dict(phase="completed"))
    legacy_state(tmp_path, host=True)
    with pytest.raises(Stop):
        legacy_state(tmp_path, host=False)
    (tmp_path / "split-installation.json").symlink_to("missing")
    with pytest.raises(Stop):
        legacy_state(tmp_path, host=True)


@pytest.mark.parametrize("payload", [b"[]", b"null"])
def test_host_rejects_non_object_journal(tmp_path, payload):
    pending = tmp_path / "pending.json"
    pending.write_bytes(payload)
    pending.chmod(0o600)
    with pytest.raises(Stop, match="Invalid updater state"):
        legacy_state(tmp_path, host=True)


def test_state_replaced_after_link_check(tmp_path, monkeypatch):
    import combined_preflight

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    original = tmp_path / "original"
    check = combined_preflight.no_links

    def replace(path):
        check(path)
        state.rename(original)
        state.symlink_to(original)

    monkeypatch.setattr(combined_preflight, "no_links", replace)
    with pytest.raises(Stop, match="Unsafe updater state"):
        legacy_state(state, host=True)
