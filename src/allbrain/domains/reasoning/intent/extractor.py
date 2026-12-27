from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict

from allbrain.domains.reasoning.intent.models import Intent
from allbrain.events import EventType
from allbrain.models.schemas import EventRead

# A task that never ends would otherwise collect every later file of its agent, once per start.
_MAX_SUPPORTING_EVENTS = 500


def _files_of(event: EventRead) -> list[str]:
    values = (event.file_path, event.payload.get("file_path"), event.payload.get("file"))
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value))


def _task_id(event: EventRead) -> str | None:
    task_id = event.payload.get("task_id")
    return task_id if isinstance(task_id, str) and task_id else None


def _task_labels(event: EventRead) -> list[str]:
    values = (event.payload.get("task"), event.payload.get("goal"), event.task_hint)
    return [value for value in values if isinstance(value, str) and value]


def _same_task_keys(event: EventRead) -> list[tuple[str, str]]:
    """Index keys of the events about the same task: the same id, or a shared label when one side has no id."""
    task_id = _task_id(event)
    if task_id is None:
        return [("label", label) for label in _task_labels(event)]
    return [("id", task_id), *(("label without id", label) for label in _task_labels(event))]


class _EventIndex:
    """Look up the events about a task or a file without walking the whole list for each event."""

    def __init__(self, events: list[EventRead]) -> None:
        self.rank: dict[str, int] = {}  # Position in time: ids are time-ordered.
        self.goals: dict[str, str] = {}
        self.supporting: set[str] = set()  # File events that belong to a running task.
        self._hits: dict[tuple[str, str, tuple[str, str]], list[int]] = defaultdict(list)
        self._file_events: dict[str, list[tuple[int, list[str]]]] = defaultdict(list)
        for event in events:
            if (task_id := _task_id(event)) is not None and task_id not in self.goals:
                label = next((label for label in _task_labels(event) if label != task_id), None)
                if label is not None:
                    self.goals[task_id] = label
        active: dict[str, set[tuple[str, str]]] = {}
        for rank, event in enumerate(sorted(events, key=lambda item: item.id)):
            agent = event.agent_id or "unknown"
            self.rank[event.id] = rank
            files, task_id = _files_of(event), _task_id(event)
            keys = [("label", label) for label in _task_labels(event)]
            keys += [("label without id", label) for _, label in keys] if task_id is None else [("id", task_id)]
            for key in {*keys, *(("file", path) for path in files)}:
                self._hits[(agent, event.type, key)].append(rank)
            if event.type == EventType.TASK_STARTED.value:
                active[agent] = set(_same_task_keys(event))
            elif event.type in {EventType.TASK_COMPLETED.value, EventType.TASK_BLOCKED.value}:
                if active.get(agent, set()).intersection(keys):
                    del active[agent]
            elif event.type == EventType.FILE_MODIFIED.value:
                self._file_events[agent].append((rank, files))
                if agent in active:
                    self.supporting.add(event.id)

    def count(self, event: EventRead, types: tuple[EventType, ...], limit: int, *, files: bool) -> int:
        """Count the same agent's events of ``types`` on this task (or file), up to ``limit``."""
        found: set[int] = set()
        keys = _same_task_keys(event) + ([("file", path) for path in _files_of(event)] if files else [])
        for ranks in self._matches(event, types, keys):
            found.update(ranks[:limit])
        return min(len(found), limit)

    def first_after(self, event: EventRead, *types: EventType) -> int | None:
        """Return when the same agent next had an event of ``types`` on this task."""
        rank = self.rank[event.id]
        later = [
            ranks[bisect_right(ranks, rank)]
            for ranks in self._matches(event, types, _same_task_keys(event))
            if ranks[-1] > rank
        ]
        return min(later, default=None)

    def files_during(self, event: EventRead) -> list[str]:
        """Return the files the agent changed between this event and the end of its task."""
        rank = self.rank[event.id]
        end = self.first_after(event, EventType.TASK_COMPLETED, EventType.TASK_BLOCKED)
        changes = self._file_events[event.agent_id or "unknown"]
        first = bisect_right(changes, rank, key=lambda change: change[0])
        files: dict[str, None] = {}
        for position, paths in changes[first : first + _MAX_SUPPORTING_EVENTS]:
            if end is not None and position > end:
                break
            files.update(dict.fromkeys(paths))
        return list(files)

    def _matches(self, event: EventRead, types: tuple[EventType, ...], keys: list[tuple[str, str]]) -> list[list[int]]:
        agent = event.agent_id or "unknown"
        found = (self._hits.get((agent, kind.value, key)) for kind in types for key in keys)
        return [ranks for ranks in found if ranks]


