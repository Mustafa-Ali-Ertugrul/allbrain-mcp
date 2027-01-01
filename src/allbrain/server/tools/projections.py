"""Response-size projections for MCP tool outputs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from allbrain.orchestrator.task_state import split_goal, task_last_activity, task_priority
from allbrain.security.redaction import mask_before_cut

_SLIM_LIST_CAP = 20
_SLIM_FILES_CAP = 30
_SLIM_TASKS_CAP = 25
_SLIM_CONFLICTS_CAP = 10
_RECENT_CONFLICT_ACTIONS = frozenset({"manual_conflict_review", "resolve_conflict"})
_STALE_TASK_DAYS = 7
_STALE_TASKS_CAP = 5

_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "deleted"})
_RECOVERY_TASK_STATUSES = frozenset({"blocked", "failed"})
# A queue row for these statuses is stale: the work either already finished or
# was retired.  ``failed`` is deliberately absent so a requeued retry row keeps
# its recovery contract.
_STALE_QUEUE_TASK_STATUSES = frozenset({"completed", "deleted"})


def _newest(value: Any, limit: int) -> list[Any]:
    """Keep the last ``limit`` entries; resume lists are ordered oldest to newest."""
    if not isinstance(value, list):
        return []
    return value[-limit:]


def _canonical_id_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [task_id for task_id in value if isinstance(task_id, str) and task_id]


def canonical_open_task_ids(task_view: dict[str, Any]) -> list[str]:
    """Return the reducer-owned open-task IDs from a task projection."""
    return _canonical_id_list(task_view.get("open_task_ids"))


def canonical_completed_task_ids(task_view: dict[str, Any]) -> list[str]:
    """Return the reducer-owned completed-task IDs from a task projection."""
    return _canonical_id_list(task_view.get("completed_task_ids"))


def canonical_deleted_task_ids(task_view: dict[str, Any]) -> list[str]:
    """Return the reducer-owned deleted-task IDs from a task projection."""
    return _canonical_id_list(task_view.get("deleted_task_ids"))


def canonical_task_labels(task_view: dict[str, Any], task_ids: list[str]) -> list[str]:
    """Return one label per canonical task ID, in the same order.

    Legacy resume arrays carry task labels (goals), and existing consumers match
    against them, so canonical arrays keep that shape. A task without a usable
    goal falls back to its ID so the array length always equals the ID count.
    """
    tasks = task_view.get("tasks")
    tasks = tasks if isinstance(tasks, dict) else {}
    labels: list[str] = []
    for task_id in task_ids:
        task = tasks.get(task_id)
        goal = task.get("goal") if isinstance(task, dict) else None
        labels.append(goal if isinstance(goal, str) and goal.strip() else task_id)
    return labels


def _without_next(label: Any) -> Any:
    """Drop the ``| next:`` part of a finished task's goal; that step is history."""
    return split_goal(label)[0] or label


def shorten(text: Any, limit: int) -> Any:
    """Cut a text to ``limit`` characters, ending in ``…``; other values stay as they are."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    return f"{mask_before_cut(text, limit - 1)}…"


def _task_by_id(tasks: dict[str, Any], task_id: Any) -> Any:
    return tasks.get(task_id) if isinstance(task_id, str) else None


def _idle_time(task: Any, now: datetime) -> timedelta:
    """Return the time since the task's last event; zero when its date cannot be used."""
    try:
        last = datetime.fromisoformat(task_last_activity(task)[0])
    except (AttributeError, ValueError):
        return timedelta()
    return now - (last if last.tzinfo else last.replace(tzinfo=UTC))


def stale_open_tasks(tasks: dict[str, Any], open_ids: list[str], now: datetime) -> list[dict[str, Any]]:
    """Return the open tasks nobody touched for a week or more, longest idle first."""
    idle = {task_id: _idle_time(tasks.get(task_id), now) for task_id in open_ids}
    return [
        {"task_id": task_id, "idle_days": idle[task_id].days}
        for task_id in sorted(idle, key=lambda task_id: idle[task_id], reverse=True)
        if idle[task_id].days >= _STALE_TASK_DAYS
    ]


