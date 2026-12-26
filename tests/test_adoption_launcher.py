"""Run the unmodified site launcher and dispatcher with the system interpreter."""

import grp
import hashlib
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import combined_adoption as adoption
import pytest
import site_update as updater
from combined_preflight import legacy_state
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from operation_files import Stop, atomic, read_json, write_json
from test_adoption_recovery import Interrupted, interrupt
from test_combined_adoption import (
    PRIMARY_COMMIT,
    Harness,
    _package_backup,
    commit,
    git,
)
from test_combined_adoption import gateway_servers as gateway_servers

from genealogy.model import canonical_bytes


@pytest.fixture
def host(tmp_path):
    h = Harness(tmp_path)
    web = tmp_path / "web"
    scripts = web / "scripts"
    shutil.copytree(updater.WEB / "scripts", scripts, ignore=shutil.ignore_patterns("__pycache__"))
    git(web, "init", "-qb", "main")
    commit(web)
    shutil.copy(h.settings, tmp_path / "genealogy-site.json")
    tools = tmp_path / "tools"
    tools.mkdir()
    state = tmp_path / "serving"
    active = h.serving
    h.serving = lambda: state.read_text().strip() or None if state.exists() else active()
    for name, body in {
        "psql": "echo wrong-role",
        # The listener serves whatever this inert service manager last started.
        "systemctl": """echo "$1" >> "$HOME/actions"
case "$1" in
  stop) : > "$HOME/serving" ;;
  start)
    target=$(basename "$(readlink -f "$HOME/site/current")")
    test ! -e "$HOME/on-start" || sh "$HOME/on-start"
    test ! -e "$HOME/broken-$target" || exit 1
    echo "$target" > "$HOME/serving" ;;
  is-active) test ! -e "$HOME/serving" || test -s "$HOME/serving" ;;
esac""",
        "runuser": "exit 80",
        "uv": "exit 81",
        "pg_dump": "exit 82",
        # Real curl and real gateway. Never contact the fixed production port.
        "curl": f"""exec /usr/bin/python3 -ISB - "$@" <<'PY'
import os, sys
args = [a.replace("http://127.0.0.1:8000", "{h.listen()}") for a in sys.argv[1:]]
os.execv("/usr/bin/curl", ["curl", *args])
PY""",
    }.items():
        atomic(tools / name, f"#!/bin/sh\n{body}\n".encode(), 0o700)

    def launch(action, *, plan=None, direct=False, background=False):
        args = (
            ["/usr/bin/python3", "-B", scripts / "site_update.py"]
            if direct
            else ["sh", scripts / "site.sh"]
        )
        args.append(action)
        if action == "adopt":
            args.extend(
                ["--plan", plan or h.plan_path, "--trust", h.trust_path, "--backup", h.backup_path]
            )
        env = {"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
        if background:
            return subprocess.Popen(
                args,
                cwd=web,
                env=env,
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        return subprocess.run(args, cwd=web, timeout=30, capture_output=True, env=env)

    return h, launch


def test_real_adopt_and_split_rollback(host, monkeypatch):
    h, launch = host
    with monkeypatch.context() as m:
        interrupt(m, "split-receipt.json")
        with pytest.raises(Interrupted):
            h.adopt()
    # No application modules or release Python are available to the launcher.
    result = launch("adopt")
    assert result.returncode == 0 and b"Split adoption ready" in result.stdout, result.stderr
    result = launch("rollback", direct=True)
    assert result.returncode == 0 and b"Split recovery baseline ready" in result.stdout
    assert (h.root / "current").resolve() == h.recovery_rel
    assert read_json(h.updates / "split-receipt.json")["active_role"] == "recovery"
    assert launch("rollback").stderr.strip() == b"No previous release"


@pytest.mark.parametrize(
    "before", ["installation.json", "verification-key.json", "policy.json", "policy-ack"]
)
def test_cancel_partial_setup_after_plan_expiry(host, monkeypatch, before):
    h, launch = host
    original = adoption.atomic

    def stop(path, *args, **kwargs):
        if path.name == before:
            raise Interrupted
        original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        interrupt(m, before, adoption)
        m.setattr(adoption, "atomic", stop)
        with pytest.raises(Interrupted):
            h.adopt()
    with monkeypatch.context() as m:
        m.setattr(time, "time", lambda: h.statement["policy_deadline"] + 10)
        with pytest.raises(Stop, match="expired"):
            h.adopt()
    # Rollback has no access to the supplied plan or signing material.
    h.plan_path.unlink()
    result = launch("rollback")
    assert result.returncode == 0, result.stderr
    assert not (h.tmp_path / "actions").exists()
    legacy_state(h.updates, host=True)
    assert not (h.updates / "split-pending.json").exists()
    fresh = dict(h.policy_state, proof="4" * 64, deadline=h.statement["policy_deadline"] + 3600)
    if before == "policy-ack":
        # A recorded policy accepts only its direct signed successor.
        fresh.update(sequence=2, previous=hashlib.sha256(h.initial_policy_raw).hexdigest())
    raw = signed_policy(h, fresh)
    h.write_plan(dict(h.statement, proof=fresh["proof"], policy_deadline=fresh["deadline"]), raw)
    h.adopt()
    assert (h.root / "current").resolve() == h.primary_rel


def signed_policy(h, state):
    signature = h.policy_key.sign(adoption.POLICY_DOMAIN + canonical_bytes(state)).hex()
    return canonical_bytes(dict(state=state, signature=signature))


def release_python(h):
    repo = h.old_rel / "checkout"
    git(repo, "init", "-qb", "main")
    active = commit(repo)
    h.old_rel = h.old_rel.rename(h.old_rel.with_name(active))
    h.site.switch_link("current", h.old_rel)
    write_json(h.root / "operation.json", dict(runtime_commit=active, phase=updater.READY))
    h.statement["predecessor"]["previous"]["commit"] = active
    h.write_plan(h.statement, h.initial_policy_raw)
    env = h.old_rel / "checkout/.venv"
    atomic(env / "pyvenv.cfg", b"home = /usr/bin\ninclude-system-site-packages = false\n")
    (env / "bin/python").symlink_to("/usr/bin/python3")
    version = subprocess.check_output(
        ["/usr/bin/python3", "-IB", "-c", "import sys;print('python%d.%d'%sys.version_info[:2])"],
        text=True,
    ).strip()
    packages = env / "lib" / version / "site-packages"
    packages.mkdir(parents=True)
    for folder in (packages, packages.parent, packages.parent.parent):
        folder.chmod(0o750)
    return packages


def use_test_group(h):
    web = h.tmp_path / "web"
    dispatcher = web / "scripts/site_update.py"
    group = grp.getgrgid(os.getgid()).gr_name
    dispatcher.write_text(
        dispatcher.read_text().replace('group = "genealogy"', f"group = {group!r}")
    )
    commit(web)


def release_dependencies(h):
    packages = release_python(h)
    # Copy the distribution's ABI-compatible Ed25519 library. System Python
    # itself has no genealogy installation; -S ignores distro and user sites.
    sources = subprocess.check_output(
        [
            "/usr/bin/python3",
            "-IB",
            "-c",
            "import cryptography, _cffi_backend; print(cryptography.__file__); print(_cffi_backend.__file__)",
        ],
        text=True,
    ).splitlines()
    shutil.copytree(
        Path(sources[0]).parent,
        packages / "cryptography",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copy(sources[1], packages)
    (packages / "genealogy").mkdir(mode=0o750)
    for name in ("__init__.py", "model.py"):
        shutil.copyfile(updater.WEB / "src/genealogy" / name, packages / "genealogy" / name)
    for item in packages.rglob("*"):
        item.chmod(0o750 if item.is_dir() else 0o640)
    return packages


def test_real_adopt_checks_signature_then_reaches_database(host):
    h, launch = host
    release_dependencies(h)
    atomic(
        h.operator / "pg_service.conf",
        f"[genealogy_import]\nhost={h.site.pg_host}\ndbname=genealogy\n".encode(),
    )
    forged = h.write_plan(
        h.statement, h.initial_policy_raw, signer=Ed25519PrivateKey.generate(), name="forged.json"
    )
    result = launch("adopt", plan=forged, direct=True)
    assert result.returncode and b"Invalid adoption signature" in result.stderr, result.stderr
    result = launch("adopt")
    assert result.returncode and b"Unexpected importer role" in result.stderr, result.stderr
    assert not (h.tmp_path / "actions").exists()
    assert not (h.updates / "split-pending.json").exists()


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_group_signal_waits_for_real_adoption_fallback(host, sig):
    h, launch = host
    packages = release_dependencies(h)
    # Resume after a hard stop at the primary pointer. The only application
    # dependency used by archive inspection is the reviewed table inventory.
    auth = packages / "genealogy/auth"
    auth.mkdir(mode=0o750)
    atomic(
        auth / "operator.py", f"REVIEWED_INVENTORIES = [{set(h.live_authz['tables'])!r}]\n".encode()
    )
    use_test_group(h)
    digest = _package_backup(
        h.tmp_path / "resume-backup", h.backup_path, h.predecessor, h.live_authz
    )
    h.statement["backup_sha256"] = digest
    h.write_plan(h.statement, h.initial_policy_raw)
    write_json(
        h.updates / "split-pending.json",
        dict(
            operation="adopt",
            phase="starting",
            predecessor_commit=h.old_rel.name,
            primary=h.statement["primary"],
            recovery=h.statement["recovery"],
            policy_epoch=5,
            backup_sha256=digest,
            adoption_sha256=hashlib.sha256(canonical_bytes(h.statement)).hexdigest(),
        ),
    )
    for name in ("current", "split-current"):
        h.site.switch_link(name, h.primary_rel)
    atomic(
        h.tmp_path / "tools/systemctl",
        f"""#!/usr/bin/python3 -ISB
import os, sys, time
from pathlib import Path
home = Path(os.environ["HOME"])
if sys.argv[1] == "start":
    if (home / "site/current").resolve().name == "{PRIMARY_COMMIT}":
        (home / "switching").touch()
        time.sleep(20)
    else:
        time.sleep(0.7)
        (home / "serving").write_text("combined")
        (home / "restored").touch()
""".encode(),
        0o700,
    )
    proc = launch("adopt", background=True)
    try:
        deadline = time.monotonic() + 10
        while not (h.tmp_path / "switching").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        os.killpg(proc.pid, sig)
        output, _ = proc.communicate(timeout=10)
        assert proc.returncode != 0 and b"Combined predecessor ready" in output
        assert (h.tmp_path / "restored").is_file()
        assert (h.root / "current").resolve() == h.old_rel
        assert not (h.updates / "split-pending.json").exists()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


@pytest.mark.parametrize("unsafe", ["interpreter", "package", "checkout", "marker", "head"])
def test_unsafe_runtime_refused_before_execution(host, unsafe):
    h, launch = host
    packages = release_python(h)
    checkout = h.old_rel / "checkout"
    if unsafe == "interpreter":
        python = checkout / ".venv/bin/python"
        python.unlink()
        atomic(python, b'#!/bin/sh\ntouch "$HOME/executed"\n', 0o700)
    elif unsafe == "package":
        (packages / "genealogy").symlink_to(updater.WEB / "src/genealogy")
    elif unsafe == "checkout":
        checkout.chmod(0o770)
    elif unsafe == "marker":
        (h.old_rel / "installed").unlink()
    else:
        (checkout / "new").touch()
        commit(checkout)
    result = launch("adopt")
    assert result.returncode != 0 and b"Adoption failed" not in result.stderr
    assert not (h.tmp_path / "executed").exists()
    assert not (h.tmp_path / "actions").exists()
