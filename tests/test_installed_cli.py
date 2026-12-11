"""Exercise the installed console script outside the source checkout."""

import json
import os
import subprocess
import sysconfig
from pathlib import Path

from browser_scenarios.records import identifier
from check_synthetic_browser import materialize


def test_installed_console_validates_and_compiles_both_audiences(tmp_path):
    inputs = materialize(tmp_path, historical=False)
    executable = Path(sysconfig.get_path("scripts")) / "genealogy"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)

    def run(*args):
        subprocess.run([executable, *args], cwd=tmp_path, env=env, check=True)

    run("validate", "corpus", "--asset-root", "assets")
    for audience in ("public", "family"):
        output = tmp_path / f"{audience}.json"
        run("compile", "corpus", output, "--inputs", inputs, "--audience", audience)
        document = json.loads(output.read_bytes())
        assert document["audience"] == audience
        people = {person["id"] for person in document["people"]}
        assert identifier("person", 1) in people
        assert (identifier("person", 95) in people) == (audience == "family")
