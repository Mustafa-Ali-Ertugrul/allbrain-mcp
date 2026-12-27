"""Domain module: conflicts."""

from __future__ import annotations

import logging
from typing import Any

from allbrain.domains.analysis.context.parallel_builder import ParallelContextBuilder
from allbrain.domains.collaboration.conflict.detector import ConflictDetector
from allbrain.domains.collaboration.conflict.resolver import ConflictResolver
from allbrain.models.schemas import (
    ConflictInput,
    ToolResult,
)
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.knowledge_graph import capture_knowledge_graph

logger = logging.getLogger(__name__)

_CONFLICT_RESOLVED_EVENT_TYPE = "conflict_resolved"


class ResolveConflictsInput(ConflictInput):
    persist: bool = False


def _open_conflicts(context: BrainContext, conflicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Leave out conflicts an earlier resolve_conflicts(persist=True) gave a winner."""
    settled = set()
    for event in context.repository.list_visible_events(
        project_path=context.project_path, types=[_CONFLICT_RESOLVED_EVENT_TYPE], limit=5000
    ):
        resolved = event.payload.get("resolved_conflicts")
        for item in resolved if isinstance(resolved, list) else []:
            conflict = item.get("conflict") if isinstance(item, dict) and item.get("winner_event_id") else None
            evidence = conflict.get("evidence_event_ids") if isinstance(conflict, dict) else None
            if isinstance(evidence, list):
                settled.add(frozenset(map(str, evidence)))
    return [conflict for conflict in conflicts if frozenset(conflict["evidence_event_ids"]) not in settled]


@handle_tool_errors
def detect_conflicts_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = ConflictInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    conflicts = _open_conflicts(context, ConflictDetector().detect(events, threshold=data.threshold))
    graph = capture_knowledge_graph(context, limit=data.limit)
    conflicts.extend(graph["conflicts"])
    audit_tool_call(
        context,
        tool_name="detect_conflicts",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(
        ok=True,
        data={
            "conflicts": conflicts,
            "count": len(conflicts),
            "conflicts_truncated": graph["conflicts_truncated"],
            "conflict_pair_count": graph["conflict_pair_count"],
            "conflict_limit": graph["conflict_limit"],
        },
    )


@handle_tool_errors
def resolve_conflicts_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = ResolveConflictsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    conflicts = _open_conflicts(context, ConflictDetector().detect(events, threshold=data.threshold))
    agent_view = ParallelContextBuilder().build_agent_view(events)
    resolved = ConflictResolver().resolve(conflicts, events, agent_view)
    response: dict[str, Any] = {"resolved_conflicts": resolved, "count": len(resolved)}
    if data.persist:
        persisted = context.repository.append_event_read(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=_CONFLICT_RESOLVED_EVENT_TYPE,
            source="allbrain",
            payload={
                "resolved_conflicts": resolved,
                "count": len(resolved),
                "threshold": data.threshold,
                "limit": data.limit,
            },
        )
        response["persisted"] = True
        response["event"] = persisted.model_dump(mode="json")
        response["event_id"] = persisted.id
    audit_tool_call(
        context,
        tool_name="resolve_conflicts",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=response)


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def detect_conflicts(limit: int = 5000, threshold: float = 0.7) -> dict[str, Any]:
        """Find contradictory semantic states between agents in the event log.

        Use this to detect when multiple agents have produced conflicting outputs
        or when the same task has been approached differently by different agents.
        This operates at the memory/state level, comparing agent outputs.

        Use `detect_contradictions` for logical/statement-level inconsistencies.

        Side effects: Read-only operation; scans events for semantic conflicts.

        Args:
            limit: Maximum number of events to scan (default 5000).
            threshold: Similarity threshold for conflict detection (default 0.7).
                Lower values are more sensitive; 0.7-0.9 is recommended.

        Returns:
            List of detected conflicts with conflicting event pairs, similarity scores,
            and suggested resolution strategies. Knowledge relation pairs are capped
            at conflict_limit; conflict_pair_count counts all matching relation pairs,
            while conflicts_truncated reports omitted relation pairs.
        """
        result = detect_conflicts_impl(context, limit=limit, threshold=threshold)
        return result.model_dump(mode="json")

    @mcp.tool
    def resolve_conflicts(limit: int = 5000, threshold: float = 0.7, persist: bool = False) -> dict[str, Any]:
        """Resolve detected conflicts automatically using conflict resolution algorithms.

        Use this after `detect_conflicts` to get resolved versions of conflicting states.
        The resolver uses heuristics like recency, agent reliability scores, and
        semantic similarity to produce a consolidated view.

        Side effects: Read-only by default (persist=False). When persist=True, appends a
        CONFLICT_RESOLVED event to the event log.

        Args:
            limit: Maximum number of events to scan (default 5000).
            threshold: Similarity threshold for conflict detection (default 0.7).
            persist: Whether to append a CONFLICT_RESOLVED event (default False). Conflicts
                it gives a winner are not reported again.

        Returns:
            List of resolved conflicts with the chosen resolution, confidence score,
            and the resolved state for each conflict.
        """
        result = resolve_conflicts_impl(context, limit=limit, threshold=threshold, persist=persist)
        return result.model_dump(mode="json")
