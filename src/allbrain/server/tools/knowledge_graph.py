from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from allbrain.domains.analysis.graph.knowledge_graph import build_knowledge_graph
from allbrain.events import EventType
from allbrain.events.relations import KnowledgeRelation
from allbrain.models.schemas import BaseInputModel, ToolResult, _coerce_iso_datetime
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.storage.database import open_write_session

_AUDIT_EVENT_TYPES: frozenset[str] = frozenset({"tool_call", "tool_call_outcome"})


class KnowledgeGraphInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entity: str | None = Field(default=None, min_length=1, max_length=255)
    predicate: str | None = Field(default=None, min_length=1, max_length=100)
    hops: int = Field(default=1, ge=1, le=5, strict=True)
    as_of: datetime | None = None
    limit: int = Field(default=500, ge=1, le=5000, strict=True)
    full_history: bool = Field(default=False, strict=True)
    exclude_audit: bool = Field(default=False, strict=True)


class UpsertRelationInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    subject: str = Field(min_length=1, max_length=255)
    predicate: str = Field(min_length=1, max_length=100)
    object: str = Field(min_length=1, max_length=255)
    cardinality: Literal["one", "many"] = "one"
    valid_from: datetime | None = None

    @field_validator("valid_from", mode="before")
    @classmethod
    def coerce_valid_from(cls, value: Any) -> Any:
        return _coerce_iso_datetime(value)


def _traverse_hops(
    relations: list[dict[str, Any]],
    *,
    start_entity: str,
    hops: int,
) -> list[dict[str, Any]]:
    frontier = {start_entity}
    visited = {start_entity}
    matched_indices: set[int] = set()
    for _ in range(hops):
        if not frontier:
            break
        next_frontier: set[str] = set()
        for idx, edge in enumerate(relations):
            subj = str(edge.get("subject", ""))
            obj = str(edge.get("object", ""))
            if subj in frontier or obj in frontier:
                matched_indices.add(idx)
                if subj not in visited:
                    next_frontier.add(subj)
                if obj not in visited:
                    next_frontier.add(obj)
        visited.update(next_frontier)
        frontier = next_frontier
    return [relations[idx] for idx in sorted(matched_indices)]


def _apply_graph_filters(
    graph: dict[str, Any],
    *,
    entity: str | None,
    predicate: str | None,
    hops: int,
) -> dict[str, Any]:
    relations = list(graph.get("relations") or [])
    if predicate is not None:
        relations = [edge for edge in relations if edge.get("predicate") == predicate]
    if entity is not None:
        relations = _traverse_hops(relations, start_entity=entity, hops=hops)
    entities = sorted({str(edge[key]) for edge in relations for key in ("subject", "object")})
    graph["relations"] = relations
    graph["entities"] = entities
    if entity is not None or predicate is not None:
        entity_set = set(entities) | ({entity} if entity else set())
        conflicts = [
            conflict
            for conflict in (graph.get("conflicts") or [])
            if (predicate is None or conflict.get("predicate") == predicate)
            and (entity is None or conflict.get("subject") in entity_set)
        ]
        graph["conflicts"] = conflicts
        graph["conflict_pair_count"] = len(conflicts)
        graph["conflicts_truncated"] = False
    return graph


def capture_knowledge_graph(
    context: BrainContext,
    *,
    limit: int,
    full_history: bool = False,
    entity: str | None = None,
    predicate: str | None = None,
    hops: int = 1,
    as_of: datetime | None = None,
    exclude_audit: bool = False,
) -> dict[str, Any]:
    promoted: set[str] | None = None
    if full_history:
        events, scanned = context.repository.events.list_graph_events(
            project_path=context.project_path,
            batch_size=min(limit, 500),
        )
        window_full = False
    else:
        if exclude_audit:
            events = context.repository.list_visible_events(
                project_path=context.project_path,
                limit=limit,
                exclude_types=set(_AUDIT_EVENT_TYPES),
            )
        else:
            events = context.repository.list_visible_events(
                project_path=context.project_path,
                limit=limit,
            )
        scanned = len(events)
        window_full = len(events) == limit
        if any(event.quarantined for event in events):
            promoted = context.repository.get_promoted_event_ids(project_path=context.project_path)
    needs_post_filter = predicate is not None or (entity is not None and hops > 1)
    graph = build_knowledge_graph(
        events,
        entity=None if needs_post_filter else entity,
        as_of=as_of,
        promoted_event_ids=promoted,
    )
    if needs_post_filter:
        graph = _apply_graph_filters(graph, entity=entity, predicate=predicate, hops=hops)
    graph.update(
        event_limit=limit,
        window_full=window_full,
        scan_mode="full_history" if full_history else "latest_window",
        scanned_event_count=scanned,
        storage_mode="indexed_stream_scan",
    )
    return graph


