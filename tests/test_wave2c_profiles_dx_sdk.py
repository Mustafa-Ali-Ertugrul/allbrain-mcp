"""Synchronous unit and contract tests for Wave 2C: Profiles, DX, and SDK.

Covers:
- FastMCP server instructions
- Tool profile registrations ("coding", "research", completeness checks)
- Lightweight git_info (status, context, diff, head, include_diff toggle)
- Context bomb mitigations (slim intent resume, deduplicated full resume,
  conflict capping, observability span deduplication, concise system metrics,
  UI replay empty state stripping, intent/contradiction caps)
- Richer MCP resources and real git branch in session lifecycle
- SDK ContextPackResult dual-format model validation
"""

from __future__ import annotations

import unittest.mock as mock
from pathlib import Path
from typing import Any

from allbrain_sdk.models import ContextPackResult

from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.server.app import _build_instructions, create_mcp_server
from allbrain.server.lifecycle_session import ensure_session_started
from allbrain.server.resources import (
    _events_schema,
    _git_fingerprint,
    _project_resume,
    _session_summary,
)
from allbrain.server.tools import (
    CODING_TOOL_NAMES,
    CORE_TOOL_NAMES,
    MINIMAL_TOOL_NAMES,
    RESEARCH_TOOL_NAMES,
    register_all_tools,
)
from allbrain.server.tools.context_pack import get_context_pack_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.git import git_info_impl
from allbrain.server.tools.intents import detect_contradictions_impl, extract_intents_impl
from allbrain.server.tools.observability import (
    get_observability_dashboard_impl,
    get_system_metrics_impl,
    get_workflow_trace_impl,
)
from allbrain.server.tools.projections import slim_resume_view
from allbrain.server.tools.snapshots import (
    create_snapshot_impl,
    resume_project_impl,
    resume_with_intent_impl,
)
from allbrain.server.tools.ui import get_ui_replay_view_impl
from tests._helpers import make_context


def _make_dummy_mcp() -> Any:
    mcp = mock.MagicMock()
    mcp.tool = lambda fn=None, **kw: (lambda f: f) if fn is None else fn
    return mcp


# ─────────────────────────────────────────────────────────────────────────────
# 1. FastMCP Server Instructions
# ─────────────────────────────────────────────────────────────────────────────


def test_fastmcp_instructions_content(tmp_path: Path) -> None:
    coding_instr = _build_instructions("coding")
    assert "get_context_pack" in coding_instr
    assert "remember" in coding_instr
    assert "claim_paths" in coding_instr
    assert "send_message" in coding_instr
    assert "allbrain://schema/events" in coding_instr
    assert (
        "`retrieve_memory` compares words: if the notes may be in another language than the question, "
        "write the question in both languages in one query."
    ) in coding_instr

    ctx = make_context(tmp_path)
    server = create_mcp_server(ctx, tool_profile="coding")
    assert server.instructions == coding_instr


# ─────────────────────────────────────────────────────────────────────────────
# 2. Tool Profiles & Completeness
# ─────────────────────────────────────────────────────────────────────────────


def test_tool_profiles_coding_and_research(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    mcp = _make_dummy_mcp()

    coding_tools = register_all_tools(mcp, ctx, tool_profile="coding")
    assert coding_tools == CODING_TOOL_NAMES
    assert len(coding_tools) == 29

    research_tools = register_all_tools(mcp, ctx, tool_profile="research")
    assert research_tools == RESEARCH_TOOL_NAMES
    assert len(research_tools) == 24

    core_tools = register_all_tools(mcp, ctx, tool_profile="core")
    assert core_tools == CORE_TOOL_NAMES
    assert len(core_tools) == 11

    minimal_tools = register_all_tools(mcp, ctx, tool_profile="minimal")
    assert minimal_tools == MINIMAL_TOOL_NAMES
    assert len(minimal_tools) == 3

    full_tools = register_all_tools(mcp, ctx, tool_profile="full")
    assert len(full_tools) == 74


# ─────────────────────────────────────────────────────────────────────────────
# 3. Lightweight Git Info & GitBrain
# ─────────────────────────────────────────────────────────────────────────────


def test_git_info_slim_and_diff(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    res_status = git_info_impl(ctx, info_type="status", include_diff=False)
    assert res_status.ok
    assert "status" in res_status.data
    assert "diff" not in res_status.data["status"]

    res_context = git_info_impl(ctx, info_type="context", include_diff=False)
    assert res_context.ok
    assert "context" in res_context.data
    assert "diff" not in res_context.data["context"]

    res_diff = git_info_impl(ctx, info_type="diff")
    assert res_diff.ok
    assert "diff" in res_diff.data

    brain = GitBrain(ctx.project_path)
    ctx_data = brain.build_git_context(include_diff=False)
    assert "head" in ctx_data
    assert "diff" not in ctx_data
    assert "dirty_count" in ctx_data


# ─────────────────────────────────────────────────────────────────────────────
# 4. Context Bomb Mitigations
# ─────────────────────────────────────────────────────────────────────────────


def test_slim_resume_view_capping_and_snapshot_flag() -> None:
    payload = {
        "snapshot_used": True,
        "goal": "Build feature",
        "open_tasks": [f"task-{i}" for i in range(50)],
        "conflict_view": {
            "conflicts": [{"id": i, "file": f"f_{i}.py"} for i in range(25)],
            "count": 25,
        },
    }
    slim = slim_resume_view(payload)
    assert slim["detail"] == "slim"
    assert slim["snapshot_used"] is True
    assert len(slim["open_tasks"]) == 20
    assert len(slim["conflict_view"]["conflicts"]) == 10
    assert slim["conflict_view"]["truncated"] is True
    assert slim["conflict_view"]["total_conflicts"] == 25


def test_resume_with_intent_slim_and_full(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "wave2c"})
    res_slim = resume_with_intent_impl(ctx, detail="slim")
    assert res_slim.ok
    assert res_slim.data["detail"] == "slim"
    assert "global_state" in res_slim.data
    assert "intent_view" in res_slim.data

    res_full = resume_with_intent_impl(ctx, detail="full")
    assert res_full.ok
    assert res_full.data["detail"] == "full"


def test_resume_project_full_deduplication(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "wave2c-dedup"})
    create_snapshot_impl(ctx, force=True)
    res_full = resume_project_impl(ctx, detail="full")
    assert res_full.ok
    assert res_full.data["detail"] == "full"
    # Ensure tool_usage is not duplicated in global_view or merged_state
    if "tool_usage" in res_full.data:
        gview = res_full.data.get("global_view", {})
        assert "tool_usage" not in gview


