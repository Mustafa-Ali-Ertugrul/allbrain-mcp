"""Hooks stay fast, valid and harmless when their database is locked or unusable."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import allbrain
from allbrain.cli._hooks import HOOK_DATABASE_WAIT_SECONDS
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from tests.test_init_lock_deadline import _lock_holder

CLAUDE_CASES = (
    ("session-start", {"session_id": "s1", "cwd": "", "hook_event_name": "SessionStart", "source": "startup"}),
    (
        "pre-edit",
        {
            "session_id": "s1",
            "cwd": "",
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/app.py"},
        },
    ),
    (
        "post-tool",
        {
            "session_id": "s1",
            "cwd": "",
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": "src/app.py"},
        },
    ),
    ("stop", {"session_id": "s1", "cwd": "", "hook_event_name": "Stop"}),
    ("session-end", {"session_id": "s1", "cwd": "", "hook_event_name": "SessionEnd", "reason": "exit"}),
)
GENERIC_CASES = (
    ("session-start", {"cwd": ""}),
    ("pre-edit", {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}),
    ("post-tool", {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}, "ok": True}),
    ("stop", {}),
)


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


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "projeler" / "Türkçe Proje Şğıİöü" / "repo"
    (project / ".git").mkdir(parents=True)
    return project


def _payload(case: str, payload: dict[str, Any], project: Path) -> dict[str, Any]:
    filled = dict(payload)
    if "cwd" in filled:
        filled["cwd"] = str(project)
    tool_input = filled.get("tool_input")
    if isinstance(tool_input, dict) and "file_path" in tool_input:
        filled["tool_input"] = {**tool_input, "file_path": str(project / tool_input["file_path"])}
    return filled


def _run_hook(
    args: list[str], payload: dict[str, Any], project: Path, env: dict[str, str], *, timeout: float = 7.5
) -> tuple[subprocess.CompletedProcess[str], float]:
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "allbrain.cli.main", *args],
        cwd=str(project),
        env=env,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc, time.monotonic() - started


def _hook_time_limit(project: Path, env: dict[str, str]) -> float:
    proc, startup = _run_hook(["hook", "not-an-event"], {}, project, env, timeout=30.0)
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    return max(7.5, 3.0 * startup + HOOK_DATABASE_WAIT_SECONDS + 1.0)


def _seed(db_path: Path, project: Path, canary: str) -> None:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        session = repo.create_session(project, "claude-code", client_name="claude-code-hook", client_version="s1")
        repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="task_updated",
            source="hook",
            payload={"note": canary},
            agent_id="claude-code",
        )
    finally:
        repo.close()


class _WriteLock:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> _WriteLock:
        code = (
            "import sqlite3,sys,time\n"
            "conn=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "print('LOCKED',flush=True)\n"
            "time.sleep(60)\n"
        )
        self.proc = subprocess.Popen(
            [sys.executable, "-c", code, str(self.db_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        assert self.proc.stdout.readline().strip() == "LOCKED"
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)


def _cases() -> list[tuple[str, list[str], dict[str, Any]]]:
    cases: list[tuple[str, list[str], dict[str, Any]]] = []
    for event, payload in CLAUDE_CASES:
        cases.append((f"claude:{event}", ["hook", event, "--claude"], payload))
    for event, payload in GENERIC_CASES:
        cases.append((f"generic:{event}", ["hook", event], payload))
    return cases


def _assert_one_short_error_line(proc: subprocess.CompletedProcess[str], canary: str) -> None:
    lines = [line for line in proc.stderr.splitlines() if line.strip()]
    assert len(lines) == 1, proc.stderr
    line = lines[0]
    assert len(line) < 200
    for forbidden in ("Traceback", "SELECT", "BEGIN IMMEDIATE", "sqlite3.OperationalError", canary):
        assert forbidden not in line


@pytest.mark.parametrize("family", ["claude", "generic"])
def test_locked_hooks_finish_briefly_with_valid_json(family: str, tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    db_path = tmp_path / "home" / ".allbrain" / "allbrain.db"
    canary = "stored-text-canary-4f1c"
    _seed(db_path, project, canary)
    cases = [case for case in _cases() if case[0].startswith(f"{family}:")]
    limit = _hook_time_limit(project, env)

    for label, args, payload in cases:
        with _WriteLock(db_path):
            proc, elapsed = _run_hook(
                [*args, "--db-path", str(db_path)],
                _payload(label.split(":", 1)[1], payload, project),
                project,
                env,
                timeout=limit + 10.0,
            )
        assert proc.returncode == 0, (label, proc.stdout, proc.stderr)
        data = json.loads(proc.stdout)
        assert isinstance(data, dict), (label, proc.stdout)
        assert elapsed < limit, (label, elapsed, limit)
        if proc.stderr.strip():
            _assert_one_short_error_line(proc, canary)
        if family == "generic" and ("skipped" in data):
            assert data["event"] == label.split(":", 1)[1]
            assert data["ok"] is True
            assert "error" not in data
        if label in {"claude:pre-edit", "claude:post-tool"} and data:
            assert "permissionDecision" not in json.dumps(data)
        assert canary not in proc.stdout


@pytest.mark.parametrize("family", ["claude", "generic"])
def test_hooks_are_neutral_on_a_broken_database_file(family: str, tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"this is not a sqlite database" * 200)
    cases = [case for case in _cases() if case[0].startswith(f"{family}:")]
    limit = _hook_time_limit(project, env)

    for label, args, payload in cases:
        proc, elapsed = _run_hook(
            [*args, "--db-path", str(broken)],
            _payload(label.split(":", 1)[1], payload, project),
            project,
            env,
            timeout=limit + 10.0,
        )
        assert proc.returncode == 0, (label, proc.stdout, proc.stderr)
        data = json.loads(proc.stdout)
        assert isinstance(data, dict), (label, proc.stdout)
        assert elapsed < limit, (label, elapsed, limit)
        _assert_one_short_error_line(proc, "unused-canary")
        if family == "claude":
            assert data == {}, (label, data)
        else:
            assert data["ok"] is True, (label, data)
            assert data["skipped"] is True, (label, data)
            assert data["event"] == label.split(":", 1)[1]
            assert "error" not in data
            if label == "generic:pre-edit":
                assert data["allowed"] is True
                assert data["conflict"] is False
            if label == "generic:post-tool":
                assert data["recorded"] is False
            if label == "generic:stop":
                assert data["closed_sessions"] == []


@pytest.mark.parametrize("family", ["claude", "generic"])
def test_hooks_finish_briefly_on_a_missing_database(family: str, tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    cases = [case for case in _cases() if case[0].startswith(f"{family}:")]
    limit = _hook_time_limit(project, env)

    for label, args, payload in cases:
        db_path = tmp_path / f"missing-{label.replace(':', '-')}.db"
        assert not db_path.exists()
        proc, elapsed = _run_hook(
            [*args, "--db-path", str(db_path)],
            _payload(label.split(":", 1)[1], payload, project),
            project,
            env,
            timeout=limit + 10.0,
        )
        assert proc.returncode == 0, (label, proc.stdout, proc.stderr)
        assert isinstance(json.loads(proc.stdout), dict), (label, proc.stdout)
        assert elapsed < limit, (label, elapsed, limit)


@pytest.mark.parametrize("family", ["claude", "generic"])
def test_hooks_finish_briefly_while_another_process_holds_the_init_lock(family: str, tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    db_path = tmp_path / "fresh.db"
    event = "post-tool" if family == "claude" else "session-start"
    args = ["hook", event, "--claude"] if family == "claude" else ["hook", event]
    payload = _payload(event, dict(CLAUDE_CASES if family == "claude" else GENERIC_CASES)[event], project)
    limit = _hook_time_limit(project, env)

    with _lock_holder(Path(f"{db_path}.init-lock")):
        proc, elapsed = _run_hook([*args, "--db-path", str(db_path)], payload, project, env, timeout=limit + 10.0)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert isinstance(json.loads(proc.stdout), dict), proc.stdout
    assert elapsed < limit, (elapsed, limit)
    assert "Traceback" not in proc.stderr


def test_unknown_hook_event_keeps_usage_exit_code(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    proc, _elapsed = _run_hook(["hook", "not-an-event", "--db-path", str(tmp_path / "hooks.db")], {}, project, env)
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["ok"] is False


def test_a_hook_waits_for_a_released_lock_within_its_budget(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    db_path = tmp_path / "hooks.db"
    _seed(db_path, project, "canary")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3,sys,time\n"
            "conn=sqlite3.connect(sys.argv[1],timeout=5,isolation_level=None)\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "print('LOCKED',flush=True)\n"
            "time.sleep(1.0)\n"
            "conn.rollback()\n",
            str(db_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        proc, elapsed = _run_hook(
            ["hook", "post-tool", "--db-path", str(db_path)],
            {"tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}, "ok": True},
            project,
            env,
            timeout=12,
        )
    finally:
        holder.kill()
        holder.wait(timeout=5)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert elapsed < 7.5
    assert proc.stderr == ""