def _stale_task_fields(task_view: dict[str, Any], open_ids: list[str], now: datetime) -> dict[str, Any]:
    stale = stale_open_tasks(task_view.get("tasks") or {}, open_ids, now)
    return {"stale_open_tasks": stale[:_STALE_TASKS_CAP], "stale_open_task_count": len(stale)} if stale else {}


def build_resume_point(task: Any) -> dict[str, Any] | None:
    """Return what the next agent needs to continue ``task``: goal, next step, last progress and handoff."""
    if not isinstance(task, dict) or task.get("status") in _STALE_QUEUE_TASK_STATUSES:
        return None
    goal, step = split_goal(task.get("goal"))
    progress = task.get("progress") or {}
    blocked = task.get("blocked_reason") if task.get("status") == "blocked" else None
    point = {
        "goal": shorten(goal, 300),
        "status": task.get("status"),
        "owner": task.get("owner"),
        "blocked_reason": shorten(blocked.strip(), 400) if isinstance(blocked, str) else None,
        "next_step": shorten(step, 500),
        "progress": progress.get("text"),
        "progress_by": progress.get("by"),
        "progress_at": progress.get("at"),
        "handoff": task.get("last_handoff"),
    }
    return {"task_id": task.get("task_id"), **{key: value for key, value in point.items() if value}}


def canonical_task_items(
    task_view: dict[str, Any], task_ids: list[str], *, with_next: bool = False
) -> list[dict[str, Any]]:
    """Return ``{"task_id", "goal"}`` (plus ``"next"`` when requested) per canonical task ID.

    The ``goal`` is the same label ``canonical_task_labels`` puts in the string arrays,
    so ``open_task_items[i]["goal"] == open_tasks[i]`` for open tasks.
    """
    items: list[dict[str, Any]] = []
    for task_id, label in zip(task_ids, canonical_task_labels(task_view, task_ids), strict=True):
        item: dict[str, Any] = {"task_id": task_id, "goal": label}
        if with_next:
            item["next"] = split_goal(label)[1]
        items.append(item)
    return items


def has_actionable_goal(task: dict[str, Any]) -> bool:
    """Return True when a task carries a goal a worker can act on.

    A missing/blank goal and a goal that merely repeats the task id carry no
    work description, so they are not actionable.  Soft-deleted tasks are
    excluded even when a late event revived their status.
    """
    if task.get("deleted_reason"):
        return False
    goal = task.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        return False
    task_id = task.get("task_id")
    return not (isinstance(task_id, str) and goal.strip() == task_id.strip())


def is_valid_open_task(task: dict[str, Any]) -> bool:
    """Return True when an open task can actually be worked on."""
    if task.get("status") in _TERMINAL_TASK_STATUSES:
        return False
    return has_actionable_goal(task)


def queue_task_retired(task: dict[str, Any]) -> bool:
    """Return True when a projected task is stale for queue purposes.

    Completed/deleted tasks and soft-deleted tasks are retired.  ``failed`` is
    not: its requeued row is the retry recovery mechanism.
    """
    if task.get("deleted_reason"):
        return True
    return task.get("status") in _STALE_QUEUE_TASK_STATUSES


def queue_candidate_task_invalid(task: dict[str, Any]) -> bool:
    """Return True when a task projected behind a queue row is not claimable.

    Queue rows are retry carriers, so ``failed`` stays eligible (its requeued
    row is the recovery mechanism).  Completed/deleted tasks, soft-deleted
    tasks, and tasks without an actionable goal are not.
    """
    if queue_task_retired(task):
        return True
    return not has_actionable_goal(task)