def test_observability_no_span_duplication(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "obs_test"})
    dash = get_observability_dashboard_impl(ctx, include_exports=False)
    assert dash.ok
    assert "exports" not in dash.data

    trace = get_workflow_trace_impl(ctx, include_exports=False)
    assert trace.ok
    assert "exports" not in trace.data


def test_system_metrics_concise(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "metrics_test"})
    res = get_system_metrics_impl(ctx)
    assert res.ok
    assert "dashboard_metrics" in res.data
    assert "system" in res.data
    assert "reliability" in res.data
    assert "observability_dashboard" not in res.data


def test_ui_replay_view_strips_empty_state_keys(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "ui_test"})
    res = get_ui_replay_view_impl(ctx)
    assert res.ok
    assert "frames" in res.data
    for frame in res.data["frames"]:
        state = frame.get("state", {})
        for val in state.values():
            assert val != {}
            assert val != []


def test_intents_and_contradictions_caps(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    for i in range(15):
        save_event_impl(ctx, type="task_started", payload={"task": f"task-{i}"})
    intents = extract_intents_impl(ctx, max_items=5)
    assert intents.ok
    assert len(intents.data["intents"]) <= 5
    assert "total_count" in intents.data

    contras = detect_contradictions_impl(ctx, max_items=5)
    assert contras.ok
    assert len(contras.data["contradictions"]) <= 5
    assert "total_count" in contras.data


# ─────────────────────────────────────────────────────────────────────────────
# 5. Richer Resources & Session Lifecycle Git Branch
# ─────────────────────────────────────────────────────────────────────────────


def test_resources_enrichment(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "res_enrich"})

    proj = _project_resume(ctx)
    assert proj["ok"] is True
    assert "active_lock_count" in proj
    assert "pending_approval_count" in proj
    assert "latest_event_at" in proj

    schema = _events_schema()
    assert schema["ok"] is True
    assert "lifecycle" in schema["event_groups"]
    assert "remember_kinds" in schema
    assert "scopes" in schema

    fp_res = _git_fingerprint(ctx)
    assert fp_res["ok"] is True


def test_session_summary_resource_enrichment(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    session = ctx.ensure_active_session()
    save_event_impl(
        ctx,
        type="session_summary",
        payload={
            "session_id": session.id,
            "goals": ["Build DX"],
            "files": ["app.py"],
            "errors": [],
            "task_ids": [1],
            "close_reason": "completed",
        },
    )
    summary = _session_summary(ctx, session.id)
    assert summary["ok"] is True
    assert summary["goals"] == ["Build DX"]
    assert summary["files"] == ["app.py"]
    assert summary["close_reason"] == "completed"


def test_lifecycle_session_real_git_branch(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    with mock.patch("allbrain.domains.memory.gitbrain.parser.GitBrain") as mock_git:
        mock_git.return_value.build_fingerprint.return_value = {
            "branch": "feature/wave2c",
            "is_repo": True,
        }
        ensure_session_started(ctx)
        events = ctx.repository.list_events(project_path=ctx.project_path)
        session_starts = [e for e in events if e.type == "session_started"]
        assert len(session_starts) >= 1
        assert session_starts[0].branch == "feature/wave2c"


# ─────────────────────────────────────────────────────────────────────────────
# 6. SDK Model Live Parity & Compatibility
# ─────────────────────────────────────────────────────────────────────────────


def test_context_pack_result_validates_live_server_output(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    save_event_impl(ctx, type="task_started", payload={"task": "sdk_parity"})
    pack_res = get_context_pack_impl(ctx)
    assert pack_res.ok

    validated = ContextPackResult.model_validate(pack_res.data)
    assert isinstance(validated.project, dict)
    assert isinstance(validated.sessions, dict)
    assert isinstance(validated.memory, dict)
    assert isinstance(validated.recent_events, list)


def test_context_pack_result_validates_legacy_shape() -> None:
    legacy_data = {
        "project_resume": {"open_tasks": []},
        "sessions": [{"id": 1, "agent": "worker"}],
        "memory": [{"content": "fact"}],
        "recent_events": [],
    }
    validated = ContextPackResult.model_validate(legacy_data)
    assert validated.project_resume == {"open_tasks": []}
    assert len(validated.sessions) == 1
    assert len(validated.memory) == 1
