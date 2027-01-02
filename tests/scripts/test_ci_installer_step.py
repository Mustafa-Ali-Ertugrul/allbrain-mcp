"""The installer smoke job runs ``allbrain install --all --verify`` in a temporary home."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
INSTALL_COMMAND = "uv run allbrain install --all"
TEMP_HOME_VARS = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME")


def _installer_step_run() -> str:
    document: dict[str, Any] = yaml.safe_load(CI.read_text(encoding="utf-8"))
    steps = document["jobs"]["installer-smoke"]["steps"]
    runs = [
        step["run"]
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("run"), str) and INSTALL_COMMAND in step["run"]
    ]
    assert len(runs) == 1, f"expected one installer step, found {len(runs)}"
    return runs[0]


def test_ci_installer_step_uses_temporary_home_and_verifies() -> None:
    run = _installer_step_run()
    lines = [line.strip() for line in run.splitlines() if line.strip() and not line.strip().startswith("#")]
    install_index = next(index for index, line in enumerate(lines) if INSTALL_COMMAND in line)
    setup = "\n".join(lines[:install_index])
    command = "\n".join(lines[install_index:])

    # Temp root is created under the original HOME, then every home variable points inside it.
    assert re.search(r'mktemp -d "\$HOME/', setup)
    for variable in TEMP_HOME_VARS:
        match = re.search(rf'(?:^|\s){variable}="([^"]+)"', setup)
        assert match, f"{variable} is not exported to a temporary folder"
        assert match.group(1).startswith("$tmp/"), f"{variable} must stay inside $tmp"
    assert '"$HOME/project"' in setup

    assert "--verify" in command
    assert re.search(r'--project "\$HOME/project"', command)
    assert re.search(r'--db-path "\$tmp/[^"]+\.db"', command)
