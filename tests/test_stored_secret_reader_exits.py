"""Old stored credentials stay masked at every exit that bypasses the tool decorator."""

from __future__ import annotations

import contextlib
import http.client
import json
import threading
import urllib.parse
from http.server import HTTPServer
from pathlib import Path
from typing import Any

from sqlmodel import select
from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.domains.memory.ui.dashboard_server import DashboardHandler
from allbrain.events.integrity import attach_integrity_hash
from allbrain.models.entities import (
    AgentMessageRecord,
    ApprovalCheckpointRecord,
    Event,
    MemoryRecord,
    PathLockRecord,
)
from allbrain.server.context import BrainContext
from allbrain.server.prompts import register_prompts
from allbrain.server.resources import _event_by_id, _git_fingerprint, _project_resume, _session_summary, _tasks_graph
from allbrain.server.tools.git import _commit_detail
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage._json import dumps as json_dumps
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context

SECRET = "Zx81-fake-value"
_LEGACY_PAYLOAD = {"password": SECRET, "dbPassword": SECRET, "note": f"dbPassword={SECRET}"}

runner = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"})


def _legacy_event(
    context: Any,
    event_type: str = "file_modified",
    payload: dict[str, Any] | None = None,
    *,
    file_path: str | None = None,
    agent_id: str | None = None,
    source: str = "legacy",
) -> str:
    saved = context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type=event_type,
        source="seed",
        payload={"seed": 1},
    )
    raw_payload = attach_integrity_hash(payload if payload is not None else _LEGACY_PAYLOAD, None)
    with open_session(context.repository.engine) as db:
        row = db.get(Event, saved.id)
        assert row is not None
        row.payload_json = json_dumps(raw_payload)
        row.integrity_hash = raw_payload["_meta"]["integrity_hash"]
        row.meta_json = json_dumps(raw_payload["_meta"])
        row.source = source
        if file_path is not None:
            row.file_path = file_path
        if agent_id is not None:
            row.agent_id = agent_id
        db.add(row)
        db.commit()
    return saved.id


def _legacy_task(context: Any) -> str:
    return _legacy_event(
        context,
        "task_created",
        {"task_id": "task-1", "goal": f"dbPassword={SECRET}", "password": SECRET},
    )


def _mcp_resource_event(context: Any) -> dict[str, Any]:
    resource_payloads = {
        "event": _event_by_id(context, _legacy_event(context)),
        "session": _session_summary(context, context.active_session.id),
        "tasks": _tasks_graph(context),
        "git": _git_fingerprint(context),
        "schema": {},
    }
    return resource_payloads


def test_mcp_resources_mask_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_event(
            context,
            "session_summary",
            {"session_id": context.active_session.id, "status": "closed", "goals": [f"dbPassword={SECRET}"]},
        )
        _legacy_task(context)
        context.git_baseline = {"branch": f"dbPassword={SECRET}", "commits": [{"summary": f"dbPassword={SECRET}"}]}
        payloads = _mcp_resource_event(context)
        assert SECRET not in json.dumps(payloads, default=str)
        assert "task-1" in json.dumps(payloads, default=str)
    finally:
        context.repository.close()


def test_mcp_prompts_mask_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_task(context)
        _legacy_event(context, "conflict_detected", _LEGACY_PAYLOAD)
        registered: dict[str, Any] = {}

        class _Registry:
            def prompt(self, fn: Any) -> Any:
                registered[fn.__name__] = fn
                return fn

        register_prompts(_Registry(), context)
        outputs = [
            registered["resume_project"]().messages[0].content.text,
            registered["task_handoff"]("task-1", "agent-a").messages[0].content.text,
            registered["investigate_conflict"](str(context.active_session.id)).messages[0].content.text,
        ]
        assert all(SECRET not in text for text in outputs)
        assert "task-1" in outputs[1] or "task-1" in outputs[0]
    finally:
        context.repository.close()


@contextlib.contextmanager
def _dashboard_server(tmp_path: Path, context: Any):
    old = (
        DashboardHandler.repo,
        DashboardHandler.auth_token,
        DashboardHandler.allowed_origins,
        DashboardHandler.db_path,
    )
    DashboardHandler.repo = context.repository
    DashboardHandler.auth_token = "test-token"
    DashboardHandler.allowed_origins = set()
    DashboardHandler.db_path = tmp_path / "allbrain.db"
    server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        (
            DashboardHandler.repo,
            DashboardHandler.auth_token,
            DashboardHandler.allowed_origins,
            DashboardHandler.db_path,
        ) = old


