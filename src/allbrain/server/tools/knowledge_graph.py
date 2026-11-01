from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from allbrain.domains.analysis.graph.knowledge_graph import build_knowledge_graph
from allbrain.models.schemas import ToolResult
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import handle_tool_errors


class KnowledgeGraphInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity: str | None = Field(default=None, min_length=1, max_length=255)
    as_of: datetime | None = None
    limit: int = Field(default=500, ge=1, le=5000, strict=True)
    full_history: bool = Field(default=False, strict=True)


def capture_knowledge_graph(
    context: BrainContext, *, limit: int, full_history: bool = False,
    entity: str | None = None, as_of: datetime | None = None,
) -> dict[str, Any]:
    promoted: set[str] | None = None
    if full_history:
        events, scanned = context.repository.events.list_graph_events(
            project_path=context.project_path, batch_size=min(limit, 500),
        )
    else:
        events = context.repository.list_visible_events(project_path=context.project_path, limit=limit)
        scanned = len(events)
        if any(event.quarantined for event in events):
            promoted = context.repository.get_promoted_event_ids(project_path=context.project_path)
    graph = build_knowledge_graph(events, entity=entity, as_of=as_of, promoted_event_ids=promoted)
    graph.update(
        event_limit=limit, window_full=not full_history and len(events) == limit,
        scan_mode="full_history" if full_history else "latest_window",
        scanned_event_count=scanned, storage_mode="indexed_stream_scan",
    )
    return graph


@handle_tool_errors
def query_knowledge_graph_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = KnowledgeGraphInput.model_validate(kwargs)
    graph = capture_knowledge_graph(context, **data.model_dump())
    audit_tool_call(
        context, tool_name="query_knowledge_graph", tool_args=data.model_dump(mode="json"),
        session_id=bind_session_id(context, None),
    )
    return ToolResult(ok=True, data=graph)


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def query_knowledge_graph(
        entity: str | None = None, as_of: str | None = None, limit: int = 500, full_history: bool = False,
    ) -> dict[str, Any]:
        """Query explicit, source-linked temporal relations in the latest visible event window.

        Uses half-open validity intervals. No inferred entities or external calls.
        window_full means older relations may be outside the scanned window.
        full_history opts into a complete indexed stream scan in one read snapshot;
        limit then controls bounded page size, not total history. No materialized index.
        Records a tool-call audit event.
        """
        return query_knowledge_graph_impl(
            context, entity=entity, as_of=as_of, limit=limit, full_history=full_history,
        ).model_dump(mode="json")
