"""Domain module: task management tools."""

from __future__ import annotations

import logging
from typing import Annotated, Any

from pydantic import Field

from allbrain.events import EventType
from allbrain.models.schemas import (
    TASK_KINDS,
    AssignTaskInput,
    CreateTaskInput,
    DeleteTaskInput,
    HandoffTaskInput,
    TaskDependencyInput,
    TaskPriorityInput,
    ToolResult,
    UpdateTaskInput,
    UserInputError,
)
from allbrain.orchestrator import (
    AgentStateBuilder,
    CapabilityRegistry,
    DeterministicScheduler,
    HandoffEngine,
    TaskGraphBuilder,
    TaskStateReducer,
)
from allbrain.security.quarantine import is_quarantined, quarantine_if_suspicious, scan_prompt_injection
from allbrain.security.rate_limit import check_tool_rate
from allbrain.server.context import BrainContext
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools._events import load_task_projection
from allbrain.server.tools._shared import (
    atomic_write,
    audit_tool_call,
    bind_session_id,
    brief_event,
)
from allbrain.server.tools._snapshot import maybe_auto_snapshot
from allbrain.server.tools._tasks import (
    append_selection_decision,
    get_open_task_or_raise,
    get_task_or_raise,
    load_known_tasks,
    observability_project_and_limit,
)
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.projections import split_dangling_edges
from allbrain.storage.repository import event_to_read

logger = logging.getLogger(__name__)

_IGNORED_PEER_AGENTS = frozenset({"", "unknown", "any", "allbrain", "system"})
TaskKindArg = Annotated[str, Field(json_schema_extra={"enum": sorted(TASK_KINDS)})]
_DEFAULT_PEER_SCORES: dict[str, int] = {
    "bugfix": 10,
    "implementation": 10,
    "refactor": 10,
    "testing": 10,
    "architecture": 10,
    "reasoning": 10,
    "design": 10,
    "review": 10,
    "research": 10,
}
_STRUCTURED_HANDOFF_FIELDS = (
    "modified_files",
    "commit_sha",
    "verification_commands",
    "open_questions",
    "invariants",
)


class _HandoffTaskExtendedInput(HandoffTaskInput):
    modified_files: list[str] | None = Field(default=None, max_length=200)
    commit_sha: str | None = Field(default=None, min_length=1, max_length=128)
    verification_commands: list[str] | None = Field(default=None, max_length=100)
    open_questions: list[str] | None = Field(default=None, max_length=100)
    invariants: list[str] | None = Field(default=None, max_length=100)


_ASSIGNMENT_DETAILS = ("breakdown", "candidate_agents", "selection_decision")


def _event_answer(event: Any, *left_out: str) -> dict[str, Any]:
    """Return a stored event for an answer, without payload keys the answer already holds elsewhere."""
    data = event_to_read(event).model_dump(mode="json")
    data["payload"] = {key: value for key, value in data["payload"].items() if key not in left_out}
    return brief_event(data)


def _brief_assignment(assignment: dict[str, Any]) -> dict[str, Any]:
    """Keep the chosen agent's breakdown and only the score of the other candidates."""
    candidates = [
        {key: item[key] for key in ("agent_id", "score") if key in item} if isinstance(item, dict) else item
        for item in assignment["candidate_agents"]
    ]
    kept = {key: value for key, value in assignment.items() if key != "selection_decision"}
    return {**kept, "candidate_agents": candidates}


def _discover_project_agents(context: BrainContext) -> tuple[set[str], set[str]]:
    sessions = context.repository.list_sessions(project_path=context.project_path, limit=50)
    active_agents = {
        s.agent_name
        for s in sessions
        if s.status == "active" and s.agent_name and s.agent_name not in _IGNORED_PEER_AGENTS
    }
    discovered = {s.agent_name for s in sessions if s.agent_name and s.agent_name not in _IGNORED_PEER_AGENTS}
    recent_events = context.repository.list_visible_events(project_path=context.project_path, limit=100)
    for event in recent_events:
        if event.agent_id and event.agent_id not in _IGNORED_PEER_AGENTS:
            discovered.add(event.agent_id)
    if context.agent_name and context.agent_name not in _IGNORED_PEER_AGENTS:
        discovered.add(context.agent_name)
    return active_agents, discovered


