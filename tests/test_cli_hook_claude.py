from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.server.tools.events import save_event_impl
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from tests._helpers import make_context_from_repo

runner = CliRunner()


def _seed_open_task(db_file: Path, project: Path) -> None:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        context = make_context_from_repo(repo, project, agent="claude-code")
        started = save_event_impl(
            context,
            type="task_started",
            payload={"task_id": "proj:demo", "goal": "proj: demo goal"},
            source="agent",
        )
        assert started.ok, started.error
        updated = save_event_impl(
            context,
            type="task_updated",
            payload={"task_id": "proj:demo", "goal": "proj: demo goal | next: write tests", "done": "scaffold"},
            source="agent",
        )
        assert updated.ok, updated.error
    finally:
        repo.close()


def _tool_use(name: str, tool_input: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": name, "input": tool_input or {}}]},
    }


def _user_prompt(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"content": text}}


def _write_transcript(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def _stop(tmp_path: Path, db_file: Path, project: Path, transcript: Path | None, active: bool = False) -> dict:
    payload: dict[str, Any] = {
        "session_id": "s1",
        "cwd": str(project),
        "hook_event_name": "Stop",
        "stop_hook_active": active,
    }
    if transcript is not None:
        payload["transcript_path"] = str(transcript)
    result = runner.invoke(
        cli_main.app,
        ["hook", "stop", "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_session_start_claude_returns_open_task_context(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    _seed_open_task(db_file, project)

    payload = {"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart", "source": "startup"}
    result = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    hso = data["hookSpecificOutput"]
    assert hso["hookEventName"] == "SessionStart"
    context = hso["additionalContext"]
    assert "proj:demo" in context
    assert "next: write tests" in context
    assert "task_started" in context
    assert len(context) < 1500


def test_session_start_claude_without_tasks_says_so(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()

    payload = {"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart", "source": "startup"}
    result = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )

    assert result.exit_code == 0, result.output
    context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "no open tasks" in context


def test_stop_blocks_when_file_changed_without_task_record(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_user_prompt("fix it"), _tool_use("Edit", {"file_path": "a.py"})],
    )

    data = _stop(tmp_path, db_file, project, transcript)

    assert data["decision"] == "block"
    assert "AllBrain" in data["reason"]
    assert "save_event" in data["reason"]


def test_stop_allows_when_task_call_recorded(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _user_prompt("fix it"),
            _tool_use("Write", {"file_path": "a.py"}),
            _tool_use("mcp__allbrain__save_event", {"type": "task_completed", "payload": {"summary": "done"}}),
        ],
    )

    assert _stop(tmp_path, db_file, project, transcript) == {}


def test_stop_allows_when_stop_hook_active(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_user_prompt("fix it"), _tool_use("Edit", {"file_path": "a.py"})],
    )

    assert _stop(tmp_path, db_file, project, transcript, active=True) == {}


def test_stop_allows_when_transcript_missing(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()

    assert _stop(tmp_path, db_file, project, tmp_path / "missing.jsonl") == {}


def test_stop_allows_read_only_turn(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _user_prompt("what is in a.py"),
            _tool_use("Read", {"file_path": "a.py"}),
            _tool_use("Bash", {"command": "ls"}),
        ],
    )

    assert _stop(tmp_path, db_file, project, transcript) == {}


def test_stop_only_counts_current_turn(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _user_prompt("start"),
            _tool_use("mcp__allbrain__save_event", {"type": "task_started", "payload": {}}),
            _user_prompt("now edit more"),
            _tool_use("Edit", {"file_path": "b.py"}),
        ],
    )

    data = _stop(tmp_path, db_file, project, transcript)

    assert data["decision"] == "block"
