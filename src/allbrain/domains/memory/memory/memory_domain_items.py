from __future__ import annotations

from collections import defaultdict

from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.domains.memory.memory.memory_helpers import _agent, _display_text, build_session_items
from allbrain.domains.memory.memory.semantic_memory import MemoryItem, SemanticMemory
from allbrain.events import EventType
from allbrain.models.schemas import EventRead

_RUNTIME_CORE_TYPES = frozenset(
    {
        EventType.FINAL_DECISION_RECORDED.value,
        EventType.RUNTIME_FEEDBACK_RECORDED.value,
        EventType.PREDICTION_ERROR_DETECTED.value,
    }
)


def _session_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    return build_session_items(events, semantic)


def _goal_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    items: list[MemoryItem] = []
    for event in canonical_event_sort(events):
        if event.type != EventType.GOAL_SET.value or event.payload.get("task_id"):
            continue
        goal = event.payload.get("goal") or event.payload.get("description") or event.payload.get("summary")
        if not isinstance(goal, str) or not goal:
            continue
        items.append(
            semantic.make_item(
                id=f"goal:{event.id}",
                content=f"goal: {goal}; agent={event.agent_id or 'unknown'}",
                tags={"kind": "goal", "status": _display_text(event.payload.get("status") or "active")},
                timestamp=event.created_at,
                importance_score=0.7,
                source_event_ids=[event.id],
            )
        )
    return items


def _file_modification_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    grouped: dict[str, list[EventRead]] = defaultdict(list)
    for event in canonical_event_sort(events):
        if event.type != EventType.FILE_MODIFIED.value:
            continue
        path = event.file_path
        if isinstance(path, str) and path:
            grouped[path].append(event)
    items: list[MemoryItem] = []
    for path, file_events in sorted(grouped.items()):
        change_kinds = sorted({_display_text(event.payload.get("change_kind") or "unknown") for event in file_events})
        agents = sorted({agent for event in file_events if (agent := _agent(event))})
        confidences = sorted({_display_text(event.payload.get("confidence") or "unknown") for event in file_events})
        content = (
            f"file {path}: changes={','.join(change_kinds)}; "
            f"agents={','.join(agents) or 'unknown'}; "
            f"confidence={','.join(confidences)}; count={len(file_events)}"
        )
        items.append(
            semantic.make_item(
                id=f"file:{path}",
                content=content,
                tags={
                    "kind": "file_modification",
                    "file_path": path,
                    "change_kinds": ",".join(change_kinds),
                    "agents": ",".join(agents) or "unknown",
                },
                timestamp=file_events[-1].created_at,
                importance_score=0.65,
                source_event_ids=[event.id for event in file_events],
            )
        )
    return items


def _collaboration_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    grouped: dict[str, list[EventRead]] = defaultdict(list)
    for event in canonical_event_sort(events):
        collaboration_id = event.payload.get("collaboration_id")
        if isinstance(collaboration_id, str) and collaboration_id:
            grouped[collaboration_id].append(event)
    items: list[MemoryItem] = []
    for collaboration_id, collab_events in sorted(grouped.items()):
        status = (
            "success"
            if any(event.type == EventType.COLLABORATION_COMPLETED.value for event in collab_events)
            else "failed"
            if any(event.type == EventType.COLLABORATION_FAILED.value for event in collab_events)
            else "active"
        )
        agents = sorted({agent for event in collab_events if (agent := _agent(event))})
        objective = _display_text(
            next(
                (event.payload.get("objective") for event in collab_events if event.payload.get("objective")),
                collaboration_id,
            )
        )
        agents_str = ",".join(agents) or "unknown"
        content = f"collaboration {collaboration_id}: {objective}; status={status}; agents={agents_str}"
        items.append(
            semantic.make_item(
                id=f"collaboration:{collaboration_id}",
                content=content,
                tags={"kind": "collaboration", "collaboration_id": collaboration_id, "status": status},
                timestamp=collab_events[-1].created_at,
                importance_score=0.8 if status == "success" else 0.7,
                source_event_ids=[event.id for event in collab_events],
            )
        )
    return items


def _organizational_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    items: list[MemoryItem] = []
    for event in canonical_event_sort(events):
        if event.type == EventType.ORGANIZATIONAL_PATTERN_DISCOVERED.value:
            pattern_id = event.payload.get("pattern_id")
            if isinstance(pattern_id, str):
                kind = _display_text(event.payload.get("kind") or "organizational_pattern")
                summary = _display_text(event.payload.get("summary") or pattern_id)
                confidence = event.payload.get("confidence", 0.0)
                content = f"organizational pattern {kind}: {summary}; confidence={_display_text(confidence)}"
                items.append(
                    semantic.make_item(
                        id=f"organizational_pattern:{pattern_id}",
                        content=content,
                        tags={"kind": kind, "pattern_id": pattern_id, "status": "discovered"},
                        timestamp=event.created_at,
                        importance_score=float(event.payload.get("confidence", 0.7) or 0.7),
                        source_event_ids=[event.id],
                    )
                )
        elif event.type == EventType.RECOMMENDATION_GENERATED.value:
            recommendation_id = event.payload.get("recommendation_id")
            if isinstance(recommendation_id, str):
                kind = _display_text(event.payload.get("kind") or "recommendation")
                items.append(
                    semantic.make_item(
                        id=f"recommendation:{recommendation_id}",
                        content=(
                            f"recommendation {kind}: {_display_text(event.payload.get('subject'))}; "
                            f"confidence={_display_text(event.payload.get('confidence', 0.0))}"
                        ),
                        tags={
                            "kind": "recommendation",
                            "recommendation_kind": kind,
                            "recommendation_id": recommendation_id,
                        },
                        timestamp=event.created_at,
                        importance_score=float(event.payload.get("confidence", 0.6) or 0.6),
                        source_event_ids=[event.id],
                    )
                )
    return items


