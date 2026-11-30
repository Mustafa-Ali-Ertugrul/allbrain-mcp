"""Focused tests for orchestrator MCP annotations and decision-pipeline behavior."""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.events import EventType
from allbrain.server import create_mcp_server
from allbrain.server.tools.orchestrator import (
    orchestrate_project_impl,
    run_decision_pipeline_impl,
)
from allbrain.server.tools.tasks import create_task_impl
from tests._helpers import make_context


def _event_count(context) -> int:
    return len(
        context.repository.list_events(
            project_path=context.project_path, limit=10000
        )
    )


def _tool_call_event_count(context) -> int:
    return sum(
        1
        for event in context.repository.list_events(
            project_path=context.project_path, limit=10000
        )
        if event.type == "tool_call"
    )


@pytest.mark.anyio
async def test_orchestrate_project_has_readonly_annotation(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="full")
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert "orchestrate_project" in tools
        assert tools["orchestrate_project"].annotations is not None
        assert tools["orchestrate_project"].annotations.readOnlyHint is True
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_run_decision_pipeline_has_not_readonly_annotation(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="full")
        tools = {tool.name: tool for tool in await server.list_tools()}
        assert "run_decision_pipeline" in tools
        assert tools["run_decision_pipeline"].annotations is not None
        assert tools["run_decision_pipeline"].annotations.readOnlyHint is False
    finally:
        context.repository.close()


def test_event_only_appends_task_and_decision_events_without_enqueue(
    tmp_path: Path,
) -> None:
    context = make_context(tmp_path)
    before = _event_count(context)
    result = run_decision_pipeline_impl(
        context,
        objective={"goal": "verify event_only behavior", "priority": 2},
        execute_mode="event_only",
        limit=200,
    )
    assert result.ok is True, result.error
    payload = result.data or {}
    assert payload.get("queue") is None
    after = _event_count(context)
    assert after > before
    types = {
        event.type
        for event in context.repository.list_events(
            project_path=context.project_path, limit=10000
        )
    }
    assert EventType.PIPELINE_RUN_STARTED.value in types
    assert any(
        t in types
        for t in (
            EventType.TASK_ASSIGNED.value,
            EventType.SELECTION_DECISION.value,
        )
    )


def test_simulate_before_execute_is_not_dry_run(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    before = _event_count(context)
    result = run_decision_pipeline_impl(
        context,
        objective={"goal": "simulate before execute", "priority": 1},
        execute_mode="event_only",
        simulate_before_execute=True,
        limit=200,
    )
    assert result.ok is True, result.error
    after = _event_count(context)
    assert after > before


def test_readonly_tool_still_writes_telemetry(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    create_task_impl(context, goal="telemetry task", kind="testing")
    before = _tool_call_event_count(context)
    result = orchestrate_project_impl(context, limit=100, include_git=False)
    assert result.ok is True, result.error
    after = _tool_call_event_count(context)
    assert after > before