def filter_agent_queue(task_view: dict[str, Any]) -> tuple[dict[str, list[str]], int]:
    """Drop unworkable tasks from ``task_view['agent_queue']``.

    Returns the filtered queue plus the number of dropped task ids so callers
    can report queue filtering separately from the historical open-task totals.
    Ids without a projected task are kept: the queue contract owns them.
    """
    queue = task_view.get("agent_queue")
    if not isinstance(queue, dict):
        return {}, 0
    tasks = task_view.get("tasks")
    tasks = tasks if isinstance(tasks, dict) else {}
    filtered: dict[str, list[str]] = {}
    dropped = 0
    for agent, task_ids in queue.items():
        if not isinstance(task_ids, list):
            continue
        kept: list[str] = []
        for task_id in task_ids:
            task = tasks.get(task_id)
            if isinstance(task, dict) and queue_candidate_task_invalid(task):
                dropped += 1
                continue
            kept.append(task_id)
        if kept:
            filtered[agent] = kept
    return filtered, dropped


def valid_open_tasks(task_view: dict[str, Any]) -> list[dict[str, Any]]:
    """Return open tasks that can actually be worked on."""
    tasks = task_view.get("tasks")
    if not isinstance(tasks, dict):
        return []
    valid: list[dict[str, Any]] = []
    for task_id in canonical_open_task_ids(task_view):
        task = tasks.get(task_id)
        if isinstance(task, dict) and is_valid_open_task(task):
            valid.append(task)
    return valid


def valid_open_task_ids(task_view: dict[str, Any]) -> set[str]:
    """Return the IDs of open tasks that can actually be worked on."""
    return {str(task.get("task_id")) for task in valid_open_tasks(task_view) if task.get("task_id")}


def select_next_open_task(task_view: dict[str, Any]) -> dict[str, Any] | None:
    """Pick the highest-priority valid open task; the most recently active one wins a tie."""
    return max(
        valid_open_tasks(task_view),
        key=lambda task: (task_priority(task), task_last_activity(task), str(task.get("task_id") or "")),
        default=None,
    )


def count_invalid_open_tasks(task_view: dict[str, Any]) -> int:
    """Count canonical open tasks that cannot actually be worked on."""
    return max(0, len(canonical_open_task_ids(task_view)) - len(valid_open_tasks(task_view)))


def canonical_task_counts(task_view: dict[str, Any]) -> dict[str, int]:
    """Return the canonical reducer-owned counts for a task projection."""
    return {
        "open_task_count": len(canonical_open_task_ids(task_view)),
        "completed_task_count": len(canonical_completed_task_ids(task_view)),
        "deleted_task_count": len(canonical_deleted_task_ids(task_view)),
        "invalid_open_task_count": count_invalid_open_tasks(task_view),
    }


def has_canonical_tasks(task_view: dict[str, Any]) -> bool:
    """Return True when the reducer projection owns at least one task."""
    tasks = task_view.get("tasks")
    if isinstance(tasks, dict) and tasks:
        return True
    return bool(
        canonical_open_task_ids(task_view) or task_view.get("completed_task_ids") or task_view.get("deleted_task_ids")
    )


def is_recoverable_task(task_view: dict[str, Any], task_id: Any) -> bool:
    """Return True when a blocked/failed task still has an actionable goal."""
    if not isinstance(task_id, str) or not task_id:
        return False
    tasks = task_view.get("tasks")
    if not isinstance(tasks, dict):
        return False
    task = tasks.get(task_id)
    if not isinstance(task, dict):
        return False
    if task.get("status") not in _RECOVERY_TASK_STATUSES:
        return False
    return has_actionable_goal(task)


def select_recoverable_task(task_view: dict[str, Any]) -> dict[str, Any] | None:
    """Pick the highest-priority recoverable blocked/failed task deterministically."""
    tasks = task_view.get("tasks")
    if not isinstance(tasks, dict):
        return None
    candidates: list[dict[str, Any]] = []
    for key, task in tasks.items():
        if not isinstance(task, dict):
            continue
        task_id = task.get("task_id") or key
        if not is_recoverable_task(task_view, task_id):
            continue
        candidate = dict(task)
        candidate["task_id"] = task_id
        candidates.append(candidate)
    if not candidates:
        return None
    candidates.sort(key=lambda task: (-task_priority(task), str(task.get("task_id") or "")))
    return candidates[0]


_RECOVERY_ACTIONS = frozenset({"handoff_task", "assign_task", "escalate"})


