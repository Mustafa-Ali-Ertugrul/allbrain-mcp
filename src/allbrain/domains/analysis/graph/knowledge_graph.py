from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.events.relations import KnowledgeRelation
from allbrain.models.schemas import EventRead


def build_knowledge_graph(
    events: list[EventRead], *, entity: str | None = None, as_of: datetime | None = None
) -> dict[str, Any]:
    at = as_of or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    relations = []
    invalid_ids = []
    for event in canonical_event_sort(events):
        if event.type != "knowledge_relation_asserted":
            continue
        try:
            relation = KnowledgeRelation.model_validate(event.payload)
        except ValidationError:
            invalid_ids.append(event.id)
            continue
        if entity and entity not in (relation.subject, relation.object):
            continue
        if relation.valid_from > at or (relation.valid_to is not None and at >= relation.valid_to):
            continue
        relations.append({**relation.model_dump(mode="json"), "source_event_id": event.id, "agent_id": event.agent_id})
    entities = sorted({edge[key] for edge in relations for key in ("subject", "object")})
    return {
        "entities": entities, "relations": relations, "as_of": at.isoformat(),
        "invalid_relation_event_ids": invalid_ids,
    }
