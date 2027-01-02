from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from allbrain.events import EventType
from allbrain.models.schemas import EventRead


@dataclass
class ProjectState:
    goal: str | None = None
    working_files: list[str] = field(default_factory=list)
    open_tasks: list[str] = field(default_factory=list)
    completed_tasks: list[str] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    tool_usage: list[dict[str, Any]] = field(default_factory=list)
    last_event_id: str | None = None
    last_working_file: str | None = None
    # Stable task identity for new task events; legacy events use normalized labels.
    open_task_refs: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProjectState:
        open_tasks = list(data.get("open_tasks", []))
        stored_refs = dict(data.get("open_task_refs", {}))
        refs: dict[str, str] = {}
        # Preserve the public list order from older snapshots while retaining
        # stable ID keys introduced by the identity-aware state.
        for task in open_tasks:
            matching = next((key for key, value in stored_refs.items() if value == task and key not in refs), None)
            refs[matching or f"legacy:{_normalize_task_label(task)}"] = task
        for key, value in stored_refs.items():
            refs.setdefault(key, value)
        return cls(
            goal=data.get("goal"),
            working_files=list(data.get("working_files", [])),
            open_tasks=list(data.get("open_tasks", [])),
            completed_tasks=list(data.get("completed_tasks", [])),
            blocked=list(data.get("blocked", [])),
            failures=list(data.get("failures", [])),
            tool_usage=list(data.get("tool_usage", [])),
            last_event_id=data.get("last_event_id"),
            last_working_file=data.get("last_working_file"),
            open_task_refs=refs,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "working_files": self.working_files,
            "open_tasks": self.open_tasks,
            "completed_tasks": self.completed_tasks,
            "blocked": self.blocked,
            "failures": self.failures,
            "tool_usage": self.tool_usage,
            "last_event_id": self.last_event_id,
            "last_working_file": self.last_working_file,
            "open_task_refs": dict(self.open_task_refs),
        }


def _normalize_task_label(label: str) -> str:
    return " ".join(label.split()).casefold()


