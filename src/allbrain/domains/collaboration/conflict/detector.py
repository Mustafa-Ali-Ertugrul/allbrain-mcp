from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from allbrain.domains.collaboration.conflict.scoring import ConflictScorer, event_file
from allbrain.events import EventType
from allbrain.models.schemas import EventRead

CONFLICT_EVENT_TYPES = {
    EventType.FILE_MODIFIED.value,
    EventType.TASK_STARTED.value,
    EventType.TASK_COMPLETED.value,
    EventType.TASK_BLOCKED.value,
}
SESSION_END_EVENT_TYPES = {EventType.SESSION_SUMMARY.value, EventType.RESOURCE_CLOSED.value}
# The events above plus those that say who works on what: all that ``detect`` looks at.
DETECTOR_EVENT_TYPES = CONFLICT_EVENT_TYPES | {
    EventType.TASK_FAILED.value,
    EventType.TASK_DELETED.value,
    EventType.LEASE_ACQUIRED.value,
    EventType.SESSION_STARTED.value,
    *SESSION_END_EVENT_TYPES,
}

# Comparing every pair is quadratic: thousands of events on one file would take minutes and gigabytes.
_MAX_NEIGHBOURS = 50
MAX_CONFLICTS = 1000


def _conflict_key(event: EventRead) -> str:
    """Derive a bucketing key for conflict detection.

    L1 (file-level) conflicts are grouped by file_path.
    L2 (task-level) conflicts are grouped by task hint / task payload.
    Falls back to the event id when neither is available.
    """
    file_path = event_file(event)
    if file_path:
        return f"file:{file_path}"
    task = event.payload.get("task") or event.task_hint
    if task:
        return f"task:{task}"
    return f"id:{event.id}"


def _agent_of(event: EventRead) -> str:
    return event.agent_id or "unknown"


def _event_task_key(event: EventRead, aliases: dict[str, str]) -> str | None:
    task_id = event.payload.get("task_id")
    label = event.payload.get("task") or event.payload.get("goal") or event.task_hint
    if isinstance(task_id, str) and task_id:
        if isinstance(label, str) and label:
            aliases[label] = task_id
        return task_id
    if isinstance(label, str) and label:
        return aliases.get(label, label)
    return None


@dataclass
class _ExecutionBoundaries:
    event_task: dict[int, str | None] = field(default_factory=dict)
    task_start: dict[tuple[str, str], int] = field(default_factory=dict)
    task_end: dict[tuple[str, str], int] = field(default_factory=dict)
    session_start: dict[int, int] = field(default_factory=dict)
    session_end: dict[int, int] = field(default_factory=dict)


def _build_boundaries(events: list[EventRead]) -> _ExecutionBoundaries:
    boundaries = _ExecutionBoundaries()
    aliases: dict[str, str] = {}
    active_task: dict[tuple[str, int], str] = {}
    for idx, event in enumerate(events):
        if event.source == "git_observer":
            continue
        sid = event.session_id
        if event.type in DETECTOR_EVENT_TYPES:  # callers may leave the other events out; the answer must not change
            boundaries.session_start.setdefault(sid, idx)
        if event.type in SESSION_END_EVENT_TYPES:
            boundaries.session_end[sid] = idx
            continue
        agent = _agent_of(event)
        if agent == "allbrain":
            continue
        explicit_task = _event_task_key(event, aliases)
        t_key = explicit_task or active_task.get((agent, sid))
        boundaries.event_task[idx] = t_key
        if event.type in {EventType.TASK_STARTED.value, EventType.LEASE_ACQUIRED.value} and explicit_task:
            active_task[(agent, sid)] = explicit_task
            boundaries.task_start.setdefault((agent, explicit_task), idx)
        elif event.type in {EventType.FILE_MODIFIED.value, EventType.TASK_BLOCKED.value} and t_key:
            boundaries.task_start.setdefault((agent, t_key), idx)
        elif (
            event.type
            in {
                EventType.TASK_COMPLETED.value,
                EventType.TASK_FAILED.value,
                EventType.TASK_DELETED.value,
            }
            and t_key
        ):
            boundaries.task_end[(agent, t_key)] = idx
            if active_task.get((agent, sid)) == t_key:
                active_task.pop((agent, sid), None)
    return boundaries


def _is_sequential_l1(idx_a: int, a: EventRead, idx_b: int, b: EventRead, bounds: _ExecutionBoundaries) -> bool:
    if idx_a > idx_b:
        idx_a, idx_b = idx_b, idx_a
        a, b = b, a
    agent_a, agent_b = _agent_of(a), _agent_of(b)
    task_a, task_b = bounds.event_task.get(idx_a), bounds.event_task.get(idx_b)
    if task_a is not None and task_a != task_b:
        end_a = bounds.task_end.get((agent_a, task_a))
        b_start = bounds.task_start.get((agent_b, task_b), idx_b) if task_b is not None else idx_b
        if end_a is not None and end_a < b_start:
            return True
    if a.session_id != b.session_id:
        sess_end_a = bounds.session_end.get(a.session_id)
        sess_start_b = bounds.session_start.get(b.session_id, idx_b)
        if sess_end_a is not None and sess_end_a < sess_start_b:
            return True
    return False


class ConflictDetector:
    def __init__(self, scorer: ConflictScorer | None = None):
        self.scorer = scorer or ConflictScorer()

    def detect(self, events: list[EventRead], threshold: float = 0.7) -> list[dict[str, Any]]:
        """Return conflicts, oldest first; only the newest ``MAX_CONFLICTS`` when there are more."""
        conflicts: list[dict[str, Any]] = []
        bounds = _build_boundaries(events)
        # Bucket candidates by file/task key so we only compare events that
        # share a file or task (the only pairs that can conflict).
        buckets: dict[str, list[tuple[int, EventRead]]] = defaultdict(list)
        for idx, event in enumerate(events):
            if event.type not in CONFLICT_EVENT_TYPES:
                continue
            if _agent_of(event) == "allbrain" or event.source == "git_observer":
                continue
            buckets[_conflict_key(event)].append((idx, event))
        for bucket in sorted(buckets.values(), key=lambda items: items[-1][0], reverse=True):
            for pos in range(len(bucket) - 1, 0, -1):
                idx_b, b = bucket[pos]
                for idx_a, a in reversed(bucket[max(0, pos - _MAX_NEIGHBOURS) : pos]):
                    if _agent_of(a) == _agent_of(b):
                        continue
                    level = self.scorer.level(a, b)
                    if level is None:
                        continue
                    if level == "L1" and _is_sequential_l1(idx_a, a, idx_b, b, bounds):
                        continue
                    score = self.scorer.score(a, b)
                    if score["score"] < threshold:
                        continue
                    conflicts.append(
                        {
                            "level": level,
                            "file": event_file(a) if level == "L1" else None,
                            "task": (a.payload.get("task") or a.task_hint) if level == "L2" else None,
                            "agents": sorted({_agent_of(a), _agent_of(b)}),
                            "score": score["score"],
                            "signals": score,
                            "at": max(a.created_at, b.created_at).isoformat(),
                            "evidence_event_ids": [a.id, b.id],
                        }
                    )
                    if len(conflicts) == MAX_CONFLICTS:
                        return conflicts[::-1]
        return conflicts[::-1]
