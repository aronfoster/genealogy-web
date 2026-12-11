"""Exercise the installed console script outside the source checkout."""

import json
import os
import subprocess
import sysconfig
from pathlib import Path

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize


def test_installed_console_validates_and_compiles_both_audiences(tmp_path):
    executable = Path(sysconfig.get_path("scripts")) / "genealogy"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    module = subprocess.check_output(
        [executable.with_name("python"), "-I", "-c", "import genealogy; print(genealogy.__file__)"],
        cwd=tmp_path,
        env=env,
        text=True,
    ).strip()
    if not Path(module).resolve().is_relative_to(Path(sysconfig.get_path("purelib")).resolve()):
        message = f"The installed console test requires the wheel, imported {module}"
        if os.environ.get("REQUIRE_INSTALLED_WHEEL") == "1":
            pytest.fail(message)
        pytest.skip(message)

    def run(*args):
        subprocess.run([executable, *args], cwd=tmp_path, env=env, check=True)

    inputs = materialize(tmp_path, historical=False)
    run("validate", "corpus", "--asset-root", "assets")
    for audience in ("public", "family"):
        output = tmp_path / f"{audience}.json"
        run("compile", "corpus", output, "--inputs", inputs, "--audience", audience)
        document = json.loads(output.read_bytes())
        assert document["audience"] == audience
        people = {person["id"] for person in document["people"]}
        assert identifier("person", 1) in people
        assert (identifier("person", 95) in people) == (audience == "family")
