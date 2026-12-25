"""Run the unmodified site launcher and dispatcher with the system interpreter."""

import shutil
import subprocess
from pathlib import Path

import pytest
import site_update as updater
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from operation_files import atomic, read_json, write_json
from test_adoption_recovery import Interrupted, interrupt
from test_combined_adoption import (
    PRIMARY_COMMIT,
    PRIMARY_GEN,
    RECOVERY_GEN,
    Harness,
    commit,
    git,
)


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
    for name, body in {
        "psql": "echo wrong-role",
        "systemctl": 'echo "$1" >> "$HOME/actions"',
        "runuser": "exit 80",
        "uv": "exit 81",
        "pg_dump": "exit 82",
        "curl": f"""exec /usr/bin/python3 -ISB - "$@" <<'PY'
import hashlib, os, sys
from pathlib import Path
args = [a for a in sys.argv if a.startswith("X-Genealogy-Probe: ")]
if args:
    active = (Path(os.environ['HOME']) / 'site/current').resolve().name
    slot = 'primary:{PRIMARY_GEN}' if active == '{PRIMARY_COMMIT}' else 'recovery:{RECOVERY_GEN}'
    print('200:' + hashlib.sha256((args[0].split()[-1] + ':' + slot).encode()).hexdigest(), end='')
else:
    print('200', end='')
PY""",
    }.items():
        atomic(tools / name, f"#!/bin/sh\n{body}\n".encode(), 0o700)

    def launch(action, *, plan=None, direct=False):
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
        return subprocess.run(
            args,
            cwd=web,
            timeout=30,
            capture_output=True,
            env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
        )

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


def test_real_adopt_checks_signature_then_reaches_database(host):
    h, launch = host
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
