"""Comprehensive synchronous tests for Wave 2D:
- Lightweight Python AST symbol index
- IDE lifecycle hook installer & tool profile wiring
- CLI extensions (--database-url, export/import, hook lifecycle)
- Interactive authenticated web dashboard GET/POST endpoints & real agent statuses
"""

from __future__ import annotations

import http.client
import io
import json
import urllib.parse
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session as DbSession
from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.domains.analysis.graph.symbol_index import extract_python_symbols
from allbrain.domains.memory.ui.dashboard_server import (
    _HTML_PAGE,
    DashboardHandler,
    start_dashboard,
)
from allbrain.events import EventType
from allbrain.install import allbrain_server, install_client, install_hooks
from allbrain.models.entities import Session as SessionModel
from allbrain.models.entities import utc_now
from allbrain.security.quarantine import mark_quarantined
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

runner = CliRunner()


# =========================================================================
# 1. Lightweight Python AST Symbol Index
# =========================================================================


def test_extract_python_symbols_classes_functions_and_imports(tmp_path: Path) -> None:
    sample = tmp_path / "module.py"
    sample.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from . import helper\n\n"
        "class Worker:\n"
        "    def run(self) -> None:\n"
        "        pass\n"
        "    async def fetch(self) -> int:\n"
        "        return 1\n\n"
        "def sync_fn(x: int) -> int:\n"
        "    return x + 1\n\n"
        "async def async_fn() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )

    result = extract_python_symbols(sample)
    assert "error" not in result
    assert result["truncated"] is False
    assert result["imports"] == [".helper", "os", "pathlib"]
    assert len(result["classes"]) == 1
    cls = result["classes"][0]
    assert cls["name"] == "Worker"
    assert cls["lineno"] == 5
    assert [m["name"] for m in cls["methods"]] == ["run", "fetch"]
    assert [m["is_async"] for m in cls["methods"]] == [False, True]
    assert [f["name"] for f in result["functions"]] == ["sync_fn", "async_fn"]
    assert [f["is_async"] for f in result["functions"]] == [False, True]


def test_extract_python_symbols_handles_errors_and_truncation(tmp_path: Path) -> None:
    non_py = tmp_path / "notes.md"
    non_py.write_text("# hello\n", encoding="utf-8")
    res_non_py = extract_python_symbols(non_py)
    assert res_non_py["classes"] == []
    assert "error" in res_non_py

    res_missing = extract_python_symbols(tmp_path / "does_not_exist.py")
    assert res_missing["functions"] == []
    assert "error" in res_missing

    bad_py = tmp_path / "broken.py"
    bad_py.write_text("def broken(:\n    pass\n", encoding="utf-8")
    res_syntax = extract_python_symbols(bad_py)
    assert res_syntax["classes"] == []
    assert "error" in res_syntax

    big_py = tmp_path / "big.py"
    big_py.write_text("def first():\n    return 1\n" + ("# filler line\n" * 40) + "def last():\n    return 2\n")
    res_trunc = extract_python_symbols(big_py, max_bytes=80)
    assert res_trunc["truncated"] is True
    assert [f["name"] for f in res_trunc["functions"]] == ["first"]


# =========================================================================
# 2. IDE Lifecycle Hook Installer & Tool Profile Wiring
# =========================================================================


def test_allbrain_server_tool_profile_default_and_explicit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = tmp_path / "proj"
    db = tmp_path / "brain.db"

    default_entry = allbrain_server(repo, project, "claude-code", db)
    assert "--tool-profile" not in default_entry["args"]

    profiled_entry = allbrain_server(repo, project, "claude-code", db, tool_profile="coding")
    idx = profiled_entry["args"].index("--tool-profile")
    assert profiled_entry["args"][idx + 1] == "coding"


