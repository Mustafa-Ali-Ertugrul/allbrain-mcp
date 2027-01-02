from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import Session as DbSession
from typer.testing import CliRunner

from allbrain.cli import _hooks as cli_hooks
from allbrain.cli import main as cli_main
from allbrain.events import EventType
from allbrain.models.entities import Event
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

runner = CliRunner()
_NOW = datetime.now(UTC)
_T0 = _NOW - timedelta(minutes=10)  # the Read happens here
_SID = "claude-reader"


def _entry(kind: str, when: datetime, content: Any) -> dict[str, Any]:
    return {"type": kind, "timestamp": when.isoformat().replace("+00:00", "Z"), "message": {"content": content}}


def _read(when: datetime, file_path: str = "parser.py") -> dict[str, Any]:
    return _entry("assistant", when, [{"type": "tool_use", "name": "Read", "input": {"file_path": file_path}}])


def _edit(when: datetime, file_path: str = "README.md") -> dict[str, Any]:
    return _entry("assistant", when, [{"type": "tool_use", "name": "Edit", "input": {"file_path": file_path}}])


def _completed(when: datetime, task_id: str = "alpha:readme") -> dict[str, Any]:
    tool_input = {"type": "task_completed", "payload": {"task_id": task_id, "summary": "done"}}
    return _entry("assistant", when, [{"type": "tool_use", "name": "mcp__allbrain__save_event", "input": tool_input}])


def _prompt(text: str = "update the README example") -> dict[str, Any]:
    return _entry("user", _T0 - timedelta(minutes=1), text)


def _write_transcript(path: Path, entries: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def _start_session(db_file: Path, project: Path, sid: str) -> None:
    payload = {"session_id": sid, "cwd": str(project), "hook_event_name": "SessionStart", "source": "startup"}
    result = runner.invoke(
        cli_main.app, ["hook", "session-start", "--claude", "--db-path", str(db_file)], input=json.dumps(payload)
    )
    assert result.exit_code == 0, result.output


def _hook_session_id(db_file: Path, project: Path, sid: str) -> int:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        rows = [s for s in repo.list_sessions(project_path=project, limit=1000) if s.client_version == sid]
        assert len(rows) == 1
        assert rows[0].id is not None
        return rows[0].id
    finally:
        repo.close()


def _record_change(db_file: Path, project: Path, session_id: int, file_path: str, when: datetime) -> None:
    """Record a hook file_modified event, then backdate its created_at (DB stores naive UTC)."""
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        recorded = repo.append_event(
            project_path=project,
            session_id=session_id,
            type=EventType.FILE_MODIFIED.value,
            source="hook",
            file_path=file_path,
            agent_id="claude-code",
            payload={"tool_name": "Edit", "ok": True, "file_path": file_path},
        )
        with DbSession(engine) as db:
            row = db.get(Event, recorded.id)
            assert row is not None
            row.created_at = when.astimezone(UTC).replace(tzinfo=None)
            db.add(row)
            db.commit()
    finally:
        repo.close()


def _stop(db_file: Path, project: Path, transcript: Path, sid: str = "claude-writer", active: bool = False) -> dict:
    payload = {
        "session_id": sid,
        "cwd": str(project),
        "hook_event_name": "Stop",
        "stop_hook_active": active,
        "transcript_path": str(transcript),
    }
    result = runner.invoke(
        cli_main.app,
        ["hook", "stop", "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    db_file = tmp_path / "stale.db"
    project = tmp_path / "proj"
    project.mkdir()
    _start_session(db_file, project, _SID)
    return db_file, project


def test_stop_blocks_when_other_session_changed_file_after_this_turn_read(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _start_session(db_file, project, "claude-editor")
    _record_change(
        db_file, project, _hook_session_id(db_file, project, "claude-editor"), "parser.py", _T0 + timedelta(seconds=5)
    )
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _prompt(),
            _read(_T0, "parser.py"),
            _edit(_T0 + timedelta(seconds=20)),
            _completed(_T0 + timedelta(seconds=30)),
        ],
    )

    data = _stop(db_file, project, transcript)

    assert data["decision"] == "block"
    assert '"parser.py"' in data["reason"]
    assert "changed by another agent session after you read them" in data["reason"]


def test_stop_allows_when_other_session_changed_file_before_the_read(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _start_session(db_file, project, "claude-editor")
    _record_change(
        db_file, project, _hook_session_id(db_file, project, "claude-editor"), "parser.py", _T0 - timedelta(seconds=5)
    )
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _completed(_T0 + timedelta(seconds=30))],
    )

    assert _stop(db_file, project, transcript) == {}


def test_stop_allows_when_the_change_is_from_this_session(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    own_id = _hook_session_id(db_file, project, _SID)
    _record_change(db_file, project, own_id, "parser.py", _T0 + timedelta(seconds=5))
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _completed(_T0 + timedelta(seconds=30))],
    )

    assert _stop(db_file, project, transcript, sid=_SID) == {}