def _governance_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    items: list[MemoryItem] = []
    for event in canonical_event_sort(events):
        if event.type == EventType.GOVERNANCE_DECISION_SYNTHESIZED.value:
            decision_id = event.payload.get("decision_id")
            if isinstance(decision_id, str):
                decision = event.payload.get("decision")
                review_id = event.payload.get("review_id")
                alignment = event.payload.get("alignment_score")
                trajectory = event.payload.get("trajectory_score")
                content = (
                    f"governance decision {_display_text(decision)}: review={_display_text(review_id)}; "
                    f"alignment={_display_text(alignment)}; trajectory={_display_text(trajectory)}"
                )
                items.append(
                    semantic.make_item(
                        id=f"governance_decision:{decision_id}",
                        content=content,
                        tags={
                            "kind": "governance_decision",
                            "decision_id": decision_id,
                            "review_id": _display_text(review_id or ""),
                            "decision": _display_text(decision or "unknown"),
                        },
                        timestamp=event.created_at,
                        importance_score=float(event.payload.get("confidence", 0.7) or 0.7),
                        source_event_ids=[event.id],
                    )
                )
        elif event.type == EventType.GOVERNANCE_ALIGNMENT_EVALUATED.value:
            report_id = event.payload.get("report_id")
            if isinstance(report_id, str):
                items.append(
                    semantic.make_item(
                        id=f"alignment_report:{report_id}",
                        content=(
                            f"alignment report score={_display_text(event.payload.get('alignment_score'))}; "
                            f"drift={_display_text(event.payload.get('long_term_drift_score'))}; "
                            f"safety={_display_text(event.payload.get('safety_alignment_score'))}"
                        ),
                        tags={
                            "kind": "alignment_report",
                            "report_id": report_id,
                            "review_id": _display_text(event.payload.get("review_id") or ""),
                        },
                        timestamp=event.created_at,
                        importance_score=1.0 - float(event.payload.get("alignment_score", 0.7) or 0.7),
                        source_event_ids=[event.id],
                    )
                )
    return items


def _runtime_core_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    items: list[MemoryItem] = []
    for event in canonical_event_sort(events):
        if event.type not in _RUNTIME_CORE_TYPES:
            continue
        run_id = event.payload.get("run_id")
        if not isinstance(run_id, str):
            continue
        if event.type == EventType.FINAL_DECISION_RECORDED.value:
            items.append(
                semantic.make_item(
                    id=f"runtime_final_decision:{run_id}",
                    content=(
                        f"runtime final decision action={_display_text(event.payload.get('action'))}; "
                        f"reason={_display_text(event.payload.get('reason'))}; "
                        f"confidence={_display_text(event.payload.get('confidence'))}"
                    ),
                    tags={
                        "kind": "runtime_final_decision",
                        "run_id": run_id,
                        "action": _display_text(event.payload.get("action") or "unknown"),
                    },
                    timestamp=event.created_at,
                    importance_score=float(event.payload.get("confidence", 0.7) or 0.7),
                    source_event_ids=[event.id],
                )
            )
        elif event.type == EventType.RUNTIME_FEEDBACK_RECORDED.value:
            items.append(
                semantic.make_item(
                    id=f"runtime_feedback:{run_id}",
                    content=(
                        f"runtime feedback status={_display_text(event.payload.get('status'))}; "
                        f"mode={_display_text(event.payload.get('execute_mode'))}"
                    ),
                    tags={
                        "kind": "runtime_feedback",
                        "run_id": run_id,
                        "status": _display_text(event.payload.get("status") or "unknown"),
                    },
                    timestamp=event.created_at,
                    importance_score=0.7,
                    source_event_ids=[event.id],
                )
            )
        elif event.type == EventType.PREDICTION_ERROR_DETECTED.value:
            items.append(
                semantic.make_item(
                    id=f"prediction_error:{event.id}",
                    content=(f"prediction error delta={_display_text(event.payload.get('error_delta'))}; run={run_id}"),
                    tags={"kind": "prediction_error", "run_id": run_id},
                    timestamp=event.created_at,
                    importance_score=0.9,
                    source_event_ids=[event.id],
                )
            )
    return items
