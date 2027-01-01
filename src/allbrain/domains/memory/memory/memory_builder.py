from __future__ import annotations

from collections import defaultdict
from typing import Any

from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.domains.memory.memory.memory_domain_items import _file_modification_items
from allbrain.domains.memory.memory.memory_helpers import _display_text, build_session_items
from allbrain.domains.memory.memory.semantic_memory import FINISHED_STATUSES, MemoryItem, SemanticMemory
from allbrain.events import EventType
from allbrain.events.numbers import finite_number
from allbrain.models.schemas import EventRead
from allbrain.orchestrator.task_state import TASK_EVENT_TYPES, TaskStateReducer
from allbrain.security.redaction import mask_before_cut

MEMORY_EVENT_TYPES: frozenset[str] = frozenset(TASK_EVENT_TYPES) | frozenset(
    {
        EventType.SESSION_SUMMARY.value,
        EventType.GOAL_SET.value,
        EventType.EVIDENCE_RECORDED.value,
        EventType.FINAL_DECISION_RECORDED.value,
        EventType.SEMANTIC_CONCEPT_CREATED.value,
        EventType.RECOMMENDATION_REJECTED.value,
        EventType.FAILURE.value,
        EventType.RUNTIME_FEEDBACK_RECORDED.value,
        EventType.PREDICTION_ERROR_DETECTED.value,
    }
)
# Kinds that come from a few event types only; other events must not use up the limit of an explicit search.
EXTRA_KIND_EVENT_TYPES: dict[str, frozenset[str]] = {
    "session": frozenset({EventType.SESSION_SUMMARY.value}),
    "goal": frozenset({EventType.GOAL_SET.value}),
    "collaboration": frozenset(
        {
            EventType.TEAM_CREATED.value,
            EventType.COLLABORATION_STARTED.value,
            EventType.COLLABORATION_COMPLETED.value,
            EventType.COLLABORATION_FAILED.value,
            EventType.DELEGATION_CREATED.value,
            EventType.DELEGATION_COMPLETED.value,
            EventType.DELEGATION_FAILED.value,
            EventType.NEGOTIATION_STARTED.value,
            EventType.NEGOTIATION_COMPLETED.value,
            EventType.NEGOTIATION_TIMEOUT.value,
            EventType.PROPOSAL_CREATED.value,
            EventType.PROPOSAL_ACCEPTED.value,
            EventType.PROPOSAL_REJECTED.value,
            EventType.VOTE_CAST.value,
            EventType.CONSENSUS_REACHED.value,
            EventType.CONSENSUS_FAILED.value,
            EventType.SUPERVISOR_INTERVENTION.value,
        }
    ),
    "organizational_pattern": frozenset({EventType.ORGANIZATIONAL_PATTERN_DISCOVERED.value}),
    "recommendation": frozenset({EventType.RECOMMENDATION_GENERATED.value}),
    "governance_decision": frozenset({EventType.GOVERNANCE_DECISION_SYNTHESIZED.value}),
    "alignment_report": frozenset({EventType.GOVERNANCE_ALIGNMENT_EVALUATED.value}),
    "runtime_feedback": frozenset({EventType.RUNTIME_FEEDBACK_RECORDED.value}),
    "prediction_error": frozenset({EventType.PREDICTION_ERROR_DETECTED.value}),
    "file_modification": frozenset({EventType.FILE_MODIFIED.value}),
}


def _memory_status(status: Any) -> str:
    if status == "completed":
        return "success"
    if status in {"failed", "blocked", "deleted"}:
        return status
    return "active"


