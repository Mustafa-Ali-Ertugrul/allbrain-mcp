from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session as DbSession

from allbrain.domains.analysis.graph import GraphQueryEngine, WorkflowGraphBuilder
from allbrain.domains.memory.metrics import AdvancedMetrics, AgentRanking
from allbrain.domains.memory.observability import DashboardDataBuilder, ObservabilityBuilder, SpanExporter, Tracer
from allbrain.domains.memory.replay import EventReplayEngine, FailureAnalyzer
from allbrain.events import EventType
from allbrain.models.schemas import UserInputError
from allbrain.server import BrainContext
from allbrain.server.tools._tasks import observability_project_and_limit
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.observability import (
    get_system_metrics_impl,
    get_workflow_graph_impl,
    get_workflow_trace_impl,
    replay_workflow_impl,
)
from tests._helpers import make_context


def seed_trace_events(context: BrainContext) -> None:
    assert save_event_impl(
        context,
        type=EventType.TASK_CREATED.value,
        payload={"task_id": "wf1", "workflow_id": "wf1", "goal": "Build feature"},
    ).ok
    assert save_event_impl(
        context,
        type=EventType.TASK_ASSIGNED.value,
        payload={"task_id": "wf1", "workflow_id": "wf1", "agent_id": "builder", "breakdown": {}},
        agent_id="builder",
    ).ok
    assert save_event_impl(
        context,
        type=EventType.SELECTION_DECISION.value,
        payload={
            "task_id": "wf1",
            "workflow_id": "wf1",
            "agent_id": "builder",
            "total_score": 0.8,
            "breakdown": {"capability": 1.0},
        },
        agent_id="builder",
    ).ok
    assert save_event_impl(
        context,
        type=EventType.AGENT_EXECUTION_STARTED.value,
        payload={"task_id": "wf1", "workflow_id": "wf1", "node_id": "n1", "agent_id": "builder"},
        agent_id="builder",
    ).ok
    assert save_event_impl(
        context,
        type=EventType.AGENT_EXECUTION_FAILED.value,
        payload={
            "task_id": "wf1",
            "workflow_id": "wf1",
            "node_id": "n1",
            "agent_id": "builder",
            "duration_ms": 250,
            "cost_usd": 0.03,
            "error": "timeout",
        },
        agent_id="builder",
    ).ok
    assert save_event_impl(
        context,
        type=EventType.TASK_FAILED.value,
        payload={"task_id": "wf1", "workflow_id": "wf1", "reason": "timeout"},
        agent_id="builder",
    ).ok


def events(context: BrainContext):
    return context.repository.list_events(project_path=context.project_path, limit=5000)


def test_trace_builds_nested_spans_and_otel_export(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)

    spans = Tracer().build_spans(events(context))
    tree = Tracer().trace_tree(events(context))
    otel = SpanExporter().to_otel(spans)

    assert any(span.kind == "workflow" for span in spans)
    assert any(span.kind == "task" and span.parent_span_id == "workflow:wf1" for span in spans)
    assert any(span.kind == "agent_execution" and span.latency_ms == 250 for span in spans)
    assert tree["children"]["task:wf1"]
    assert otel["resourceSpans"][0]["scopeSpans"][0]["spans"]


def test_replay_is_deterministic_and_cursor_resumable(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)
    all_events = events(context)

    full = EventReplayEngine().replay(all_events)
    first = EventReplayEngine().replay(all_events, cursor=0, step_count=2)
    resumed = EventReplayEngine().replay(all_events, cursor=first["cursor"])
    repeated = EventReplayEngine().replay(all_events)

    assert full == repeated
    assert first["has_more"] is True
    assert resumed["final_state"]["tasks"]["wf1"]["status"] == "failed"


def test_failure_analyzer_finds_failed_agent_and_reason(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)

    result = FailureAnalyzer().analyze(events(context))

    assert result["count"] == 2
    assert result["failures"][0]["agent_id"] == "builder"
    assert result["failures"][0]["reason"] == "timeout"


def test_graph_builder_queries_failed_paths_and_cost(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)
    assert save_event_impl(
        context,
        type=EventType.TASK_DEPENDENCY_ADDED.value,
        payload={"task_id": "wf1", "workflow_id": "wf1", "depends_on": "root"},
    ).ok

    graph = WorkflowGraphBuilder().build(events(context))
    query = GraphQueryEngine(graph)

    assert graph["has_cycle"] is False
    assert any(edge["edge_type"] == "dependency" for edge in graph["edges"])
    assert query.find_paths(agent="builder", failed=True)
    assert query.get_cost_by_workflow("wf1") == 0.03
    assert query.most_expensive_agent() == {"agent_id": "builder", "cost_usd": 0.03}


def test_advanced_metrics_and_ranking(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)

    metrics = AdvancedMetrics().build(events(context))
    ranking = AgentRanking().leaderboard(events(context))

    assert metrics["agents"]["builder"]["p95_latency_ms"] == 250
    assert metrics["agents"]["builder"]["cost_usd"] == 0.03
    assert ranking[0]["agent_id"] == "builder"


