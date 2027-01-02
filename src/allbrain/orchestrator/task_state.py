from __future__ import annotations

from copy import deepcopy
from typing import Any

from uuid6 import uuid7

from allbrain.events import EventType
from allbrain.events.numbers import finite_number
from allbrain.models.schemas import EventRead
from allbrain.security.redaction import mask_before_cut

TASK_EVENT_TYPES = {
    EventType.TASK_CREATED.value,
    EventType.TASK_ASSIGNED.value,
    EventType.TASK_STARTED.value,
    EventType.TASK_BLOCKED.value,
    EventType.TASK_COMPLETED.value,
    EventType.TASK_FAILED.value,
    EventType.TASK_DEPENDENCY_ADDED.value,
    EventType.TASK_PRIORITY_CHANGED.value,
    EventType.TASK_UPDATED.value,
    EventType.TASK_DELETED.value,
    EventType.HANDOFF_CREATED.value,
    EventType.SUBTASK_CREATED.value,
    EventType.SUBTASK_STARTED.value,
    EventType.SUBTASK_COMPLETED.value,
    EventType.SUBTASK_FAILED.value,
    EventType.WORKFLOW_CREATED.value,
    EventType.WORKFLOW_STARTED.value,
    EventType.WORKFLOW_COMPLETED.value,
    EventType.WORKFLOW_FAILED.value,
    EventType.RESULT_AGGREGATED.value,
    EventType.WORKFLOW_STATE_CHANGED.value,
    EventType.RETRY_SCHEDULED.value,
    EventType.AGENT_REGISTERED.value,
    EventType.AGENT_HEALTH_CHANGED.value,
    EventType.AGENT_EXECUTION_STARTED.value,
    EventType.AGENT_EXECUTION_COMPLETED.value,
    EventType.AGENT_EXECUTION_FAILED.value,
    EventType.COST_CEILING_EXCEEDED.value,
    EventType.CAPABILITY_UPDATED.value,
    EventType.QUEUE_ITEM_ENQUEUED.value,
    EventType.QUEUE_ITEM_DEQUEUED.value,
    EventType.LEASE_ACQUIRED.value,
    EventType.WORKER_STARTED.value,
    EventType.WORKER_STOPPED.value,
    EventType.LEASE_EXPIRED.value,
    EventType.TASK_REQUEUED.value,
}


_REOPENING_EVENTS = frozenset(
    {
        EventType.TASK_CREATED.value,
        EventType.TASK_ASSIGNED.value,
        EventType.TASK_STARTED.value,
        EventType.TASK_BLOCKED.value,
        EventType.TASK_UPDATED.value,
    }
)

_DEFAULT_PRIORITY = 3
_HANDOFF_LISTS = ("open_questions", "verification_commands", "modified_files", "invariants")


def task_last_activity(task: dict[str, Any]) -> tuple[str, str]:
    """Sort key: when the task last received an event (oldest first)."""
    history = task.get("history")
    last = history[-1] if isinstance(history, list) and history else None
    if not isinstance(last, dict):
        return "", ""
    return str(last.get("created_at") or ""), str(last.get("event_id") or "")


def task_priority(task: dict[str, Any]) -> int:
    """Return a task's priority as a number; a value that is not one counts as the default."""
    return int(finite_number(task.get("priority"), _DEFAULT_PRIORITY))


def _file_list(value: Any, current: list[str]) -> list[str]:
    """Return stored related_files without duplicates, or the current list when the value is not a list."""
    if not isinstance(value, list):
        return current
    return list(dict.fromkeys(item for item in value if isinstance(item, str)))


def _agent_name(value: Any, fallback: str | None) -> str | None:
    return value if isinstance(value, str) and value else fallback


NEXT_MARKER = "| next:"


def split_goal(goal: Any) -> tuple[str, str | None]:
    """Return the goal without its next step, and the next step (text after the last marker) if there is one."""
    if not isinstance(goal, str):
        return "", None
    base = goal.partition(NEXT_MARKER)[0].strip()
    _, marker, step = goal.rpartition(NEXT_MARKER)
    return base, (step.strip() or None) if marker else None


def with_next_step(goal: Any, step: Any, task_id: str) -> Any:
    """Put ``step`` into ``goal``; anything but a string leaves the goal alone, an empty string removes the step."""
    if not isinstance(step, str):
        return goal
    step = " ".join(step.split())
    while NEXT_MARKER in step:  # removing one marker can join the parts of another
        step = " ".join(step.replace(NEXT_MARKER, " ").split())
    base = split_goal(goal)[0]
    if not step:
        return base or None
    return f"{base or task_id} {NEXT_MARKER} {step}"


