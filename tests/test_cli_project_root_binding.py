from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

runner = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"})


def _make_repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    sub = root / "src" / "pkg"
    sub.mkdir(parents=True)
    return root, sub


def _claude_hook(event: str, payload: dict[str, Any], db_file: Path) -> Any:
    return runner.invoke(
        cli_main.app,
        ["hook", event, "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )


def _start_claude(db_file: Path, cwd: Path, sid: str = "s1") -> None:
    result = _claude_hook(
        "session-start",
        {"session_id": sid, "cwd": str(cwd), "hook_event_name": "SessionStart", "source": "startup"},
        db_file,
    )
    assert result.exit_code == 0, result.output


def _seed_event(db_file: Path, project: Path) -> str:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        session = repo.create_session(project, "cli-agent")
        assert session.id is not None
        event = repo.append_event(
            project_path=project,
            session_id=session.id,
            type="task_started",
            source="agent",
            payload={"task": "root-bound"},
            agent_id="cli-agent",
        )
        return str(event.id)
    finally:
        repo.close()


def test_claude_session_start_from_subfolder_binds_to_repo_root(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"

    _start_claude(db_file, sub)

    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        root_sessions = [s for s in repo.list_sessions(project_path=root, limit=1000) if s.client_version == "s1"]
        assert len(root_sessions) == 1
        assert repo.get_project_by_path(sub) is None
        assert repo.list_sessions(project_path=sub, limit=1000) == []
    finally:
        repo.close()


def test_claude_post_tool_from_subfolder_records_repo_relative_paths(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _start_claude(db_file, sub)
    absolute_file = root / "src" / "pkg" / "abs_file.py"

    for target in (str(absolute_file), "rel_file.py"):
        payload = {
            "session_id": "s1",
            "cwd": str(sub),
            "hook_event_name": "PostToolUse",
            "tool_name": "Edit",
            "tool_input": {"file_path": target},
            "tool_response": {"success": True},
        }
        result = _claude_hook("post-tool", payload, db_file)
        assert result.exit_code == 0, result.output

    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        events = repo.list_events(project_path=root, type="file_modified", limit=10)
        assert sorted(e.file_path or "" for e in events) == ["src/pkg/abs_file.py", "src/pkg/rel_file.py"]
        assert repo.list_events(project_path=sub, type="file_modified", limit=10) == []
    finally:
        repo.close()


def test_plain_hook_project_subfolder_binds_to_repo_root(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"

    result = runner.invoke(
        cli_main.app,
        [
            "hook",
            "session-start",
            "--project",
            str(sub),
            "--agent",
            "claude-code",
            "--db-path",
            str(db_file),
        ],
    )

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert Path(data["project"]).resolve() == root.resolve()
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        assert repo.list_sessions(project_path=root, limit=10)
        assert repo.get_project_by_path(sub) is None
    finally:
        repo.close()


def test_events_from_subfolder_sees_root_project_events(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "brain.db"
    event_id = _seed_event(db_file, root)

    result = runner.invoke(
        cli_main.app,
        ["events", "--project", str(sub), "--db-path", str(db_file), "--json"],
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [row["id"] for row in rows] == [event_id]


def test_export_from_subfolder_exports_root_project_events(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "brain.db"
    _seed_event(db_file, root)
    output = tmp_path / "export.jsonl"

    result = runner.invoke(
        cli_main.app,
        ["export", "--output", str(output), "--project", str(sub), "--db-path", str(db_file)],
    )

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["exported_sessions"] == 1
    assert data["exported_events"] == 1


def test_import_into_subfolder_targets_repo_root(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    source_db = tmp_path / "source.db"
    _seed_event(source_db, root)
    input_file = tmp_path / "export.jsonl"
    export = runner.invoke(
        cli_main.app,
        ["export", "--output", str(input_file), "--project", str(root), "--db-path", str(source_db)],
    )
    assert export.exit_code == 0, export.output

    dry_db = tmp_path / "dry.db"
    dry = runner.invoke(
        cli_main.app,
        ["import", str(input_file), "--project", str(sub), "--db-path", str(dry_db), "--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    dry_data = json.loads(dry.output)
    assert Path(dry_data["target_project_path"]).resolve() == root.resolve()
    assert not dry_db.exists()

    target_db = tmp_path / "target.db"
    imported = runner.invoke(
        cli_main.app,
        ["import", str(input_file), "--project", str(sub), "--db-path", str(target_db)],
    )
    assert imported.exit_code == 0, imported.output
    data = json.loads(imported.output)
    assert Path(data["target_project_path"]).resolve() == root.resolve()
    assert data["imported_events"] == 1


def test_outside_git_repo_keeps_original_path(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "nested"
    plain.mkdir(parents=True)
    hook_db = tmp_path / "hooks.db"
    _start_claude(hook_db, plain)
    engine = create_engine_for_path(hook_db)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        hook_sessions = [s for s in repo.list_sessions(project_path=plain, limit=1000) if s.client_version == "s1"]
        assert len(hook_sessions) == 1
    finally:
        repo.close()

    db_file = tmp_path / "brain.db"
    event_id = _seed_event(db_file, plain)
    events = runner.invoke(
        cli_main.app,
        ["events", "--project", str(plain), "--db-path", str(db_file), "--json"],
    )
    assert events.exit_code == 0, events.output
    assert [row["id"] for row in json.loads(events.output)] == [event_id]

    output = tmp_path / "export.jsonl"
    export = runner.invoke(
        cli_main.app,
        ["export", "--output", str(output), "--project", str(plain), "--db-path", str(db_file)],
    )
    assert export.exit_code == 0, export.output
    export_data = json.loads(export.output)
    assert export_data["exported_sessions"] == 1
    assert export_data["exported_events"] == 1

    dry = runner.invoke(
        cli_main.app,
        ["import", str(output), "--project", str(plain), "--db-path", str(tmp_path / "dry.db"), "--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    assert Path(json.loads(dry.output)["target_project_path"]).resolve() == plain.resolve()
