from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from allbrain.cli import _hooks as cli_hooks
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

    assert cli_hooks._candidate_lock_paths("app.py", root, base_dir=sub) == ["src/pkg/app.py"]
    assert cli_hooks._candidate_lock_paths("../other.py", root, base_dir=sub) == ["src/other.py"]
    assert cli_hooks._candidate_lock_paths(str(sub / "app.py"), root, base_dir=sub) == ["src/pkg/app.py"]
    assert cli_hooks._candidate_lock_paths(str(tmp_path / "outside.py"), root, base_dir=sub) == []
    assert cli_hooks._candidate_lock_paths("../../../outside.py", root, base_dir=sub) == []
    assert cli_hooks._candidate_lock_paths("~/outside.py", root, base_dir=sub) == []
    assert cli_hooks._candidate_lock_paths("src/pkg/app.py", root, base_dir=None) == ["src/pkg/app.py"]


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


# ---------------------------------------------------------------------------
# install, direct installer_main, onboard step 2, doctor --clients,
# restart, and uninstall project-root binding
# ---------------------------------------------------------------------------


def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "fake_home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    return home


def _make_nested_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    outer = tmp_path / "outer"
    (outer / ".git").mkdir(parents=True)
    inner = outer / "packages" / "inner"
    (inner / ".git").mkdir(parents=True)
    sub = inner / "src" / "app"
    sub.mkdir(parents=True)
    return outer, inner, sub


def _make_disallowed_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    import allbrain.config as cfg

    outer = tmp_path / "outer"
    (outer / ".git").mkdir(parents=True)
    allowed = outer / "allowed"
    sub = allowed / "src"
    sub.mkdir(parents=True)
    monkeypatch.setattr(cfg, "_ALLOWED_PROJECT_ROOTS", [cfg._normalize_path_for_compare(allowed)])
    return outer, allowed, sub


def _read_mcp_project_arg(mcp_json: Path) -> Path:
    data = json.loads(mcp_json.read_text(encoding="utf-8"))
    server = data["mcpServers"]["allbrain"]
    args = server["args"]
    start_idx = args.index("start")
    project_arg = Path(args[args.index("--project", start_idx) + 1]).resolve()
    assert Path(server["cwd"]).resolve() == project_arg
    return project_arg


def _write_mcp_allbrain(project: Path, db_path: Path, *, extra_servers: dict[str, Any] | None = None) -> Path:
    servers: dict[str, Any] = dict(extra_servers or {})
    servers["allbrain"] = {
        "command": "uv",
        "args": ["run", "allbrain", "start", "--project", str(project), "--db-path", str(db_path)],
        "cwd": str(project),
    }
    path = project / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")
    return path


def _write_codex_allbrain(project: Path, db_path: Path) -> Path:
    path = project / ".codex" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "[mcp_servers.allbrain]\n"
        'command = "uv"\n'
        f'args = ["run", "allbrain", "start", "--project", {json.dumps(str(project))}, '
        f'"--db-path", {json.dumps(str(db_path))}]\n'
        f"cwd = {json.dumps(str(project))}\n",
        encoding="utf-8",
    )
    return path


