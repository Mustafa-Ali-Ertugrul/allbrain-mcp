from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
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


def _plain_hook(
    event: str,
    project: Path,
    db_file: Path,
    *,
    file: str | None = None,
    agent: str = "claude-code",
    json_input: dict[str, Any] | None = None,
) -> Any:
    args = [
        "hook",
        event,
        "--project",
        str(project),
        "--agent",
        agent,
        "--db-path",
        str(db_file),
    ]
    if file is not None:
        args.extend(["--file", file])
    if json_input is not None:
        args.extend(["--json-input", json.dumps(json_input)])
    return runner.invoke(cli_main.app, args)


def _claim_lock(db_file: Path, project: Path, rel_file: str, owner: str = "codex") -> None:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        repo.collab.claim_paths(project, paths=[rel_file], owner_agent=owner, task_id="t1")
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


def _seed_locks(db_file: Path, project: Path, owner: str, paths: list[str]) -> None:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        repo.collab.claim_paths(project, paths=paths, owner_agent=owner, task_id="t-lock")
    finally:
        repo.close()


def _claude_pre_edit(db_file: Path, project_arg: Path, target_file: str, *, sid: str = "s1") -> Any:
    payload = {
        "session_id": sid,
        "cwd": str(project_arg),
        "hook_event_name": "PreToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": target_file},
    }
    return runner.invoke(
        cli_main.app,
        ["hook", "pre-edit", "--claude", "--project", str(project_arg), "--db-path", str(db_file)],
        input=json.dumps(payload),
    )


def _plain_pre_edit(db_file: Path, project_arg: Path, target_file: str, *, agent: str = "claude-code") -> Any:
    return runner.invoke(
        cli_main.app,
        [
            "hook",
            "pre-edit",
            "--project",
            str(project_arg),
            "--agent",
            agent,
            "--file",
            target_file,
            "--db-path",
            str(db_file),
        ],
    )


def test_claude_pre_edit_subfolder_absolute_path_denies_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/pkg/app.py"])

    res = _claude_pre_edit(db_file, sub, str(sub / "app.py"))

    assert res.exit_code == 0, res.output
    assert "lock check failed" not in res.stderr
    hso = json.loads(res.stdout)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert '"codex"' in hso["permissionDecisionReason"]


def test_claude_pre_edit_subfolder_relative_path_denies_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/pkg/app.py"])

    res = _claude_pre_edit(db_file, sub, "app.py")

    assert res.exit_code == 0, res.output
    assert "lock check failed" not in res.stderr
    hso = json.loads(res.stdout)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert '"src/pkg/app.py"' in hso["permissionDecisionReason"]