def test_install_client_forwards_tool_profile(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    project = tmp_path / "proj"
    project.mkdir()
    db = tmp_path / "shared.db"

    install_client("claude", repo, project, False, False, force=True, db_path=db, tool_profile="coding")
    mcp_cfg = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    args = mcp_cfg["mcpServers"]["allbrain"]["args"]
    assert args[args.index("--tool-profile") + 1] == "coding"

    install_client("codex", repo, project, False, False, force=True, db_path=db, tool_profile="research")
    codex_toml = (project / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert '"--tool-profile"' in codex_toml
    assert '"research"' in codex_toml


def test_install_hooks_claude_backup_merge_and_idempotency(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    original = {
        "permissions": {"allow": ["Read"]},
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]},
            ]
        },
    }
    settings_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

    first = install_hooks("claude-code", project, force=True)
    assert first["installed"] is True
    backup_path = project / ".claude" / "settings.json.bak"
    assert backup_path.exists()
    assert json.loads(backup_path.read_text(encoding="utf-8")) == original

    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged["permissions"] == {"allow": ["Read"]}
    assert set(merged["hooks"].keys()) >= {"SessionStart", "PreToolUse", "PostToolUse", "Stop", "SessionEnd"}
    # Existing user hook preserved alongside AllBrain hook
    assert len(merged["hooks"]["PreToolUse"]) == 2
    assert any("echo user-hook" in json.dumps(item) for item in merged["hooks"]["PreToolUse"])
    assert any("allbrain hook pre-edit --claude" in json.dumps(item) for item in merged["hooks"]["PreToolUse"])
    assert any("allbrain hook session-start --claude" in json.dumps(item) for item in merged["hooks"]["SessionStart"])
    assert any("allbrain hook post-tool --claude" in json.dumps(item) for item in merged["hooks"]["PostToolUse"])
    assert any("allbrain hook stop --claude" in json.dumps(item) for item in merged["hooks"]["Stop"])
    assert any("allbrain hook session-end --claude" in json.dumps(item) for item in merged["hooks"]["SessionEnd"])
    assert merged["hooks"]["PreToolUse"][-1]["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    assert merged["hooks"]["PostToolUse"][0]["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"

    # Idempotent on second call: no duplicate AllBrain entries
    second = install_hooks("claude", project, force=True)
    assert second["installed"] is True
    merged_again = json.loads(settings_path.read_text(encoding="utf-8"))
    assert len(merged_again["hooks"]["PreToolUse"]) == 2
    assert len(merged_again["hooks"]["SessionStart"]) == 1
    assert len(merged_again["hooks"]["PostToolUse"]) == 1
    assert len(merged_again["hooks"]["Stop"]) == 1
    assert len(merged_again["hooks"]["SessionEnd"]) == 1


def test_install_hooks_cursor_and_codex_templates_do_not_clobber(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    cursor_cfg = project / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text('{"mcpServers": {"custom": {}}}\n', encoding="utf-8")

    res_cursor = install_hooks("cursor", project, db_path=tmp_path / "shared.db")
    res_codex = install_hooks("codex", project)

    assert res_cursor["template"] is True
    assert res_codex["template"] is True
    assert Path(res_cursor["path"]) == project / ".allbrain" / "hooks" / "cursor-hooks.json"
    assert Path(res_codex["path"]) == project / ".allbrain" / "hooks" / "codex-hooks.json"
    # Existing user config untouched
    assert json.loads(cursor_cfg.read_text(encoding="utf-8")) == {"mcpServers": {"custom": {}}}
    tpl = json.loads(Path(res_cursor["path"]).read_text(encoding="utf-8"))
    assert "allbrain hook pre-edit" in tpl["hooks"]["pre-edit"]


def test_cli_install_forwards_tool_profile_and_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    project = tmp_path / "proj"
    project.mkdir()
    db = tmp_path / "shared.db"
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/uv" if name == "uv" else None)

    res = runner.invoke(
        cli_main.app,
        [
            "install",
            "--claude",
            "--project",
            str(project),
            "--db-path",
            str(db),
            "--tool-profile",
            "coding",
            "--hooks",
            "--force",
        ],
    )
    assert res.exit_code == 0, res.output
    mcp_cfg = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert "--tool-profile" in mcp_cfg["mcpServers"]["allbrain"]["args"]
    assert (project / ".claude" / "settings.json").exists()


# =========================================================================
# 3. CLI Extensions: --database-url, export/import, hook
# =========================================================================


def test_cli_database_url_on_status_doctor_start_and_ui(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "url_test.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    project = tmp_path / "proj"
    project.mkdir()

    # Seed DB via sqlite engine
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    sess = repo.create_session(project, "codex")
    repo.append_event(
        project_path=project,
        session_id=sess.id or 0,
        type="goal_set",
        source="test",
        payload={"goal": "verify database url"},
        agent_id="codex",
    )
    repo.close()

    # status --database-url
    res_status = runner.invoke(
        cli_main.app,
        ["status", "--project", str(project), "--database-url", db_url, "--json"],
    )
    assert res_status.exit_code == 0, res_status.output
    status_data = json.loads(res_status.output or res_status.stderr)
    assert status_data["events"] == 1
    assert status_data["sessions"] == 1

    # doctor --database-url
    res_doctor = runner.invoke(
        cli_main.app,
        ["doctor", "--project", str(project), "--database-url", db_url],
    )
    assert res_doctor.exit_code == 0, res_doctor.output
    assert "All checks passed." in (res_doctor.output or res_doctor.stderr)

    # start --database-url
    captured_start: dict[str, Any] = {}

    def fake_run_mcp_server(
        project: Path,
        agent: str,
        db_path: Path | None,
        tool_profile: str = "full",
        database_url: str | None = None,
    ) -> None:
        captured_start["database_url"] = database_url
        captured_start["tool_profile"] = tool_profile

    monkeypatch.setattr(cli_main, "run_mcp_server", fake_run_mcp_server)
    res_start = runner.invoke(
        cli_main.app,
        ["start", "--project", str(project), "--database-url", db_url, "--tool-profile", "coding"],
    )
    assert res_start.exit_code == 0
    assert captured_start == {"database_url": db_url, "tool_profile": "coding"}

    # ui --database-url
    captured_ui: dict[str, Any] = {}

    def fake_start_dashboard(
        host: str = "127.0.0.1",
        port: int = 8080,
        db_path: Path | None = None,
        database_url: str | None = None,
    ) -> None:
        captured_ui["database_url"] = database_url

    monkeypatch.setattr("allbrain.domains.memory.ui.dashboard_server.start_dashboard", fake_start_dashboard)
    res_ui = runner.invoke(cli_main.app, ["ui", "--database-url", db_url])
    assert res_ui.exit_code == 0
    assert captured_ui["database_url"] == db_url


def test_cli_export_and_import_round_trip(tmp_path: Path) -> None:
    src_db = tmp_path / "src.db"
    dst_db = tmp_path / "dst.db"
    proj_src = tmp_path / "proj_src"
    proj_dst = tmp_path / "proj_dst"
    proj_src.mkdir()
    proj_dst.mkdir()

    engine = create_engine_for_path(src_db)
    init_db(engine)
    repo = BrainRepository(engine)
    sess = repo.create_session(proj_src, "claude-code")
    repo.append_event(
        project_path=proj_src,
        session_id=sess.id or 0,
        type="goal_set",
        source="test",
        payload={"goal": "export me"},
        agent_id="claude-code",
    )
    repo.memories.create_memory(
        proj_src,
        kind="decision",
        title="Use JSONL export",
        content="Portable project backup format",
    )
    repo.close()

    jsonl_path = tmp_path / "backup.jsonl"
    res_exp = runner.invoke(
        cli_main.app,
        ["export", "--output", str(jsonl_path), "--project", str(proj_src), "--db-path", str(src_db)],
    )
    assert res_exp.exit_code == 0, res_exp.output
    exp_summary = json.loads(res_exp.output or res_exp.stderr)
    assert exp_summary["exported_events"] == 1
    assert exp_summary["exported_memories"] == 1

    res_imp = runner.invoke(
        cli_main.app,
        ["import", str(jsonl_path), "--project", str(proj_dst), "--db-path", str(dst_db)],
    )
    assert res_imp.exit_code == 0, res_imp.output
    imp_summary = json.loads(res_imp.output or res_imp.stderr)
    assert imp_summary["imported_events"] == 1
    assert imp_summary["imported_memories"] == 1

    # Export with --no-memories omits memories
    jsonl_no_mem = tmp_path / "no_mem.jsonl"
    res_exp_no_mem = runner.invoke(
        cli_main.app,
        [
            "export",
            "--output",
            str(jsonl_no_mem),
            "--project",
            str(proj_src),
            "--db-path",
            str(src_db),
            "--no-memories",
        ],
    )
    assert res_exp_no_mem.exit_code == 0
    assert json.loads(res_exp_no_mem.output or res_exp_no_mem.stderr)["exported_memories"] == 0


def test_cli_hook_lifecycle_and_pre_edit_conflict(tmp_path: Path) -> None:
    db_file = tmp_path / "hooks.db"
    project = tmp_path / "proj"
    project.mkdir()

    # session-start creates session
    res_start = runner.invoke(
        cli_main.app,
        ["hook", "session-start", "--project", str(project), "--agent", "claude-code", "--db-path", str(db_file)],
    )
    assert res_start.exit_code == 0, res_start.output
    start_data = json.loads(res_start.stdout)
    assert start_data["ok"] is True
    assert start_data["session_id"] is not None

    # Another agent locks src/app.py
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    repo.collab.claim_paths(project, paths=["src/app.py"], owner_agent="codex", reason="editing")
    repo.close()

    # pre-edit by claude-code on locked file -> exit 2 + JSON conflict warning
    res_conflict = runner.invoke(
        cli_main.app,
        [
            "hook",
            "pre-edit",
            "--project",
            str(project),
            "--agent",
            "claude-code",
            "--file",
            "src/app.py",
            "--db-path",
            str(db_file),
        ],
    )
    assert res_conflict.exit_code == 2
    conflict_data = json.loads(res_conflict.stdout)
    assert conflict_data["conflict"] is True
    assert conflict_data["allowed"] is False
    assert conflict_data["conflicts"][0]["owner_agent"] == "codex"

    # pre-edit with Claude Code JSON payload via --json-input on same file by lock owner -> exit 0
    res_owner = runner.invoke(
        cli_main.app,
        [
            "hook",
            "pre-edit",
            "--project",
            str(project),
            "--agent",
            "codex",
            "--db-path",
            str(db_file),
            "--json-input",
            json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(project / "src" / "app.py")}}),
        ],
    )
    assert res_owner.exit_code == 0
    assert json.loads(res_owner.stdout)["allowed"] is True

    # post-tool records outcome event
    res_post = runner.invoke(
        cli_main.app,
        [
            "hook",
            "post-tool",
            "--project",
            str(project),
            "--agent",
            "claude-code",
            "--file",
            "src/other.py",
            "--db-path",
            str(db_file),
            "--json-input",
            json.dumps({"tool_name": "Edit", "ok": True, "summary": "updated helper"}),
        ],
    )
    assert res_post.exit_code == 0, res_post.output
    post_data = json.loads(res_post.stdout)
    assert post_data["recorded"] is True

    # stop closes active session and writes SESSION_SUMMARY
    res_stop = runner.invoke(
        cli_main.app,
        ["hook", "stop", "--project", str(project), "--agent", "claude-code", "--db-path", str(db_file)],
    )
    assert res_stop.exit_code == 0, res_stop.output
    stop_data = json.loads(res_stop.stdout)
    assert stop_data["closed_sessions"] == [start_data["session_id"]]
    assert stop_data["summaries_written"] == [start_data["session_id"]]

    # Verify DB state after stop
    engine = create_engine_for_path(db_file)
    repo = BrainRepository(engine)
    try:
        active_left = [
            s for s in repo.list_sessions(project_path=project, status="active") if s.agent_name == "claude-code"
        ]
        assert active_left == []
        summaries = repo.latest_session_summaries([start_data["session_id"]])
        assert start_data["session_id"] in summaries
        assert summaries[start_data["session_id"]].type == EventType.SESSION_SUMMARY.value
    finally:
        repo.close()