def test_install_from_subfolder_binds_to_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "shared.db"

    res_explicit = runner.invoke(
        cli_main.app,
        ["install", "claude", "codex", "--project", str(sub), "--db-path", str(db_file), "--force"],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert (root / ".mcp.json").is_file()
    assert (root / ".codex" / "config.toml").is_file()
    assert _read_mcp_project_arg(root / ".mcp.json") == root.resolve()
    assert not (sub / ".mcp.json").exists()
    assert not (sub / ".codex" / "config.toml").exists()

    # Default --project (.) when cwd is a subfolder
    (root / ".mcp.json").unlink()
    monkeypatch.chdir(sub)
    res_cwd = runner.invoke(
        cli_main.app,
        ["install", "claude", "--db-path", str(db_file), "--force"],
    )
    assert res_cwd.exit_code == 0, res_cwd.output
    assert (root / ".mcp.json").is_file()
    assert _read_mcp_project_arg(root / ".mcp.json") == root.resolve()
    assert not (sub / ".mcp.json").exists()


def test_install_boundaries_non_git_nested_and_disallowed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    db_file = tmp_path / "shared.db"

    # Outside git repo keeps original path
    plain = tmp_path / "plain" / "nested"
    plain.mkdir(parents=True)
    res_plain = runner.invoke(
        cli_main.app,
        ["install", "claude", "--project", str(plain), "--db-path", str(db_file), "--force"],
    )
    assert res_plain.exit_code == 0, res_plain.output
    assert (plain / ".mcp.json").is_file()
    assert _read_mcp_project_arg(plain / ".mcp.json") == plain.resolve()

    # Nested git repo binds to inner root, not outer
    outer, inner, sub = _make_nested_repo(tmp_path / "nested_case")
    res_nested = runner.invoke(
        cli_main.app,
        ["install", "claude", "--project", str(sub), "--db-path", str(db_file), "--force"],
    )
    assert res_nested.exit_code == 0, res_nested.output
    assert (inner / ".mcp.json").is_file()
    assert _read_mcp_project_arg(inner / ".mcp.json") == inner.resolve()
    assert not (outer / ".mcp.json").exists()
    assert not (sub / ".mcp.json").exists()

    # Git root outside allowed roots stays on subfolder
    outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "disallowed_case", monkeypatch)
    res_dis = runner.invoke(
        cli_main.app,
        ["install", "claude", "--project", str(sub_dis), "--db-path", str(db_file), "--force"],
    )
    assert res_dis.exit_code == 0, res_dis.output
    assert (sub_dis / ".mcp.json").is_file()
    assert _read_mcp_project_arg(sub_dis / ".mcp.json") == sub_dis.resolve()
    assert not (outer_dis / ".mcp.json").exists()


def test_direct_installer_main_binds_subfolder_and_respects_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from allbrain.install import main as installer_main

    _isolate_home(monkeypatch, tmp_path)
    db_file = tmp_path / "direct.db"

    root, sub = _make_repo(tmp_path / "direct_repo")
    installer_main(["claude", "--project", str(sub), "--db-path", str(db_file), "--force"])
    assert (root / ".mcp.json").is_file()
    assert _read_mcp_project_arg(root / ".mcp.json") == root.resolve()
    assert not (sub / ".mcp.json").exists()

    plain = tmp_path / "direct_plain" / "leaf"
    plain.mkdir(parents=True)
    installer_main(["claude", "--project", str(plain), "--db-path", str(db_file), "--force"])
    assert (plain / ".mcp.json").is_file()
    assert _read_mcp_project_arg(plain / ".mcp.json") == plain.resolve()

    outer, inner, nested_sub = _make_nested_repo(tmp_path / "direct_nested")
    installer_main(["claude", "--project", str(nested_sub), "--db-path", str(db_file), "--force"])
    assert (inner / ".mcp.json").is_file()
    assert _read_mcp_project_arg(inner / ".mcp.json") == inner.resolve()
    assert not (outer / ".mcp.json").exists()

    outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "direct_disallowed", monkeypatch)
    installer_main(["claude", "--project", str(sub_dis), "--db-path", str(db_file), "--force"])
    assert (sub_dis / ".mcp.json").is_file()
    assert _read_mcp_project_arg(sub_dis / ".mcp.json") == sub_dis.resolve()
    assert not (outer_dis / ".mcp.json").exists()