class IntentExtractor:
    def extract(self, events: list[EventRead]) -> list[Intent]:
        index = _EventIndex(events)
        intents: list[Intent] = []
        for event in events:
            if event.id in index.supporting:
                continue
            intent = self._extract_one(event, index)
            if intent is not None:
                intents.append(intent)
        return intents

    def _extract_one(self, event: EventRead, index: _EventIndex) -> Intent | None:
        agent_id = event.agent_id or "unknown"
        related_files = _files_of(event)
        if event.type == EventType.TASK_STARTED.value:
            task = self._task(event)
            return self._intent(
                event,
                agent_id,
                task or "task started",
                "task_started",
                self._status(event, index, "active"),
                list(dict.fromkeys(related_files + index.files_during(event))),
                self._confidence(event, index, 0.7),
            )
        if event.type == EventType.TASK_COMPLETED.value:
            task = index.goals.get(_task_id(event) or "") or self._task(event)
            return self._intent(
                event,
                agent_id,
                task or "task completed",
                "task_completed",
                "completed",
                related_files,
                self._confidence(event, index, 0.8),
            )
        if event.type == EventType.TASK_BLOCKED.value:
            task = self._task(event)
            return self._intent(
                event,
                agent_id,
                task or "task blocked",
                "task_blocked",
                "blocked",
                related_files,
                self._confidence(event, index, 0.85),
            )
        if event.type == EventType.FAILURE.value:
            return self._intent(
                event,
                agent_id,
                "debug failure",
                "failure",
                "active",
                related_files,
                self._confidence(event, index, 0.75),
            )
        if event.type == EventType.FILE_MODIFIED.value and event.file_path:
            return self._intent(
                event,
                agent_id,
                "file modification",
                "file_modified",
                "active",
                related_files,
                self._confidence(event, index, 0.5),
            )
        return None

    def _intent(
        self,
        event: EventRead,
        agent_id: str,
        goal: str,
        sub_goal: str,
        status: str,
        related_files: list[str],
        confidence: float,
    ) -> Intent:
        return Intent(
            intent_id=f"intent_{event.id}_{sub_goal}",
            agent_id=agent_id,
            goal=goal,
            sub_goal=sub_goal,
            status=status,
            related_files=related_files,
            confidence=confidence,
            source_event_id=event.id,
            created_at=event.created_at,
        )

    def _task(self, event: EventRead) -> str | None:
        task = event.payload.get("task") or event.payload.get("goal") or event.task_hint or event.payload.get("task_id")
        return task if isinstance(task, str) and task else None

    def _confidence(self, event: EventRead, index: _EventIndex, base_confidence: float) -> float:
        multiplier = (
            1.0
            + index.count(event, (EventType.FILE_MODIFIED,), 5, files=True) * 0.05
            + index.count(event, (EventType.TASK_COMPLETED,), 2, files=False) * 0.12
            + index.count(event, (EventType.TASK_BLOCKED, EventType.FAILURE), 2, files=True) * 0.04
        )
        return round(min(1.0, base_confidence * multiplier), 4)

    def _status(self, event: EventRead, index: _EventIndex, default: str) -> str:
        if index.first_after(event, EventType.TASK_COMPLETED) is not None:
            return "completed"
        if index.first_after(event, EventType.TASK_BLOCKED) is not None:
            return "blocked"
        return default
