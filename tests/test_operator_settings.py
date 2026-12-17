import ast
import json
import re
from pathlib import Path

import pytest
from operation_files import Stop, locked, private_dir, sha, write_json
from operator_settings import OperatorSettings

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def example():
    return json.loads((SCRIPTS / "operator-settings.example.json").read_bytes())


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", True),
        ("version", 2),
        ("project", 42),
        ("zone", "us-east1-c"),
        ("instance", "--remote"),
        ("reader_account", "../account"),
        ("reader_role", "roles/owner"),
        ("domain", "a..example"),
        ("runtime_sa", "workshop-reader@synthetic-project.iam.gserviceaccount.com"),
        ("extra", "unknown"),
        ("release_root", "relative"),
        ("asset_root", "/"),
        ("asset_root", "/opt/workshop/operator/sub"),
        ("operator_dir", "/opt/../local"),
        ("data_mount", "//root"),
        ("reader_key", "/opt/workshop/operator/pin.json"),
        ("reader_pin", "/outside/pin"),
        ("asset_source", "/opt/workshop/operator//source"),
    ],
)
def test_bad_settings(tmp_path, key, value):
    path = tmp_path / "settings"
    write_json(path, {**example(), key: value})
    with pytest.raises(Stop):
        OperatorSettings.load(path)


def test_explicit_protected_settings(tmp_path):
    path = tmp_path / "settings"
    write_json(path, example())
    site = OperatorSettings.load(path)
    assert site.reader == "workshop-reader@synthetic-project.iam.gserviceaccount.com"
    assert site.role == "projects/synthetic-project/roles/workshopReader"
    path.chmod(0o644)
    with pytest.raises(Stop):
        OperatorSettings.load(path)
    path.chmod(0o600)
    path.write_bytes(b'{"version":1,' + path.read_bytes()[1:])
    with pytest.raises(Stop):
        OperatorSettings.load(path)
    fields = example()
    del fields["reader_account"]
    write_json(path, fields)
    with pytest.raises(Stop):
        OperatorSettings.load(path)


def test_lock_rejects_unsafe_files(tmp_path):
    path = tmp_path / "lock"
    path.write_bytes(b"")
    assert sha(path) == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    path.chmod(0o644)
    with pytest.raises(Stop), locked(path):
        pytest.fail()
    path.chmod(0o600)
    (tmp_path / "alias").hardlink_to(path)
    with pytest.raises(Stop), locked(path):
        pytest.fail()
    link = tmp_path / "linked"
    link.symlink_to(tmp_path)
    with pytest.raises(Stop):
        private_dir(link / "test")


LITERAL = re.compile(
    r"/(?:etc|srv)(?:/|$)|[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com|projects/[a-z0-9-]+/roles/|/roles/[A-Za-z0-9_.]+|^[a-z0-9-]+@$"
)


@pytest.mark.parametrize(
    "fragment", ["/srv/workshop", "/etc/example", "workshop-reader@", "/roles/exampleReader"]
)
def test_guard_detects_installation_fragments(fragment):
    assert LITERAL.search(fragment)


def test_scripts_do_not_embed_installation_paths_or_accounts():
    # The isolated issuer has one fixed trust anchor. An installation or
    # candidate must never be able to redirect the approval register.
    issuer_anchor = (SCRIPTS / "release_admission.py", "/etc/genealogy/accepted-release.json")
    exceptions = []
    for path in SCRIPTS.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if LITERAL.search(node.value):
                    assert (path, node.value) == issuer_anchor, (path, node.lineno)
                    exceptions.append(node.value)
    assert len(exceptions) <= 1
