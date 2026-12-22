"""Regression coverage for orchestrate_project on a project with no tasks.

The snapshot-empty path used to reach ``_events.load_task_projection`` with a
``{}`` task projection and then ``KeyError: 'agent_queue'`` inside
``OrchestratedResumeEngine.build_from_task_state``. The MCP surface reported
that as ``internal_error`` while ``use_snapshot=False`` worked.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.domains.memory.resume.orchestrated import OrchestratedResumeEngine
from allbrain.server import create_mcp_server
from allbrain.server.tools.orchestrator import orchestrate_project_impl
from allbrain.server.tools.tasks import assign_task_impl, create_task_impl
from tests._helpers import make_context


@pytest.mark.anyio
async def test_mcp_orchestrate_project_on_task_free_project_returns_ok(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="full")
        assert "orchestrate_project" in {tool.name for tool in await server.list_tools()}

        result = await server.call_tool("orchestrate_project", {"detail": "slim", "use_snapshot": True})
        payload = getattr(result, "structuredContent", None) or {}
        if "ok" not in payload and getattr(result, "content", None):
            import json

            payload = json.loads(result.content[0].text)

        assert payload["ok"] is True, payload.get("error")
        assert payload["data"]["open_task_count"] == 0
        assert payload["data"]["completed_task_count"] == 0
        assert payload["data"]["deleted_task_count"] == 0
        assert payload["data"]["open_tasks"] == []
        assert payload["data"]["agent_queue"] == {}
        assert payload["data"]["decision_view"]["required_action"] == "none"
    finally:
        context.repository.close()


def test_impl_on_task_free_project_with_snapshot_returns_empty_schema(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = orchestrate_project_impl(context, detail="full", include_git=False, use_snapshot=True)

    assert result.ok is True, result.error
    data = result.data
    assert data["task_view"]["tasks"] == {}
    assert data["task_view"]["open_task_ids"] == []
    assert data["task_view"]["completed_task_ids"] == []
    assert data["task_view"]["deleted_task_ids"] == []
    assert data["task_view"]["agent_queue"] == {}
    assert data["assignment_view"] == {
        "agent_queue": {},
        "agent_queue_task_count": 0,
        "agent_queue_invalid_task_count": 0,
        "agent_queue_scope": "open_tasks_with_owner",
    }
    assert data["handoff_view"] == {"handoffs": [], "count": 0}
    assert data["task_graph"] == {
        "nodes": [],
        "edges": [],
        "handoff_edges": [],
        "dangling_edges": [],
        "dangling_edge_count": 0,
    }
    assert data["decision_view"]["required_action"] == "none"
    assert data["decision_view"]["next_step"] == "no active task"
    assert data["global_view"]["orchestrator_snapshot_used"] is True


def test_impl_on_task_free_project_matches_replay_path(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    with_snapshot = orchestrate_project_impl(context, detail="full", include_git=False, use_snapshot=True)
    without_snapshot = orchestrate_project_impl(context, detail="full", include_git=False, use_snapshot=False)

    assert with_snapshot.ok is True, with_snapshot.error
    assert without_snapshot.ok is True, without_snapshot.error
    assert with_snapshot.data["task_view"] == without_snapshot.data["task_view"]
    assert with_snapshot.data["assignment_view"] == without_snapshot.data["assignment_view"]
    assert with_snapshot.data["handoff_view"] == without_snapshot.data["handoff_view"]


def test_impl_on_project_with_tasks_still_returns_owned_queue(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    created = create_task_impl(context, goal="real task", kind="implementation", priority=4)
    assert created.ok is True, created.error
    task_id = created.data["payload"]["task_id"]

    assert assign_task_impl(context, task_id=task_id, agent_id="codex").ok is True

    result = orchestrate_project_impl(context, detail="full", include_git=False, use_snapshot=True)
    assert result.ok is True, result.error
    assert result.data["task_view"]["open_task_ids"] == [task_id]
    assert result.data["assignment_view"] == {
        "agent_queue": {"codex": [task_id]},
        "agent_queue_task_count": 1,
        "agent_queue_invalid_task_count": 0,
        "agent_queue_scope": "open_tasks_with_owner",
    }
    assert result.data["decision_view"]["required_action"] == "continue"


def test_build_from_task_state_accepts_incomplete_projection(tmp_path: Path) -> None:
    engine = OrchestratedResumeEngine()
    built = engine.build_from_task_state(task_state={"tasks": {}, "agent_queue": {}}, base={}, metrics={})

    assert built["assignment_view"] == {"agent_queue": {}}
    assert built["handoff_view"] == {"handoffs": [], "count": 0}
    assert built["task_graph"] == {"nodes": [], "edges": []}
    assert built["decision_view"]["required_action"] == "none"