def test_onboard_step2_passes_repo_root_to_installer_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.install as install_pkg

    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "onboard.db"
    install_calls: list[list[str]] = []
    verify_projects: list[Path] = []

    monkeypatch.setattr(install_pkg, "main", lambda argv: install_calls.append(list(argv)))
    monkeypatch.setattr(install_pkg, "verify", lambda _repo, proj, **_kw: verify_projects.append(proj))

    # Explicit --project pointing to subfolder
    confirm_answers = iter([False, False])
    monkeypatch.setattr(cli_main.Confirm, "ask", lambda *args, **kwargs: next(confirm_answers))
    res_explicit = runner.invoke(
        cli_main.app,
        ["onboard", "--codex", "--project", str(sub), "--db-path", str(db_file)],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    proj_idx = install_calls[-1].index("--project") + 1
    assert Path(install_calls[-1][proj_idx]).resolve() == root.resolve()
    assert verify_projects[-1].resolve() == root.resolve()

    # Default --project (.) when cwd is subfolder
    monkeypatch.chdir(sub)
    confirm_answers = iter([False, False])
    res_cwd = runner.invoke(
        cli_main.app,
        ["onboard", "--codex", "--db-path", str(db_file)],
    )
    assert res_cwd.exit_code == 0, res_cwd.output
    proj_idx = install_calls[-1].index("--project") + 1
    assert Path(install_calls[-1][proj_idx]).resolve() == root.resolve()
    assert verify_projects[-1].resolve() == root.resolve()


def test_onboard_step2_boundaries_non_git_nested_and_disallowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import allbrain.install as install_pkg

    _isolate_home(monkeypatch, tmp_path)
    db_file = tmp_path / "onboard.db"
    install_calls: list[list[str]] = []
    monkeypatch.setattr(install_pkg, "main", lambda argv: install_calls.append(list(argv)))
    monkeypatch.setattr(install_pkg, "verify", lambda *args, **kwargs: None)

    def _run_onboard(target: Path) -> Path:
        answers = iter([False, False])
        monkeypatch.setattr(cli_main.Confirm, "ask", lambda *args, **kwargs: next(answers))
        res = runner.invoke(
            cli_main.app,
            ["onboard", "--codex", "--project", str(target), "--db-path", str(db_file)],
        )
        assert res.exit_code == 0, res.output
        argv = install_calls[-1]
        return Path(argv[argv.index("--project") + 1]).resolve()

    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    assert _run_onboard(plain) == plain.resolve()

    _outer, inner, nested_sub = _make_nested_repo(tmp_path / "nested")
    assert _run_onboard(nested_sub) == inner.resolve()

    _outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "disallowed", monkeypatch)
    assert _run_onboard(sub_dis) == sub_dis.resolve()


def test_doctor_clients_from_subfolder_inspects_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.ops.clients as ops_clients

    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(ops_clients, "list_allbrain_processes", lambda: [])
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "shared.db"
    _write_mcp_allbrain(root, db_file)

    res_explicit = runner.invoke(
        cli_main.app,
        ["doctor", "--clients", "--project", str(sub), "--json"],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    report = json.loads(res_explicit.output)
    assert Path(report["project"]).resolve() == root.resolve()
    claude = next(c for c in report["clients"] if c["client"] == "claude")
    assert claude["status"] == "configured"

    # Default --project (.) when cwd is subfolder
    monkeypatch.chdir(sub)
    res_cwd = runner.invoke(cli_main.app, ["doctor", "--clients", "--json"])
    assert res_cwd.exit_code == 0, res_cwd.output
    report_cwd = json.loads(res_cwd.output)
    assert Path(report_cwd["project"]).resolve() == root.resolve()
    claude_cwd = next(c for c in report_cwd["clients"] if c["client"] == "claude")
    assert claude_cwd["status"] == "configured"


def test_doctor_clients_boundaries_non_git_nested_and_disallowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import allbrain.ops.clients as ops_clients

    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(ops_clients, "list_allbrain_processes", lambda: [])
    db_file = tmp_path / "shared.db"

    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    _write_mcp_allbrain(plain, db_file)
    res_plain = runner.invoke(cli_main.app, ["doctor", "--clients", "--project", str(plain), "--json"])
    assert res_plain.exit_code == 0, res_plain.output
    rep_plain = json.loads(res_plain.output)
    assert Path(rep_plain["project"]).resolve() == plain.resolve()
    assert next(c for c in rep_plain["clients"] if c["client"] == "claude")["status"] == "configured"

    outer, inner, nested_sub = _make_nested_repo(tmp_path / "nested")
    _write_mcp_allbrain(outer, db_file)
    _write_mcp_allbrain(inner, db_file)
    res_nested = runner.invoke(cli_main.app, ["doctor", "--clients", "--project", str(nested_sub), "--json"])
    assert res_nested.exit_code == 0, res_nested.output
    rep_nested = json.loads(res_nested.output)
    assert Path(rep_nested["project"]).resolve() == inner.resolve()

    _outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "disallowed", monkeypatch)
    res_dis = runner.invoke(cli_main.app, ["doctor", "--clients", "--project", str(sub_dis), "--json"])
    assert res_dis.exit_code == 0, res_dis.output
    rep_dis = json.loads(res_dis.output)
    assert Path(rep_dis["project"]).resolve() == sub_dis.resolve()