# =========================================================================
# 4. Interactive Authenticated Web Dashboard
# =========================================================================


class _InMemorySocket:
    def __init__(self, payload: bytes = b"") -> None:
        self._rfile = io.BytesIO(payload)
        self.sent = bytearray()

    def makefile(self, mode: str = "rb", buffering: int = -1) -> io.BytesIO:
        _ = (mode, buffering)
        return self._rfile

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _dispatch(
    method: str,
    target: str,
    *,
    token: str | None = "dash-token",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    headers: dict[str, str] = {"Host": "127.0.0.1"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    raw_body = b""
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))
    lines = [f"{method} {target} HTTP/1.1"]
    lines.extend(f"{k}: {v}" for k, v in headers.items())
    sock = _InMemorySocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + raw_body)
    server = SimpleNamespace(server_name="127.0.0.1", server_port=80)
    DashboardHandler(sock, ("127.0.0.1", 0), server)  # type: ignore[arg-type]
    resp = http.client.HTTPResponse(_InMemorySocket(bytes(sock.sent)), method=method)  # type: ignore[arg-type]
    resp.begin()
    raw_resp = resp.read()
    return resp.status, dict(resp.headers), json.loads(raw_resp.decode("utf-8"))


@pytest.fixture
def dashboard_fixture(tmp_path: Path) -> Any:
    db_file = tmp_path / "dash.db"
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    # Project A: active agent, stale agent, closed agent, task, lock, approval, quarantine
    s_active = repo.create_session(proj_a, "agent-active")
    s_stale = repo.create_session(proj_a, "agent-stale")
    s_closed = repo.create_session(proj_a, "agent-closed")
    repo.close_session(s_closed.id or 0, status="closed", reason="done")

    # Backdate s_stale heartbeat beyond 5 minutes
    with DbSession(engine) as db:
        row = db.get(SessionModel, s_stale.id)
        assert row is not None
        row.last_heartbeat_at = utc_now() - timedelta(minutes=15)
        db.add(row)
        db.commit()

    repo.append_event(
        project_path=proj_a,
        session_id=s_active.id or 0,
        type=EventType.TASK_CREATED.value,
        source="agent",
        agent_id="agent-active",
        payload={"task_id": "t-open", "goal": "Open dashboard task", "priority": 4},
    )
    repo.append_event(
        project_path=proj_a,
        session_id=s_active.id or 0,
        type=EventType.TASK_CREATED.value,
        source="agent",
        agent_id="agent-active",
        payload={"task_id": "t-done", "goal": "Done dashboard task", "priority": 3},
    )
    repo.append_event(
        project_path=proj_a,
        session_id=s_active.id or 0,
        type=EventType.TASK_COMPLETED.value,
        source="agent",
        agent_id="agent-active",
        payload={"task_id": "t-done"},
    )
    q_event = repo.append_event(
        project_path=proj_a,
        session_id=s_active.id or 0,
        type="goal_set",
        source="agent",
        agent_id="agent-active",
        payload=mark_quarantined({"description": "suspicious prompt"}),
    )
    claim_res = repo.collab.claim_paths(proj_a, paths=["src/foo.py"], owner_agent="agent-active", reason="work")
    lock_id = claim_res["acquired"][0]["id"]
    approval = repo.collab.create_approval(
        proj_a,
        requested_by="agent-active",
        action="deploy",
        summary="Deploy v2",
    )

    # Project B (newer event so default selection picks B unless ?project=A is passed)
    s_b = repo.create_session(proj_b, "agent-b")
    repo.append_event(
        project_path=proj_b,
        session_id=s_b.id or 0,
        type="goal_set",
        source="agent",
        agent_id="agent-b",
        payload={"goal": "project B"},
    )

    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    DashboardHandler.repo = repo
    DashboardHandler.auth_token = "dash-token"
    DashboardHandler.allowed_origins = {"http://allowed.example"}
    DashboardHandler.db_path = db_file
    try:
        yield SimpleNamespace(
            repo=repo,
            proj_a=str(proj_a.resolve()),
            proj_b=str(proj_b.resolve()),
            lock_id=lock_id,
            approval_id=approval["id"],
            quarantined_event_id=q_event.id,
        )
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
        repo.close()


