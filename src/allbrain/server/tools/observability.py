"""Domain module: observability."""

from __future__ import annotations

import logging
from typing import Any

from allbrain.domains.governance.reliability.metrics import ReliabilityMetrics
from allbrain.domains.memory.api.observability_api import ObservabilityAPI
from allbrain.domains.memory.observability import ObservabilityBuilder
from allbrain.models.schemas import OrchestratorInput, ToolResult, UserInputError
from allbrain.security.input_guard import sanitize_user_text
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools._tasks import observability_project_and_limit
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.snapshot.constants import NON_SEMANTIC_EVENT_TYPES

logger = logging.getLogger(__name__)


@handle_tool_errors
def get_observability_dashboard_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    include_exports = bool(kwargs.pop("include_exports", False))
    data = OrchestratorInput.model_validate({"include_git": True, "use_snapshot": True, **kwargs})
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    audit_tool_call(
        context,
        tool_name="get_observability_dashboard",
        tool_args={"limit": data.limit, "include_exports": include_exports},
        session_id=bound_session_id,
    )
    dash = ObservabilityBuilder().build(events)
    if not include_exports:
        dash.pop("exports", None)
    return ToolResult(ok=True, data=dash)


@handle_tool_errors
def replay_workflow_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=project_path, limit=limit)
    try:
        cursor = int(kwargs.get("cursor", 0) or 0)
    except (TypeError, ValueError) as exc:
        raise UserInputError(f"invalid cursor: {exc}") from exc
    step_count = kwargs.get("step_count")
    if step_count is not None:
        try:
            step_count = int(step_count)
        except (TypeError, ValueError) as exc:
            raise UserInputError(f"invalid step_count: {exc}") from exc
    if cursor < 0 or (step_count is not None and step_count < 1):
        raise UserInputError("cursor must be at least 0 and step_count at least 1")
    replay = ObservabilityAPI().replay(
        events,
        workflow_id=kwargs.get("workflow_id"),
        task_id=kwargs.get("task_id"),
        cursor=cursor,
        step_count=step_count,
        deterministic=bool(kwargs.get("deterministic", True)),
    )
    viz = replay.get("visualization", {})
    replay = replay | {
        "tasks": viz.get("workflow_replay", {}).get("tasks", {}),
        "task_count": viz.get("workflow_replay", {}).get("task_count", 0),
    }
    audit_tool_call(
        context,
        tool_name="replay_workflow",
        tool_args={
            "project_path": kwargs.get("project_path"),
            "workflow_id": kwargs.get("workflow_id"),
            "task_id": kwargs.get("task_id"),
            "cursor": kwargs.get("cursor", 0),
            "step_count": kwargs.get("step_count"),
            "deterministic": kwargs.get("deterministic", True),
            "limit": limit,
        },
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data={"replay": replay})


def _collect_psutil_summary() -> dict[str, Any]:
    try:
        import psutil

        return {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "memory_percent": psutil.virtual_memory().percent,
            "disk_percent": psutil.disk_usage(".").percent,
        }
    except Exception:
        return {"cpu_percent": None, "memory_percent": None, "disk_percent": None}


