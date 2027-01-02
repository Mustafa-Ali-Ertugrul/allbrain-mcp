"""Event cursor batching and task projection helpers."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import bindparam, or_, text
from sqlmodel import col, select

from allbrain.domains.collaboration.conflict.detector import DETECTOR_EVENT_TYPES, SESSION_END_EVENT_TYPES
from allbrain.events import EventType
from allbrain.models.entities import Event
from allbrain.models.schemas import UserInputError
from allbrain.security.quarantine import filter_quarantined
from allbrain.server.context import BrainContext
from allbrain.storage.database import open_session
from allbrain.storage.event_read import event_to_read


def iter_events_through_cursor(repository, *, project_path: str | Path, batch_size: int) -> Iterator:
    """Yield events through a stable high-water cursor without full materialization.

    This is a generator alternative to :func:`load_events_through_cursor` that
    avoids holding the complete event list in memory. Callers that need random
    access or ``len()`` should use the list-returning version.
    """
    high_water_events = repository.list_events(project_path=project_path, limit=1)
    if not high_water_events:
        return
    high_water_cursor = high_water_events[-1].id
    cursor = None
    while True:
        batch = repository.list_events_after(
            project_path=project_path,
            event_cursor=cursor,
            through_cursor=high_water_cursor,
            limit=batch_size,
        )
        if not batch:
            return
        yield from batch
        cursor = batch[-1].id
        if cursor == high_water_cursor:
            return


def visible_session_events(context: BrainContext, session_id: int) -> list:
    """Load one session's events, without quarantined ones or a summary that was built from them."""
    events = context.repository.list_session_events(session_id)
    visible = filter_quarantined(
        events, context.repository.get_promoted_event_ids(project_path=context.project_path) if events else set()
    )
    tainted = len(visible) != len(events)
    return [
        event
        for event in visible
        if event.type != EventType.SESSION_SUMMARY.value
        or (not tainted and event.payload.get("session_id", session_id) in (session_id, str(session_id)))
    ]


def load_events_through_cursor(repository, *, project_path: str | Path, batch_size: int) -> list:
    """Load complete project history through a stable high-water event cursor."""
    return list(iter_events_through_cursor(repository, project_path=project_path, batch_size=batch_size))


def select_resume_conflict_window(events: list, *, limit: int = 1_000) -> list:
    """Keep the newest detector inputs while excluding observer and internal events."""
    if limit < 1:
        return []
    candidates = [
        event
        for event in events
        if event.type in DETECTOR_EVENT_TYPES
        and event.source != "git_observer"
        and (event.agent_id != "allbrain" or event.type in SESSION_END_EVENT_TYPES)
    ]
    return candidates[-limit:]


def load_resume_conflict_window(context: BrainContext, *, project_id: int, limit: int = 1_000) -> list:
    """Read the newest detector inputs without letting observer noise consume the window."""
    with open_session(context.repository.engine) as db:
        rows = db.exec(
            select(Event)
            .where(
                Event.project_id == project_id,
                Event.status == "active",
                col(Event.type).in_(_stored_types(DETECTOR_EVENT_TYPES)),
                Event.source != "git_observer",
                or_(
                    Event.agent_id.is_(None),
                    Event.agent_id != "allbrain",
                    col(Event.type).in_(_stored_types(SESSION_END_EVENT_TYPES)),
                ),
            )
            .order_by(col(Event.stream_position).desc(), col(Event.id).desc())
            .limit(limit)
        ).all()
    return [event_to_read(row) for row in reversed(rows)]


def _stored_types(event_types: set[str]) -> set[str]:
    """Old rows may hold a type in capitals; reading an event changes it to lower case."""
    return event_types | {event_type.upper() for event_type in event_types}


def newest_activity_at(context: BrainContext, *, project_id: int, excluded_types: set[str]) -> datetime | None:
    """Return the time of the newest active event that is not one of the excluded types."""
    excluded = sorted(_stored_types(excluded_types))
    if context.repository.engine.dialect.name == "sqlite":
        sql = (
            # The unary + keeps SQLite on the created_at order; without that index it sorts instead of failing.
            "SELECT created_at FROM event "
            "WHERE +project_id = :project_id AND +status = 'active' "
            "AND type NOT IN :excluded_types ORDER BY created_at DESC LIMIT 1"
        )
        statement = text(sql).bindparams(bindparam("excluded_types", expanding=True)).columns(Event.created_at)
        with open_session(context.repository.engine) as db:
            row = db.exec(statement, params={"project_id": project_id, "excluded_types": excluded}).first()
        return None if row is None else row[0]
    statement = (
        select(Event.created_at)
        .where(
            Event.project_id == project_id,
            Event.status == "active",
            col(Event.type).not_in(excluded),
        )
        .order_by(col(Event.created_at).desc())
        .limit(1)
    )
    with open_session(context.repository.engine) as db:
        return db.exec(statement).first()


def iter_event_pages_through_cursor(
    repository,
    *,
    project_path: str | Path,
    batch_size: int,
    event_cursor: str | None = None,
):
    """Yield stable high-water event pages without materializing full history."""
    if batch_size < 1:
        raise UserInputError("batch_size must be at least 1")
    high_water_events = repository.list_events(project_path=project_path, limit=1)
    if not high_water_events:
        return
    high_water_cursor = high_water_events[-1].id
    cursor = event_cursor
    while True:
        batch = repository.list_events_after(
            project_path=project_path,
            event_cursor=cursor,
            through_cursor=high_water_cursor,
            limit=batch_size,
        )
        if not batch:
            return
        yield batch
        cursor = batch[-1].id
        if cursor == high_water_cursor:
            return


_MIN_PROJECTION_PAGE = 5000


