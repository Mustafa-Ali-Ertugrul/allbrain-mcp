from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.storage import create_engine_for_path, init_db

runner = CliRunner()


def _hook(args: list[str], payload: dict[str, Any], db_file: Path) -> dict[str, Any]:
    result = runner.invoke(
        cli_main.app,
        ["hook", *args, "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _tool_payload(event: str, sid: str, project: Path, tool: str, rel_file: str | None = None) -> dict[str, Any]:
    tool_input = {"file_path": str(project / rel_file)} if rel_file else {}
    return {
        "session_id": sid,
        "cwd": str(project),
        "hook_event_name": event,
        "tool_name": tool,
        "tool_input": tool_input,
        "tool_response": {"success": True},
    }


def _start(db_file: Path, project: Path, sid: str) -> None:
    _hook(["session-start"], {"session_id": sid, "cwd": str(project), "hook_event_name": "SessionStart"}, db_file)


def _end(db_file: Path, project: Path, sid: str) -> None:
    _hook(["session-end"], {"session_id": sid, "cwd": str(project), "hook_event_name": "SessionEnd"}, db_file)


def _edit(db_file: Path, project: Path, sid: str, rel_file: str, tool: str = "Edit") -> dict[str, Any]:
    return _hook(["post-tool"], _tool_payload("PostToolUse", sid, project, tool, rel_file), db_file)


def _pre(db_file: Path, project: Path, sid: str, rel_file: str, tool: str = "Edit") -> dict[str, Any]:
    return _hook(["pre-edit"], _tool_payload("PreToolUse", sid, project, tool, rel_file), db_file)


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    db_file = tmp_path / "coord.db"
    project = tmp_path / "proj"
    project.mkdir()
    engine = create_engine_for_path(db_file)
    init_db(engine)
    engine.dispose()
    _start(db_file, project, "sess-a")
    _start(db_file, project, "sess-b")
    return db_file, project


def test_other_session_edit_triggers_warning_with_file_name(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    assert _edit(db_file, project, "sess-a", "parser.py") == {}

    data = _pre(db_file, project, "sess-b", "README.md")

    hso = data["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert "permissionDecision" not in hso  # warning only: never auto-approve the edit
    assert "permissionDecisionReason" not in hso
    warning = hso["additionalContext"]
    assert "parser.py" in warning
    assert "min ago" in warning
    assert "re-read them before relying on their contents" in warning
    assert str(project) not in warning  # project-relative path, not absolute


def test_own_session_changes_do_not_warn(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _edit(db_file, project, "sess-a", "parser.py")

    assert _pre(db_file, project, "sess-a", "README.md") == {}


def test_changes_older_than_window_are_ignored(tmp_path: Path, monkeypatch: Any) -> None:
    db_file, project = _setup(tmp_path)
    _edit(db_file, project, "sess-a", "parser.py")
    later = datetime.now(UTC) + timedelta(minutes=16)
    monkeypatch.setattr(cli_main, "_claude_now", lambda: later)

    assert _pre(db_file, project, "sess-b", "README.md") == {}


def test_closed_session_changes_are_ignored(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _edit(db_file, project, "sess-a", "parser.py")
    _end(db_file, project, "sess-a")

    assert _pre(db_file, project, "sess-b", "README.md") == {}


def test_non_edit_tool_returns_empty(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _edit(db_file, project, "sess-a", "parser.py")

    assert _pre(db_file, project, "sess-b", "README.md", tool="Read") == {}
    assert _hook(["pre-edit"], _tool_payload("PreToolUse", "sess-b", project, "Bash"), db_file) == {}


def test_non_edit_post_tool_records_nothing(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)

    assert _edit(db_file, project, "sess-a", "notes.txt", tool="Read") == {}
    assert _pre(db_file, project, "sess-b", "README.md") == {}


def test_post_tool_records_file_modified_on_own_session(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _edit(db_file, project, "sess-a", "src/parser.py", tool="Write")

    engine = create_engine_for_path(db_file)
    try:
        from allbrain.storage import BrainRepository

        repo = BrainRepository(engine)
        events = repo.list_events(project_path=project, type="file_modified", limit=10)
        assert [(e.file_path, e.session_id) for e in events] == [("src/parser.py", events[0].session_id)]
        sessions = repo.list_sessions(project_path=project, status="active", limit=10)
        owner = [s for s in sessions if s.client_version == "sess-a"]
        assert owner and events[0].session_id == owner[0].id
    finally:
        engine.dispose()


def test_exception_path_returns_empty_and_exit_zero(tmp_path: Path, monkeypatch: Any) -> None:
    db_file, project = _setup(tmp_path)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated failure")

    monkeypatch.setattr(cli_main, "_claude_pre_edit", boom)
    monkeypatch.setattr(cli_main, "_claude_post_tool", boom)

    assert _pre(db_file, project, "sess-b", "README.md") == {}
    assert _edit(db_file, project, "sess-a", "parser.py") == {}