def test_dashboard_get_routes_and_real_agent_statuses(dashboard_fixture: Any) -> None:
    # /api/projects lists both projects
    status, _, proj_data = _dispatch("GET", "/api/projects")
    assert status == 200
    paths = {p["canonical_project_path"] for p in proj_data["projects"]}
    assert {dashboard_fixture.proj_a, dashboard_fixture.proj_b} <= paths

    qa = urllib.parse.urlencode({"project": dashboard_fixture.proj_a})

    # /api/overview computes real active/stale/closed agent status
    status, _, ov = _dispatch("GET", f"/api/overview?{qa}")
    assert status == 200
    by_name = {a["name"]: a["status"] for a in ov["agents"]}
    assert by_name["agent-active"] == "active"
    assert by_name["agent-stale"] == "stale"
    assert by_name["agent-closed"] == "closed"

    # /api/tasks
    status, _, tasks = _dispatch("GET", f"/api/tasks?{qa}")
    assert status == 200
    assert [t["task_id"] for t in tasks["open_tasks"]] == ["t-open"]
    assert tasks["completed_count"] == 1
    assert isinstance(tasks["queue_counts"], dict)

    # /api/locks
    status, _, locks = _dispatch("GET", f"/api/locks?{qa}")
    assert status == 200
    assert locks["count"] == 1
    assert locks["locks"][0]["id"] == dashboard_fixture.lock_id

    # /api/approvals
    status, _, approvals = _dispatch("GET", f"/api/approvals?{qa}")
    assert status == 200
    assert approvals["count"] == 1
    assert approvals["approvals"][0]["status"] == "pending"

    # /api/quarantine
    status, _, quar = _dispatch("GET", f"/api/quarantine?{qa}")
    assert status == 200
    assert quar["count"] == 1
    assert quar["events"][0]["id"] == dashboard_fixture.quarantined_event_id