def test_stop_allows_when_this_session_edited_the_file_after_reading_it(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _start_session(db_file, project, "claude-editor")
    _record_change(
        db_file, project, _hook_session_id(db_file, project, "claude-editor"), "parser.py", _T0 + timedelta(seconds=5)
    )
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _prompt(),
            _read(_T0, "parser.py"),
            _edit(_T0 + timedelta(seconds=10), "parser.py"),
            _completed(_T0 + timedelta(seconds=30)),
        ],
    )

    assert _stop(db_file, project, transcript) == {}


def test_stop_stale_read_respects_stop_hook_active(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _start_session(db_file, project, "claude-editor")
    _record_change(
        db_file, project, _hook_session_id(db_file, project, "claude-editor"), "parser.py", _T0 + timedelta(seconds=5)
    )
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _completed(_T0 + timedelta(seconds=30))],
    )

    assert _stop(db_file, project, transcript, active=True) == {}


def test_stop_stale_read_allows_on_db_error(tmp_path: Path, monkeypatch: Any) -> None:
    db_file, project = _setup(tmp_path)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _completed(_T0 + timedelta(seconds=30))],
    )

    def broken_engine(**_kwargs: Any) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cli_main, "resolve_engine", broken_engine)

    assert _stop(db_file, project, transcript) == {}


def test_scope_block_skipped_when_prompt_names_every_completed_task(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    prompt = "6) save_event task_completed epsilon:does-not-exist 8) close Epsilon:Unicode with task_completed"
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _prompt(prompt),
            _completed(_T0, "epsilon:does-not-exist"),
            _completed(_T0 + timedelta(seconds=1), "epsilon:unicode"),
        ],
    )

    assert _stop(db_file, project, transcript) == {}


def test_scope_block_kept_when_prompt_names_only_one_completed_task(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _prompt("close epsilon:unicode"),
            _completed(_T0, "epsilon:does-not-exist"),
            _completed(_T0 + timedelta(seconds=1), "epsilon:unicode"),
        ],
    )

    data = _stop(db_file, project, transcript)

    assert data["decision"] == "block"
    assert "epsilon:does-not-exist" in data["reason"]


def _stale_text(files: str = '"parser.py"') -> str:
    return cli_hooks._CLAUDE_STALE_READ_REASON.format(files=files)


def _record_other_change(db_file: Path, project: Path, file_path: str = "parser.py") -> None:
    _start_session(db_file, project, "claude-editor")
    _record_change(
        db_file, project, _hook_session_id(db_file, project, "claude-editor"), file_path, _T0 + timedelta(seconds=5)
    )


def test_stop_combines_edit_without_record_and_stale_read(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _record_other_change(db_file, project)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _edit(_T0 + timedelta(seconds=20))],
    )

    data = _stop(db_file, project, transcript)

    assert data["decision"] == "block"
    assert data["reason"] == f"1) {cli_hooks._CLAUDE_STOP_REASON}\n\n2) {_stale_text()}"


def test_stop_stale_read_alone_is_the_only_reason(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _record_other_change(db_file, project)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _completed(_T0 + timedelta(seconds=30))],
    )

    data = _stop(db_file, project, transcript)

    assert data == {"decision": "block", "reason": _stale_text()}


def test_stop_edit_alone_is_the_only_reason(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _edit(_T0 + timedelta(seconds=20))],
    )

    data = _stop(db_file, project, transcript)

    assert data == {"decision": "block", "reason": cli_hooks._CLAUDE_STOP_REASON}


def test_stop_combines_scope_and_stale_read(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _record_other_change(db_file, project)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _prompt("fix it"),
            _read(_T0, "parser.py"),
            _completed(_T0 + timedelta(seconds=20), "alpha:one"),
            _completed(_T0 + timedelta(seconds=30), "beta:two"),
        ],
    )

    data = _stop(db_file, project, transcript)

    assert data["decision"] == "block"
    assert data["reason"].startswith("1) You completed alpha:one, beta:two in this turn.")
    assert data["reason"].endswith(f"\n\n2) {_stale_text()}")


def test_stop_active_allows_combined_edit_and_stale_read(tmp_path: Path) -> None:
    db_file, project = _setup(tmp_path)
    _record_other_change(db_file, project)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _edit(_T0 + timedelta(seconds=20))],
    )

    assert _stop(db_file, project, transcript, active=True) == {}


def test_stop_edit_kept_when_stale_read_db_fails(tmp_path: Path, monkeypatch: Any) -> None:
    db_file, project = _setup(tmp_path)
    transcript = _write_transcript(
        tmp_path / "t.jsonl",
        [_prompt(), _read(_T0, "parser.py"), _edit(_T0 + timedelta(seconds=20))],
    )

    def broken_engine(**_kwargs: Any) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(cli_main, "resolve_engine", broken_engine)

    assert _stop(db_file, project, transcript) == {"decision": "block", "reason": cli_hooks._CLAUDE_STOP_REASON}
