from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.events.relations import KnowledgeRelation, KnowledgeRelationRetraction
from allbrain.models.schemas import EventRead

CONFLICT_LIMIT = 1000


def build_knowledge_graph(
    events: list[EventRead],
    *,
    entity: str | None = None,
    predicate: str | None = None,
    hops: int = 1,
    as_of: datetime | None = None,
    promoted_event_ids: set[str] | None = None,
) -> dict[str, Any]:
    at = as_of or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    ordered = canonical_event_sort(events)
    visible = _visible_events(ordered, promoted_event_ids)
    assertions, retractions, invalid_ids = _parse_relation_events(visible)
    event_ids = {event.id: event for event in visible}
    ends, unresolved_ids = _resolve_retraction_ends(assertions, retractions, event_ids, invalid_ids)
    active_relations = _active_relations(assertions, ends, at)
    if predicate is not None:
        active_relations = [edge for edge in active_relations if edge["predicate"] == predicate]
    relations = _traverse_hops(active_relations, start_entity=entity, hops=hops) if entity else active_relations
    entities = sorted({edge[key] for edge in relations for key in ("subject", "object")})
    if entity and (predicate is not None or hops > 1):
        reached = {entity, *entities}
        in_reach = [edge for edge in active_relations if edge["subject"] in reached]
        conflicts, pair_count = _detect_conflicts(in_reach, assertions, None)
    else:
        conflicts, pair_count = _detect_conflicts(active_relations, assertions, entity)
    return {
        "entities": entities,
        "relations": relations,
        "as_of": at.isoformat(),
        "invalid_relation_event_ids": invalid_ids,
        "unresolved_retraction_event_ids": unresolved_ids,
        "conflicts": conflicts,
        "conflicts_truncated": pair_count > len(conflicts),
        "conflict_pair_count": pair_count,
        "conflict_limit": CONFLICT_LIMIT,
    }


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
            ends = {edge["subject"], edge["object"]}
            if ends & frontier:
                matched_indices.add(idx)
                next_frontier |= ends - visited
        visited |= next_frontier
        frontier = next_frontier
    return [relations[idx] for idx in sorted(matched_indices)]


def _visible_events(ordered: list[EventRead], promoted_event_ids: set[str] | None) -> list[EventRead]:
    promoted = {
        (event.project_id, event.caused_by)
        for event in ordered
        if event.type in ("quarantine_lifted", "QUARANTINE_LIFTED") and not event.quarantined and event.caused_by
    }
    extra_promoted = promoted_event_ids or set()
    return [
        event
        for event in ordered
        if not event.quarantined or (event.project_id, event.id) in promoted or event.id in extra_promoted
    ]


def _parse_relation_events(
    visible: list[EventRead],
) -> tuple[
    dict[str, tuple[EventRead, KnowledgeRelation]],
    list[tuple[EventRead, KnowledgeRelationRetraction]],
    list[str],
]:
    invalid_ids: list[str] = []
    assertions: dict[str, tuple[EventRead, KnowledgeRelation]] = {}
    retractions: list[tuple[EventRead, KnowledgeRelationRetraction]] = []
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
    return assertions, retractions, invalid_ids


def _resolve_retraction_ends(
    assertions: dict[str, tuple[EventRead, KnowledgeRelation]],
    retractions: list[tuple[EventRead, KnowledgeRelationRetraction]],
    event_ids: dict[str, EventRead],
    invalid_ids: list[str],
) -> tuple[dict[str, datetime], list[str]]:
    ends: dict[str, datetime] = {}
    unresolved_ids: list[str] = []
    for event, retraction in retractions:
        source = assertions.get(retraction.source_event_id)
        if source is None:
            target_list = invalid_ids if retraction.source_event_id in event_ids else unresolved_ids
            target_list.append(event.id)
            continue
        if source[0].project_id != event.project_id:
            invalid_ids.append(event.id)
            continue
        previous_end = ends.get(retraction.source_event_id)
        if previous_end is None or retraction.valid_from < previous_end:
            ends[retraction.source_event_id] = retraction.valid_from
    return ends, unresolved_ids


def _active_relations(
    assertions: dict[str, tuple[EventRead, KnowledgeRelation]],
    ends: dict[str, datetime],
    at: datetime,
) -> list[dict[str, Any]]:
    active: list[dict[str, Any]] = []
    for event, relation in assertions.values():
        end = relation.valid_to
        if event.id in ends and (end is None or ends[event.id] < end):
            end = ends[event.id]
        if relation.valid_from > at or (end is not None and at >= end):
            continue
        active.append(
            {
                **relation.model_dump(mode="json"),
                "valid_to": end.isoformat() if end else None,
                "source_event_id": event.id,
                "agent_id": event.agent_id,
            }
        )
    return active


def _new_pair_count_for_edge(
    edge: dict[str, Any],
    counts: dict[str, int],
    total: int,
    same: int,
    entity: str | None,
) -> int:
    if entity is None or entity in (edge["subject"], edge["object"]):
        return total - same
    return counts.get(entity, 0)


def _append_conflict_runs(
    conflicts: list[dict[str, Any]],
    runs: list[tuple[str, list[dict[str, Any]]]],
    edge: dict[str, Any],
    entity: str | None,
) -> None:
    edge_matches_entity = entity is None or entity in (edge["subject"], edge["object"])
    for target, previous in runs:
        if target == edge["object"]:
            continue
        if not edge_matches_entity and target != entity:
            continue
        for other in previous:
            conflicts.append(
                {
                    "kind": "knowledge_relation",
                    "subject": edge["subject"],
                    "predicate": edge["predicate"],
                    "objects": [other["object"], edge["object"]],
                    "evidence_event_ids": [other["source_event_id"], edge["source_event_id"]],
                    "agents": sorted({other["agent_id"] or "unknown", edge["agent_id"] or "unknown"}),
                    "resolution": "manual_review",
                    "score": 1.0,
                }
            )
            if len(conflicts) == CONFLICT_LIMIT:
                return


def _detect_conflicts(
    active_relations: list[dict[str, Any]],
    assertions: dict[str, tuple[EventRead, KnowledgeRelation]],
    entity: str | None,
) -> tuple[list[dict[str, Any]], int]:
    conflicts: list[dict[str, Any]] = []
    buckets: dict[tuple[int, str, str], list[tuple[str, list[dict[str, Any]]]]] = {}
    object_counts: dict[tuple[int, str, str], dict[str, int]] = {}
    bucket_counts: dict[tuple[int, str, str], int] = {}
    pair_count = 0
    for edge in active_relations:
        if edge["cardinality"] != "one":
            continue
        project_id = assertions[edge["source_event_id"]][0].project_id
        key = (project_id, edge["subject"], edge["predicate"])
        runs = buckets.setdefault(key, [])
        counts = object_counts.setdefault(key, {})
        total = bucket_counts.get(key, 0)
        same = counts.get(edge["object"], 0)
        new_pairs = _new_pair_count_for_edge(edge, counts, total, same, entity)
        pair_count += new_pairs
        if new_pairs and len(conflicts) < CONFLICT_LIMIT:
            _append_conflict_runs(conflicts, runs, edge, entity)
        counts[edge["object"]] = same + 1
        bucket_counts[key] = total + 1
        if runs and runs[-1][0] == edge["object"]:
            runs[-1][1].append(edge)
        else:
            runs.append((edge["object"], [edge]))
    return conflicts, pair_count