class MemoryBuilder:
    def build(self, events: list[EventRead]) -> list[MemoryItem]:
        semantic = SemanticMemory()
        items: list[MemoryItem] = []
        events_by_task: dict[str, list[EventRead]] = defaultdict(list)
        ordered_events = canonical_event_sort(events)
        task_state = TaskStateReducer().build(ordered_events)["tasks"]
        for event in ordered_events:
            if event.type in {EventType.TOOL_CALL.value, EventType.TOOL_CALL_OUTCOME.value}:
                continue
            task_id = event.payload.get("task_id")
            if isinstance(task_id, str) and task_id:
                events_by_task[task_id].append(event)

        for task_id, task_events in sorted(events_by_task.items()):
            projected_task = task_state.get(task_id, {})
            status = _memory_status(projected_task.get("status"))
            if status == "deleted":
                continue
            goal = projected_task.get("goal") or self._other_goal(task_events) or task_id
            outcome_event = self._outcome_event(task_events, status)
            done = self._latest_done(task_events, task_events[-1].session_id)
            outcome, outcome_fields = self._outcome(outcome_event)
            summary = self._task_summary(task_id, task_events, goal=goal, status=status, done=done, outcome=outcome)
            items.append(
                semantic.make_item(
                    id=f"workflow:{task_id}",
                    content=summary,
                    tags={
                        "kind": "workflow",
                        "task_id": task_id,
                        "status": status,
                        "agent": self._last_agent(task_events) or "unknown",
                        "has_done": "true" if done else "false",
                        "outcome_fields": ",".join(outcome_fields),
                        **({"outcome_event_id": outcome_event.id} if outcome_event else {}),
                    },
                    timestamp=task_events[-1].created_at,
                    importance_score=self._importance(status),
                    source_event_ids=[event.id for event in task_events],
                )
            )
            failure = self._failure_pattern(task_id, task_events)
            if failure:
                items.append(
                    semantic.make_item(
                        id=f"failure:{task_id}",
                        content=failure,
                        tags={
                            "kind": "failure_pattern",
                            "task_id": task_id,
                            "agent": self._failed_agent(task_events) or "unknown",
                            "reason": self._failure_reason(task_events) or "unknown",
                        },
                        timestamp=task_events[-1].created_at,
                        importance_score=0.9,
                        source_event_ids=[event.id for event in task_events],
                    )
                )
            fallback = self._fallback_pattern(task_id, task_events, status)
            if fallback:
                items.append(
                    semantic.make_item(
                        id=f"fallback:{task_id}",
                        content=fallback,
                        tags={"kind": "fallback_pattern", "task_id": task_id},
                        timestamp=task_events[-1].created_at,
                        importance_score=0.8,
                        source_event_ids=[event.id for event in task_events],
                    )
                )
        items.extend(self._session_items(events, semantic))
        items.extend(self._goal_items(events, semantic))
        items.extend(_file_modification_items(events, semantic))
        items.extend(self._knowledge_items(events, semantic))
        items.extend(self._collaboration_items(events, semantic))
        items.extend(self._organizational_items(events, semantic))
        items.extend(self._governance_items(events, semantic))
        items.extend(self._runtime_core_items(events, semantic))
        return items

    def _session_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
        return build_session_items(events, semantic)

    def _goal_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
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

    def _knowledge_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
        items: list[MemoryItem] = []
        for event in canonical_event_sort(events):
            if event.payload.get("memory_id"):
                continue
            built = _build_knowledge_item(event, semantic)
            if built is not None:
                items.append(built)
        return items

    def _other_goal(self, events: list[EventRead]) -> Any:
        """Return a goal that only other events carry; a goal removed from the task itself stays removed."""
        others = (event.payload.get("goal") for event in reversed(events) if event.type not in _GOAL_EVENTS)
        return next(filter(None, others), None)

    def _task_summary(
        self,
        task_id: str,
        events: list[EventRead],
        *,
        goal: Any,
        status: str,
        done: str | None,
        outcome: str,
    ) -> str:
        if not isinstance(goal, str):
            goal = _display_text(goal)
        if status in FINISHED_STATUSES:
            # The next step and the last progress note of finished work are history; the outcome replaces them.
            goal = str(goal).partition("| next:")[0].strip() or goal
            done = None if outcome else done
        agents = ", ".join(dict.fromkeys(agent for event in events if (agent := _agent(event))))
        outcome_event = self._outcome_event(events, status)
        failure = self._failure_reason([outcome_event]) if outcome_event and status == "failed" else None
        summary = f"task {task_id}: {goal}; status={status}; agents={agents or 'unknown'}; failure={failure or 'none'}"
        if done:
            summary = f"{summary}; done={done}"
        return f"{summary}; {outcome}" if outcome else summary

    def _outcome_event(self, events: list[EventRead], status: str) -> EventRead | None:
        closing_type = _CLOSING_EVENTS.get(status)
        for event in reversed(events):
            if closing_type is not None:
                # Late worker events do not reopen a closed task, so they do not hide how it ended.
                if event.type == closing_type:
                    return event
                continue
            if event.type in _TASK_CLOSING_EVENTS:
                # The task was reopened: an earlier closing event is history, not the current outcome.
                return None
            if event.type in _OUTCOME_EVENT_TYPES:
                return event
            if event.type in _TASK_EVENT_BOUNDARIES:
                return None
        return None

    def _latest_done(self, events: list[EventRead], session_id: int | None) -> str | None:
        """Return the latest done note from the current attempt's session."""
        for event in reversed(events):
            if event.type in _ATTEMPT_START_EVENTS or event.type in _TASK_CLOSING_EVENTS:
                return None
            if session_id is not None and event.session_id != session_id:
                continue
            if event.type == EventType.TASK_UPDATED.value:
                done = event.payload.get("done")
                if isinstance(done, str) and done.strip():
                    return mask_before_cut(done, 400).strip()
        return None

    def _outcome(self, event: EventRead | None) -> tuple[str, list[str]]:
        if event is None:
            return "", []
        parts: list[str] = []
        fields: list[str] = []
        for key in _OUTCOME_FIELDS:
            formatted = _format_outcome_value(event.payload.get(key))
            if formatted is not None:
                parts.append(f"{key}={formatted}")
                fields.append(key)
        return "; ".join(parts), fields

    def _importance(self, status: str) -> float:
        if status == "failed":
            return 0.8
        if status == "success":
            return 0.7
        return 0.4

    def _last_agent(self, events: list[EventRead]) -> str | None:
        for event in reversed(events):
            agent = _agent(event)
            if agent:
                return agent
        return None

    def _failure_reason(self, events: list[EventRead]) -> str | None:
        for event in reversed(events):
            if event.type in {EventType.TASK_FAILED.value, EventType.AGENT_EXECUTION_FAILED.value}:
                reason = event.payload.get("reason") or event.payload.get("error") or event.payload.get("error_type")
                if isinstance(reason, str) and reason:
                    return reason
        return None

    def _failed_agent(self, events: list[EventRead]) -> str | None:
        for event in reversed(events):
            if event.type in {EventType.TASK_FAILED.value, EventType.AGENT_EXECUTION_FAILED.value}:
                agent = _agent(event)
                if agent:
                    return agent
        return None

    def _failure_pattern(self, task_id: str, events: list[EventRead]) -> str | None:
        reason = self._failure_reason(events)
        agent = self._failed_agent(events)
        if not reason:
            return None
        return f"failure pattern task={task_id} agent={agent or 'unknown'} reason={reason}"

    def _fallback_pattern(self, task_id: str, events: list[EventRead], status: str) -> str | None:
        assignments = [
            _agent(event) for event in events if event.type == EventType.TASK_ASSIGNED.value and _agent(event)
        ]
        if len(assignments) < 2:
            return None
        return f"fallback pattern task={task_id}: {assignments[0]} -> {assignments[-1]} status={status}"

    def _collaboration_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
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

    def _organizational_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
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
                            importance_score=finite_number(event.payload.get("confidence"), 0.7),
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
                            importance_score=finite_number(event.payload.get("confidence"), 0.6),
                            source_event_ids=[event.id],
                        )
                    )
        return items

    def _governance_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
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
                            importance_score=finite_number(event.payload.get("confidence"), 0.7),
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
                            importance_score=1.0 - finite_number(event.payload.get("alignment_score"), 0.7),
                            source_event_ids=[event.id],
                        )
                    )
        return items

    def _runtime_core_items(self, events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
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
                        importance_score=finite_number(event.payload.get("confidence"), 0.7),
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
                        content=(
                            f"prediction error delta={_display_text(event.payload.get('error_delta'))}; run={run_id}"
                        ),
                        tags={"kind": "prediction_error", "run_id": run_id},
                        timestamp=event.created_at,
                        importance_score=0.9,
                        source_event_ids=[event.id],
                    )
                )
        return items