def test_dashboard_post_actions_promote_decide_release(dashboard_fixture: Any) -> None:
    qa = urllib.parse.urlencode({"project": dashboard_fixture.proj_a})

    # 1. Promote quarantined event
    status, _, promoted = _dispatch(
        "POST",
        f"/api/quarantine/promote?{qa}",
        body={"event_id": dashboard_fixture.quarantined_event_id},
    )
    assert status == 200
    assert promoted["ok"] is True
    assert promoted["promoted_event_id"] == dashboard_fixture.quarantined_event_id
    _, _, quar_after = _dispatch("GET", f"/api/quarantine?{qa}")
    assert quar_after["count"] == 0

    # 2. Decide approval
    status, _, decided = _dispatch(
        "POST",
        f"/api/approvals/decide?{qa}",
        body={"approval_id": dashboard_fixture.approval_id, "decision": "approved", "comment": "LGTM"},
    )
    assert status == 200
    assert decided["ok"] is True
    assert decided["approval"]["status"] == "approved"
    assert decided["approval"]["comment"] == "LGTM"

    # 3. Release lock
    status, _, released = _dispatch(
        "POST",
        f"/api/locks/release?{qa}",
        body={"lock_id": dashboard_fixture.lock_id},
    )
    assert status == 200
    assert released["ok"] is True
    assert released["released_count"] == 1
    _, _, locks_after = _dispatch("GET", f"/api/locks?{qa}")
    assert locks_after["count"] == 0


def test_dashboard_html_has_project_selector_and_tabs() -> None:
    assert 'id="projectSelect"' in _HTML_PAGE
    assert "showTab('overview')" in _HTML_PAGE
    assert "showTab('events')" in _HTML_PAGE
    assert "showTab('tasks-locks')" in _HTML_PAGE
    assert "showTab('approvals-quarantine')" in _HTML_PAGE
    assert "showTab('graph')" in _HTML_PAGE


def test_start_dashboard_accepts_database_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = tmp_path / "url_dash.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    captured: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, addr: tuple[str, int], handler_cls: type[DashboardHandler]) -> None:
            captured["has_repo"] = handler_cls.repo is not None
            captured["db_path"] = handler_cls.db_path

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            captured["closed"] = True

    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    monkeypatch.setattr("allbrain.domains.memory.ui.dashboard_server.HTTPServer", _FakeServer)
    try:
        start_dashboard(host="127.0.0.1", port=0, database_url=db_url)
        assert captured["has_repo"] is True
        assert captured["closed"] is True
        assert db_file.exists()
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