def _choose_assignment(
    context: BrainContext,
    *,
    task: dict[str, Any],
    task_state: dict[str, Any],
    explicit_agent_id: str | None,
    exclude_agent_id: str | None,
    metrics: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    base_registry = CapabilityRegistry.from_env()
    if explicit_agent_id:
        return DeterministicScheduler(base_registry).choose_agent(
            task=task,
            task_state=task_state,
            explicit_agent_id=explicit_agent_id,
            events=[],
            metrics=metrics,
        )
    default_caps = {agent: dict(scores) for agent, scores in base_registry.capabilities.items()}
    active_agents, discovered = _discover_project_agents(context)
    non_default = [agent for agent in discovered if agent not in default_caps]
    if not non_default:
        return DeterministicScheduler(base_registry).choose_agent(
            task=task,
            task_state=task_state,
            exclude_agent_id=exclude_agent_id,
            events=[],
            metrics=metrics,
        )
    merged_caps = dict(default_caps)
    for agent in sorted(discovered):
        merged_caps.setdefault(agent, dict(_DEFAULT_PEER_SCORES))
    active_peers = [agent for agent in sorted(active_agents) if agent != exclude_agent_id]
    recent_peers = [agent for agent in sorted(discovered) if agent != exclude_agent_id]
    preferred = active_peers or recent_peers
    if preferred:
        try:
            return DeterministicScheduler(CapabilityRegistry({a: merged_caps[a] for a in preferred})).choose_agent(
                task=task,
                task_state=task_state,
                events=[],
                metrics=metrics,
            )
        except ValueError:
            pass
    return DeterministicScheduler(CapabilityRegistry(merged_caps)).choose_agent(
        task=task,
        task_state=task_state,
        exclude_agent_id=exclude_agent_id,
        events=[],
        metrics=metrics,
    )


def _recommend_handoff(
    context: BrainContext,
    *,
    task: dict[str, Any],
    task_state: dict[str, Any],
    from_agent: str,
    to_agent: str | None,
    metrics: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if to_agent is not None:
        return HandoffEngine().recommend(
            task=task,
            task_state=task_state,
            from_agent=from_agent,
            to_agent=to_agent,
            events=[],
            metrics=metrics,
        )
    assignment = _choose_assignment(
        context,
        task=task,
        task_state=task_state,
        explicit_agent_id=None,
        exclude_agent_id=from_agent,
        metrics=metrics,
    )
    return {
        "from_agent": from_agent,
        "to_agent": assignment["agent_id"],
        "assignment": assignment,
    }


@handle_tool_errors
def create_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    check_tool_rate("create_task")
    data = CreateTaskInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    agent_id = data.agent_id or context.agent_name
    if data.enqueue and not agent_id:
        raise UserInputError("agent_id is required when enqueue=true and context has no agent")
    task_id = data.task_id or TaskStateReducer.new_task_id()
    project = context.repository.get_project_by_path(context.project_path)
    event_payload = quarantine_if_suspicious(
        {
            "task_id": task_id,
            "goal": data.goal,
            "kind": data.kind,
            "related_files": data.related_files,
            "priority": data.priority,
            "enqueue": data.enqueue,
            "agent_id": data.agent_id,
        },
        kwargs,
        tool_name="create_task",
    )
    quarantined = is_quarantined(event_payload)
    queue_item: dict[str, Any] | None = None
    with atomic_write(context) as db:
        if project is not None and project.id is not None:
            task_state = load_known_tasks(context, _session=db)
            existing = task_state.get("tasks", {}) if isinstance(task_state, dict) else {}
            if task_id in existing:
                raise UserInputError(
                    f"task_id {task_id!r} already exists: create_task does not silently overwrite existing tasks"
                )
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_CREATED.value,
            source="allbrain",
            payload=event_payload,
            task_hint=data.goal,
            importance=data.priority,
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="create_task",
            tool_args=data.model_dump(mode="json") | {"task_id": task_id},
            session_id=bound_session_id,
            _session=db,
        )
        if data.enqueue and not quarantined:
            queue_item = QueueCoordinator(context).enqueue_task(
                task_id=task_id,
                goal=data.goal,
                kind=data.kind,
                priority=data.priority,
                agent_id=agent_id,
                workflow_id=task_id,
                metadata={"source": "create_task"},
                idempotency_prefix="task",
                _session=db,
                _session_id=bound_session_id,
            )
    maybe_auto_snapshot(context, project_path=context.project_path)
    payload = _event_answer(event)
    if queue_item is not None:
        payload["queue"] = queue_item
    if quarantined:
        payload["note"] = (
            "The task text looked like a prompt injection and was quarantined; it was not queued."
            if data.enqueue
            else "The task text looked like a prompt injection and was quarantined."
        )
    return ToolResult(ok=True, data=payload)


@handle_tool_errors
def assign_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    check_tool_rate("assign_task")
    data = AssignTaskInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    project = context.repository.get_project_by_path(context.project_path)
    if project is None or project.id is None:
        raise UserInputError("project does not exist")
    task_state, metrics = load_task_projection(context, project_id=project.id, batch_size=data.limit)
    task = get_open_task_or_raise(task_state, data.task_id)
    assignment = _choose_assignment(
        context,
        task=task,
        task_state=task_state,
        explicit_agent_id=data.agent_id,
        exclude_agent_id=None,
        metrics=metrics,
    )
    with atomic_write(context) as db:
        get_open_task_or_raise(load_known_tasks(context, data.task_id, _session=db), data.task_id)
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_ASSIGNED.value,
            source="allbrain",
            payload={
                "task_id": data.task_id,
                "agent_id": assignment["agent_id"],
                "score": assignment["score"],
                "breakdown": assignment["breakdown"],
                "reason": assignment["reason"],
                "candidate_agents": assignment["candidate_agents"],
            },
            task_hint=task.get("goal"),
            _session=db,
        )
        decision_event = append_selection_decision(
            context,
            project_path=context.project_path,
            session_id=bound_session_id,
            task_id=data.task_id,
            assignment=assignment,
            assignment_event_id=event.id,
            task_hint=task.get("goal"),
            _session=db,
        )
        QueueCoordinator(context).manager.route_queued_task(
            db, data.task_id, assignment["agent_id"], session_id=bound_session_id
        )
        audit_tool_call(
            context,
            tool_name="assign_task",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(
        ok=True,
        data={
            "event": _event_answer(event, *_ASSIGNMENT_DETAILS),
            "decision_event": _event_answer(decision_event, *_ASSIGNMENT_DETAILS),
            "assignment": _brief_assignment(assignment),
        },
    )


def _check_new_dependency(task_state: dict[str, Any], task_id: str, depends_on: str) -> None:
    """Refuse an edge that would make tasks wait for each other forever."""
    needs: dict[str, set[str]] = {}
    for edge in task_state.get("dependencies", []):
        needs.setdefault(str(edge.get("task_id")), set()).add(str(edge.get("depends_on")))
    pending, seen = [depends_on], set()
    while pending:
        current = pending.pop()
        if current == task_id:
            raise UserInputError(f"{task_id} cannot depend on {depends_on}: that would be a dependency cycle")
        if current not in seen:
            seen.add(current)
            pending.extend(needs.get(current, ()))


@handle_tool_errors
def add_task_dependency_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = TaskDependencyInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    with atomic_write(context) as db:
        task_state = load_known_tasks(context, data.task_id, data.depends_on, _session=db)
        for task_id in (data.task_id, data.depends_on):
            if get_task_or_raise(task_state, task_id).get("status") == "deleted":
                raise UserInputError(f"Task {task_id} was deleted; create a new task instead")
        _check_new_dependency(task_state, data.task_id, data.depends_on)
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_DEPENDENCY_ADDED.value,
            source="allbrain",
            payload={"task_id": data.task_id, "depends_on": data.depends_on},
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="add_task_dependency",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(ok=True, data=event_to_read(event).model_dump(mode="json"))


@handle_tool_errors
def change_task_priority_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = TaskPriorityInput.model_validate(kwargs)
    load_known_tasks(context, data.task_id)
    bound_session_id = bind_session_id(context, None)
    with atomic_write(context) as db:
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_PRIORITY_CHANGED.value,
            source="allbrain",
            payload={"task_id": data.task_id, "old": data.old, "new": data.new},
            importance=data.new,
            _session=db,
        )
        QueueCoordinator(context).manager.set_queued_priority(db, data.task_id, data.new)
        audit_tool_call(
            context,
            tool_name="change_task_priority",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(ok=True, data=event_to_read(event).model_dump(mode="json"))


def _check_handoff_lease(context: BrainContext, task_id: str, from_agent: str, _session: Any | None = None) -> None:
    holders = QueueCoordinator(context).manager.lease_holders(task_id, _session=_session)
    for holder in holders:
        if holder != from_agent:
            raise UserInputError(f"{holder} is working on {task_id}; only a handoff from {holder} can move it")


def _release_handoff_locks(
    context: BrainContext,
    db: Any,
    *,
    project_id: int,
    task_id: str,
    from_agent: str,
    to_agent: str,
    caller_agent: str,
) -> dict[str, Any]:
    """Release the caller's own locks for the task it gives away.

    ``from_agent`` is only a claim, so locks stay when somebody else is named there:
    otherwise any agent could free the locks of another one.
    """
    if from_agent != caller_agent or to_agent == from_agent:
        return {"released_locks": []}
    collab = context.repository.collab
    released = collab.release_task_locks(db, project_id=project_id, task_id=task_id, owner_agent=from_agent)
    untagged = collab.untagged_lock_paths(db, project_id=project_id, owner_agent=from_agent)
    return {"released_locks": released, **({"untagged_locks_kept": untagged} if untagged else {})}


def _append_handoff_events(
    context: BrainContext,
    *,
    bound_session_id: int,
    project_id: int,
    data: _HandoffTaskExtendedInput,
    task: dict[str, Any],
    assignment: dict[str, Any],
    resolved_to: str,
    handoff_extras: dict[str, Any],
    raw_input: dict[str, Any],
) -> tuple[Any, Any, Any, dict[str, Any] | None, dict[str, Any]]:
    handoff_payload = {
        "task_id": data.task_id,
        "from_agent": data.from_agent,
        "to_agent": resolved_to,
        "reason": data.reason,
        "assignment": assignment,
        **handoff_extras,
    }
    # Only the note is hidden then: the assignment event below still moves the task.
    handoff_payload = quarantine_if_suspicious(handoff_payload, raw_input, tool_name="handoff_task")
    note = {**({"handoff_reason": data.reason} if data.reason is not None else {}), **handoff_extras}
    caller_agent = context.agent_name
    with atomic_write(context) as db:
        get_open_task_or_raise(load_known_tasks(context, data.task_id, _session=db), data.task_id)
        _check_handoff_lease(context, data.task_id, data.from_agent, _session=db)
        handoff_event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.HANDOFF_CREATED.value,
            source="allbrain",
            payload=handoff_payload,
            task_hint=task.get("goal"),
            _session=db,
        )
        assigned_event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_ASSIGNED.value,
            source="allbrain",
            payload={
                "task_id": data.task_id,
                "agent_id": assignment["agent_id"],
                "score": assignment["score"],
                "breakdown": assignment["breakdown"],
                "reason": "handoff",
                "candidate_agents": assignment["candidate_agents"],
            },
            task_hint=task.get("goal"),
            caused_by=handoff_event.id,
            _session=db,
        )
        decision_event = append_selection_decision(
            context,
            project_path=context.project_path,
            session_id=bound_session_id,
            task_id=data.task_id,
            assignment=assignment,
            assignment_event_id=assigned_event.id,
            task_hint=task.get("goal"),
            caused_by=handoff_event.id,
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="handoff_task",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
        queue_meta: dict[str, Any] = {
            "handoff_from": data.from_agent,
            "handoff_to": resolved_to,
            "handoff_event_id": handoff_event.id,
            **dict.fromkeys(("handoff_reason", *_STRUCTURED_HANDOFF_FIELDS)),  # drops an earlier handoff's note
            **({} if is_quarantined(handoff_payload) else note),
        }
        queue_item = QueueCoordinator(context).reassign_task_queue_item(
            task_id=data.task_id,
            to_agent=resolved_to,
            goal=task.get("goal"),
            metadata_update=queue_meta,
            enqueue_if_missing=True,
            _session=db,
            _session_id=bound_session_id,
        )
        locks = _release_handoff_locks(
            context,
            db,
            project_id=project_id,
            task_id=data.task_id,
            from_agent=data.from_agent,
            to_agent=resolved_to,
            caller_agent=caller_agent,
        )
    return handoff_event, assigned_event, decision_event, queue_item, locks


@handle_tool_errors
def handoff_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = _HandoffTaskExtendedInput.model_validate(kwargs)
    # Agent names decide who gets the task, so they cannot be hidden like the note: refuse them instead.
    if scan_prompt_injection([kwargs.get("from_agent"), kwargs.get("to_agent")]):
        raise UserInputError("from_agent and to_agent must be agent names")
    bound_session_id = bind_session_id(context, None)
    project = context.repository.get_project_by_path(context.project_path)
    if project is None or project.id is None:
        raise UserInputError("project does not exist")
    task_state, metrics = load_task_projection(context, project_id=project.id, batch_size=data.limit)
    task = get_open_task_or_raise(task_state, data.task_id)
    _check_handoff_lease(context, data.task_id, data.from_agent)
    recommendation = _recommend_handoff(
        context,
        task=task,
        task_state=task_state,
        from_agent=data.from_agent,
        to_agent=data.to_agent,
        metrics=metrics,
    )
    resolved_to = str(recommendation["to_agent"])
    handoff_extras = {
        field: getattr(data, field) for field in _STRUCTURED_HANDOFF_FIELDS if getattr(data, field) is not None
    }
    handoff_event, assigned_event, decision_event, queue_item, locks = _append_handoff_events(
        context,
        bound_session_id=bound_session_id,
        project_id=project.id,
        data=data,
        task=task,
        assignment=recommendation["assignment"],
        resolved_to=resolved_to,
        handoff_extras=handoff_extras,
        raw_input=kwargs,
    )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(
        ok=True,
        data={
            "handoff_event": _event_answer(handoff_event, "assignment"),
            "assigned_event": _event_answer(assigned_event, *_ASSIGNMENT_DETAILS),
            "decision_event": _event_answer(decision_event, *_ASSIGNMENT_DETAILS),
            "handoff": {**recommendation, "assignment": _brief_assignment(recommendation["assignment"])},
            "queue": queue_item,
            **locks,
        },
    )


@handle_tool_errors
def get_task_graph_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    _project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    project = context.repository.get_project_by_path(context.project_path)
    if project is None or project.id is None:
        raise UserInputError("project does not exist")
    task_state, metrics = load_task_projection(context, project_id=project.id, batch_size=limit)
    agent_state = AgentStateBuilder().build(metrics=metrics, task_state=task_state)
    graph = split_dangling_edges(TaskGraphBuilder().build(task_state))
    audit_tool_call(
        context,
        tool_name="get_task_graph",
        tool_args={"limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data={"task_view": task_state, "task_graph": graph, "agent_state": agent_state})


@handle_tool_errors
def update_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    check_tool_rate("update_task")
    data = UpdateTaskInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    payload = quarantine_if_suspicious(
        {
            "task_id": data.task_id,
            "goal": data.goal,
            "kind": data.kind,
            "related_files": data.related_files,
            **({"next_step": data.next_step} if data.next_step is not None else {}),
        },
        kwargs,
        tool_name="update_task",
    )
    with atomic_write(context) as db:
        task_state = load_known_tasks(context, data.task_id, _session=db)
        task = get_task_or_raise(task_state, data.task_id)
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_UPDATED.value,
            source="allbrain",
            payload=payload,
            task_hint=data.goal,
            _session=db,
        )
        if task.get("status") == "completed" and not is_quarantined(payload):
            QueueCoordinator(context).manager.reopen_task_rows(
                db, data.task_id, owner_agent=task.get("owner"), session_id=bound_session_id
            )
        audit_tool_call(
            context,
            tool_name="update_task",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(ok=True, data=_event_answer(event))


@handle_tool_errors
def delete_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    check_tool_rate("delete_task")
    data = DeleteTaskInput.model_validate(kwargs)
    load_known_tasks(context, data.task_id, include_quarantined=True)
    bound_session_id = bind_session_id(context, None)
    with atomic_write(context) as db:
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.TASK_DELETED.value,
            source="allbrain",
            payload={"task_id": data.task_id, "reason": data.reason},
            task_hint=data.reason or data.task_id,
            _session=db,
        )
        QueueCoordinator(context).manager.close_task_rows(db, data.task_id, session_id=bound_session_id)
        audit_tool_call(
            context,
            tool_name="delete_task",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(ok=True, data=event_to_read(event).model_dump(mode="json"))


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def create_task(
        goal: str,
        kind: TaskKindArg = "implementation",
        related_files: list[str] | None = None,
        priority: int = 3,
        task_id: str | None = None,
        agent_id: str | None = None,
        enqueue: bool = False,
    ) -> dict[str, Any]:
        """Create a task in the event-sourced graph; optionally enqueue for claim workers.

        Side effects: TASK_CREATED event. When enqueue=true, also inserts a queue item
        scoped to agent_id (or the current session agent) for claim_task workers.

        Args:
            goal: Task objective (what, not how).
            kind: Category (implementation/bugfix/refactor/review/testing/research/design/...).
            related_files: Optional related file paths.
            priority: 1-5 importance (default 3).
            task_id: Optional explicit ID; else UUIDv7.
            agent_id: Target agent when enqueue=true, or "any" for shared-pool queueing.
            enqueue: If true, queue for claim_task/complete_task (default false).
        """
        result = create_task_impl(
            context,
            goal=goal,
            kind=kind,
            related_files=related_files or [],
            priority=priority,
            task_id=task_id,
            agent_id=agent_id,
            enqueue=enqueue,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def assign_task(
        task_id: str,
        agent_id: str | None = None,
        limit: int = 5000,
    ) -> dict[str, Any]:
        """Assign a task to the best-fit agent using deterministic scheduling.

        Use this after `create_task` to allocate work. If agent_id is None, the
        DeterministicScheduler selects the best candidate based on task requirements,
        agent capabilities, and historical performance metrics.

        Side effects: Creates a TASK_ASSIGNED event in the event log. This is the
        critical step that moves work from the todo list to an agent's responsibility.

        Args:
            task_id: ID of the task to assign (must exist in the event log).
            agent_id: Optional explicit agent ID (e.g., "codex", "claude", "opencode").
                If None, auto-selects the best-fit agent using the DeterministicScheduler.
            limit: Replay batch size used while building task state for agent selection
                (default 5000).

        Returns:
            Assignment result including the selected agent_id, confidence score,
            breakdown of why this agent was chosen, and candidate_agents list.
        """
        result = assign_task_impl(
            context,
            task_id=task_id,
            agent_id=agent_id,
            limit=limit,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def add_task_dependency(
        task_id: str,
        depends_on: str,
    ) -> dict[str, Any]:
        """Declare a dependency between two tasks in the task graph.

        Use this to enforce execution order: task_id will not be assigned to an agent
        until all its dependencies (depends_on) are completed. This creates a DAG
        (Directed Acyclic Graph) structure for safe parallel execution.

        Unlike `get_task_graph` which visualizes dependencies, this actually modifies
        the task graph by adding a new edge.

        Side effects: Creates a TASK_DEPENDENCY_ADDED event in the event log.

        Args:
            task_id: ID of the dependent task (the one that must wait).
            depends_on: ID of the prerequisite task (must complete first).

        Returns:
            The created TASK_DEPENDENCY_ADDED event as a JSON-serializable dict.
        """
        result = add_task_dependency_impl(context, task_id=task_id, depends_on=depends_on)
        return result.model_dump(mode="json")

    @mcp.tool
    def change_task_priority(
        task_id: str,
        new: int,
        old: int | None = None,
    ) -> dict[str, Any]:
        """Change a task's priority level in the event-sourced task graph.

        Use this to reprioritize work without creating a new task. The priority value
        (1-5) directly influences scheduling order via the DeterministicScheduler.

        Side effects: Creates a TASK_PRIORITY_CHANGED event in the event log. The old field
        is optional but recommended for audit trails and debugging.

        Args:
            task_id: ID of the task to update.
            new: New priority value from 1 (lowest) to 5 (critical).
            old: Previous priority value (optional, for audit trail and debugging).

        Returns:
            The created TASK_PRIORITY_CHANGED event as a JSON-serializable dict.
        """
        result = change_task_priority_impl(context, task_id=task_id, old=old, new=new)
        return result.model_dump(mode="json")

    @mcp.tool
    def update_task(
        task_id: str,
        goal: str | None = None,
        kind: TaskKindArg | None = None,
        related_files: list[str] | None = None,
        next_step: str | None = None,
    ) -> dict[str, Any]:
        """Update a task's goal, next step, kind, or related_files after creation.

        Unlike `change_task_priority` which only updates the priority field,
        this tool allows modifying the core task definition. Fields set to
        None are left unchanged. Use this when requirements shift or initial
        scoping was incomplete.

        Side effects: Creates a TASK_UPDATED event in the event log. The new
        values are applied on top of existing task state during replay.

        Args:
            task_id: ID of the task to update (must exist in the event log).
            goal: Optional new task objective. Pass None to keep existing.
            kind: Optional new task category (e.g., "implementation", "bugfix", "review",
                "testing", "research"). Pass None to keep existing.
            related_files: Optional list of file paths to replace the existing
                list entirely (not merged). Pass None to keep existing.
            next_step: Optional text saying what to do next; the goal stays.
                Pass None to keep the existing step, "" to remove it.

        Returns:
            The created TASK_UPDATED event as a JSON-serializable dict.
        """
        result = update_task_impl(
            context,
            task_id=task_id,
            goal=goal,
            kind=kind,
            related_files=related_files,
            next_step=next_step,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def delete_task(
        task_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Soft-delete a task by marking it as deleted in the event log.

        Excluded from open_task_ids and agent scheduling while staying in history.

        Args:
            task_id: ID of the task to soft-delete.
            reason: Optional explanation of why the task is being deleted.
        """
        result = delete_task_impl(
            context,
            task_id=task_id,
            reason=reason,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def handoff_task(
        task_id: str,
        from_agent: str,
        to_agent: str | None = None,
        reason: str | None = None,
        limit: int = 5000,
        modified_files: list[str] | None = None,
        commit_sha: str | None = None,
        verification_commands: list[str] | None = None,
        open_questions: list[str] | None = None,
        invariants: list[str] | None = None,
    ) -> dict[str, Any]:
        """Hand off a task from one agent to another and reassign its queue item.

        Args:
            task_id: ID of the task to hand off.
            from_agent: Current agent handling the task.
            to_agent: Target agent (None auto-selects an active project peer or best fit).
            reason: Optional reason for the handoff.
            limit: Replay batch size for state building (default 5000).
            modified_files: Optional files modified before handoff.
            commit_sha: Optional commit SHA for handoff state.
            verification_commands: Optional commands to verify the work.
            open_questions: Optional unresolved questions for the next agent.
            invariants: Optional invariants the next agent must preserve.
        """
        result = handoff_task_impl(
            context,
            task_id=task_id,
            from_agent=from_agent,
            to_agent=to_agent,
            reason=reason,
            limit=limit,
            modified_files=modified_files,
            commit_sha=commit_sha,
            verification_commands=verification_commands,
            open_questions=open_questions,
            invariants=invariants,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    def get_task_graph(limit: int = 5000) -> dict[str, Any]:
        """Build and return the full task dependency graph.

        For execution flow traces with state transitions, use `workflow_info(view="graph")` instead.

        Args:
            limit: Replay batch size when building the graph (default 5000).
        """
        result = get_task_graph_impl(context, limit=limit)
        return result.model_dump(mode="json")