_TASK_EVENT_BOUNDARIES = {
    EventType.TASK_CREATED.value,
    EventType.TASK_ASSIGNED.value,
    EventType.TASK_STARTED.value,
    EventType.TASK_REQUEUED.value,
    EventType.LEASE_EXPIRED.value,
    EventType.AGENT_EXECUTION_STARTED.value,
    EventType.AGENT_EXECUTION_COMPLETED.value,
    EventType.TASK_COMPLETED.value,
    EventType.TASK_FAILED.value,
    EventType.TASK_BLOCKED.value,
    EventType.TASK_DELETED.value,
}
_GOAL_EVENTS = {EventType.TASK_CREATED.value, EventType.TASK_STARTED.value, EventType.TASK_UPDATED.value}
_CLOSING_EVENTS = {"success": EventType.TASK_COMPLETED.value, "failed": EventType.TASK_FAILED.value}
_TASK_CLOSING_EVENTS = frozenset(_CLOSING_EVENTS.values())
_OUTCOME_EVENT_TYPES = {
    EventType.TASK_COMPLETED.value,
    EventType.TASK_FAILED.value,
    EventType.AGENT_EXECUTION_COMPLETED.value,
    EventType.AGENT_EXECUTION_FAILED.value,
}
_ATTEMPT_START_EVENTS = {
    EventType.TASK_CREATED.value,
    EventType.TASK_ASSIGNED.value,
    EventType.TASK_STARTED.value,
    EventType.TASK_REQUEUED.value,
    EventType.LEASE_EXPIRED.value,
    EventType.AGENT_EXECUTION_STARTED.value,
}
_RUNTIME_CORE_TYPES = frozenset(
    {
        EventType.FINAL_DECISION_RECORDED.value,
        EventType.RUNTIME_FEEDBACK_RECORDED.value,
        EventType.PREDICTION_ERROR_DETECTED.value,
    }
)
_OUTCOME_FIELDS = (
    "root_cause",
    "solution",
    "decision",
    "outcome",
    "verification",
    "summary",
    "result",
    "open_issues",
    "output",  # what complete_task stores
)