class StateMachine:
    # Build the handler dispatch table once at class definition time.
    _HANDLER: dict[EventType, str] = {
        EventType.TOOL_CALL: "_record_tool_usage",
        EventType.GOAL_SET: "_apply_goal_set",
        EventType.TASK_CREATED: "_apply_task_created",
        EventType.TASK_STARTED: "_apply_task_started",
        EventType.TASK_COMPLETED: "_apply_task_completed",
        EventType.TASK_FAILED: "_apply_task_failed",
        EventType.TASK_ASSIGNED: "_apply_task_unblocked",
        EventType.TASK_REQUEUED: "_apply_task_unblocked",
        EventType.LEASE_ACQUIRED: "_apply_task_unblocked",
        EventType.LEASE_EXPIRED: "_apply_task_unblocked",
        EventType.QUEUE_ITEM_DEQUEUED: "_apply_task_unblocked",
        EventType.TASK_UPDATED: "_apply_task_updated",
        EventType.TASK_DELETED: "_apply_task_deleted",
        EventType.FILE_MODIFIED: "_apply_file_modified",
        EventType.FAILURE: "_apply_failure",
        EventType.TASK_BLOCKED: "_apply_blocked",
    }

    def __init__(self, state: ProjectState | None = None) -> None:
        self.state = state or ProjectState()
        self._applied_event_ids: set[str] = set()
        self._failure_refs: list[tuple[str | None, str | None]] = [
            self._failure_ref_from_payload(failure) for failure in self.state.failures
        ]
        self._tool_usage_index: dict[str, int] = {
            usage["event_id"]: index
            for index, usage in enumerate(self.state.tool_usage)
            if isinstance(usage, dict) and isinstance(usage.get("event_id"), str)
        }
        open_labels = {_normalize_task_label(label) for label in self.state.open_task_refs.values()}
        self._closed_task_refs: set[str] = set()
        self._closed_task_labels: set[str] = {
            _normalize_task_label(label)
            for label in self.state.completed_tasks
            if _normalize_task_label(label) not in open_labels
        }

    def apply(self, event: EventRead) -> None:
        if event.id in self._applied_event_ids:
            return
        self._applied_event_ids.add(event.id)
        self.state.last_event_id = event.id
        try:
            event_type = EventType(event.type)
        except ValueError:
            return
        handler_name = self._HANDLER.get(event_type)
        if handler_name is not None:
            handler = getattr(self, handler_name, None)
            if handler is not None:
                handler(event)

    def get_state(self) -> ProjectState:
        return self.state

    def _mark_working_file(self, file_path: str) -> None:
        if file_path in self.state.working_files:
            self.state.working_files.remove(file_path)
        self.state.working_files.append(file_path)
        self.state.last_working_file = file_path

    def _apply_goal_set(self, event: EventRead) -> None:
        goal = event.payload.get("goal") or event.task_hint
        if isinstance(goal, str) and goal:
            self.state.goal = goal

    def _apply_task_created(self, event: EventRead) -> None:
        key, task = self._task_ref(event)
        if key and task:
            self._clear_task_blockers(keys={key}, labels={_normalize_task_label(task)})
            self._closed_task_refs.discard(key)
            self._closed_task_labels.discard(_normalize_task_label(task))
            self.state.open_task_refs[key] = task
            self._sync_open_tasks()

    def _apply_task_started(self, event: EventRead) -> None:
        key, task = self._task_ref(event)
        if key and task:
            self._clear_task_blockers(keys={key}, labels={_normalize_task_label(task)})
            self._closed_task_refs.discard(key)
            self._closed_task_labels.discard(_normalize_task_label(task))
            self.state.open_task_refs[key] = task
            self._sync_open_tasks()

    def _apply_task_completed(self, event: EventRead) -> None:
        key, task = self._task_ref(event)
        if not key or not task:
            return
        primary_key = key
        # Try the primary key first; if not found, try the alternate format
        # (legacy ↔ id) since TASK_STARTED may have used a different key
        # derivation than TASK_COMPLETED for the same task.
        if key not in self.state.open_task_refs:
            alt_key = self._alternate_ref_key(key)
            if alt_key in self.state.open_task_refs:
                key = alt_key
            else:
                # A label-only completion (no task_id) must still close a
                # task that was opened by id under the same label.
                label = _normalize_task_label(task)
                key = next(
                    (ref for ref, value in self.state.open_task_refs.items() if _normalize_task_label(value) == label),
                    key,
                )
        removed = self.state.open_task_refs.pop(key, None)
        self._closed_task_refs.add(primary_key)
        self._closed_task_refs.add(key)
        self._closed_task_labels.add(_normalize_task_label(task))
        if removed:
            self._closed_task_labels.add(_normalize_task_label(removed))
        self._sync_open_tasks()
        closed_keys = {k for k in (primary_key, key) if k}
        closed_labels = {_normalize_task_label(v) for v in (task, removed) if v}
        self._clear_task_failures(keys=closed_keys, labels=closed_labels)
        self._clear_task_blockers(keys=closed_keys, labels=closed_labels)
        payload_task_id = event.payload.get("task_id")
        is_id_only = isinstance(payload_task_id, str) and task == payload_task_id
        completed_label = removed if (removed and is_id_only) else task
        if completed_label not in self.state.completed_tasks:
            self.state.completed_tasks.append(completed_label)

    def _apply_task_deleted(self, event: EventRead) -> None:
        task_id = event.payload.get("task_id")
        if isinstance(task_id, str) and task_id:
            ref_key = f"id:{task_id}"
            self._closed_task_refs.add(ref_key)
            self.state.open_task_refs.pop(ref_key, None)
            self._sync_open_tasks()
            self._clear_task_blockers(keys={ref_key}, labels=set())

    def _apply_task_updated(self, event: EventRead) -> None:
        task_id = event.payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return
        ref_key = f"id:{task_id}"
        raw_status = event.payload.get("status")
        if isinstance(raw_status, str) and raw_status.strip().lower() in {"completed", "deleted"}:
            self._closed_task_refs.add(ref_key)
            self.state.open_task_refs.pop(ref_key, None)
            self._sync_open_tasks()
            return
        if ref_key in self._closed_task_refs:
            return
        goal = event.payload.get("goal") or event.payload.get("task") or event.task_hint
        if isinstance(goal, str) and goal:
            if ref_key not in self.state.open_task_refs and _normalize_task_label(goal) in self._closed_task_labels:
                return
            self.state.open_task_refs[ref_key] = goal
            self._sync_open_tasks()

    def _apply_file_modified(self, event: EventRead) -> None:
        file_path = event.file_path or event.payload.get("file_path") or event.payload.get("file")
        if isinstance(file_path, str) and file_path:
            self._mark_working_file(file_path)

    def _apply_task_unblocked(self, event: EventRead) -> None:
        """Work on the task goes on, or it ended in another way: it no longer waits for its blocker."""
        task_id = event.payload.get("task_id")
        if isinstance(task_id, str) and task_id:
            self._clear_task_blockers(keys={f"id:{task_id}"}, labels=set())

    def _apply_task_failed(self, event: EventRead) -> None:
        self._apply_task_unblocked(event)
        self._apply_failure(event)

    def _apply_failure(self, event: EventRead) -> None:
        self.state.failures.append(event.payload)
        self._failure_refs.append(self._failure_ref_from_event(event))

    def _failure_ref_from_event(self, event: EventRead) -> tuple[str | None, str | None]:
        if not (
            event.payload.get("task_id") or event.payload.get("task") or event.payload.get("goal") or event.task_hint
        ):
            return None, None
        return self._task_ref(event)

    def _failure_ref_from_payload(self, payload: Any) -> tuple[str | None, str | None]:
        if not isinstance(payload, dict):
            return None, None
        task_id = payload.get("task_id")
        task = payload.get("task") or payload.get("goal")
        key = f"id:{task_id}" if isinstance(task_id, str) and task_id else None
        label = task if isinstance(task, str) and task else (task_id if isinstance(task_id, str) and task_id else None)
        if key is None and label is not None:
            key = f"legacy:{_normalize_task_label(label)}"
        return key, label

    def _clear_task_failures(self, *, keys: set[str], labels: set[str]) -> None:
        if not self.state.failures:
            return
        kept_failures: list[dict[str, Any]] = []
        kept_refs: list[tuple[str | None, str | None]] = []
        for index, failure in enumerate(self.state.failures):
            f_key, f_label = (
                self._failure_refs[index]
                if index < len(self._failure_refs)
                else self._failure_ref_from_payload(failure)
            )
            if (f_key and f_key in keys) or (f_label and _normalize_task_label(f_label) in labels):
                continue
            kept_failures.append(failure)
            kept_refs.append((f_key, f_label))
        self.state.failures = kept_failures
        self._failure_refs = kept_refs

    def _clear_task_blockers(self, *, keys: set[str], labels: set[str]) -> None:
        """Drop the blockers of a task that was started again, finished or deleted."""

        def _belongs(blocker: Any) -> bool:
            key, label = self._failure_ref_from_payload(blocker)
            return key in keys or (label is not None and _normalize_task_label(label) in labels)

        self.state.blocked = [blocker for blocker in self.state.blocked if not _belongs(blocker)]

    def _apply_blocked(self, event: EventRead) -> None:
        self.state.blocked.append(event.payload)

    def _task_ref(self, event: EventRead) -> tuple[str | None, str | None]:
        task_id = event.payload.get("task_id")
        task = event.payload.get("task") or event.payload.get("goal") or event.task_hint
        if not isinstance(task, str) or not task:
            task = task_id if isinstance(task_id, str) and task_id else None
        if isinstance(task_id, str) and task_id:
            return f"id:{task_id}", task
        if isinstance(task, str) and task:
            return f"legacy:{_normalize_task_label(task)}", task
        return None, None

    @staticmethod
    def _alternate_ref_key(key: str) -> str:
        """Return the alternate key format (id: ↔ legacy:) for matching."""
        if key.startswith("id:"):
            return f"legacy:{_normalize_task_label(key[3:])}"
        if key.startswith("legacy:"):
            return f"id:{key[7:]}"
        return key

    def _sync_open_tasks(self) -> None:
        self.state.open_tasks = list(self.state.open_task_refs.values())

    def _record_tool_usage(self, event: EventRead) -> None:
        if event.id in self._tool_usage_index:
            return
        self._tool_usage_index[event.id] = len(self.state.tool_usage)
        self.state.tool_usage.append(
            {
                "event_id": event.id,
                "tool_name": event.payload.get("tool_name"),
                "tool_args": event.payload.get("tool_args", {}),
                "timestamp": event.payload.get("timestamp"),
                "session_id": event.payload.get("session_id", event.session_id),
            }
        )