def rebuild_recovery_decision(
    task: dict[str, Any], task_view: dict[str, Any], metrics: dict[str, Any] | None
) -> dict[str, Any]:
    """Rebuild a recovery recommendation for a chosen blocked/failed task."""
    task_id = str(task["task_id"])
    owner = task.get("owner")
    if not owner:
        return {
            "next_step": f"assign blocked task {task_id}",
            "required_action": "assign_task",
            "task_id": task_id,
            "confidence": 0.7,
        }
    from allbrain.orchestrator import DeterministicScheduler

    try:
        recommendation = DeterministicScheduler().choose_agent(
            task=task,
            task_state=task_view,
            exclude_agent_id=owner,
            metrics=metrics or {},
        )
    except (ValueError, KeyError, TypeError) as exc:
        # Malformed task/metrics payloads surface as KeyError/TypeError inside the
        # scheduler; no eligible candidate surfaces as ValueError. Both must become
        # a safe escalation. Only the exception class is recorded so task or
        # metric values cannot leak into the decision view.
        no_eligible_agent = isinstance(exc, ValueError)
        return {
            "next_step": (
                f"no eligible agent for handoff of {task_id}"
                if no_eligible_agent
                else f"escalate task {task_id} for manual review"
            ),
            "required_action": "escalate",
            "task_id": task_id,
            "confidence": 0.5,
            "reason": "no_eligible_agent" if no_eligible_agent else "malformed_recovery_input",
            "error_type": type(exc).__name__,
        }
    return {
        "next_step": f"handoff task {task_id} to {recommendation['agent_id']}",
        "required_action": "handoff_task",
        "task_id": task_id,
        "recommended_agent": recommendation["agent_id"],
        "score": recommendation["score"],
        "breakdown": recommendation["breakdown"],
        "confidence": 0.85,
    }


