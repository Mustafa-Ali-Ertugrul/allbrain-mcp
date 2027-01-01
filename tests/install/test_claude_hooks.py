"""Claude Code hook installation uses hook --claude mode and keeps user hooks."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.install import install_hooks
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

runner = CliRunner()

EDIT_MATCHER = "Edit|Write|MultiEdit|NotebookEdit"
CLAUDE_EVENTS = {
    "SessionStart": "session-start",
    "PreToolUse": "pre-edit",
    "PostToolUse": "post-tool",
    "Stop": "stop",
    "SessionEnd": "session-end",
}


def _settings(project: Path) -> dict[str, Any]:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))


def _commands(entry: dict[str, Any]) -> list[str]:
    return [str(item["command"]) for item in entry.get("hooks", [])]


def _allbrain_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in entries if any(cmd.startswith("allbrain hook ") for cmd in _commands(entry))]


def _invoke_hook(command: str, payload: dict[str, Any]) -> Any:
    argv = shlex.split(command)
    assert argv[0] == "allbrain"
    result = runner.invoke(cli_main.app, argv[1:], input=json.dumps(payload))
    assert result.exit_code == 0, result.output
    return result


def test_claude_hooks_use_claude_mode_for_every_event(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    database = tmp_path / "hooks.db"
    install_hooks("claude", project, db_path=database, force=True)

    hooks = _settings(project)["hooks"]
    for event, subcommand in CLAUDE_EVENTS.items():
        assert event in hooks, f"missing {event}"
        entries = _allbrain_entries(hooks[event])
        assert len(entries) == 1
        command = _commands(entries[0])[0]
        assert command.startswith(f"allbrain hook {subcommand} --claude")
        assert "--db-path" in command

    assert hooks["PreToolUse"][0]["matcher"] == EDIT_MATCHER
    assert hooks["PostToolUse"][0]["matcher"] == EDIT_MATCHER


def test_reinstall_replaces_old_entries_and_keeps_foreign_hooks(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    foreign_pre = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]}
    foreign_end = {"hooks": [{"type": "command", "command": "echo user-end"}]}
    old = {
        "hooks": {
            "SessionStart": [
                {"hooks": [{"type": "command", "command": "allbrain hook session-start --db-path /old.db"}]}
            ],
            "PreToolUse": [
                foreign_pre,
                {
                    "matcher": "Edit|Write|MultiEdit",
                    "hooks": [{"type": "command", "command": "allbrain hook pre-edit --db-path /old.db"}],
                },
            ],
            "PostToolUse": [
                {
                    "matcher": "Edit|Write|MultiEdit|Bash",
                    "hooks": [{"type": "command", "command": "allbrain hook post-tool --db-path /old.db"}],
                }
            ],
            "Stop": [{"hooks": [{"type": "command", "command": "allbrain hook stop --db-path /old.db"}]}],
            "SessionEnd": [foreign_end],
        }
    }
    settings_path.write_text(json.dumps(old, indent=2), encoding="utf-8")
    database = tmp_path / "hooks.db"

    install_hooks("claude", project, db_path=database, force=True)
    first = _settings(project)
    install_hooks("claude", project, db_path=database, force=True)
    second = _settings(project)

    assert second == first
    hooks = second["hooks"]
    for event in CLAUDE_EVENTS:
        entries = hooks[event]
        assert len(_allbrain_entries(entries)) == 1, event
        assert "/old.db" not in json.dumps(entries)
        allbrain_command = _commands(_allbrain_entries(entries)[0])[0]
        assert " --claude" in allbrain_command
    assert foreign_pre in hooks["PreToolUse"]
    assert len(hooks["PreToolUse"]) == 2
    assert foreign_end in hooks["SessionEnd"]
    assert len(hooks["SessionEnd"]) == 2
    assert hooks["PreToolUse"][-1]["matcher"] == EDIT_MATCHER
    assert hooks["PostToolUse"][0]["matcher"] == EDIT_MATCHER


def test_installed_commands_keep_session_open_at_stop_and_summarize_once(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    database = tmp_path / "hooks.db"
    install_hooks("claude", project, db_path=database, force=True)
    hooks = _settings(project)["hooks"]
    start_cmd = _commands(_allbrain_entries(hooks["SessionStart"])[0])[0]
    stop_cmd = _commands(_allbrain_entries(hooks["Stop"])[0])[0]
    end_cmd = _commands(_allbrain_entries(hooks["SessionEnd"])[0])[0]

    base = {"session_id": "s1", "cwd": str(project)}
    _invoke_hook(start_cmd, {**base, "hook_event_name": "SessionStart", "source": "startup"})
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "what is in a.py"}})
        + "\n"
        + json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stop_result = _invoke_hook(stop_cmd, {**base, "hook_event_name": "Stop", "transcript_path": str(transcript)})
    assert json.loads(stop_result.stdout) == {}

    engine = create_engine_for_path(database)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        rows = [
            session
            for session in repo.list_sessions(project_path=project, limit=100)
            if session.client_name == "claude-code-hook" and session.client_version == "s1"
        ]
        assert len(rows) == 1
        assert rows[0].status == "active"
        session_id = rows[0].id or 0
    finally:
        repo.close()

    _invoke_hook(end_cmd, {**base, "hook_event_name": "SessionEnd", "reason": "other"})
    _invoke_hook(end_cmd, {**base, "hook_event_name": "SessionEnd", "reason": "other"})

    engine = create_engine_for_path(database)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        rows = [session for session in repo.list_sessions(project_path=project, limit=100) if session.id == session_id]
        assert len(rows) == 1
        assert rows[0].status == "closed"
        summaries = [event for event in repo.list_session_events(session_id) if event.type == "session_summary"]
        assert len(summaries) == 1
    finally:
        repo.close()


def test_reinstall_keeps_a_user_hook_that_shares_an_entry_with_ours(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    guard = {"type": "command", "command": "python scripts/my_user_guard.py"}
    old = {"type": "command", "command": "allbrain hook pre-edit --db-path /old.db"}
    settings_path.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [old, guard]}]}}), encoding="utf-8"
    )

    install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)

    entries = _settings(project)["hooks"]["PreToolUse"]
    assert entries[0] == {"matcher": "Edit", "hooks": [guard]}
    assert len(entries) == 2 and "/old.db" not in json.dumps(entries)


def test_notebook_edit_respects_path_locks_and_is_recorded(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    database = tmp_path / "hooks.db"
    install_hooks("claude", project, db_path=database, force=True)
    hooks = _settings(project)["hooks"]
    engine = create_engine_for_path(database)
    init_db(engine)
    repository = BrainRepository(engine)
    try:
        session = repository.create_session(project, "other-agent")
        repository.collab.claim_paths(project, paths=["locked.ipynb"], owner_agent="other-agent", reason="editing")

        def payload(event: str, name: str) -> dict[str, Any]:
            return {
                "session_id": "s1",
                "cwd": str(project),
                "hook_event_name": event,
                "tool_name": "NotebookEdit",
                "tool_input": {"notebook_path": str(project / name), "new_source": "1"},
            }

        denied = _invoke_hook(_commands(hooks["PreToolUse"][0])[0], payload("PreToolUse", "locked.ipynb"))
        assert "deny" in denied.output
        _invoke_hook(_commands(hooks["PostToolUse"][0])[0], payload("PostToolUse", "free.ipynb"))
        events = repository.list_events(project_path=project, limit=50)
        assert [e.file_path for e in events if e.type == "file_modified"] == ["free.ipynb"]
        assert session.id is not None
    finally:
        repository.close()
