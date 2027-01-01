"""SessionStart hook: a failed task read is a neutral failure, never "no open tasks"."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import allbrain
from allbrain.cli import _hooks as hooks
from allbrain.cli import main as cli_main
from allbrain.models.schemas import ToolResult
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

runner = CliRunner()
CANARY = "stored-text-canary-9d2f"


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


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    return project


def _seed(db_path: Path, project: Path, task_id: str = "p:open", goal: str = "p: open work") -> int:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        session = repo.create_session(project, "claude-code", client_name="claude-code-hook", client_version="s1")
        repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="task_started",
            source="agent",
            payload={"task_id": task_id, "goal": goal},
            agent_id="claude-code",
        )
        return session.id or 0
    finally:
        repo.close()


def _run_hook(
    args: list[str], payload: dict[str, Any], project: Path, env: dict[str, str], *, timeout: float = 20.0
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
    return max(7.5, 3.0 * startup + hooks.HOOK_DATABASE_WAIT_SECONDS + 1.0)


def _assert_one_short_error_line(text: str) -> None:
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1, text
    assert len(lines[0]) < 200, lines[0]
    for forbidden in ("Traceback", "SELECT", "sqlite3.", CANARY):
        assert forbidden not in lines[0]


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


def test_session_start_bad_utf8_row_is_neutral_and_leaks_no_text(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    db_path = tmp_path / "bad.db"
    _seed(db_path, project, task_id="p:open", goal=f"p: {CANARY}")
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE event SET payload_json = CAST(? AS TEXT) WHERE type = 'task_started'",
            (b'{"task_id":"p:open","goal":"' + CANARY.encode() + b'\xff"}',),
        )
    limit = _hook_time_limit(project, env)
    proc, elapsed = _run_hook(
        ["hook", "session-start", "--claude", "--db-path", str(db_path)],
        {"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart"},
        project,
        env,
        timeout=limit + 10.0,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert json.loads(proc.stdout) == {}
    assert "no open tasks" not in proc.stdout
    assert CANARY not in proc.stdout and CANARY not in proc.stderr
    _assert_one_short_error_line(proc.stderr)
    assert elapsed < limit, (elapsed, limit)


def test_session_start_failed_resume_is_not_reported_as_no_open_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    db_path = tmp_path / "fail.db"
    _seed(db_path, project)
    snapshots = pytest.importorskip("allbrain.server.tools.snapshots")
    monkeypatch.setattr(
        snapshots,
        "resume_project_impl",
        lambda *_a, **_k: ToolResult(ok=False, error="Database is busy", error_code="database_busy"),
    )
    result = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--claude", "--db-path", str(db_path)],
        input=json.dumps({"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart"}),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {}
    assert "no open tasks" not in result.stdout
    _assert_one_short_error_line(result.stderr)


def test_claude_session_start_raises_when_task_read_fails_under_lock(tmp_path: Path) -> None:
    project = _project(tmp_path)
    db_path = tmp_path / "locked.db"
    _seed(db_path, project)
    with _write_lock(db_path):
        engine = create_engine_for_path(db_path, wait_seconds=0.5)
        repo = BrainRepository(engine, owns_engine=False)
        try:
            with pytest.raises(RuntimeError):
                hooks._claude_session_start(repo, project, "claude-code", "s1")
        finally:
            engine.dispose()


def test_session_start_hook_does_not_wait_for_hanging_git(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project = _project(tmp_path)
    db_path = tmp_path / "hanging-git.db"
    _seed(db_path, project)
    script = tmp_path / "slow_git_hook.py"
    script.write_text(
        "import sys, time\n"
        "from allbrain.domains.analysis.context import builder as analysis_context\n"
        "from allbrain.domains.memory.resume import context_builder\n"
        "class SlowGit:\n"
        "    def __init__(self, *a, **k): pass\n"
        "    def build_git_context(self, *a, **k):\n"
        "        time.sleep(60)\n"
        "        return {}\n"
        "analysis_context.GitBrain = SlowGit\n"
        "context_builder.GitBrain = SlowGit\n"
        "sys.argv = ['allbrain'] + sys.argv[1:]\n"
        "from allbrain.cli import main\n"
        "main.app()\n",
        encoding="utf-8",
    )
    limit = _hook_time_limit(project, env)
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, str(script), "hook", "session-start", "--claude", "--db-path", str(db_path)],
        cwd=str(project),
        env=env,
        input=json.dumps({"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart"}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=limit + 10.0,
    )
    elapsed = time.monotonic() - started
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    data = json.loads(proc.stdout)
    assert "p:open" in data["hookSpecificOutput"]["additionalContext"]
    assert elapsed < limit, (elapsed, limit)


def test_session_start_does_not_read_git_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    db_path = tmp_path / "git.db"
    _seed(db_path, project)
    from allbrain.domains.analysis.context import builder as analysis_context
    from allbrain.domains.memory.resume import context_builder

    calls: list[str] = []

    class _RecordingGit:
        def __init__(self, project_path: Any) -> None:
            self.project_path = project_path

        def build_git_context(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            calls.append(str(self.project_path))
            return {}

    monkeypatch.setattr(analysis_context, "GitBrain", _RecordingGit)
    monkeypatch.setattr(context_builder, "GitBrain", _RecordingGit)
    engine = create_engine_for_path(db_path)
    repo = BrainRepository(engine)
    try:
        output = hooks._claude_session_start(repo, project, "claude-code", "s1")
    finally:
        repo.close()
    assert calls == []
    context = output["hookSpecificOutput"]["additionalContext"]
    assert "p:open" in context


def test_hook_command_silences_library_logging_and_restores_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    db_path = tmp_path / "logging.db"
    _seed(db_path, project)
    seen: list[int] = []
    original = hooks._claude_session_start

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(logging.root.manager.disable)
        logging.getLogger("allbrain.test.hook").error("library-log-canary")
        return original(*args, **kwargs)

    monkeypatch.setattr(hooks, "_claude_session_start", spy)
    before = logging.root.manager.disable
    result = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--claude", "--db-path", str(db_path)],
        input=json.dumps({"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart"}),
    )
    assert result.exit_code == 0, result.output
    assert seen == [logging.CRITICAL]
    assert logging.root.manager.disable == before
    assert "library-log-canary" not in result.stderr
