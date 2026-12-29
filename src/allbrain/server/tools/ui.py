"""Domain module: ui."""

from __future__ import annotations

import logging
from typing import Any

from allbrain.domains.memory.ui import GraphExplorer, MetricsDashboard, ReplayViewer, TraceViewer
from allbrain.models.schemas import (
    ToolResult,
    UserInputError,
)
from allbrain.security.input_guard import sanitize_user_text
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools._tasks import (
    filter_observability_events,
    observability_project_and_limit,
)
from allbrain.server.tools.decorators import handle_tool_errors

logger = logging.getLogger(__name__)


@handle_tool_errors
def get_ui_trace_view_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    _, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = filter_observability_events(
        context.repository.list_visible_events(project_path=context.project_path, limit=limit),
        workflow_id=kwargs.get("workflow_id"),
        task_id=kwargs.get("task_id"),
    )
    view = TraceViewer().build(events)
    audit_tool_call(
        context,
        tool_name="get_ui_trace_view",
        tool_args={"workflow_id": kwargs.get("workflow_id"), "task_id": kwargs.get("task_id"), "limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=view)


def _strip_empty_state_keys(view: dict[str, Any]) -> dict[str, Any]:
    """Strip empty reducer namespaces per frame to prevent context-bombing."""
    frames = view.get("frames")
    if isinstance(frames, list):
        cleaned = []
        for frame in frames:
            if isinstance(frame, dict) and isinstance(frame.get("state"), dict):
                cleaned.append({**frame, "state": {k: v for k, v in frame["state"].items() if v}})
            else:
                cleaned.append(frame)
        view["frames"] = cleaned
    return view


@handle_tool_errors
def get_ui_replay_view_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    _, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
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
    events = filter_observability_events(
        context.repository.list_visible_events(project_path=context.project_path, limit=limit),
        workflow_id=kwargs.get("workflow_id"),
        task_id=kwargs.get("task_id"),
    )
    view = ReplayViewer().build(
        events,
        cursor=cursor,
        step_count=step_count,
    )
    view = _strip_empty_state_keys(view)
    audit_tool_call(
        context,
        tool_name="get_ui_replay_view",
        tool_args={
            "workflow_id": kwargs.get("workflow_id"),
            "task_id": kwargs.get("task_id"),
            "cursor": cursor,
            "step_count": step_count,
            "limit": limit,
        },
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=view)


@handle_tool_errors
def get_ui_graph_view_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    _, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = filter_observability_events(
        context.repository.list_visible_events(project_path=context.project_path, limit=limit),
        workflow_id=kwargs.get("workflow_id"),
        task_id=kwargs.get("task_id"),
    )
    view = GraphExplorer().build(events)
    audit_tool_call(
        context,
        tool_name="get_ui_graph_view",
        tool_args={"workflow_id": kwargs.get("workflow_id"), "task_id": kwargs.get("task_id"), "limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=view)


@handle_tool_errors
def get_ui_metrics_view_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    _, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=limit)
    view = MetricsDashboard().build(events)
    audit_tool_call(
        context,
        tool_name="get_ui_metrics_view",
        tool_args={"limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=view)


@handle_tool_errors
def ui_view_impl(
    context: BrainContext,
    *,
    view: str = "metrics",
    workflow_id: str | None = None,
    task_id: str | None = None,
    cursor: int = 0,
    step_count: int | None = None,
    limit: int = 5000,
) -> ToolResult:
    """Dispatch ui_view requests while rejecting unknown view names."""
    if not isinstance(view, str):
        raise UserInputError("Invalid view; expected one of: metrics, trace, graph, replay")
    view_lower = view.strip().lower()
    if view_lower == "metrics":
        return get_ui_metrics_view_impl(context, limit=limit)
    if view_lower == "trace":
        return get_ui_trace_view_impl(context, workflow_id=workflow_id, task_id=task_id, limit=limit)
    if view_lower == "graph":
        return get_ui_graph_view_impl(context, workflow_id=workflow_id, task_id=task_id, limit=limit)
    if view_lower == "replay":
        return get_ui_replay_view_impl(
            context,
            workflow_id=workflow_id,
            task_id=task_id,
            cursor=cursor,
            step_count=step_count,
            limit=limit,
        )
    raise UserInputError(f"Invalid view {sanitize_user_text(view)!r}; expected one of: metrics, trace, graph, replay")


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def ui_view(
        view: str = "metrics",
        workflow_id: str | None = None,
        task_id: str | None = None,
        cursor: int = 0,
        step_count: int | None = None,
        limit: int = 5000,
    ) -> dict[str, Any]:
        """Return UI-formatted view data for dashboards, graphs, traces, or replay.

        Consolidated tool replacing `get_ui_trace_view`, `get_ui_replay_view`,
        `get_ui_graph_view`, and `get_ui_metrics_view`. Use the `view` parameter
        to select the type of presentation-ready data.

        Side effects: Read-only operation.

        Args:
            view: Type of UI view to return:
                - "metrics": agent performance and system health dashboard data
                  with comparison tables, gauges, and summary cards (default)
                - "trace": timeline-ready workflow execution trace with steps
                  and agent actions
                - "graph": interactive directed graph with typed nodes and edges
                - "replay": step-through replay player data with cursor support
            workflow_id: Optional workflow ID to filter by. Used for trace, graph,
                and replay views.
            task_id: Optional task ID to filter by. Used for trace, graph, and
                replay views.
            cursor: Starting cursor position for replay pagination (default 0).
                Only used when view is "replay".
            step_count: Number of steps to include in replay (None = all). Only
                used when view is "replay".
            limit: Max events to process (default 5000).

        Returns:
            UI-formatted data in the requested view format. Each view type
            returns a different shape optimized for frontend rendering.
        """
        result = ui_view_impl(
            context,
            view=view,
            workflow_id=workflow_id,
            task_id=task_id,
            cursor=cursor,
            step_count=step_count,
            limit=limit,
        )
        return result.model_dump(mode="json")