def test_restart_from_subfolder_binds_db_reinstall_and_verify_to_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import allbrain.install as install_pkg
    import allbrain.ops

    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    shared_db = tmp_path / "shared.db"
    _write_mcp_allbrain(root, shared_db)

    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", lambda: [])
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", lambda: [])
    installed: list[tuple[str, Path, Path | None]] = []
    verified: list[tuple[Path, Path | None]] = []
    monkeypatch.setattr(
        install_pkg,
        "install_client",
        lambda name, _repo, proj, *_args, **kwargs: installed.append((name, proj, kwargs.get("db_path"))),
    )
    monkeypatch.setattr(
        install_pkg,
        "verify",
        lambda _repo, proj, **kwargs: verified.append((proj, kwargs.get("db_path"))),
    )

    res_explicit = runner.invoke(
        cli_main.app,
        ["restart", "--all", "--project", str(sub), "--verify"],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert installed and all(proj.resolve() == root.resolve() for _n, proj, _db in installed)
    assert all(db == shared_db.resolve() for _n, _proj, db in installed)
    assert verified == [(root.resolve(), shared_db.resolve())]

    # Default --project (.) when cwd is subfolder
    installed.clear()
    verified.clear()
    monkeypatch.chdir(sub)
    res_cwd = runner.invoke(cli_main.app, ["restart", "--all", "--verify"])
    assert res_cwd.exit_code == 0, res_cwd.output
    assert installed and all(proj.resolve() == root.resolve() for _n, proj, _db in installed)
    assert all(db == shared_db.resolve() for _n, _proj, db in installed)
    assert verified == [(root.resolve(), shared_db.resolve())]


def test_restart_from_subfolder_refuses_split_root_databases_before_killing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import allbrain.ops

    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    _write_mcp_allbrain(root, tmp_path / "a.db")
    gemini_cfg = root / ".gemini" / "settings.json"
    gemini_cfg.parent.mkdir(parents=True, exist_ok=True)
    gemini_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "allbrain": {
                        "command": "uv",
                        "args": ["run", "allbrain", "start", "--db-path", str(tmp_path / "b.db")],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("process lookup/kill must not run on split root DBs")

    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", _forbidden)
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", _forbidden)

    res = runner.invoke(cli_main.app, ["restart", "--all", "--project", str(sub)])
    assert res.exit_code != 0
    assert "--db-path" in str(res.exception)


def test_restart_boundaries_non_git_nested_and_disallowed_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.install as install_pkg
    import allbrain.ops

    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", lambda: [])
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", lambda: [])
    db_file = tmp_path / "shared.db"
    installed: list[Path] = []
    verified: list[Path] = []
    monkeypatch.setattr(
        install_pkg,
        "install_client",
        lambda _name, _repo, proj, *_args, **_kwargs: installed.append(proj),
    )
    monkeypatch.setattr(
        install_pkg,
        "verify",
        lambda _repo, proj, **_kwargs: verified.append(proj),
    )

    def _run_restart(target: Path) -> tuple[Path, Path]:
        installed.clear()
        verified.clear()
        res = runner.invoke(
            cli_main.app,
            ["restart", "--all", "--project", str(target), "--db-path", str(db_file), "--verify"],
        )
        assert res.exit_code == 0, res.output
        assert len({p.resolve() for p in installed}) == 1
        return installed[0].resolve(), verified[0].resolve()

    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    assert _run_restart(plain) == (plain.resolve(), plain.resolve())

    _outer, inner, nested_sub = _make_nested_repo(tmp_path / "nested")
    assert _run_restart(nested_sub) == (inner.resolve(), inner.resolve())

    _outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "disallowed", monkeypatch)
    assert _run_restart(sub_dis) == (sub_dis.resolve(), sub_dis.resolve())


def test_uninstall_from_subfolder_removes_repo_root_configs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "shared.db"
    _write_mcp_allbrain(root, db_file, extra_servers={"other": {"command": "echo"}})
    _write_codex_allbrain(root, db_file)

    res_explicit = runner.invoke(
        cli_main.app,
        ["uninstall", "--claude", "--codex", "--project", str(sub)],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    mcp_after = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
    assert "allbrain" not in mcp_after.get("mcpServers", {})
    assert "other" in mcp_after.get("mcpServers", {})
    assert "allbrain" not in (root / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "subfolder config" not in res_explicit.output.lower()

    # Default --project (.) when cwd is subfolder
    _write_mcp_allbrain(root, db_file)
    monkeypatch.chdir(sub)
    res_cwd = runner.invoke(cli_main.app, ["uninstall", "--claude"])
    assert res_cwd.exit_code == 0, res_cwd.output
    mcp_cwd = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
    assert "allbrain" not in mcp_cwd.get("mcpServers", {})


def test_uninstall_from_subfolder_warns_without_deleting_legacy_subfolder_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path)
    db_file = tmp_path / "shared.db"
    sub_mcp = _write_mcp_allbrain(sub, db_file)
    sub_codex = _write_codex_allbrain(sub, db_file)
    before_mcp = sub_mcp.read_text(encoding="utf-8")
    before_codex = sub_codex.read_text(encoding="utf-8")

    # Uninstalling claude warns about sub/.mcp.json, does not delete it, and ignores unselected codex
    res = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(sub)])
    assert res.exit_code == 0, res.output
    assert sub_mcp.read_text(encoding="utf-8") == before_mcp
    assert sub_codex.read_text(encoding="utf-8") == before_codex
    assert str(sub_mcp.resolve()) in res.output
    assert str(sub_codex.resolve()) not in res.output

    # Dry-run also warns without touching anything
    res_dry = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(sub), "--dry-run"])
    assert res_dry.exit_code == 0, res_dry.output
    assert sub_mcp.read_text(encoding="utf-8") == before_mcp
    assert str(sub_mcp.resolve()) in res_dry.output

    # Subfolder config with no allbrain entry produces no false warning
    sub_mcp.write_text(json.dumps({"mcpServers": {"other": {"command": "echo"}}}), encoding="utf-8")
    res_clean = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(sub)])
    assert res_clean.exit_code == 0, res_clean.output
    assert str(sub_mcp.resolve()) not in res_clean.output


