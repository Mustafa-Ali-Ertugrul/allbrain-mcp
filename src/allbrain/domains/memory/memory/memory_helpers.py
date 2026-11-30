from __future__ import annotations

from datetime import UTC, datetime

from allbrain.domains.memory.memory.semantic_memory import MemoryItem, SemanticMemory
from allbrain.events import EventType
from allbrain.models.schemas import EventRead


def _agent(event):
    value = (
        event.payload.get("agent_id")
        or event.payload.get("from_agent")
        or event.payload.get("to_agent")
        or event.agent_id
    )
    return value if isinstance(value, str) and value else None


def _latest_session_summary_events(events: list[EventRead]) -> list[EventRead]:
    """Return the latest summary per session from already-loaded events.

    Callers must pass project-scoped, visibility-filtered events; this helper
    does not filter quarantined or unsafe summaries.
    """
    latest: dict[str, EventRead] = {}
    for event in events:
        if event.type != EventType.SESSION_SUMMARY.value:
            continue
        session_id = str(event.payload.get("session_id") or event.session_id)
        current = latest.get(session_id)
        if current is None or _recency_key(event) > _recency_key(current):
            latest[session_id] = event
    return sorted(latest.values(), key=_recency_key)


def _recency_key(event: EventRead) -> tuple[int, datetime, str]:
    position = event.stream_position if event.stream_position is not None else -1
    return (position, _as_utc(event.created_at), event.id)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def build_session_items(events: list[EventRead], semantic: SemanticMemory) -> list[MemoryItem]:
    items: list[MemoryItem] = []
    for event in _latest_session_summary_events(events):
        payload = event.payload
        session_id = str(payload.get("session_id") or event.session_id)
        goals = "; ".join(str(value) for value in payload.get("goals", []) if value)
        files = ", ".join(str(value) for value in payload.get("files", []) if value)
        tools = ", ".join(str(value) for value in payload.get("tools", []) if value)
        errors = "; ".join(str(value) for value in payload.get("errors", []) if value)
        status = str(payload.get("status") or "unknown")
        agent = str(payload.get("agent") or event.agent_id or "unknown")
        content = (
            f"session {session_id}: status={status}; agent={agent}; "
            f"goals={goals or 'none'}; files={files or 'none'}; "
            f"tools={tools or 'none'}; errors={errors or 'none'}"
        )
        match_content = (
            f"session {session_id}: status={status}; agent={agent}; goals={goals or 'none'}; errors={errors or 'none'}"
        )
        items.append(
            semantic.make_item(
                id=f"session:{session_id}",
                content=content,
                tags={"kind": "session", "session_id": session_id, "status": status, "agent": agent},
                timestamp=event.created_at,
                importance_score=0.8 if errors else 0.65,
                source_event_ids=[event.id],
                match_content=match_content,
            )
        )
    return items


def _task_summary(task_id: str, events: list[EventRead]) -> str:
    goal = next((event.payload.get("goal") for event in events if event.payload.get("goal")), task_id)
    status = _status(events)
    agents = ", ".join(dict.fromkeys(agent for event in events if (agent := _agent(event))))
    failure = _failure_reason(events)
    return f"task {task_id}: {goal}; status={status}; agents={agents or 'unknown'}; failure={failure or 'none'}"


def _status(events: list[EventRead]) -> str:
    if any(event.type == EventType.TASK_COMPLETED.value for event in events):
        return "success"
    if any(event.type in {EventType.TASK_FAILED.value, EventType.AGENT_EXECUTION_FAILED.value} for event in events):
        return "failed"
    if any(event.type == EventType.TASK_BLOCKED.value for event in events):
        return "blocked"
    return "active"


def _importance(events: list[EventRead]) -> float:
    if _status(events) == "failed":
        return 0.8
    if _status(events) == "success":
        return 0.7
    return 0.4


def _last_agent(events: list[EventRead]) -> str | None:
    for event in reversed(events):
        agent = _agent(event)
        if agent:
            return agent
    return None


def _failure_reason(events: list[EventRead]) -> str | None:
    for event in reversed(events):
        if event.type in {EventType.TASK_FAILED.value, EventType.AGENT_EXECUTION_FAILED.value}:
            reason = event.payload.get("reason") or event.payload.get("error") or event.payload.get("error_type")
            if isinstance(reason, str) and reason:
                return reason
    return None


def _failed_agent(events: list[EventRead]) -> str | None:
    for event in reversed(events):
        if event.type in {EventType.TASK_FAILED.value, EventType.AGENT_EXECUTION_FAILED.value}:
            agent = _agent(event)
            if agent:
                return agent
    return None


def _failure_pattern(task_id: str, events: list[EventRead]) -> str | None:
    reason = _failure_reason(events)
    agent = _failed_agent(events)
    if not reason:
        return None
    return f"failure pattern task={task_id} agent={agent or 'unknown'} reason={reason}"


def _fallback_pattern(task_id: str, events: list[EventRead]) -> str | None:
    assignments = [_agent(event) for event in events if event.type == EventType.TASK_ASSIGNED.value and _agent(event)]
    if len(assignments) < 2:
        return None
    return f"fallback pattern task={task_id}: {assignments[0]} -> {assignments[-1]} status={_status(events)}"