def test_sprint11_mcp_impls_return_stable_payloads(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    seed_trace_events(context)

    trace = get_workflow_trace_impl(context, workflow_id="wf1")
    replay = replay_workflow_impl(context, workflow_id="wf1", cursor=0, step_count=3)
    graph = get_workflow_graph_impl(context, workflow_id="wf1")
    metrics = get_system_metrics_impl(context)

    assert trace.ok and trace.data["trace"]["spans"]
    assert replay.ok and replay.data["replay"]["frames"]
    assert graph.ok and graph.data["graph"]["nodes"]
    assert metrics.ok and metrics.data["agent_ranking"]


def test_get_system_metrics_rejects_zero_limit(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = get_system_metrics_impl(context, limit=0)
    assert result.ok is False
    assert result.error_code == "user_input_error"
    assert "limit" in (result.error or "")


def test_observability_project_and_limit_zero_limit_raises(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    with pytest.raises(UserInputError):
        observability_project_and_limit(context, {"limit": 0})


def test_observability_project_and_limit_boundary_limits(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert observability_project_and_limit(context, {"limit": 1})[1] == 1
    assert observability_project_and_limit(context, {"limit": 50000})[1] == 50000
    for bad in ({"limit": -1}, {"limit": 50001}):
        with pytest.raises(UserInputError):
            observability_project_and_limit(context, bad)


def test_observability_project_and_limit_default_and_none(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert observability_project_and_limit(context, {})[1] == 5000
    assert observability_project_and_limit(context, {"limit": None})[1] == 5000
    assert observability_project_and_limit(context, {"limit": 100})[1] == 100


def test_observability_project_and_limit_falsy_nonzero_defaults(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert observability_project_and_limit(context, {"limit": ""})[1] == 5000
    assert observability_project_and_limit(context, {"limit": False})[1] == 5000


def test_observability_project_and_limit_zero_and_zero_float_rejected(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for bad in ({"limit": 0}, {"limit": 0.0}):
        with pytest.raises(UserInputError):
            observability_project_and_limit(context, bad)


def test_observability_project_and_limit_numeric_string_and_bool(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert observability_project_and_limit(context, {"limit": "100"})[1] == 100
    assert observability_project_and_limit(context, {"limit": True})[1] == 1


def test_get_system_metrics_accepts_falsy_nonzero_limits(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for value in ("", False, None):
        result = get_system_metrics_impl(context, limit=value)
        assert result.ok is True, f"limit={value!r} should default to 5000"


def test_get_system_metrics_rejects_zero_float_limit(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = get_system_metrics_impl(context, limit=0.0)
    assert result.ok is False
    assert result.error_code == "user_input_error"


def test_dashboard_metrics_separate_execution_latency_from_multiday_workflow_duration(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    created = save_event_impl(
        context,
        type=EventType.TASK_CREATED.value,
        payload={"task_id": "wf_30d", "workflow_id": "wf_30d", "goal": "Long workflow"},
    )
    assert created.ok
    created_id = created.data["id"]

    with DbSession(context.repository.engine) as db:
        from allbrain.models.entities import Event

        row = db.get(Event, created_id)
        assert row is not None
        row.created_at = datetime.now(UTC) - timedelta(days=30)
        db.add(row)
        db.commit()

    assert save_event_impl(
        context,
        type=EventType.AGENT_EXECUTION_COMPLETED.value,
        payload={
            "task_id": "wf_30d",
            "workflow_id": "wf_30d",
            "node_id": "n1",
            "agent_id": "builder",
            "duration_ms": 250,
        },
        agent_id="builder",
    ).ok

    all_events = events(context)
    dashboard = DashboardDataBuilder().build(all_events)
    obs = ObservabilityBuilder().build(all_events)["dashboard_metrics"]

    thirty_days_ms = 30 * 86_400_000
    for metrics in (dashboard, obs):
        assert metrics["latency_p95_ms"] == 250
        assert metrics["latency_p99_ms"] == 250
        assert metrics["workflow_duration_p95_ms"] >= thirty_days_ms
        assert metrics["workflow_duration_p99_ms"] >= thirty_days_ms


def test_dashboard_metrics_zero_execution_latency_without_agent_execution_spans(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    assert save_event_impl(
        context,
        type=EventType.TASK_CREATED.value,
        payload={"task_id": "wf_only", "workflow_id": "wf_only", "goal": "No execution yet"},
    ).ok

    all_events = events(context)
    dashboard = DashboardDataBuilder().build(all_events)
    obs = ObservabilityBuilder().build(all_events)["dashboard_metrics"]

    for metrics in (dashboard, obs):
        assert metrics["latency_p95_ms"] == 0
        assert metrics["latency_p99_ms"] == 0