@handle_tool_errors
def get_workflow_trace_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    include_exports = bool(kwargs.pop("include_exports", False))
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=project_path, limit=limit)
    result = ObservabilityAPI().workflow_trace(
        events, workflow_id=kwargs.get("workflow_id"), task_id=kwargs.get("task_id")
    )
    if not include_exports:
        result.pop("exports", None)
    audit_tool_call(
        context,
        tool_name="get_workflow_trace",
        tool_args={
            "workflow_id": kwargs.get("workflow_id"),
            "task_id": kwargs.get("task_id"),
            "limit": limit,
            "include_exports": include_exports,
        },
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def get_system_metrics_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=project_path, limit=limit)
    dash = ObservabilityBuilder().build(events)
    result = {
        "dashboard_metrics": dash.get("dashboard_metrics", {}),
        "advanced_metrics": dash.get("advanced_metrics", {}),
        "agent_ranking": dash.get("agent_ranking", {}),
        "reliability": ReliabilityMetrics().build(events),
        "system": _collect_psutil_summary(),
    }
    audit_tool_call(context, tool_name="get_system_metrics", tool_args={"limit": limit}, session_id=bound_session_id)
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def get_reliability_status_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=project_path, limit=limit)
    result = ReliabilityMetrics().build(events)
    from allbrain.server.tools.sessions import build_session_report

    result["sessions"] = build_session_report(context, limit=min(limit, 5000), include_empty=True, detail_limit=0)
    result["session_maintenance"] = context.last_cleanup or {
        "status": "never_run",
        "last_run_at": None,
        "reconciled": 0,
        "deleted_empty": 0,
    }
    result["middleware_failure_counts"] = context.failure_counts()
    semantic_events = [e for e in events if e.type not in NON_SEMANTIC_EVENT_TYPES]
    memory_event_count = len(semantic_events)
    memory_items = 0
    memory_categories: dict[str, int] = {}
    if memory_event_count > 0:
        try:
            from allbrain.domains.memory.memory import MemoryBuilder

            items = MemoryBuilder().build(events)
            memory_items = len(items)
            from collections import Counter

            memory_categories = dict(sorted(Counter(item.tags.get("kind", "other") for item in items).items()))
        except Exception:
            memory_items = 0
    result["memory_coverage"] = {
        "total_events": len(events),
        "semantic_event_count": memory_event_count,
        "memory_item_count": memory_items,
        "coverage_rate": round(memory_items / memory_event_count, 6) if memory_event_count else 0.0,
        "categories": memory_categories,
    }
    audit_tool_call(
        context, tool_name="get_reliability_status", tool_args={"limit": limit}, session_id=bound_session_id
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def get_workflow_graph_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=project_path, limit=limit)
    result = ObservabilityAPI().graph(events, workflow_id=kwargs.get("workflow_id"), task_id=kwargs.get("task_id"))
    audit_tool_call(
        context,
        tool_name="get_workflow_graph",
        tool_args={"workflow_id": kwargs.get("workflow_id"), "task_id": kwargs.get("task_id"), "limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def compare_agents_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = OrchestratorInput.model_validate({"include_git": True, "use_snapshot": True, **kwargs})
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    comparison = ObservabilityBuilder().agent_comparison(events)
    audit_tool_call(context, tool_name="compare_agents", tool_args={"limit": data.limit}, session_id=bound_session_id)
    return ToolResult(ok=True, data=comparison)


@handle_tool_errors
def workflow_info_impl(
    context: BrainContext,
    *,
    view: str = "trace",
    workflow_id: str | None = None,
    task_id: str | None = None,
    cursor: int = 0,
    step_count: int | None = None,
    deterministic: bool = True,
    limit: int = 5000,
    include_exports: bool = False,
) -> ToolResult:
    """Dispatch workflow_info requests while rejecting unknown view names."""
    if not isinstance(view, str):
        raise UserInputError("Invalid view; expected one of: trace, graph, replay")
    view_lower = view.strip().lower()
    if view_lower == "trace":
        return get_workflow_trace_impl(
            context,
            workflow_id=workflow_id,
            task_id=task_id,
            limit=limit,
            include_exports=include_exports,
        )
    if view_lower == "graph":
        return get_workflow_graph_impl(context, workflow_id=workflow_id, task_id=task_id, limit=limit)
    if view_lower == "replay":
        return replay_workflow_impl(
            context,
            workflow_id=workflow_id,
            task_id=task_id,
            cursor=cursor,
            step_count=step_count,
            deterministic=deterministic,
            limit=limit,
        )
    raise UserInputError(f"Invalid view {sanitize_user_text(view)!r}; expected one of: trace, graph, replay")


def register_tools(mcp, context: BrainContext) -> None:

    @mcp.tool
    def get_observability_dashboard(limit: int = 5000, include_exports: bool = False) -> dict[str, Any]:
        """Observability dashboard: agents, workflows, system overview (read-only).

        Args:
            limit: Max events to process (default 5000).
            include_exports: Include raw exported traces (default False to avoid duplication).
        """
        result = get_observability_dashboard_impl(context, limit=limit, include_exports=include_exports)
        return result.model_dump(mode="json")

    @mcp.tool
    def workflow_info(
        view: str = "trace",
        workflow_id: str | None = None,
        task_id: str | None = None,
        cursor: int = 0,
        step_count: int | None = None,
        deterministic: bool = True,
        limit: int = 5000,
        include_exports: bool = False,
    ) -> dict[str, Any]:
        """Retrieve workflow execution data: trace, graph, or replay.

        Consolidated tool replacing `get_workflow_trace`, `get_workflow_graph`, and
        `replay_workflow`. Use the `view` parameter to select the representation.

        Side effects: Read-only operation. Does not modify event state.

        Args:
            view: Type of workflow data to return:
                - "trace": chronological execution trace with timestamps, agent
                  assignments, decisions, and state transitions (default)
                - "graph": structural DAG showing task dependencies and relationships
                - "replay": deterministic step-by-step replay from stored events
            workflow_id: Optional workflow ID to filter by.
            task_id: Optional task ID to filter by.
            cursor: Starting cursor position for replay (default 0). Only used when
                view is "replay".
            step_count: Number of steps to replay (None = all). Only used when view
                is "replay". The final state covers all of them; the answer holds at most
                the newest 200 frames, `frames_omitted` counts the rest.
            deterministic: Whether to enforce seeded deterministic replay (default
                True). Only used when view is "replay".
            limit: Max events to process (default 5000).
            include_exports: Include raw exported traces for view="trace" (default False).

        Returns:
            Workflow data in the requested view format: execution trace steps,
            graph nodes/edges, or replayed state transitions.
        """
        result = workflow_info_impl(
            context,
            view=view,
            workflow_id=workflow_id,
            task_id=task_id,
            cursor=cursor,
            step_count=step_count,
            deterministic=deterministic,
            limit=limit,
            include_exports=include_exports,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def get_system_metrics(limit: int = 5000) -> dict[str, Any]:
        """Return system-level performance metrics (CPU, memory, event rates).

        Collects resource usage statistics, event throughput rates, and tool call
        frequency data. Includes reliability metrics like lease recovery rates and
        duplicate detection counts.

        Use this for monitoring server health, detecting resource bottlenecks, or
        performance tuning. `get_reliability_status` provides deeper durability and
        consistency indicators.

        Side effects: Read-only operation. Aggregates psutil-based resource usage
        and event processing rates.

        Args:
            limit: Maximum number of events to analyze (default 5000).

        Returns:
            System metrics with CPU, memory, event throughput, tool call frequency,
            and reliability indicators.
        """
        result = get_system_metrics_impl(context, limit=limit)
        return result.model_dump(mode="json")

    @mcp.tool
    def get_reliability_status(limit: int = 5000) -> dict[str, Any]:
        """Return reliability and durability metrics for the system.

        Aggregates lease recovery rates, duplicate detection counts, failure tallies,
        and session health data. Also computes memory coverage rates from semantic
        events versus total events.

        Use this to assess system health, investigate whether any events or leases
        have been lost or duplicated, and verify persistent storage consistency.

        Side effects: Read-only operation. Builds reliability report from event log.

        Args:
            limit: Maximum number of events to analyze (default 5000).

        Returns:
            Reliability report with lease statistics, failure counts, session
            summaries, memory coverage rates, and category breakdowns.
        """
        result = get_reliability_status_impl(context, limit=limit)
        return result.model_dump(mode="json")

    @mcp.tool
    def compare_agents(limit: int = 5000) -> dict[str, Any]:
        """Compare agent performance metrics side-by-side.

        Returns success rates, failure counts, blocked counts, assigned tasks,
        and confidence scores for each agent in the project. Builds an agent
        comparison matrix from event history.

        Use this to evaluate which agents are performing well, detect underperforming
        agents, or balance workload distribution across multi-agent systems.

        Side effects: Read-only operation. Aggregates from event log.

        Args:
            limit: Maximum number of events to process (default 5000).

        Returns:
            Agent comparison data with per-agent success rates, failure counts,
            task assignments, confidence scores, and performance rankings.
        """
        result = compare_agents_impl(context, limit=limit)
        return result.model_dump(mode="json")