@handle_tool_errors
def query_knowledge_graph_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = KnowledgeGraphInput.model_validate(kwargs)
    graph = capture_knowledge_graph(context, **data.model_dump())
    audit_tool_call(
        context,
        tool_name="query_knowledge_graph",
        tool_args=data.model_dump(mode="json"),
        session_id=bind_session_id(context, None),
    )
    return ToolResult(ok=True, data=graph)


@handle_tool_errors
def upsert_relation_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = UpsertRelationInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    effective_at = data.valid_from or datetime.now(UTC)
    if effective_at.tzinfo is None:
        effective_at = effective_at.replace(tzinfo=UTC)
    relation = KnowledgeRelation(
        subject=data.subject,
        predicate=data.predicate,
        object=data.object,
        valid_from=effective_at,
        cardinality=data.cardinality,
    )
    retract_source_ids: list[str] = []
    if relation.cardinality == "one":
        current = capture_knowledge_graph(
            context,
            limit=5000,
            full_history=True,
            entity=relation.subject,
            predicate=relation.predicate,
            hops=1,
            as_of=effective_at,
        )
        for edge in current.get("relations", []):
            if (
                edge.get("subject") == relation.subject
                and edge.get("predicate") == relation.predicate
                and edge.get("cardinality") == "one"
                and edge.get("object") != relation.object
            ):
                source_id = edge.get("source_event_id")
                if isinstance(source_id, str) and source_id:
                    retract_source_ids.append(source_id)

    retracted_event_ids: list[str] = []
    iso_time = relation.valid_from.isoformat()
    payload = {
        "subject": relation.subject,
        "predicate": relation.predicate,
        "object": relation.object,
        "valid_from": iso_time,
        "cardinality": relation.cardinality,
    }
    with open_write_session(context.repository.engine) as db:
        for old_source_id in retract_source_ids:
            retract_evt = context.repository.append_event(
                project_path=context.project_path,
                session_id=bound_session_id,
                type=EventType.KNOWLEDGE_RELATION_RETRACTED.value,
                source="agent",
                payload={"source_event_id": old_source_id, "valid_from": iso_time},
                agent_id=context.agent_name,
                _session=db,
            )
            retracted_event_ids.append(retract_evt.id)
        asserted = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.KNOWLEDGE_RELATION_ASSERTED.value,
            source="agent",
            payload=payload,
            agent_id=context.agent_name,
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="upsert_relation",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
        db.commit()
    return ToolResult(
        ok=True,
        data={
            "event_id": asserted.id,
            "relation": {**payload, "source_event_id": asserted.id},
            "retracted_source_event_ids": retract_source_ids,
            "retracted_event_ids": retracted_event_ids,
            "retracted_count": len(retracted_event_ids),
        },
    )


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def query_knowledge_graph(
        entity: str | None = None,
        predicate: str | None = None,
        hops: int = 1,
        as_of: str | None = None,
        limit: int = 500,
        full_history: bool = False,
        exclude_audit: bool = False,
    ) -> dict[str, Any]:
        """Query explicit, source-linked temporal relations via visible window or indexed graph scan.

        Uses half-open validity intervals. Pass ``full_history=True`` for a
        complete indexed graph-event stream scan, or ``exclude_audit=True`` to
        exclude ``tool_call``/``tool_call_outcome`` from the latest window.
        Supports optional ``predicate`` filtering and multi-hop ``hops`` (1-5).
        """
        return query_knowledge_graph_impl(
            context,
            entity=entity,
            predicate=predicate,
            hops=hops,
            as_of=as_of,
            limit=limit,
            full_history=full_history,
            exclude_audit=exclude_audit,
        ).model_dump(mode="json")

    @mcp.tool
    def upsert_relation(
        subject: str,
        predicate: str,
        object: str,
        cardinality: Literal["one", "many"] = "one",
        valid_from: str | None = None,
    ) -> dict[str, Any]:
        """Assert a temporal knowledge relation, retracting active conflicts for cardinality='one'.

        When ``cardinality`` is ``"one"``, any active conflicting edge with the
        same ``(subject, predicate)`` and a different ``object`` is retracted at
        ``valid_from`` before asserting the new relation atomically.
        """
        return upsert_relation_impl(
            context,
            subject=subject,
            predicate=predicate,
            object=object,
            cardinality=cardinality,
            valid_from=valid_from,
        ).model_dump(mode="json")
