from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import ConfigDict, Field, field_validator

from allbrain.domains.analysis.graph.knowledge_graph import build_knowledge_graph
from allbrain.events import EventType
from allbrain.events.relations import KnowledgeRelation
from allbrain.models.schemas import BaseInputModel, ToolResult, _coerce_iso_datetime
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.storage.database import open_write_session

_AUDIT_EVENT_TYPES: frozenset[str] = frozenset({"tool_call", "tool_call_outcome"})


class KnowledgeGraphInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid")

    entity: str | None = Field(default=None, min_length=1, max_length=255)
    predicate: str | None = Field(default=None, min_length=1, max_length=100)
    hops: int = Field(default=1, ge=1, le=5, strict=True)
    as_of: datetime | None = None
    limit: int = Field(default=500, ge=1, le=5000, strict=True)
    full_history: bool = Field(default=False, strict=True)
    exclude_audit: bool = Field(default=False, strict=True)

    @field_validator("entity", "predicate")
    @classmethod
    def reject_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value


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
    _session: Any | None = None,
) -> dict[str, Any]:
    promoted: set[str] | None = None
    if full_history:
        events, scanned = context.repository.events.list_graph_events(
            project_path=context.project_path,
            batch_size=min(limit, 500),
            _session=_session,
        )
        window_full = False
    else:
        if exclude_audit:
            events = context.repository.list_visible_events(
                project_path=context.project_path,
                limit=limit,
                exclude_types=set(_AUDIT_EVENT_TYPES),
                _session=_session,
            )
        else:
            events = context.repository.list_visible_events(
                project_path=context.project_path,
                limit=limit,
                _session=_session,
            )
        scanned = len(events)
        window_full = len(events) == limit
        if any(event.quarantined for event in events):
            promoted = context.repository.get_promoted_event_ids(project_path=context.project_path, _session=_session)
    graph = build_knowledge_graph(
        events,
        entity=entity,
        predicate=predicate,
        hops=hops,
        as_of=as_of,
        promoted_event_ids=promoted,
    )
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


def _competing_edges(
    context: BrainContext, relation: KnowledgeRelation, _session: Any | None = None
) -> tuple[dict[str, Any] | None, list[str], str | None]:
    """Return the identical active edge, the edges to retract, and when a later edge takes over."""

    def edges_at(moment: datetime) -> list[dict[str, Any]]:
        graph = capture_knowledge_graph(
            context,
            limit=5000,
            full_history=True,
            entity=relation.subject,
            predicate=relation.predicate,
            as_of=moment,
            _session=_session,
        )
        return [
            edge
            for edge in graph["relations"]
            if edge["subject"] == relation.subject and edge["cardinality"] == relation.cardinality
        ]

    current = edges_at(relation.valid_from)
    same = next((edge for edge in current if edge["object"] == relation.object and edge["valid_to"] is None), None)
    if relation.cardinality != "one":
        return same, [], None
    conflicting = [edge["source_event_id"] for edge in current if edge["object"] != relation.object]
    now = datetime.now(UTC)
    later = [
        edge["valid_from"]
        for edge in (edges_at(now) if relation.valid_from < now else [])
        if datetime.fromisoformat(edge["valid_from"]) > relation.valid_from
    ]
    return same, conflicting, min(later, key=datetime.fromisoformat, default=None)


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
    retracted_event_ids: list[str] = []
    iso_time = relation.valid_from.isoformat()
    # Read the current edges inside the write lock: two agents writing at once must see each other's edge.
    with open_write_session(context.repository.engine) as db:
        same_edge, retract_source_ids, valid_to = _competing_edges(context, relation, _session=db)
        payload = {
            "subject": relation.subject,
            "predicate": relation.predicate,
            "object": relation.object,
            "valid_from": iso_time,
            "cardinality": relation.cardinality,
            **({"valid_to": valid_to} if valid_to else {}),
        }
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
        if same_edge is not None:
            event_id = same_edge["source_event_id"]
            payload["valid_from"] = same_edge["valid_from"]
        else:
            event_id = context.repository.append_event(
                project_path=context.project_path,
                session_id=bound_session_id,
                type=EventType.KNOWLEDGE_RELATION_ASSERTED.value,
                source="agent",
                payload=payload,
                agent_id=context.agent_name,
                _session=db,
            ).id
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
            "event_id": event_id,
            "relation": {**payload, "source_event_id": event_id},
            "unchanged": same_edge is not None,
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
        ``valid_from`` before asserting the new relation atomically. A backdated
        relation ends where the next known one starts. Asserting an active edge
        again writes nothing and returns ``unchanged: true``.
        """
        return upsert_relation_impl(
            context,
            subject=subject,
            predicate=predicate,
            object=object,
            cardinality=cardinality,
            valid_from=valid_from,
        ).model_dump(mode="json")
