"""Broken UTF-8 on hook stdin must behave like other broken stdin, without a traceback or content leak."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import allbrain
from allbrain.cli._hooks import parse_hook_payload


class _InvalidUtf8Stdin:
    def isatty(self) -> bool:
        return False

    def read(self) -> str:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")


def test_parse_hook_payload_treats_invalid_utf8_stdin_as_empty(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", _InvalidUtf8Stdin())
    assert parse_hook_payload(None) == {}


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
    (home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
    (home / "AppData" / "Local").mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("ALLBRAIN_") or key in {"PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE"}:
            env.pop(key, None)
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(home / "AppData" / "Roaming"),
            "LOCALAPPDATA": str(home / "AppData" / "Local"),
            "ALLBRAIN_ALLOWED_PROJECT_ROOTS": str(tmp_path),
            "PYTHONPATH": str(Path(allbrain.__file__).resolve().parents[1]),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
        }
    )
    return env


def _run_hook(tmp_path: Path, db_path: Path, payload: bytes) -> subprocess.CompletedProcess[bytes]:
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "allbrain.cli.main",
            "hook",
            "session-start",
            "--claude",
            "--project",
            str(project),
            "--db-path",
            str(db_path),
        ],
        cwd=str(project),
        env=_env(tmp_path),
        input=payload,
        capture_output=True,
        timeout=30,
    )


def test_hook_cli_invalid_utf8_stdin_matches_empty_stdin_without_leaking_content(tmp_path: Path) -> None:
    canary = "stdin-canary-4f1c"
    invalid = _run_hook(tmp_path, tmp_path / "invalid.db", b'{"note":"' + canary.encode() + b'"}\xff')
    empty = _run_hook(tmp_path, tmp_path / "empty.db", b"")

    assert invalid.returncode == 0
    assert json.loads(invalid.stdout.decode("utf-8")) == json.loads(empty.stdout.decode("utf-8"))
    stderr = invalid.stderr.decode("utf-8", errors="replace")
    lines = [line for line in stderr.splitlines() if line.strip()]
    assert len(lines) <= 1
    assert "Traceback" not in stderr
    assert canary not in stderr
    assert canary not in invalid.stdout.decode("utf-8", errors="replace")