def _dashboard_get(port: int, path: str) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request("GET", path, headers={"Authorization": "Bearer test-token"})
    response = connection.getresponse()
    text = response.read().decode()
    connection.close()
    assert response.status == 200, text
    return text


def test_dashboard_endpoints_mask_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_event(context)
        _legacy_task(context)
        context.repository.collab.create_approval(
            context.project_path,
            requested_by="agent-a",
            action="deploy",
            summary="ordinary summary",
            details={"note": "ordinary"},
        )
        project = context.repository.get_project_by_path(context.project_path)
        assert project is not None and project.id is not None
        with open_session(context.repository.engine) as db:
            approval = db.get(
                ApprovalCheckpointRecord, context.repository.collab.list_approvals(context.project_path)[0]["id"]
            )
            assert approval is not None
            approval.summary = f"dbPassword={SECRET}"
            approval.details_json = json.dumps({"password": SECRET, "note": f"dbPassword={SECRET}"})
            db.add(approval)
            db.commit()
        project_query = urllib.parse.quote(str(context.project_path))
        outputs: list[str] = []
        with _dashboard_server(tmp_path, context) as port:
            for endpoint in ("events", "tasks", "approvals"):
                outputs.append(_dashboard_get(port, f"/api/{endpoint}?project={project_query}"))
        assert all(SECRET not in text for text in outputs)
        assert "task-1" in outputs[1]
    finally:
        context.repository.close()


def test_cli_events_output_masks_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_event(context, agent_id=f"dbPassword={SECRET}")
        db_file = tmp_path / "allbrain.db"
        for extra in (["--json"], []):
            result = runner.invoke(
                cli_main.app,
                ["events", "--project", context.project_path, "--db-path", str(db_file), *extra],
            )
            assert result.exit_code == 0, result.output
            assert SECRET not in result.output
    finally:
        context.repository.close()


def test_cli_export_stays_raw_for_backup(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_event(context)
        project = context.repository.get_project_by_path(context.project_path)
        assert project is not None and project.id is not None
        with open_write_session(context.repository.engine) as db:
            db.add(
                MemoryRecord(
                    id="mem-legacy",
                    project_id=project.id,
                    scope="project",
                    kind="note",
                    title=f"dbPassword={SECRET}",
                    content=json.dumps({"password": SECRET}),
                )
            )
            db.commit()
        output = tmp_path / "export.jsonl"
        result = runner.invoke(
            cli_main.app,
            [
                "export",
                "--output",
                str(output),
                "--project",
                context.project_path,
                "--db-path",
                str(tmp_path / "allbrain.db"),
            ],
        )
        assert result.exit_code == 0, result.output
        exported = output.read_text(encoding="utf-8")
        assert SECRET in exported
        assert "mem-legacy" in exported
    finally:
        context.repository.close()


def _claude_hook(db_file: Path, args: list[str], payload: dict[str, Any]) -> dict[str, Any]:
    result = runner.invoke(
        cli_main.app,
        ["hook", *args, "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_claude_hook_session_start_masks_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_task(context)
        db_file = tmp_path / "allbrain.db"
        result = _claude_hook(
            db_file,
            ["session-start"],
            {"session_id": "sess-a", "cwd": context.project_path, "hook_event_name": "SessionStart"},
        )
        text = json.dumps(result)
        assert SECRET not in text
        assert "task-1" in text
    finally:
        context.repository.close()


def test_claude_hook_pre_edit_warning_masks_legacy_secret(tmp_path: Path) -> None:
    db_file = tmp_path / "coord.db"
    project = tmp_path / "proj"
    project.mkdir()

    def start_payload(sid: str) -> dict[str, Any]:
        return {"session_id": sid, "cwd": str(project), "hook_event_name": "SessionStart"}

    _claude_hook(db_file, ["session-start"], start_payload("sess-a"))
    _claude_hook(db_file, ["session-start"], start_payload("sess-b"))
    _claude_hook(
        db_file,
        ["post-tool"],
        {
            "session_id": "sess-a",
            "cwd": str(project),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(project / "parser.py")},
            "tool_response": {"success": True},
        },
    )
    engine = create_engine_for_path(db_file)
    try:
        with open_session(engine) as db:
            row = db.exec(select(Event).where(Event.type == "file_modified").order_by(Event.created_at.desc())).first()
            assert row is not None
            row.file_path = f"dbPassword={SECRET}.txt"
            db.add(row)
            db.commit()
    finally:
        engine.dispose()
    result = _claude_hook(
        db_file,
        ["pre-edit"],
        {
            "session_id": "sess-b",
            "cwd": str(project),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(project / "README.md")},
            "tool_response": {"success": True},
        },
    )
    text = json.dumps(result)
    assert "additionalContext" in text
    assert SECRET not in text


def test_claude_hook_lock_denial_masks_quoted_legacy_secret(tmp_path: Path) -> None:
    db_file = tmp_path / "coord.db"
    project = tmp_path / "proj"
    project.mkdir()
    _claude_hook(
        db_file, ["session-start"], {"session_id": "s1", "cwd": str(project), "hook_event_name": "SessionStart"}
    )
    engine = create_engine_for_path(db_file)
    try:
        repo = BrainRepository(engine, owns_engine=False)
        repo.collab.claim_paths(project_path=project, owner_agent="other", paths=["a.py"])
        with open_write_session(engine) as db:
            lock = db.exec(select(PathLockRecord)).one()
            lock.owner_agent = f'agent dbPassword="{SECRET}"'
            db.add(lock)
            db.commit()
    finally:
        engine.dispose()
    result = _claude_hook(
        db_file,
        ["pre-edit"],
        {
            "session_id": "s1",
            "cwd": str(project),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(project / "a.py")},
        },
    )
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "a.py" in json.dumps(result)
    assert SECRET not in json.dumps(result)


