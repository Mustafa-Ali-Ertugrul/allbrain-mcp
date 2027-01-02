"""Pre-edit hook: the path-lock decision comes from reads and never waits on a heartbeat write."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import allbrain
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "AppData" / "Roaming").mkdir(parents=True)
    (home / "AppData" / "Local").mkdir(parents=True)
    for key, value in {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    return home


def _env(tmp_path: Path) -> dict[str, str]:
    home = tmp_path / "home"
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
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "ALLBRAIN_ALLOWED_PROJECT_ROOTS": str(tmp_path),
            "PYTHONPATH": str(Path(allbrain.__file__).resolve().parents[1]),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONNOUSERSITE": "1",
        }
    )
    return env


def _seed_claimed_path(db_path: Path, project: Path) -> None:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        repo.create_session(project, "claude-code", client_name="claude-code-hook", client_version="s1")
        repo.collab.claim_paths(project_path=project, owner_agent="other-agent", paths=["src/app.py"], ttl_seconds=600)
    finally:
        repo.close()


@contextlib.contextmanager
def _write_lock(db_path: Path):
    code = (
        "import sqlite3,sys,time\n"
        "conn=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "print('LOCKED',flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code, str(db_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"
        yield
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_pre_edit_denies_locked_path_while_database_write_is_locked(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    db_path = tmp_path / "pre-edit.db"
    _seed_claimed_path(db_path, project)
    payload: dict[str, Any] = {
        "session_id": "s1",
        "cwd": str(project),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(project / "src" / "app.py")},
    }
    with _write_lock(db_path):
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-m", "allbrain.cli.main", "hook", "pre-edit", "--claude", "--db-path", str(db_path)],
            cwd=str(project),
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        elapsed = time.monotonic() - started
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    hso = data["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "locked by" in hso["permissionDecisionReason"]
    assert elapsed < 15.0
    if proc.stderr.strip():
        lines = [line for line in proc.stderr.splitlines() if line.strip()]
        assert len(lines) == 1, proc.stderr
        assert len(lines[0]) < 200