def _load_task_events(
    context: BrainContext,
    db: Any,
    *,
    project_id: int,
    include_quarantined: bool,
    since_position: int | None = None,
) -> list[Any]:
    """Read only task-event columns from the caller's transaction and apply the visible-event rule."""
    from allbrain.orchestrator.task_state import TASK_EVENT_TYPES
    from allbrain.storage.event_read import event_to_read
    from allbrain.storage.event_repository import _active_clause

    statement = select(
        Event.id,
        Event.type,
        Event.payload_json,
        Event.payload_version,
        Event.agent_id,
        Event.session_id,
        Event.created_at,
        Event.stream_position,
    ).where(
        Event.project_id == project_id,
        _active_clause(db),
        col(Event.type).in_(sorted(_stored_types(set(TASK_EVENT_TYPES)))),
    )
    if since_position is not None:
        statement = statement.where(col(Event.stream_position) > since_position)
    rows = db.execute(statement.order_by(col(Event.stream_position), col(Event.id))).all()
    promoted_ids = (
        set()
        if include_quarantined
        else context.repository.get_promoted_event_ids(project_path=context.project_path, _session=db)
    )
    events: list[Any] = []
    for row in rows:
        read = event_to_read(
            SimpleNamespace(
                id=row.id,
                project_id=project_id,
                session_id=row.session_id,
                agent_id=row.agent_id,
                type=row.type,
                source="",
                file_path=None,
                payload_json=row.payload_json,
                payload_version=row.payload_version,
                task_hint=None,
                importance=None,
                impact_score=None,
                caused_by=None,
                branch=None,
                created_at=row.created_at,
                stream_position=row.stream_position,
            )
        )
        if include_quarantined or not read.quarantined or read.id in promoted_ids:
            events.append(read)
    return events


def _snapshot_tail_start(db: Any, snapshot: Any, project_id: int) -> tuple[bool, int | None]:
    if snapshot.event_cursor is None:
        return True, None
    position = db.exec(
        select(Event.stream_position).where(
            Event.id == snapshot.event_cursor,
            Event.project_id == project_id,
            Event.status == "active",
        )
    ).first()
    return position is not None, position


def load_task_state(
    context: BrainContext,
    *,
    project_id: int,
    include_quarantined: bool = False,
    use_snapshot: bool = True,
    _session: Any | None = None,
) -> dict[str, Any]:
    """Build task state from a valid snapshot and its visible task-event tail."""
    from allbrain.orchestrator import TaskStateReducer
    from allbrain.storage.snapshot_repo import SnapshotRepo, snapshot_is_stale

    if _session is None:
        with open_session(context.repository.engine) as db:
            return load_task_state(
                context,
                project_id=project_id,
                include_quarantined=include_quarantined,
                use_snapshot=use_snapshot,
                _session=db,
            )

    reducer = TaskStateReducer()
    if use_snapshot and not include_quarantined:
        snapshot = SnapshotRepo(context.repository.engine).get_latest(project_id, _session=_session)
        if snapshot is not None and snapshot_is_stale(snapshot, _session=_session):
            snapshot = None
        if snapshot is not None:
            valid_cursor, cursor_position = _snapshot_tail_start(_session, snapshot, project_id)
            task_state = snapshot.state.get("task_view")
            if valid_cursor and isinstance(task_state, dict):
                tail = _load_task_events(
                    context,
                    _session,
                    project_id=project_id,
                    include_quarantined=False,
                    since_position=cursor_position,
                )
                return reducer.apply_events(task_state, tail)
    events = _load_task_events(
        context,
        _session,
        project_id=project_id,
        include_quarantined=include_quarantined,
    )
    return reducer.build(events)


def load_task_projection(
    context: BrainContext,
    *,
    project_id: int,
    batch_size: int,
    use_snapshot: bool = True,
    include_quarantined: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build task and agent projections from a compatible snapshot plus pages.

    Quarantined tasks are left out, also for tools that act on a task: assigning
    or handing one off would copy its text into new, unquarantined events.
    """
    from allbrain.orchestrator import TaskStateReducer
    from allbrain.orchestrator.metrics import AgentPerformanceReducer
    from allbrain.security.quarantine import filter_quarantined
    from allbrain.storage.snapshot_repo import SnapshotRepo, snapshot_is_stale

    task_state: dict[str, Any] = {}
    metrics: dict[str, Any] = {}
    cursor: str | None = None
    snapshot = SnapshotRepo(context.repository.engine).get_latest(project_id) if use_snapshot else None
    if snapshot is not None and snapshot_is_stale(snapshot, engine=context.repository.engine):
        snapshot = None
    if include_quarantined:
        snapshot = None  # Snapshots never hold quarantined events.
    if snapshot is not None:
        task_state = dict(snapshot.state.get("task_view", {}))
        metrics = dict(snapshot.state.get("agent_metrics", {}))
        cursor = snapshot.event_cursor

    promoted_ids: set[str] = set()
    if not include_quarantined:
        promoted_ids = context.repository.get_promoted_event_ids(project_path=context.project_path)
    task_reducer = TaskStateReducer()
    metric_reducer = AgentPerformanceReducer()
    if not task_state:
        task_state = task_reducer.build([])  # an empty project has the same keys as any other
    for page in iter_event_pages_through_cursor(
        context.repository,
        project_path=context.project_path,
        # Every page copies the whole state, and all pages are read anyway: small pages only cost time.
        batch_size=max(batch_size, _MIN_PROJECTION_PAGE) if batch_size > 0 else batch_size,
        event_cursor=cursor,
    ):
        if not include_quarantined:
            page = filter_quarantined(page, promoted_ids)
        task_state = task_reducer.apply_events(task_state, page)
        metrics = metric_reducer.apply_events(metrics, page)
    return task_state, metrics
