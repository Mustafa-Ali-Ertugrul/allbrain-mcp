from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.events.relations import KnowledgeRelation, KnowledgeRelationRetraction
from allbrain.models.schemas import EventRead

CONFLICT_LIMIT = 1000


def build_knowledge_graph(
    events: list[EventRead], *, entity: str | None = None, as_of: datetime | None = None,
    promoted_event_ids: set[str] | None = None,
) -> dict[str, Any]:
    at = as_of or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    ordered = canonical_event_sort(events)
    promoted = {
        (event.project_id, event.caused_by) for event in ordered
        if event.type in ("quarantine_lifted", "QUARANTINE_LIFTED") and not event.quarantined and event.caused_by
    }
    visible = [
        event for event in ordered
        if not event.quarantined or (event.project_id, event.id) in promoted
        or event.id in (promoted_event_ids or set())
    ]
    relations: list[dict[str, Any]] = []
    invalid_ids: list[str] = []
    unresolved_ids: list[str] = []
    assertions: dict[str, tuple[EventRead, KnowledgeRelation]] = {}
    retractions: list[tuple[EventRead, KnowledgeRelationRetraction]] = []
    event_ids = {event.id: event for event in visible}
    for event in visible:
        if event.type not in ("knowledge_relation_asserted", "knowledge_relation_retracted"):
            continue
        try:
            if event.type == "knowledge_relation_asserted":
                assertions[event.id] = (event, KnowledgeRelation.model_validate(event.payload))
            else:
                retractions.append((event, KnowledgeRelationRetraction.model_validate(event.payload)))
        except ValidationError:
            invalid_ids.append(event.id)
    ends: dict[str, datetime] = {}
    for event, retraction in retractions:
        source = assertions.get(retraction.source_event_id)
        if source is None:
            if retraction.source_event_id in event_ids:
                invalid_ids.append(event.id)
            else:
                unresolved_ids.append(event.id)
            continue
        if source[0].project_id != event.project_id:
            invalid_ids.append(event.id)
            continue
        previous_end = ends.get(retraction.source_event_id)
        if previous_end is None or retraction.valid_from < previous_end:
            ends[retraction.source_event_id] = retraction.valid_from
    for event, relation in assertions.values():
        if entity and entity not in (relation.subject, relation.object):
            continue
        end = relation.valid_to
        if event.id in ends and (end is None or ends[event.id] < end):
            end = ends[event.id]
        if relation.valid_from > at or (end is not None and at >= end):
            continue
        relations.append({
            **relation.model_dump(mode="json"), "valid_to": end.isoformat() if end else None,
            "source_event_id": event.id, "agent_id": event.agent_id,
        })
    conflicts: list[dict[str, Any]] = []
    buckets: dict[tuple[int, str, str], list[tuple[str, list[dict[str, Any]]]]] = {}
    object_counts: dict[tuple[int, str, str], dict[str, int]] = {}
    bucket_counts: dict[tuple[int, str, str], int] = {}
    pair_count = 0
    for edge in relations:
        if edge["cardinality"] != "one":
            continue
        project_id = assertions[edge["source_event_id"]][0].project_id
        key = (project_id, edge["subject"], edge["predicate"])
        runs = buckets.setdefault(key, [])
        counts = object_counts.setdefault(key, {})
        total = bucket_counts.get(key, 0)
        same = counts.get(edge["object"], 0)
        new_pairs = total - same
        pair_count += new_pairs
        if new_pairs and len(conflicts) < CONFLICT_LIMIT:
            for target, previous in runs:
                if target == edge["object"]:
                    continue
                for other in previous:
                    conflicts.append({
                        "kind": "knowledge_relation", "subject": edge["subject"], "predicate": edge["predicate"],
                        "objects": [other["object"], edge["object"]],
                        "evidence_event_ids": [other["source_event_id"], edge["source_event_id"]],
                        "agents": sorted({other["agent_id"] or "unknown", edge["agent_id"] or "unknown"}),
                        "resolution": "manual_review", "score": 1.0,
                    })
                    if len(conflicts) == CONFLICT_LIMIT:
                        break
                if len(conflicts) == CONFLICT_LIMIT:
                    break
        counts[edge["object"]] = same + 1
        bucket_counts[key] = total + 1
        if runs and runs[-1][0] == edge["object"]:
            runs[-1][1].append(edge)
        else:
            runs.append((edge["object"], [edge]))
    entities = sorted({edge[key] for edge in relations for key in ("subject", "object")})
    return {
        "entities": entities, "relations": relations, "as_of": at.isoformat(),
        "invalid_relation_event_ids": invalid_ids,
        "unresolved_retraction_event_ids": unresolved_ids,
        "conflicts": conflicts,
        "conflicts_truncated": pair_count > len(conflicts),
        "conflict_pair_count": pair_count,
        "conflict_limit": CONFLICT_LIMIT,
    }