def _short_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    return mask_before_cut(value.strip(), limit) or None


def _short_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [text for item in value if (text := _short_text(item, 160))][:5] or None


def _handoff_note(event: EventRead) -> dict[str, Any]:
    """Return what the next agent should see of a handoff, limited in size because every snapshot stores it."""
    payload = event.payload
    note = {
        "from_agent": _short_text(payload.get("from_agent"), 128),
        "to_agent": _short_text(payload.get("to_agent"), 128),
        "reason": _short_text(payload.get("reason"), 400),
        "at": event.created_at.isoformat(),
        "commit_sha": _short_text(payload.get("commit_sha"), 128),
        **{key: _short_list(payload.get(key)) for key in _HANDOFF_LISTS},
    }
    return {key: value for key, value in note.items() if value is not None}


def _copy_task_for_write(task: dict[str, Any]) -> dict[str, Any]:
    """Copy only the containers a handler can change; untouched tasks keep sharing their base state."""
    copied = dict(task)
    for key, value in task.items():
        if isinstance(value, list):
            copied[key] = list(value)
        elif isinstance(value, dict):
            copied[key] = deepcopy(value)
    return copied


class TaskStateReducer:
    """Reducer for building task state from event history.

    Applies event-sourcing pattern to reconstruct task state, dependencies,
    and handoffs from immutable event log. Uses handler pattern for
    extensibility and testability.
    """

    def __init__(self) -> None:
        """Initialize task state reducer with event handlers."""
        self._handlers: dict[str, Any] = {
            EventType.TASK_CREATED.value: self._handle_task_created,
            EventType.TASK_ASSIGNED.value: self._handle_task_assigned,
            EventType.TASK_STARTED.value: self._handle_task_started,
            EventType.TASK_BLOCKED.value: self._handle_task_blocked,
            EventType.TASK_COMPLETED.value: self._handle_task_completed,
            EventType.TASK_FAILED.value: self._handle_task_failed,
            EventType.TASK_PRIORITY_CHANGED.value: self._handle_priority_changed,
            EventType.TASK_UPDATED.value: self._handle_task_updated,
            EventType.TASK_DELETED.value: self._handle_task_deleted,
            EventType.LEASE_EXPIRED.value: self._handle_task_requeued,
            EventType.TASK_REQUEUED.value: self._handle_task_requeued,
            EventType.TASK_DEPENDENCY_ADDED.value: self._handle_dependency_added,
            EventType.HANDOFF_CREATED.value: self._handle_handoff_created,
            EventType.SUBTASK_CREATED.value: self._handle_subtask,
            EventType.SUBTASK_STARTED.value: self._handle_subtask,
            EventType.SUBTASK_COMPLETED.value: self._handle_subtask,
            EventType.SUBTASK_FAILED.value: self._handle_subtask,
            EventType.WORKFLOW_STATE_CHANGED.value: self._handle_workflow_state,
            EventType.RETRY_SCHEDULED.value: self._handle_retry,
            EventType.AGENT_EXECUTION_STARTED.value: self._handle_agent_execution,
            EventType.AGENT_EXECUTION_COMPLETED.value: self._handle_agent_execution,
            EventType.AGENT_EXECUTION_FAILED.value: self._handle_agent_execution,
            EventType.AGENT_REGISTERED.value: self._handle_agent_registered,
            EventType.AGENT_HEALTH_CHANGED.value: self._handle_agent_health,
            EventType.COST_CEILING_EXCEEDED.value: self._handle_cost_violation,
            EventType.CAPABILITY_UPDATED.value: self._handle_capability_update,
            EventType.LEASE_ACQUIRED.value: self._handle_claim_event,
            EventType.QUEUE_ITEM_DEQUEUED.value: self._handle_claim_event,
        }

    def build(self, events: list[EventRead]) -> dict[str, Any]:
        state: dict[str, Any] = {"tasks": {}, "dependencies": [], "handoffs": []}
        for event in events:
            self.apply_event(state, event)
        return self._finalize(**state)

    def apply_events(self, base_state: dict[str, Any], events: list[EventRead]) -> dict[str, Any]:
        tasks = dict(base_state.get("tasks", {}))
        state = {
            "tasks": tasks,
            "dependencies": list(base_state.get("dependencies", [])),
            "handoffs": list(base_state.get("handoffs", [])),
        }
        copied: set[str] = set()
        for event in events:
            if event.type in TASK_EVENT_TYPES:
                task_id = event.payload.get("task_id")
                if isinstance(task_id, str) and task_id and task_id not in copied:
                    task = tasks.get(task_id)
                    if isinstance(task, dict):
                        tasks[task_id] = _copy_task_for_write(task)
                    copied.add(task_id)
            self.apply_event(state, event)
        return self._finalize(**state)

    def apply_event(self, state: dict[str, Any], event: EventRead) -> None:
        """Apply one event to a reducer-owned state in place."""
        if event.type not in TASK_EVENT_TYPES:
            return
        task_id = event.payload.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return
        tasks = state.setdefault("tasks", {})
        dependencies = state.setdefault("dependencies", [])
        handoffs = state.setdefault("handoffs", [])
        task = tasks.setdefault(task_id, self._new_task(task_id))
        self._apply_event(task, event, dependencies, handoffs)

    @staticmethod
    def new_task_id() -> str:
        return str(uuid7())

    def _new_task(self, task_id: str) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "goal": None,
            "kind": "implementation",
            "related_files": [],
            "priority": 3,
            "status": "created",
            "owner": None,
            "ownership_history": [],
            "history": [],
            "blocked_reason": None,
            "failure": None,
            "progress": None,
            "last_handoff": None,
        }

    def _apply_event(
        self,
        task: dict[str, Any],
        event: EventRead,
        dependencies: list[dict[str, str]],
        handoffs: list[dict[str, Any]],
    ) -> None:
        """Apply event to task state using registered handler.

        Delegates to event-specific handler functions. All handlers
        mutate task/dependencies/handoffs in-place for performance.
        """
        task["history"].append({"event_id": event.id, "type": event.type, "created_at": event.created_at.isoformat()})
        if task["status"] == "deleted" and event.type != EventType.TASK_CREATED.value:
            return  # A late event from a worker must not bring a deleted task back; creating it again does.

        if task["status"] in {"completed", "deleted"} and event.type in _REOPENING_EVENTS:
            # The step of the finished work is done; a task that is opened again must not show it.
            task["goal"] = with_next_step(task["goal"], "", task["task_id"])

        handler = self._handlers.get(event.type)
        if handler:
            handler(task, event, dependencies, handoffs)
        if task["status"] != "blocked":
            task["blocked_reason"] = None

    def _handle_task_created(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_CREATED event - initialize task with goal and files."""
        payload = event.payload
        task["goal"] = with_next_step(payload.get("goal") or task["goal"], payload.get("next_step"), task["task_id"])
        task["progress"] = task["last_handoff"] = None
        task["kind"] = payload.get("kind") or task["kind"]
        task["related_files"] = _file_list(payload.get("related_files") or None, task["related_files"])
        task["priority"] = int(finite_number(payload.get("priority"), task_priority(task)))
        task["status"] = "created"
        task.pop("deleted_reason", None)

    def _handle_task_assigned(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_ASSIGNED event - assign agent and update ownership."""
        payload = event.payload
        agent_id = _agent_name(payload.get("agent_id"), event.agent_id)
        task["owner"] = agent_id
        if agent_id and (not task["ownership_history"] or task["ownership_history"][-1] != agent_id):
            task["ownership_history"].append(agent_id)
        task["status"] = "assigned"

    def _handle_task_started(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_STARTED event - mark task as started or in_progress with owner."""
        payload = event.payload
        agent_id = payload.get("agent_id") or event.agent_id
        if isinstance(agent_id, str) and agent_id and agent_id != "any":
            task["owner"] = agent_id
            if not task["ownership_history"] or task["ownership_history"][-1] != agent_id:
                task["ownership_history"].append(agent_id)
        has_claim = bool(payload.get("queue_item_id") or payload.get("lease_id"))
        task["status"] = "in_progress" if (has_claim or task.get("status") == "in_progress") else "started"
        goal = payload.get("task") or payload.get("goal") or task["goal"]
        task["goal"] = with_next_step(goal, payload.get("next_step"), task["task_id"])

    def _handle_claim_event(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle LEASE_ACQUIRED / QUEUE_ITEM_DEQUEUED - mark claimed task in_progress."""
        payload = event.payload
        agent_id = payload.get("agent_id") or event.agent_id
        if isinstance(agent_id, str) and agent_id and agent_id != "any":
            task["owner"] = agent_id
            if not task["ownership_history"] or task["ownership_history"][-1] != agent_id:
                task["ownership_history"].append(agent_id)
        if task.get("status") not in {"completed", "deleted"}:
            task["status"] = "in_progress"

    def _handle_task_blocked(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_BLOCKED event - mark task as blocked with reason."""
        task["status"] = "blocked"
        task["blocked_reason"] = event.payload.get("reason")

    def _handle_task_completed(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_COMPLETED event - mark task as completed."""
        task["status"] = "completed"
        task["progress"] = task["last_handoff"] = None

    def _handle_task_failed(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_FAILED event - mark task as failed with error."""
        payload = event.payload
        task["status"] = "failed"
        task["failure"] = payload.get("error") or payload.get("reason")

    def _handle_priority_changed(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_PRIORITY_CHANGED event - update task priority."""
        task["priority"] = int(finite_number(event.payload.get("new"), task_priority(task)))

    def _handle_task_updated(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_UPDATED event - update task goal, next step, progress, kind, or related_files.

        An update on a completed task reopens it: status moves to "started", the
        same state a task_started without a claim produces, so resume_project
        lists it as open again with the new goal/next. Owner and history are kept.
        """
        payload = event.payload
        if task.get("status") == "completed":
            task["status"] = "started"
        if "goal" in payload and payload["goal"] is not None:
            task["goal"] = payload["goal"]
        task["goal"] = with_next_step(task["goal"], payload.get("next_step"), task["task_id"])
        if done := _short_text(payload.get("done"), 400):
            agent = _agent_name(payload.get("agent_id"), event.agent_id)
            task["progress"] = {"text": done, "by": agent, "at": event.created_at.isoformat()}
        if "kind" in payload and payload["kind"] is not None:
            task["kind"] = payload["kind"]
        if "related_files" in payload and payload["related_files"] is not None:
            task["related_files"] = _file_list(payload["related_files"], task["related_files"])

    def _handle_task_deleted(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_DELETED event - mark task as deleted."""
        task["status"] = "deleted"
        task["progress"] = task["last_handoff"] = None
        task["deleted_reason"] = event.payload.get("reason")

    def _handle_task_requeued(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle queue recovery events without reopening terminal tasks."""
        if task.get("status") not in {"completed", "deleted"}:
            task["status"] = "started"
            task["failure"] = None

    def _handle_dependency_added(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle TASK_DEPENDENCY_ADDED event - add dependency edge."""
        depends_on = event.payload.get("depends_on")
        node_id = event.payload.get("node_id")
        if not isinstance(depends_on, str) or not depends_on:
            return
        subtasks = task.get("subtasks", {})
        if isinstance(node_id, str) and node_id and (node_id in subtasks or depends_on in subtasks):
            sub = subtasks.get(node_id)
            if isinstance(sub, dict):
                sub_deps = sub.setdefault("depends_on", [])
                if depends_on not in sub_deps:
                    sub_deps.append(depends_on)
            target_id = node_id
        else:
            target_id = task["task_id"]
        if target_id == depends_on:
            return
        edge = {"task_id": target_id, "depends_on": depends_on}
        if edge not in deps:
            deps.append(edge)

    def _handle_handoff_created(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle HANDOFF_CREATED event - record agent handoff."""
        payload = event.payload
        handoff = {
            "task_id": task["task_id"],
            "from_agent": payload.get("from_agent"),
            "to_agent": payload.get("to_agent"),
            "reason": payload.get("reason"),
            "event_id": event.id,
        }
        handoffs.append(handoff)
        task["last_handoff"] = _handoff_note(event)

    def _handle_subtask(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle SUBTASK_* events - manage subtask lifecycle."""
        payload = event.payload
        subtask_id = payload.get("node_id")
        if subtask_id is not None and not isinstance(subtask_id, str):
            return
        subtasks = task.setdefault("subtasks", {})
        sub = subtasks.setdefault(
            subtask_id,
            {
                "node_id": subtask_id,
                "status": "pending",
                "agent_id": None,
                "goal": payload.get("goal"),
                "score": payload.get("score"),
                "reason": payload.get("reason"),
            },
        )
        if event.type == EventType.SUBTASK_CREATED.value:
            sub["status"] = "pending"
            sub["goal"] = payload.get("goal") or sub.get("goal")
        elif event.type == EventType.SUBTASK_STARTED.value:
            sub["status"] = "running"
            sub["agent_id"] = payload.get("agent_id") or event.agent_id
        elif event.type == EventType.SUBTASK_COMPLETED.value:
            sub["status"] = "completed"
            sub["agent_id"] = payload.get("agent_id") or event.agent_id
        elif event.type == EventType.SUBTASK_FAILED.value:
            sub["status"] = "failed"
            sub["reason"] = payload.get("reason")
            sub["retry_count"] = payload.get("retry_count", 0)

    def _handle_workflow_state(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle WORKFLOW_STATE_CHANGED event - track workflow transitions."""
        payload = event.payload
        task.setdefault("workflow_states", []).append(
            {
                "node_id": payload.get("node_id"),
                "previous_status": payload.get("previous_status"),
                "new_status": payload.get("new_status"),
                "reason": payload.get("reason"),
                "agent_id": payload.get("agent_id") or event.agent_id,
            }
        )

    def _handle_retry(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle RETRY_SCHEDULED event - record retry attempts."""
        payload = event.payload
        task.setdefault("retries", []).append(
            {
                "node_id": payload.get("node_id"),
                "retry_count": payload.get("retry_count"),
                "reason": payload.get("reason"),
            }
        )

    def _handle_agent_execution(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle AGENT_EXECUTION_* events - track agent execution metrics."""
        payload = event.payload
        task.setdefault("agent_executions", []).append(
            {
                "node_id": payload.get("node_id"),
                "agent_id": payload.get("agent_id"),
                "event_type": event.type,
                "duration_ms": payload.get("duration_ms"),
                "input_tokens": payload.get("input_tokens"),
                "output_tokens": payload.get("output_tokens"),
                "cost_usd": payload.get("cost_usd"),
                "success": payload.get("success"),
                "error": payload.get("error"),
            }
        )

    def _handle_agent_registered(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle AGENT_REGISTERED event - track registered agents."""
        payload = event.payload
        task.setdefault("registered_agents", []).append(
            {
                "agent_id": payload.get("agent_id"),
                "provider": payload.get("provider"),
                "version": payload.get("version"),
            }
        )

    def _handle_agent_health(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle AGENT_HEALTH_CHANGED event - track agent health changes."""
        payload = event.payload
        task.setdefault("agent_health", []).append(
            {
                "agent_id": payload.get("agent_id"),
                "status": payload.get("status"),
                "consecutive_failures": payload.get("consecutive_failures"),
            }
        )

    def _handle_cost_violation(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle COST_CEILING_EXCEEDED event - track cost violations."""
        payload = event.payload
        task.setdefault("cost_violations", []).append(
            {
                "agent_id": payload.get("agent_id"),
                "estimated_cost": payload.get("estimated_cost"),
                "limit": payload.get("limit"),
            }
        )

    def _handle_capability_update(
        self, task: dict[str, Any], event: EventRead, deps: list[dict[str, str]], handoffs: list[dict[str, Any]]
    ) -> None:
        """Handle CAPABILITY_UPDATED event - track capability changes."""
        payload = event.payload
        task.setdefault("capability_updates", []).append(
            {
                "agent_id": payload.get("agent_id"),
                "domain": payload.get("domain"),
                "capability": payload.get("capability"),
            }
        )

    def _agent_queue(self, tasks: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
        queue: dict[str, list[str]] = {}
        for task_id, task in tasks.items():
            owner = task.get("owner")
            if not owner or task.get("status") in {"completed", "failed", "deleted"}:
                continue
            queue.setdefault(owner, []).append(task_id)
        for task_ids in queue.values():
            task_ids.sort(key=lambda item: (-task_priority(tasks[item]), item))
        return dict(sorted(queue.items()))

    def _finalize(
        self,
        *,
        tasks: dict[str, dict[str, Any]],
        dependencies: list[dict[str, str]],
        handoffs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        queue = self._agent_queue(tasks)
        # Stored snapshots sort JSON keys, so dict order is creation order only on a
        # full replay. Ordering by activity gives both paths the same, useful order.
        recent = sorted(tasks.items(), key=lambda item: task_last_activity(item[1]))
        return {
            "tasks": tasks,
            "dependencies": dependencies,
            "handoffs": handoffs,
            "agent_queue": queue,
            "open_task_ids": [
                task_id for task_id, task in recent if task["status"] not in {"completed", "failed", "deleted"}
            ],
            "completed_task_ids": [task_id for task_id, task in recent if task["status"] == "completed"],
            "deleted_task_ids": [task_id for task_id, task in recent if task["status"] == "deleted"],
        }