def test_uninstall_boundaries_non_git_nested_and_disallowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    db_file = tmp_path / "shared.db"

    # Outside git repo removes config at original path
    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    _write_mcp_allbrain(plain, db_file)
    res_plain = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(plain)])
    assert res_plain.exit_code == 0, res_plain.output
    assert "allbrain" not in json.loads((plain / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})

    # Nested git repo removes inner root config and leaves outer untouched
    outer, inner, nested_sub = _make_nested_repo(tmp_path / "nested")
    _write_mcp_allbrain(outer, db_file)
    _write_mcp_allbrain(inner, db_file)
    res_nested = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(nested_sub)])
    assert res_nested.exit_code == 0, res_nested.output
    assert "allbrain" not in json.loads((inner / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})
    assert "allbrain" in json.loads((outer / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})

    # Disallowed git root removes subfolder config and leaves outer untouched
    outer_dis, _allowed, sub_dis = _make_disallowed_git_repo(tmp_path / "disallowed", monkeypatch)
    _write_mcp_allbrain(outer_dis, db_file)
    _write_mcp_allbrain(sub_dis, db_file)
    res_dis = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(sub_dis)])
    assert res_dis.exit_code == 0, res_dis.output
    assert "allbrain" not in json.loads((sub_dis / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})
    assert "allbrain" in json.loads((outer_dis / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers", {})


def test_a_path_with_square_brackets_is_shown_in_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    root, sub = _make_repo(tmp_path / "work[old]")
    _write_mcp_allbrain(sub, tmp_path / "shared.db")
    noted = runner.invoke(cli_main.app, ["uninstall", "--claude", "--project", str(sub), "--dry-run"])
    assert f"git root ({root.resolve()})" in noted.output
    missing = tmp_path / "a[b].jsonl"
    refused = runner.invoke(cli_main.app, ["import", str(missing), "--project", str(root)])
    assert str(missing) in refused.output