def aligned_decision_view(
    decision: dict[str, Any], task_view: dict[str, Any], metrics: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return a decision view that only recommends workable open or recoverable tasks."""
    aligned = dict(decision)
    action = aligned.get("required_action")
    if action in _RECOVERY_ACTIONS:
        if is_recoverable_task(task_view, aligned.get("task_id")):
            return aligned
        # The engine may pick an invalid blocked/failed task (for example one
        # whose goal repeats its task_id). Fall back to the best recoverable task
        # instead of letting the invalid one hide it.
        fallback = select_recoverable_task(task_view)
        if fallback is not None:
            return rebuild_recovery_decision(fallback, task_view, metrics)
    open_ids = canonical_open_task_ids(task_view)
    recommended = aligned.get("task_id")
    if recommended in valid_open_task_ids(task_view) and action not in (None, "none"):
        return aligned
    candidate = select_next_open_task(task_view)
    if candidate is not None:
        return {
            "next_step": f"continue task {candidate['task_id']}",
            "required_action": "continue",
            "task_id": candidate["task_id"],
            "confidence": 1.0,
        }
    if open_ids:
        return {"next_step": "no valid open task to continue", "required_action": "none", "confidence": 1.0}
    return {"next_step": "no active task", "required_action": "none", "confidence": 1.0}


def apply_canonical_task_view(
    resume: dict[str, Any], task_view: dict[str, Any], metrics: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Overlay the reducer-owned task counts and arrays on a resume payload.

    The legacy state machine tracks task labels, so it can report a different
    open/completed/deleted set than the canonical task reducer used by
    ``orchestrate_project``. Counts and the project task arrays always come from
    the same reducer ID sets, so ``len(open_tasks) == open_task_count`` and
    ``len(completed) == completed_task_count``. Entries stay strings: a task's
    goal with its ID as the fallback, ordered from least to most recently active,
    matching the legacy label shape existing consumers already read. The canonical next
    step only replaces the legacy one when the reducer owns open tasks: a
    label-only project or a project with no open work keeps its existing
    reminder (failure investigation, conflict review, or "Start next task").
    An active project blocker also keeps the legacy blocker-first reminder, so
    an unrelated open task never hides work that is waiting on a decision.
    """
    if not has_canonical_tasks(task_view):
        return {**resume, "resume_point": None}
    counts = canonical_task_counts(task_view)
    open_ids = canonical_open_task_ids(task_view)
    completed_ids = canonical_completed_task_ids(task_view)
    open_tasks = canonical_task_labels(task_view, open_ids)
    completed = canonical_task_labels(task_view, completed_ids)
    valid_ids = valid_open_task_ids(task_view)
    updated = {
        **resume,
        **counts,
        "open_tasks": open_tasks,
        "completed": completed,
        "open_task_items": canonical_task_items(task_view, open_ids, with_next=True),
        "invalid_open_task_ids": [task_id for task_id in open_ids if task_id not in valid_ids],
        "completed_items": canonical_task_items(task_view, completed_ids),
        "resume_point": None,
        **_stale_task_fields(task_view, open_ids, now or datetime.now(UTC)),
    }
    global_view = updated.get("global_view")
    if isinstance(global_view, dict):
        global_view = {
            **global_view,
            **counts,
            "open_tasks": open_tasks,
            "completed_tasks": completed,
        }
        updated["global_view"] = global_view

    tasks = task_view.get("tasks") or {}
    blocked = updated.get("blocked")
    if isinstance(blocked, list) and blocked:
        # "Resolve blockers first": describe the task that was blocked last.
        blocked_ids = [blocker.get("task_id") for blocker in reversed(blocked) if isinstance(blocker, dict)]
        points = (build_resume_point(_task_by_id(tasks, task_id)) for task_id in blocked_ids)
        updated["resume_point"] = next((point for point in points if point), None)
        return updated
    decision = updated.get("decision_view") if isinstance(updated.get("decision_view"), dict) else {}
    if decision.get("required_action") in _RECENT_CONFLICT_ACTIONS:
        candidate = select_next_open_task(task_view) or select_recoverable_task(task_view)
        if candidate is not None:
            updated["resume_point"] = build_resume_point(candidate)
        return updated
    if not open_ids:
        candidate = select_recoverable_task(task_view)
        if candidate is not None:
            updated["resume_point"] = build_resume_point(candidate)
        return updated

    aligned = aligned_decision_view(decision, task_view, metrics)
    updated["decision_view"] = aligned
    updated["next_step"] = aligned.get("next_step")
    updated["resume_point"] = build_resume_point(_task_by_id(tasks, aligned.get("task_id")))
    if isinstance(global_view, dict):
        global_view["next_step"] = aligned.get("next_step")
    return updated


def split_dangling_edges(graph: dict[str, Any]) -> dict[str, Any]:
    """Split graph edges by endpoint namespace and drop invalid task edges.

    ``depends_on`` edges link task IDs, so both endpoints must be graph nodes.
    ``handoff`` edges link agent IDs (``from_agent``/``to_agent``); agent IDs are
    not task nodes, so they are kept in a separate ``handoff_edges`` list instead
    of being compared against the task-node set.
    """
    nodes = graph.get("nodes")
    edges = graph.get("edges")
    node_ids: set[Any] = set()
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict):
                node_ids.add(node.get("task_id"))
    valid_edges: list[Any] = []
    handoff_edges: list[Any] = []
    dangling_edges: list[Any] = []
    if isinstance(edges, list):
        for edge in edges:
            if not isinstance(edge, dict):
                dangling_edges.append(edge)
            elif edge.get("edge_type") == "handoff":
                handoff_edges.append(edge)
            elif edge.get("from") in node_ids and edge.get("to") in node_ids:
                valid_edges.append(edge)
            else:
                dangling_edges.append(edge)
    return {
        **graph,
        "edges": valid_edges,
        "handoff_edges": handoff_edges,
        "dangling_edges": dangling_edges,
        "dangling_edge_count": len(dangling_edges),
    }


