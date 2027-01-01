"""SessionStart hooks and server startup must not need or start git."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import allbrain
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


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


def _path_without_git() -> str:
    names = ("git.exe", "git.cmd", "git.bat") if os.name == "nt" else ("git",)
    kept: list[str] = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and any((Path(entry) / name).is_file() for name in names):
            continue
        if entry:
            kept.append(entry)
    return os.pathsep.join(kept)


def _project_and_db(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj"
    (project / ".git").mkdir(parents=True)
    db_path = tmp_path / "hook.db"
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
            payload={"task_id": "p:open", "goal": "p: open work"},
            agent_id="claude-code",
        )
    finally:
        repo.close()
    return project, db_path


def _session_payload(project: Path) -> dict[str, Any]:
    return {
        "session_id": "s1",
        "cwd": str(project),
        "hook_event_name": "SessionStart",
    }


def _context_text(proc: subprocess.CompletedProcess[str]) -> str:
    data = json.loads(proc.stdout)
    return str(data["hookSpecificOutput"]["additionalContext"])


def test_claude_session_start_hook_starts_no_git_process(tmp_path: Path) -> None:
    env = _env(tmp_path)
    project, db_path = _project_and_db(tmp_path)
    audit_log = tmp_path / "popen.log"
    env["ALLBRAIN_AUDIT_LOG"] = str(audit_log)
    script = tmp_path / "audited_hook.py"
    script.write_text(
        "import os, sys\n"
        "log = os.environ['ALLBRAIN_AUDIT_LOG']\n"
        "def audit(event, args):\n"
        "    if event == 'subprocess.Popen':\n"
        "        with open(log, 'a', encoding='utf-8') as handle:\n"
        "            handle.write(repr(args[:2]) + '\\n')\n"
        "sys.addaudithook(audit)\n"
        "sys.argv = ['allbrain'] + sys.argv[1:]\n"
        "from allbrain.cli import main\n"
        "main.app(standalone_mode=False)\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, str(script), "hook", "session-start", "--claude", "--db-path", str(db_path)],
        cwd=str(project),
        env=env,
        input=json.dumps(_session_payload(project)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    context = _context_text(proc)
    assert "p:open" in context
    assert "p: open work" in context
    starts = audit_log.read_text(encoding="utf-8").splitlines() if audit_log.exists() else []
    git_starts = [line for line in starts if re.search(r"\bgit(?:\.exe)?\b", line.lower())]
    assert git_starts == [], starts


def test_claude_session_start_hook_returns_open_tasks_without_git_on_path(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env["PATH"] = _path_without_git()
    project, db_path = _project_and_db(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "allbrain.cli.main",
            "hook",
            "session-start",
            "--claude",
            "--db-path",
            str(db_path),
        ],
        cwd=str(project),
        env=env,
        input=json.dumps(_session_payload(project)),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    context = _context_text(proc)
    assert "p:open" in context
    assert "p: open work" in context
    assert "Traceback" not in proc.stderr


def test_server_creates_without_git_on_path(tmp_path: Path) -> None:
    env = _env(tmp_path)
    env["PATH"] = _path_without_git()
    project, _db_path = _project_and_db(tmp_path)
    server_db = tmp_path / "server.db"
    code = (
        "from allbrain.storage import BrainRepository, create_engine_for_path, init_db\n"
        "from allbrain.server.context import BrainContext\n"
        "from allbrain.server.app import create_mcp_server\n"
        f"engine = create_engine_for_path({str(server_db)!r})\n"
        "init_db(engine)\n"
        "repo = BrainRepository(engine)\n"
        f"context = BrainContext(repository=repo, project_path={str(project)!r}, agent_name='test')\n"
        "create_mcp_server(context)\n"
        "repo.close()\n"
        "print('server created')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert "server created" in proc.stdout