def test_claude_pre_edit_subfolder_parent_relative_inside_repo_denies_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/other.py"])

    res = _claude_pre_edit(db_file, sub, "../other.py")

    assert res.exit_code == 0, res.output
    assert "lock check failed" not in res.stderr
    hso = json.loads(res.stdout)["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert '"src/other.py"' in hso["permissionDecisionReason"]


def test_claude_pre_edit_subfolder_outside_repo_allows_without_crash(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["*"])

    for target in (str(tmp_path / "outside.py"), "../../../outside.py", "~/outside.py"):
        res = _claude_pre_edit(db_file, sub, target)
        assert res.exit_code == 0, res.output
        assert "lock check failed" not in res.stderr
        assert json.loads(res.stdout) == {}


def test_claude_pre_edit_subfolder_app_does_not_collide_with_root_app_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["app.py"])

    res_sub = _claude_pre_edit(db_file, sub, "app.py")
    assert res_sub.exit_code == 0, res_sub.output
    assert "lock check failed" not in res_sub.stderr
    assert json.loads(res_sub.stdout) == {}

    res_root = _claude_pre_edit(db_file, sub, "../../app.py")
    assert res_root.exit_code == 0, res_root.output
    assert json.loads(res_root.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_plain_pre_edit_subfolder_absolute_path_conflicts_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/pkg/app.py"])

    res = _plain_pre_edit(db_file, sub, str(sub / "app.py"))

    assert res.exit_code == 2, res.output
    data = json.loads(res.stdout)
    assert data["conflict"] is True
    assert data["allowed"] is False
    assert data["conflicts"][0]["owner_agent"] == "codex"


def test_plain_pre_edit_subfolder_relative_path_conflicts_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/pkg/app.py"])

    res = _plain_pre_edit(db_file, sub, "app.py")

    assert res.exit_code == 2, res.output
    data = json.loads(res.stdout)
    assert data["conflict"] is True
    assert data["allowed"] is False
    assert data["conflicts"][0]["path_pattern"] == "src/pkg/app.py"


def test_plain_pre_edit_subfolder_parent_relative_inside_repo_conflicts_root_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/other.py"])

    res = _plain_pre_edit(db_file, sub, "../other.py")

    assert res.exit_code == 2, res.output
    data = json.loads(res.stdout)
    assert data["conflict"] is True
    assert data["allowed"] is False
    assert data["conflicts"][0]["path_pattern"] == "src/other.py"


def test_plain_pre_edit_subfolder_outside_repo_allows_without_crash(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["*"])

    for target in (str(tmp_path / "outside.py"), "../../../outside.py", "~/outside.py"):
        res = _plain_pre_edit(db_file, sub, target)
        assert res.exit_code == 0, res.output
        data = json.loads(res.stdout)
        assert data["conflict"] is False
        assert data["allowed"] is True
        assert data["conflicts"] == []


def test_plain_pre_edit_subfolder_app_does_not_collide_with_root_app_lock(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["app.py"])

    res_sub = _plain_pre_edit(db_file, sub, "app.py")
    assert res_sub.exit_code == 0, res_sub.output
    data = json.loads(res_sub.stdout)
    assert data["conflict"] is False
    assert data["allowed"] is True

    res_root = _plain_pre_edit(db_file, sub, "../../app.py")
    assert res_root.exit_code == 2, res_root.output
    assert json.loads(res_root.stdout)["conflict"] is True


def test_plain_pre_edit_with_project_at_root_supports_cwd_and_root_relative(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _seed_locks(db_file, root, "codex", ["src/pkg/app.py"])

    # cwd-relative from parent of repo
    monkeypatch.chdir(tmp_path)
    res_parent = _plain_pre_edit(db_file, root, "repo/src/pkg/app.py")
    assert res_parent.exit_code == 2, res_parent.output
    assert json.loads(res_parent.stdout)["conflict"] is True

    # cwd-relative from subfolder while --project points at root
    monkeypatch.chdir(sub)
    res_sub_cwd = _plain_pre_edit(db_file, root, "app.py")
    assert res_sub_cwd.exit_code == 2, res_sub_cwd.output
    assert json.loads(res_sub_cwd.stdout)["conflict"] is True

    # root-relative from unrelated cwd while --project points at root
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.chdir(other_dir)
    res_root_rel = _plain_pre_edit(db_file, root, "src/pkg/app.py")
    assert res_root_rel.exit_code == 2, res_root_rel.output
    assert json.loads(res_root_rel.stdout)["conflict"] is True


def test_candidate_lock_paths_explicit_base_dir_excludes_raw_candidate(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)

    assert cli_main._candidate_lock_paths("app.py", root, base_dir=sub) == ["src/pkg/app.py"]
    assert cli_main._candidate_lock_paths("../other.py", root, base_dir=sub) == ["src/other.py"]
    assert cli_main._candidate_lock_paths(str(sub / "app.py"), root, base_dir=sub) == ["src/pkg/app.py"]
    assert cli_main._candidate_lock_paths(str(tmp_path / "outside.py"), root, base_dir=sub) == []
    assert cli_main._candidate_lock_paths("../../../outside.py", root, base_dir=sub) == []
    assert cli_main._candidate_lock_paths("~/outside.py", root, base_dir=sub) == []
    assert cli_main._candidate_lock_paths("src/pkg/app.py", root, base_dir=None) == ["src/pkg/app.py"]


def test_plain_pre_edit_from_subfolder_allows_same_name_file_in_subfolder(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _claim_lock(db_file, root, "a.py")

    result = _plain_hook("pre-edit", sub, db_file, file="a.py")

    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["allowed"] is True
    assert data["conflict"] is False


def test_plain_pre_edit_from_subfolder_denies_locked_subfolder_file(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _claim_lock(db_file, root, "src/pkg/a.py")

    for target in ("a.py", str(sub / "a.py")):
        result = _plain_hook("pre-edit", sub, db_file, file=target)
        assert result.exit_code == 2, (target, result.output)
        assert json.loads(result.output)["conflict"] is True


def test_plain_pre_edit_root_file_lock_denies_root_edit(tmp_path: Path) -> None:
    root, _sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    _claim_lock(db_file, root, "a.py")

    result = _plain_hook("pre-edit", root, db_file, file="a.py")

    assert result.exit_code == 2, result.output
    assert json.loads(result.output)["conflict"] is True


def test_plain_post_tool_from_subfolder_stores_repo_relative_paths(tmp_path: Path) -> None:
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "hooks.db"
    outside = tmp_path / "outside.py"

    for target in ("rel_file.py", str(sub / "abs_file.py")):
        result = _plain_hook("post-tool", sub, db_file, file=target)
        assert result.exit_code == 0, result.output

    outside_result = _plain_hook("post-tool", root, db_file, file=str(outside))
    assert outside_result.exit_code == 0, outside_result.output

    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        events = repo.list_events(project_path=root, type="tool_call_outcome", limit=10)
        paths = sorted(e.file_path or "" for e in events)
        assert paths == sorted(["src/pkg/abs_file.py", "src/pkg/rel_file.py", str(outside)])
        stored_payloads = sorted(str(e.payload.get("file_path")) for e in events)
        assert stored_payloads == paths
        assert repo.list_events(project_path=sub, type="tool_call_outcome", limit=10) == []
    finally:
        repo.close()


def test_plain_pre_edit_resolution_independent_of_process_cwd(tmp_path: Path, monkeypatch: Any) -> None:
    root, sub = _make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    db_file = tmp_path / "hooks.db"
    _claim_lock(db_file, root, "a.py")
    _claim_lock(db_file, root, "src/pkg/b.py")

    monkeypatch.chdir(sub)
    allowed_from_sub = _plain_hook("pre-edit", sub, db_file, file="a.py")
    denied_from_sub = _plain_hook("pre-edit", sub, db_file, file="b.py")

    monkeypatch.chdir(elsewhere)
    allowed_from_elsewhere = _plain_hook("pre-edit", sub, db_file, file="a.py")
    denied_from_elsewhere = _plain_hook("pre-edit", sub, db_file, file="b.py")

    assert allowed_from_sub.exit_code == 0, allowed_from_sub.output
    assert allowed_from_elsewhere.exit_code == 0, allowed_from_elsewhere.output
    assert json.loads(allowed_from_sub.output) == json.loads(allowed_from_elsewhere.output)
    assert denied_from_sub.exit_code == 2, denied_from_sub.output
    assert denied_from_elsewhere.exit_code == 2, denied_from_elsewhere.output
    assert json.loads(denied_from_sub.output) == json.loads(denied_from_elsewhere.output)


def test_cli_binding_ignores_git_root_outside_allowed_roots(tmp_path: Path, monkeypatch: Any) -> None:
    import allbrain.config as cfg

    outer = tmp_path / "outer"
    (outer / ".git").mkdir(parents=True)
    allowed = outer / "allowed"
    sub = allowed / "src"
    sub.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ALLOWED_PROJECT_ROOTS", [cfg._normalize_path_for_compare(allowed)])

    db_file = tmp_path / "brain.db"
    event_id = _seed_event(db_file, sub)

    result = runner.invoke(
        cli_main.app,
        ["events", "--project", str(sub), "--db-path", str(db_file), "--json"],
    )

    assert result.exit_code == 0, result.output
    assert [row["id"] for row in json.loads(result.output)] == [event_id]


def test_doctor_verify_integrity_from_subfolder_checks_root_events(tmp_path: Path) -> None:
    from sqlmodel import select

    from allbrain.storage.database import open_write_session
    from allbrain.storage.repository import Event

    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "brain.db"
    _seed_event(db_file, root)

    engine = create_engine_for_path(db_file)
    try:
        with open_write_session(engine) as db:
            evt = db.exec(select(Event).where(Event.stream_position == 1)).first()
            assert evt is not None
            data = json.loads(evt.payload_json)
            data["task"] = "tampered"
            evt.payload_json = json.dumps(data)
            db.add(evt)
            db.commit()
    finally:
        engine.dispose()

    result = runner.invoke(
        cli_main.app,
        ["doctor", "--db-path", str(db_file), "--project", str(sub), "--verify-integrity"],
    )

    assert result.exit_code == 1, result.output
    assert "FAIL  Integrity:" in result.output
    assert "1 events" in result.output


def test_onboard_from_subfolder_saves_demo_event_on_repo_root(tmp_path: Path, monkeypatch: Any) -> None:
    import allbrain.install as install_pkg

    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "brain.db"
    monkeypatch.setattr(install_pkg, "main", lambda argv: None)
    monkeypatch.setattr(install_pkg, "verify", lambda *args, **kwargs: None)
    confirm_answers = iter([False, True])
    prompt_answers = iter(["task_started", "Set up AllBrain MCP"])
    monkeypatch.setattr(cli_main.Confirm, "ask", lambda *args, **kwargs: next(confirm_answers))
    monkeypatch.setattr(cli_main.Prompt, "ask", lambda *args, **kwargs: next(prompt_answers))

    result = runner.invoke(
        cli_main.app,
        ["onboard", "--codex", "--project", str(sub), "--db-path", str(db_file)],
    )

    assert result.exit_code == 0, result.output
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        events = repo.list_events(project_path=root, limit=10)
        assert [e.source for e in events] == ["cli-onboard"]
        assert repo.get_project_by_path(sub) is None
        assert repo.list_events(project_path=sub, limit=10) == []
    finally:
        repo.close()


def test_verify_from_subfolder_binds_to_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.install as install_pkg

    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "verify.db"
    captured: list[dict[str, Any]] = []

    def fake_verify(repo: Path, project: Path, **kwargs: Any) -> None:
        captured.append({"repo": repo, "project": project, **kwargs})

    monkeypatch.setattr(install_pkg, "verify", fake_verify)

    # Explicit --project pointing to a repo subfolder
    res_explicit = runner.invoke(
        cli_main.app,
        ["verify", "--project", str(sub), "--db-path", str(db_file)],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert captured[-1]["project"].resolve() == root.resolve()
    assert captured[-1]["db_path"] == db_file.resolve()

    # Default --project (.) when cwd is a repo subfolder
    monkeypatch.chdir(sub)
    res_cwd = runner.invoke(
        cli_main.app,
        ["verify", "--db-path", str(db_file)],
    )
    assert res_cwd.exit_code == 0, res_cwd.output
    assert captured[-1]["project"].resolve() == root.resolve()
    assert captured[-1]["db_path"] == db_file.resolve()


def test_verify_outside_git_repo_keeps_original_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.install as install_pkg

    plain = tmp_path / "plain" / "nested"
    plain.mkdir(parents=True)
    db_file = tmp_path / "verify.db"
    captured: dict[str, Any] = {}

    def fake_verify(repo: Path, project: Path, **kwargs: Any) -> None:
        captured.update(kwargs, project=project)

    monkeypatch.setattr(install_pkg, "verify", fake_verify)

    result = runner.invoke(
        cli_main.app,
        ["verify", "--project", str(plain), "--db-path", str(db_file)],
    )
    assert result.exit_code == 0, result.output
    assert captured["project"].resolve() == plain.resolve()


def test_verify_ignores_git_root_outside_allowed_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.config as cfg
    import allbrain.install as install_pkg

    outer = tmp_path / "outer"
    (outer / ".git").mkdir(parents=True)
    allowed = outer / "allowed"
    sub = allowed / "src"
    sub.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ALLOWED_PROJECT_ROOTS", [cfg._normalize_path_for_compare(allowed)])

    db_file = tmp_path / "verify.db"
    captured: dict[str, Any] = {}

    def fake_verify(repo: Path, project: Path, **kwargs: Any) -> None:
        captured.update(kwargs, project=project)

    monkeypatch.setattr(install_pkg, "verify", fake_verify)

    result = runner.invoke(
        cli_main.app,
        ["verify", "--project", str(sub), "--db-path", str(db_file)],
    )
    assert result.exit_code == 0, result.output
    assert captured["project"].resolve() == sub.resolve()