def slim_resume_view(data: dict[str, Any]) -> dict[str, Any]:
    """Project multi-agent resume payload to a compact agent-facing view.

    Lists keep their newest entries, which come last. ``open_task_ids`` lines up
    with ``open_tasks``; open tasks that cannot be worked on are only named in
    ``invalid_open_task_ids``, so ``open_task_count`` covers both.
    """
    git = data.get("git")
    git_slim: dict[str, Any] | None = None
    if isinstance(git, dict):
        git_slim = {key: git[key] for key in ("branch", "head", "is_repo") if key in git}
        if git.get("complete") is False:
            git_slim["complete"] = False
    decision = data.get("decision_view") if isinstance(data.get("decision_view"), dict) else {}
    conflict = data.get("conflict_view") if isinstance(data.get("conflict_view"), dict) else {}
    conflict_slim = _cap_conflict_view(conflict)
    counts = {
        key: int(data[key] or 0)
        for key in (
            "open_task_count",
            "completed_task_count",
            "deleted_task_count",
            "invalid_open_task_count",
        )
        if key in data
    }
    open_tasks_source = data.get("open_tasks")
    completed_source = data.get("completed") or data.get("completed_tasks")
    tasks: dict[str, Any] = {}
    items = data.get("open_task_items")
    if isinstance(items, list):
        invalid_ids = data.get("invalid_open_task_ids") or []
        items = [item for item in items if item["task_id"] not in invalid_ids]
        open_tasks_source = [item["goal"] for item in items]
        tasks["open_task_ids"] = [item["task_id"] for item in _newest(items, _SLIM_LIST_CAP)]
        tasks["invalid_open_task_ids"] = _newest(invalid_ids, _SLIM_LIST_CAP)
    open_tasks = _newest(open_tasks_source, _SLIM_LIST_CAP)
    completed = [_without_next(label) for label in _newest(completed_source, _SLIM_LIST_CAP)]
    return {
        "detail": "slim",
        "snapshot_used": bool(data.get("snapshot_used", False)),
        "goal": data.get("goal"),
        **counts,
        "open_tasks": open_tasks,
        "open_tasks_truncated": isinstance(open_tasks_source, list) and len(open_tasks_source) > len(open_tasks),
        **tasks,
        **{key: data[key] for key in ("stale_open_tasks", "stale_open_task_count") if key in data},
        "completed": completed,
        "completed_truncated": isinstance(completed_source, list) and len(completed_source) > len(completed),
        "blocked": _newest(data.get("blocked"), _SLIM_LIST_CAP),
        "failures": _newest(data.get("failures"), _SLIM_LIST_CAP),
        "working_files": _newest(data.get("working_files"), _SLIM_FILES_CAP),
        "next_step": data.get("next_step") or decision.get("next_step"),
        "resume_point": data.get("resume_point"),
        "conflict_count": int(conflict.get("count") or 0),
        "conflict_view": conflict_slim,
        "git": git_slim,
    }


def _cap_conflict_view(conflict: dict[str, Any]) -> dict[str, Any]:
    """Keep the newest ``_SLIM_CONFLICTS_CAP`` conflicts in ``conflict_view``."""
    conflicts = conflict.get("conflicts")
    if not isinstance(conflicts, list) or len(conflicts) <= _SLIM_CONFLICTS_CAP:
        return conflict
    newest = sorted(enumerate(conflicts), key=lambda item: (_conflict_at(item[1]), item[0]))[-_SLIM_CONFLICTS_CAP:]
    return {
        **conflict,
        "conflicts": [item for _index, item in newest],
        "truncated": True,
        "total_conflicts": len(conflicts),
    }