def _format_outcome_value(value: object) -> str | None:
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (list, tuple)):
        text = " | ".join(item.strip() for item in value if isinstance(item, str) and item.strip())
    else:
        return None
    return mask_before_cut(text, 400) if text else None


def _agent(event: EventRead) -> str | None:
    value = (
        event.payload.get("agent_id")
        or event.payload.get("from_agent")
        or event.payload.get("to_agent")
        or event.agent_id
    )
    return value if isinstance(value, str) and value else None


def _first_text(payload: dict[str, object], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return mask_before_cut(value.strip(), 400)
    return None


def _build_knowledge_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    etype = event.type
    if etype == EventType.FINAL_DECISION_RECORDED.value:
        return _decision_event_item(event, semantic)
    if etype == EventType.EVIDENCE_RECORDED.value:
        return _evidence_event_item(event, semantic)
    if etype == EventType.SEMANTIC_CONCEPT_CREATED.value:
        return _concept_event_item(event, semantic)
    if etype == EventType.RECOMMENDATION_REJECTED.value:
        return _rejected_recommendation_item(event, semantic)
    if etype == EventType.FAILURE.value and not event.payload.get("task_id"):
        return _standalone_failure_item(event, semantic)
    return None


def _decision_event_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    if isinstance(event.payload.get("run_id"), str):
        return None
    title = _first_text(event.payload, "decision", "title", "action", "summary")
    reason = _first_text(event.payload, "rationale", "reason", "description")
    if not title and not reason:
        return None
    parts = [f"decision: {title}" if title else "decision"]
    if reason:
        parts.append(f"rationale={reason}")
    return semantic.make_item(
        id=f"decision:{event.id}",
        content="; ".join(parts),
        tags={"kind": "decision", "agent": _agent(event) or "unknown"},
        timestamp=event.created_at,
        importance_score=0.85,
        source_event_ids=[event.id],
    )


def _evidence_event_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    summary = _first_text(event.payload, "summary", "claim", "evidence", "description", "content", "context_key")
    if not summary:
        return None
    source = _first_text(event.payload, "source", "context_key")
    content = f"evidence: {summary}" + (f"; source={source}" if source and source != summary else "")
    return semantic.make_item(
        id=f"evidence:{event.id}",
        content=content,
        tags={"kind": "fact", "event_type": EventType.EVIDENCE_RECORDED.value, "agent": _agent(event) or "unknown"},
        timestamp=event.created_at,
        importance_score=0.75,
        source_event_ids=[event.id],
    )


def _concept_event_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    name = _first_text(event.payload, "name", "concept", "title", "concept_id")
    desc = _first_text(event.payload, "description", "summary", "definition", "content")
    if not name and not desc:
        return None
    parts = [f"concept: {name or 'unnamed'}"]
    if desc:
        parts.append(desc)
    concept_key = _first_text(event.payload, "concept_id") or event.id
    return semantic.make_item(
        id=f"concept:{concept_key}",
        content="; ".join(parts),
        tags={
            "kind": "fact",
            "event_type": EventType.SEMANTIC_CONCEPT_CREATED.value,
            "agent": _agent(event) or "unknown",
        },
        timestamp=event.created_at,
        importance_score=0.75,
        source_event_ids=[event.id],
    )


def _rejected_recommendation_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    subject = _first_text(event.payload, "subject", "title", "recommendation", "recommendation_id")
    reason = _first_text(event.payload, "reason", "rationale", "summary", "description")
    if not subject and not reason:
        return None
    parts = [f"rejected alternative: {subject or 'recommendation'}"]
    if reason:
        parts.append(f"reason={reason}")
    rec_key = _first_text(event.payload, "recommendation_id") or event.id
    return semantic.make_item(
        id=f"rejected_alternative:{rec_key}",
        content="; ".join(parts),
        tags={"kind": "rejected_alternative", "agent": _agent(event) or "unknown"},
        timestamp=event.created_at,
        importance_score=0.8,
        source_event_ids=[event.id],
    )


def _standalone_failure_item(event: EventRead, semantic: SemanticMemory) -> MemoryItem | None:
    reason = _first_text(event.payload, "reason", "error", "message", "root_cause", "summary", "description")
    if not reason:
        return None
    root_cause = _first_text(event.payload, "root_cause")
    agent = _agent(event) or "unknown"
    content = f"failure pattern agent={agent} reason={reason}"
    if root_cause and root_cause != reason:
        content = f"{content}; root_cause={root_cause}"
    return semantic.make_item(
        id=f"failure:{event.id}",
        content=content,
        tags={"kind": "failure_pattern", "agent": agent, "reason": reason},
        timestamp=event.created_at,
        importance_score=0.85,
        source_event_ids=[event.id],
    )