def test_commit_detail_masks_legacy_secret() -> None:
    result = _commit_detail(
        "abc123",
        f"dbPassword={SECRET}",
        json.dumps({"password": SECRET}),
        "2026-01-01T00:00:00+00:00",
        False,
        ["a.py"],
        1,
        0,
    )
    assert SECRET not in json.dumps(result)


def test_wait_for_events_direct_reader_masks_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        _legacy_event(context)
        result = context.repository.collab.wait_for_events(context.project_path, since_position=0, timeout_seconds=0.0)
        assert SECRET not in json.dumps(result)
    finally:
        context.repository.close()


def test_project_resume_resource_masks_legacy_secret_in_project_path(tmp_path: Path) -> None:
    db_file = tmp_path / "allbrain.db"
    project = tmp_path / f"proj_dbPassword={SECRET}"
    project.mkdir()
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        sess = repo.create_session(project, "agent-a")
        context = BrainContext(repository=repo, project_path=str(project), active_session=sess, agent_name="agent-a")
        result = _project_resume(context)
        assert result["ok"] is True
        assert SECRET not in json.dumps(result, default=str)
        assert "proj_dbPassword" in result["project_path"]
    finally:
        repo.close()


def test_plain_hook_neutral_answer_masks_legacy_secret_in_project_path(tmp_path: Path) -> None:
    secret_project = tmp_path / f"proj_dbPassword={SECRET}"
    secret_project.mkdir()
    bad_db = tmp_path / "bad.db"
    bad_db.write_bytes(b"not a sqlite database")
    result = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--project", str(secret_project), "--db-path", str(bad_db)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["skipped"] is True
    assert payload["event"] == "session-start"
    assert SECRET not in result.stdout
    assert SECRET not in result.stderr


def test_message_and_approval_readers_mask_legacy_secret(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        message = context.repository.collab.send_message(
            context.project_path,
            from_agent="sender",
            to_agent=context.agent_name,
            body="ordinary body",
        )
        approval = context.repository.collab.create_approval(
            context.project_path,
            requested_by="sender",
            action="deploy",
            summary="ordinary summary",
        )
        with open_session(context.repository.engine) as db:
            msg = db.get(AgentMessageRecord, message["id"])
            assert msg is not None
            msg.body = f"dbPassword={SECRET}"
            msg.subject = json.dumps({"password": SECRET})
            db.add(msg)
            appr = db.get(ApprovalCheckpointRecord, approval["id"])
            assert appr is not None
            appr.summary = f"dbPassword={SECRET}"
            appr.details_json = json.dumps({"password": SECRET})
            db.add(appr)
            db.commit()
        inbox = context.repository.collab.read_inbox(context.project_path, agent_id=context.agent_name)
        approvals = context.repository.collab.list_approvals(context.project_path)
        assert SECRET not in json.dumps({"inbox": inbox, "approvals": approvals})
    finally:
        context.repository.close()