def _conflict_at(conflict: Any) -> datetime:
    at = conflict.get("at") if isinstance(conflict, dict) else None
    if isinstance(at, str):
        try:
            at = datetime.fromisoformat(at)
        except ValueError:
            at = None
    if not isinstance(at, datetime):
        return datetime.min.replace(tzinfo=UTC)
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def slim_intent_view(result: dict[str, Any]) -> dict[str, Any]:
    """Project ``resume_with_intent`` output to a compact view (drops the intent graph and full state)."""
    global_state = result.get("global_state") if isinstance(result.get("global_state"), dict) else {}
    intent_view = result.get("intent_view") if isinstance(result.get("intent_view"), dict) else {}
    contradiction_view = result.get("contradiction_view") if isinstance(result.get("contradiction_view"), dict) else {}
    intents = intent_view.get("intents") if isinstance(intent_view.get("intents"), list) else []
    contradictions = contradiction_view.get("contradictions")
    if not isinstance(contradictions, list):
        contradictions = []
    return {
        "detail": "slim",
        "global_state": slim_resume_view(global_state),
        "intent_view": {
            "intents": intents[-_SLIM_LIST_CAP:],
            "active_intents": intent_view.get("active_intents", len(intents)),
            "unique_agents": intent_view.get("unique_agents", []),
            "total_count": len(intents),
            "truncated": len(intents) > _SLIM_LIST_CAP,
        },
        "contradiction_view": {
            "contradictions": contradictions[:_SLIM_LIST_CAP],
            "count": contradiction_view.get("count", len(contradictions)),
            "truncated": len(contradictions) > _SLIM_LIST_CAP,
        },
        "decision_view": result.get("decision_view", {}),
    }


def slim_orchestrate_view(data: dict[str, Any]) -> dict[str, Any]:
    """Project orchestration payload to task/agent summary without nested megablobs."""
    task_view = data.get("task_view") if isinstance(data.get("task_view"), dict) else {}
    tasks = task_view.get("tasks") if isinstance(task_view.get("tasks"), dict) else {}
    open_ids = task_view.get("open_task_ids") if isinstance(task_view.get("open_task_ids"), list) else []
    completed_ids = task_view.get("completed_task_ids") if isinstance(task_view.get("completed_task_ids"), list) else []
    deleted_ids = task_view.get("deleted_task_ids") if isinstance(task_view.get("deleted_task_ids"), list) else []
    agent_queue, queue_invalid_count = filter_agent_queue(task_view)
    top_tasks: list[dict[str, Any]] = []
    for task_id in _newest(open_ids, _SLIM_TASKS_CAP):
        task = tasks.get(task_id) if isinstance(tasks, dict) else None
        if not isinstance(task, dict):
            top_tasks.append({"task_id": task_id})
            continue
        top_tasks.append(
            {
                "task_id": task.get("task_id", task_id),
                "goal": task.get("goal"),
                "status": task.get("status"),
                "owner": task.get("owner"),
                "priority": task.get("priority"),
            }
        )
    decision = data.get("decision_view") if isinstance(data.get("decision_view"), dict) else {}
    global_view = data.get("global_view") if isinstance(data.get("global_view"), dict) else {}
    assignment = data.get("assignment_view") if isinstance(data.get("assignment_view"), dict) else {}
    assignment_queue = assignment.get("agent_queue")
    queue = assignment_queue if isinstance(assignment_queue, dict) else agent_queue
    reported_invalid = assignment.get("agent_queue_invalid_task_count")
    if not isinstance(reported_invalid, int):
        reported_invalid = queue_invalid_count
    return {
        "detail": "slim",
        "open_task_count": len(open_ids),
        "invalid_open_task_count": count_invalid_open_tasks(task_view),
        "completed_task_count": len(completed_ids),
        "deleted_task_count": len(deleted_ids),
        # Same shape as slim_resume_view: the real total stays in open_task_count
        # while open_tasks is capped at _SLIM_TASKS_CAP.
        "open_tasks_truncated": len(open_ids) > len(top_tasks),
        "open_tasks": top_tasks,
        "agent_queue": {agent: list(ids)[:_SLIM_LIST_CAP] for agent, ids in queue.items() if isinstance(ids, list)},
        "agent_queue_task_count": sum(len(ids) for ids in queue.values() if isinstance(ids, list)),
        "agent_queue_invalid_task_count": int(reported_invalid),
        "agent_queue_scope": "open_tasks_with_owner",
        "decision_view": {
            "next_step": decision.get("next_step"),
            "required_action": decision.get("required_action"),
            "confidence": decision.get("confidence"),
        },
        "goal": global_view.get("goal"),
        "next_step": decision.get("next_step") or global_view.get("next_step"),
        "orchestrator_snapshot_used": global_view.get("orchestrator_snapshot_used"),
    }
