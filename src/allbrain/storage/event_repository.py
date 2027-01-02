from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy import String, and_, func, inspect, or_, true, type_coerce, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import aliased
from sqlmodel import Session as DbSession
from sqlmodel import col, select
from uuid6 import uuid7

from allbrain.domains.memory.foundations.versioning import current_payload_version
from allbrain.events import EventType
from allbrain.events.integrity import (
    GENESIS,
    ROW_DIGEST_COLUMNS,
    attach_integrity_hash,
    attach_row_digest,
    compute_integrity_hash,
    compute_row_digest,
    extract_integrity_hash,
    extract_row_digest,
)
from allbrain.events.relations import KnowledgeRelation, KnowledgeRelationRetraction
from allbrain.events.schemas import normalize_event_type_name
from allbrain.models.entities import Event, Project, utc_now
from allbrain.models.entities import Session as SessionRecord
from allbrain.models.schemas import EventRead, UserInputError
from allbrain.security.quarantine import is_effectively_quarantined, is_quarantined
from allbrain.security.redaction import sanitize_payload, sanitize_text
from allbrain.storage._json import dumps as _dumps_json
from allbrain.storage._json import loads as _loads_json
from allbrain.storage.database import open_session, open_write_session, read_session
from allbrain.storage.event_read import event_to_read
from allbrain.storage.project_repository import ProjectRepository, resolve_project_by_key
from allbrain.storage.session_repository import SessionRepository

_REPEATED_SLASH_RE = re.compile(r"/{2,}")
_DRIVE_RE = re.compile(r"[A-Za-z]:")

GRAPH_EVENT_TYPES: tuple[str, ...] = (
    EventType.KNOWLEDGE_RELATION_ASSERTED.value,
    EventType.KNOWLEDGE_RELATION_RETRACTED.value,
    EventType.QUARANTINE_LIFTED.value,
    "KNOWLEDGE_RELATION_ASSERTED",
    "KNOWLEDGE_RELATION_RETRACTED",
    "QUARANTINE_LIFTED",
)


def _canonical_event_type(value: str) -> str:
    try:
        return normalize_event_type_name(value)
    except ValueError:
        return value


def _normalize_filter_path(file_path: str) -> str:
    text = file_path.strip().replace("\\", "/")
    network = "//" if text.startswith("//") else ""
    normalized = network + _REPEATED_SLASH_RE.sub("/", text[len(network) :])
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized != "/":
        normalized = normalized.rstrip("/")
    return normalized


def _project_file_path(file_path: str, project_root: str) -> str:
    """One spelling per file: forward slashes, and relative when the file is inside the project."""
    normalized = _normalize_filter_path(file_path)
    root = _normalize_filter_path(project_root)
    inside = normalized[: len(root) + 1]
    prefix = f"{root}/"
    if os.name == "nt":
        inside, prefix = inside.lower(), prefix.lower()
    if root and inside == prefix:
        return normalized[len(root) + 1 :] or file_path
    return file_path if _is_outside_path(normalized) or not normalized else normalized


def _is_outside_path(normalized: str) -> bool:
    return normalized.startswith("/") or _DRIVE_RE.match(normalized) is not None


def _text_match(column: Any, query: str) -> Any:
    """Substring match that ignores case for every letter; SQLite's ``lower()`` only knows ASCII."""
    column = func.lower(func.coalesce(column, ""))
    needle = query.lower().replace("i\u0307", "i")  # Python lowercases the dotted capital I to two characters
    for letter in sorted(set(needle)):
        upper = letter.upper()
        if not letter.isascii() and len(upper) == 1 and upper != letter:
            column = func.replace(column, upper, letter)
    if "i" in needle or "ı" in needle:
        needle = needle.replace("ı", "i")
        column = func.replace(func.replace(column, "İ", "i"), "ı", "i")
    return column.like(f"%{_escape_like(needle)}%", escape="\\")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _status_column_available(db: DbSession) -> bool:
    """The ``status`` column exists only after Alembic 0010; legacy schemas must read as all-active."""
    try:
        columns = inspect(db.connection()).get_columns("event")
    except Exception:
        # Missing ``event`` table (empty/legacy database) or otherwise
        # unavailable introspection: legacy schemas read as all-active.
        return False
    return "status" in {column["name"] for column in columns}


def _row_matches_digest(row: Mapping[str, Any], digest: str) -> bool:
    try:
        return compute_row_digest(row) == digest
    except (TypeError, ValueError, OverflowError):  # a damaged value, for example text in a number column
        return False


def _active_clause(db: DbSession, model: type[Event] = Event) -> Any:
    return col(model.status) == "active" if _status_column_available(db) else true()


def _event_row_by_id(db: DbSession, event_id: str) -> Event | None:
    if _status_column_available(db):
        return db.get(Event, event_id)
    row = db.execute(sa.text("SELECT * FROM event WHERE id = :id"), {"id": event_id}).first()
    return Event(**row._mapping) if row is not None else None


def _as_utc(value: datetime) -> datetime:
    """Stored times are UTC and SQLite compares them without looking at an offset."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _apply_path_and_text_filters(
    statement: Any,
    *,
    file_path: str | None = None,
    project_root: str = "",
    text_query: str | None = None,
) -> Any:
    if file_path is not None:
        norm_path = _normalize_filter_path(_project_file_path(file_path, project_root))
        if norm_path:
            norm_col = func.replace(col(Event.file_path), "\\", "/")
            spellings = [norm_path]
            root = _normalize_filter_path(project_root)
            if root and not _is_outside_path(norm_path):
                spellings.append(f"{root}/{norm_path}")  # older events kept the full path
            matches = []
            for spelling in spellings:
                escaped = _escape_like(spelling)
                folder = f"{escaped}%" if spelling == "/" else f"{escaped}/%"
                # Windows file names ignore case; SQLite's LIKE only folds ASCII and PostgreSQL's not at all.
                if os.name == "nt":
                    matches.append(norm_col.ilike(escaped, escape="\\"))
                    matches.append(norm_col.ilike(folder, escape="\\"))
                else:
                    matches.append(norm_col == spelling)
                    matches.append(norm_col.like(folder, escape="\\"))
            statement = statement.where(or_(*matches))
    if text_query is not None:
        cleaned_query = text_query.strip()
        if cleaned_query:
            matches = [
                _text_match(column, cleaned_query)
                for column in (col(Event.payload_json), col(Event.task_hint), col(Event.file_path))
            ]
            # The payload is stored as JSON, where quotes, backslashes and line breaks are escaped.
            as_json = _dumps_json(cleaned_query)[1:-1]
            if as_json != cleaned_query:
                matches.append(_text_match(col(Event.payload_json), as_json))
            statement = statement.where(or_(*matches))
    return statement


def _apply_event_filters(
    statement: Any,
    *,
    session_id: int | None = None,
    agent_id: str | None = None,
    type: str | None = None,
    types: list[str] | set[str] | None = None,
    exclude_types: list[str] | set[str] | None = None,
    file_path: str | None = None,
    project_root: str = "",
    text_query: str | None = None,
    branch: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> Any:
    if session_id is not None:
        statement = statement.where(Event.session_id == session_id)
    if agent_id is not None:
        statement = statement.where(Event.agent_id == agent_id)
    if type is not None:
        statement = statement.where(Event.type == _canonical_event_type(type))
    if types:
        canonical_types = sorted({_canonical_event_type(item) for item in types if item})
        if canonical_types:
            statement = statement.where(col(Event.type).in_(canonical_types))
    if exclude_types:
        canonical_excluded = sorted({_canonical_event_type(item) for item in exclude_types if item})
        if canonical_excluded:
            statement = statement.where(col(Event.type).not_in(canonical_excluded))
    if branch is not None:
        statement = statement.where(Event.branch == branch)
    if since is not None:
        statement = statement.where(col(Event.created_at) >= _as_utc(since))
    if until is not None:
        statement = statement.where(col(Event.created_at) <= _as_utc(until))
    return _apply_path_and_text_filters(
        statement, file_path=file_path, project_root=project_root, text_query=text_query
    )


def _canonical_event_type(value: str) -> str:
    try:
        return normalize_event_type_name(value)
    except ValueError:
        return value


def _require_parent_event(db: DbSession, event_id: str, project_id: int | None) -> None:
    parent = _event_row_by_id(db, event_id)
    if (
        parent is None
        or (_status_column_available(db) and parent.status != "active")
        or parent.project_id != project_id
    ):
        raise UserInputError(f"caused_by event {event_id} does not exist in project")


class EventRepository:
    """Event-scoped storage: append, list, paginate, and aggregate events."""

    def __init__(
        self,
        engine: Engine,
        *,
        owns_engine: bool = False,
        projects: ProjectRepository,
        sessions: SessionRepository,
    ):
        self.engine = engine
        self.owns_engine = owns_engine
        self.projects = projects
        self.sessions = sessions

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def append_event(
        self,
        *,
        project_path: str | Path | None,
        session_id: int,
        type: str,
        source: str,
        payload: dict[str, Any],
        file_path: str | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        caused_by: str | None = None,
        branch: str | None = None,
        _session: DbSession | None = None,
    ) -> Event:
        if _session is not None:
            return self._append_event_in_session(
                _session,
                project_path=project_path,
                session_id=session_id,
                type=type,
                source=source,
                payload=payload,
                file_path=file_path,
                agent_id=agent_id,
                task_hint=task_hint,
                importance=importance,
                impact_score=impact_score,
                caused_by=caused_by,
                branch=branch,
            )
        with open_write_session(self.engine) as db:
            return self._append_event_in_session(
                db,
                project_path=project_path,
                session_id=session_id,
                type=type,
                source=source,
                payload=payload,
                file_path=file_path,
                agent_id=agent_id,
                task_hint=task_hint,
                importance=importance,
                impact_score=impact_score,
                caused_by=caused_by,
                branch=branch,
            )

    def _append_event_in_session(
        self,
        db: DbSession,
        *,
        project_path: str | Path | None,
        session_id: int,
        type: str,
        source: str,
        payload: dict[str, Any],
        file_path: str | None,
        agent_id: str | None,
        task_hint: str | None,
        importance: int | None,
        impact_score: float | None,
        caused_by: str | None,
        branch: str | None,
    ) -> Event:
        event = self._append_event_core(
            db,
            project_path=project_path,
            session_id=session_id,
            type=type,
            source=source,
            payload=payload,
            file_path=file_path,
            agent_id=agent_id,
            task_hint=task_hint,
            importance=importance,
            impact_score=impact_score,
            caused_by=caused_by,
            branch=branch,
        )
        db.flush()
        if _status_column_available(db):
            db.refresh(event)
        return event

    def append_event_read(self, **kwargs: Any) -> EventRead:
        """Append an event and return its public read model."""
        return event_to_read(self.append_event(**kwargs))

    def abort_events(self, *, project_path: str | Path | None, event_ids: list[str]) -> int:
        """Mark this project's events aborted without unlinking chain rows."""
        if not event_ids:
            return 0
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_write_session(self.engine) as db:
            if not _status_column_available(db):
                raise RuntimeError("event table is not migrated for aborted status; cannot abort events")
            result = db.execute(
                update(Event)
                .where(Event.project_id == project.id, Event.id.in_(event_ids), _active_clause(db))
                .values(status="aborted")
            )
            return result.rowcount or 0

    def _validate_relation_payload(
        self, db: DbSession, *, project_id: int | None, event_type: str, payload: dict[str, Any]
    ) -> None:
        if event_type == EventType.KNOWLEDGE_RELATION_ASSERTED.value:
            KnowledgeRelation.model_validate(payload)
            return
        if event_type == EventType.KNOWLEDGE_RELATION_RETRACTED.value:
            retraction = KnowledgeRelationRetraction.model_validate(payload)
            target = _event_row_by_id(db, retraction.source_event_id)
            if (
                target is None
                or (_status_column_available(db) and target.status != "active")
                or target.project_id != project_id
                or _canonical_event_type(target.type) != EventType.KNOWLEDGE_RELATION_ASSERTED.value
            ):
                raise UserInputError(
                    "source_event_id must reference a knowledge relation assertion in the same project"
                )

    def _append_event_core(
        self,
        db: DbSession,
        *,
        project_path: str | Path | None,
        session_id: int,
        type: str,
        source: str,
        payload: dict[str, Any],
        file_path: str | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        caused_by: str | None = None,
        branch: str | None = None,
    ) -> Event:
        type = _canonical_event_type(type)
        session = self.sessions.get_session(db, session_id)
        if session is None:
            raise UserInputError(f"session_id {session_id} does not exist")

        project = self.projects.get_or_create_project(db, project_path)
        if session.project_id != project.id:
            raise UserInputError("session_id does not belong to project_path")
        if caused_by is not None:
            _require_parent_event(db, caused_by, project.id)

        # Defense-in-depth: always redact secrets from payload at storage layer
        payload = sanitize_payload(payload)
        source, file_path, agent_id, task_hint, branch = (
            sanitize_text(value) if value else value for value in (source, file_path, agent_id, task_hint, branch)
        )
        if file_path:
            file_path = _project_file_path(file_path, project.canonical_project_path)
        self._validate_relation_payload(db, project_id=project.id, event_type=type, payload=payload)
        if not isinstance(payload, dict):
            payload = {"value": payload}

        bound_agent_id = agent_id or session.agent_name
        row_values = {
            "id": str(uuid7()),
            "type": type,
            "source": source,
            "agent_id": bound_agent_id,
            "file_path": file_path,
            "task_hint": task_hint,
            "importance": importance,
            "impact_score": impact_score,
            "branch": branch or bound_agent_id,
            "created_at": utc_now(),
            "payload_version": current_payload_version(),
        }
        # The digest covers stable columns and is included in the unchanged 1.2.x chain input.
        payload = attach_row_digest(payload, row_values)
        prev_hash = self._latest_integrity_hash(db, project_id=project.id or 0)
        payload = attach_integrity_hash(payload, prev_hash)
        integrity_hash = extract_integrity_hash(payload)
        meta = payload.get("_meta")
        meta_json = _dumps_json(meta) if isinstance(meta, dict) else None

        # Atomically claim the next stream position: a single UPDATE ... RETURNING
        # both advances the per-project counter and yields the value to assign, so
        # concurrent appends can never observe the same position.
        next_position = (
            db.execute(
                update(Project)
                .where(col(Project.id) == project.id)
                .values(next_event_position=col(Project.next_event_position) + 1)
                .returning(col(Project.next_event_position))
            ).scalar_one()
            - 1
        )

        event = Event(
            **row_values,
            project_id=project.id or 0,
            session_id=session.id or 0,
            payload_json=_dumps_json(payload),
            caused_by=caused_by,
            stream_position=next_position,
            integrity_hash=integrity_hash,
            meta_json=meta_json,
        )
        if _status_column_available(db):
            db.add(event)
        else:
            # Pre-0010 schemas have no ``event.status`` column, so an ORM flush
            # would fail on the mapped column's Python-side default. Insert only
            # the columns that exist there; every legacy row reads as active,
            # which matches the instance's default status.
            columns = [column.name for column in Event.__table__.columns if column.name != "status"]
            db.execute(
                sa.text(
                    "INSERT INTO event (" + ", ".join(columns) + ") "  # nosec B608
                    "VALUES (" + ", ".join(f":{name}" for name in columns) + ")"
                ),
                {name: getattr(event, name) for name in columns},
            )
        return event

    def _latest_integrity_hash(self, db: DbSession, *, project_id: int) -> str | None:
        """Return integrity_hash of the newest event for *project_id*, if any.

        Missing / legacy payloads without the field yield ``None`` so the next
        event starts from the genesis base (backward compatible).
        """
        # Select only the columns this helper reads: pre-0010 schemas have no
        # ``event.status`` column, so a full-entity ``select(Event)`` would fail.
        statement = (
            select(Event.integrity_hash, Event.payload_json)
            .where(Event.project_id == project_id)
            .order_by(col(Event.stream_position).desc(), col(Event.id).desc())
            .limit(1)
        )
        previous = db.exec(statement).first()
        if previous is None:
            return None
        integrity_hash, payload_json = previous
        if integrity_hash:
            return integrity_hash
        try:
            payload = _loads_json(payload_json)
        except Exception:
            return None
        return extract_integrity_hash(payload if isinstance(payload, dict) else None)

    def list_events(
        self,
        *,
        project_path: str | Path | None,
        session_id: int | None = None,
        agent_id: str | None = None,
        type: str | None = None,
        types: list[str] | set[str] | None = None,
        exclude_types: list[str] | set[str] | None = None,
        file_path: str | None = None,
        text_query: str | None = None,
        branch: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        _session: DbSession | None = None,
    ) -> list[EventRead]:
        project = self.projects.get_project_by_path(project_path, _session=_session)
        if project is None:
            return []
        with read_session(self.engine, _session) as db:
            statement = _apply_event_filters(
                select(Event).where(Event.project_id == project.id, _active_clause(db)),
                session_id=session_id,
                agent_id=agent_id,
                type=type,
                types=types,
                exclude_types=exclude_types,
                file_path=file_path,
                project_root=project.canonical_project_path,
                text_query=text_query,
                branch=branch,
                since=since,
                until=until,
            )
            # Order by the database-authoritative stream position rather than
            # UUIDv7 id so clock skew across hosts cannot reorder events.
            statement = statement.order_by(col(Event.stream_position).desc(), col(Event.id).desc()).limit(limit)
            events = list(reversed(db.exec(statement).all()))
            return [event_to_read(event) for event in events]

    def get_promoted_event_ids(self, *, project_path: str | Path | None, _session: DbSession | None = None) -> set[str]:
        project = self.projects.get_project_by_path(project_path, _session=_session)
        if project is None:
            return set()
        target = aliased(Event)
        with read_session(self.engine, _session) as db:
            statement = (
                select(Event)
                .join(target, col(Event.caused_by) == col(target.id))
                .where(
                    Event.project_id == project.id,
                    _active_clause(db),
                    _active_clause(db, target),
                    target.project_id == project.id,
                    col(Event.type).in_((EventType.QUARANTINE_LIFTED.value, "QUARANTINE_LIFTED")),
                )
                .execution_options(yield_per=500)
            )
            return {
                event.caused_by
                for event in db.exec(statement)
                if event.caused_by and not is_quarantined(_loads_json(event.payload_json))
            }

    @staticmethod
    def _summary_session_ids(event: EventRead) -> set[int] | None:
        payload_session_id = event.payload.get("session_id", event.session_id)
        if isinstance(payload_session_id, str) and payload_session_id.isascii() and payload_session_id.isdigit():
            try:
                payload_session_id = int(payload_session_id)
            except ValueError:
                return None
        if (
            type(payload_session_id) is not int
            or not 1 <= payload_session_id <= 9223372036854775807
            or type(event.session_id) is not int
            or not 1 <= event.session_id <= 9223372036854775807
        ):
            return None
        return {event.session_id, payload_session_id}

    def _unsafe_summary_ids(
        self,
        db: DbSession,
        *,
        project_id: int,
        events: list[EventRead],
        promoted_ids: set[str],
        session_safety: dict[int, bool],
    ) -> set[str]:
        sources: dict[str, set[int]] = {}
        unsafe: set[str] = set()
        for event in events:
            if event.type != EventType.SESSION_SUMMARY.value:
                continue
            event_sessions = self._summary_session_ids(event)
            if event_sessions is None:
                unsafe.add(event.id)
                continue
            sources[event.id] = event_sessions
        session_ids = set().union(*sources.values()) if sources else set()
        unchecked = session_ids - session_safety.keys()
        if unchecked:
            valid_sessions = set(
                db.exec(
                    select(SessionRecord.id).where(
                        SessionRecord.project_id == project_id, col(SessionRecord.id).in_(unchecked)
                    )
                ).all()
            )
            tainted: set[int] = set()
            if valid_sessions:
                statement = select(Event.id, Event.session_id, Event.payload_json).where(
                    Event.project_id == project_id,
                    _active_clause(db),
                    col(Event.session_id).in_(valid_sessions),
                )
                if self.engine.dialect.name == "sqlite":
                    statement = statement.where(func.instr(col(Event.payload_json), '"quarantined"') > 0)
                else:
                    statement = statement.where(col(Event.payload_json).like('%"quarantined"%'))
                for event_id, session_id, payload_json in db.exec(statement.execution_options(yield_per=500)):
                    if event_id not in promoted_ids and is_quarantined(_loads_json(payload_json)):
                        tainted.add(session_id)
            session_safety.update(
                (session_id, session_id in valid_sessions and session_id not in tainted) for session_id in unchecked
            )
        unsafe.update(
            event_id for event_id, ids in sources.items() if not all(session_safety[session_id] for session_id in ids)
        )
        return unsafe

    def list_visible_events(
        self,
        *,
        project_path: str | Path | None,
        since: datetime | None = None,
        since_position: int | None = None,
        types: list[str] | set[str] | None = None,
        exclude_types: list[str] | set[str] | None = None,
        file_path: str | None = None,
        text_query: str | None = None,
        limit: int = 50,
        exclude_unsafe_summaries: bool = False,
        _session: DbSession | None = None,
        _session_safety: dict[int, bool] | None = None,
    ) -> list[EventRead]:
        if limit < 1:
            raise UserInputError("limit must be positive")
        project = self.projects.get_project_by_path(project_path, _session=_session)
        if project is None:
            return []
        promoted_ids = self.get_promoted_event_ids(project_path=project_path, _session=_session)
        visible: list[EventRead] = []
        session_safety: dict[int, bool] = _session_safety if _session_safety is not None else {}
        position: int | None = None
        batch_size = max(100, min(limit, 500))
        with read_session(self.engine, _session) as db:
            while len(visible) < limit:
                statement = _apply_event_filters(
                    select(Event).where(Event.project_id == project.id, _active_clause(db)),
                    types=types,
                    exclude_types=exclude_types,
                    file_path=file_path,
                    project_root=project.canonical_project_path,
                    text_query=text_query,
                    since=since,
                )
                if since_position is not None:
                    statement = statement.where(col(Event.stream_position) > since_position)
                if position is not None:
                    statement = statement.where(col(Event.stream_position) < position)
                rows = db.exec(statement.order_by(col(Event.stream_position).desc()).limit(batch_size)).all()
                if not rows:
                    break
                events = [event_to_read(event) for event in rows]
                unsafe = (
                    self._unsafe_summary_ids(
                        db,
                        project_id=project.id or 0,
                        events=events,
                        promoted_ids=promoted_ids,
                        session_safety=session_safety,
                    )
                    if exclude_unsafe_summaries
                    else set()
                )
                for event in events:
                    if (not event.quarantined or event.id in promoted_ids) and event.id not in unsafe:
                        visible.append(event)
                        if len(visible) == limit:
                            break
                position = rows[-1].stream_position
                if len(rows) < batch_size:
                    break
        return list(reversed(visible))

    def list_graph_events(
        self,
        *,
        project_path: str | Path | None,
        batch_size: int = 500,
        _session: DbSession | None = None,
    ) -> tuple[list[EventRead], int]:
        if type(batch_size) is not int or not 1 <= batch_size <= 5000:
            raise UserInputError("batch_size must be an integer between 1 and 5000")
        events: list[EventRead] = []
        scanned = 0
        canonical_path = self.projects.resolve_project_path(project_path)
        with read_session(self.engine, _session) as db:
            # The caller's transaction is already open: SQLite refuses a second BEGIN and
            # PostgreSQL a new isolation level, and the write lock keeps other writers out.
            if _session is None:
                if self.engine.dialect.name == "sqlite":
                    db.connection().exec_driver_sql("BEGIN")
                else:
                    db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            project = resolve_project_by_key(db, canonical_path)
            if project is None:
                return [], 0
            scanned = int(
                db.exec(
                    select(func.count(col(Event.id))).where(
                        Event.project_id == project.id,
                        _active_clause(db),
                    )
                ).one()
            )
            position: int | None = None
            while True:
                statement = select(Event).where(
                    Event.project_id == project.id,
                    _active_clause(db),
                    col(Event.type).in_(GRAPH_EVENT_TYPES),
                )
                if position is not None:
                    statement = statement.where(col(Event.stream_position) > position)
                rows = db.exec(statement.order_by(col(Event.stream_position)).limit(batch_size)).all()
                if not rows:
                    break
                events.extend(event_to_read(row) for row in rows)
                position = rows[-1].stream_position
                if len(rows) < batch_size:
                    break
            promoted = {
                event.caused_by
                for event in events
                if event.type in (EventType.QUARANTINE_LIFTED.value, "QUARANTINE_LIFTED")
                and not event.quarantined
                and event.caused_by
            }
            return [event for event in events if not event.quarantined or event.id in promoted], scanned

    def list_events_paginated(
        self,
        *,
        project_path: str | Path | None,
        session_id: int | None = None,
        agent_id: str | None = None,
        type: str | None = None,
        types: list[str] | set[str] | None = None,
        exclude_types: list[str] | set[str] | None = None,
        file_path: str | None = None,
        text_query: str | None = None,
        branch: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
        order: Literal["asc", "desc"] = "asc",
    ) -> tuple[list[EventRead], bool]:
        """Return a forward page of events plus a ``has_more`` flag.

        Events are ordered by ``stream_position`` ascending. When ``cursor`` is
        provided it must be the ID of a prior event; only events after that
        cursor (by stream position) are returned. ``has_more`` is ``True`` when
        additional events exist beyond the returned page.
        """
        if order not in ("asc", "desc"):
            raise UserInputError("order must be asc or desc")
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return [], False
        with open_session(self.engine) as db:
            statement = _apply_event_filters(
                select(Event).where(Event.project_id == project.id, _active_clause(db)),
                session_id=session_id,
                agent_id=agent_id,
                type=type,
                types=types,
                exclude_types=exclude_types,
                file_path=file_path,
                project_root=project.canonical_project_path,
                text_query=text_query,
                branch=branch,
                since=since,
                until=until,
            )
            if cursor is not None:
                cursor_position = self._cursor_stream_position(
                    db,
                    project_id=project.id or 0,
                    event_cursor=cursor,
                    cursor_name="cursor",
                )
                statement = statement.where(
                    col(Event.stream_position) < cursor_position
                    if order == "desc"
                    else col(Event.stream_position) > cursor_position
                )
            # Fetch one extra row to detect whether more pages exist.
            ordering = (
                (col(Event.stream_position).desc(), col(Event.id).desc())
                if order == "desc"
                else (col(Event.stream_position), col(Event.id))
            )
            statement = statement.order_by(*ordering).limit(limit + 1)
            rows = db.exec(statement).all()
            has_more = len(rows) > limit
            page = rows[:limit]
            return [event_to_read(event) for event in page], has_more

    def summarize_events(
        self,
        *,
        project_path: str | Path | None,
        session_id: int | None = None,
        agent_id: str | None = None,
        type: str | None = None,
        branch: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> dict[str, Any]:
        """Return aggregate counts for matching events without loading records.

        Groups are computed in the database (``GROUP BY``) so large windows do
        not stream every row to the caller. Returns total count and counts by
        type, agent, and calendar date, plus the first/last event timestamps.
        """
        project = self.projects.get_project_by_path(project_path)
        empty: dict[str, Any] = {
            "total": 0,
            "by_type": {},
            "by_agent": {},
            "by_date": {},
            "first_event_at": None,
            "last_event_at": None,
        }
        if project is None:
            return empty

        def _apply_filters(statement: Any) -> Any:
            statement = statement.where(Event.project_id == project.id, _active_clause(db))
            if session_id is not None:
                statement = statement.where(Event.session_id == session_id)
            if agent_id is not None:
                statement = statement.where(Event.agent_id == agent_id)
            if type is not None:
                statement = statement.where(Event.type == _canonical_event_type(type))
            if branch is not None:
                statement = statement.where(Event.branch == branch)
            if since is not None:
                statement = statement.where(col(Event.created_at) >= _as_utc(since))
            if until is not None:
                statement = statement.where(col(Event.created_at) <= _as_utc(until))
            return statement

        with open_session(self.engine) as db:
            active = _active_clause(db)
            type_rows = db.exec(
                _apply_filters(select(Event.type, func.count())).where(active).group_by(col(Event.type))
            ).all()
            by_type = {str(row[0]): int(row[1]) for row in type_rows}

            agent_rows = db.exec(
                _apply_filters(select(Event.agent_id, func.count())).where(active).group_by(col(Event.agent_id))
            ).all()
            by_agent = {(row[0] if row[0] is not None else "unknown"): int(row[1]) for row in agent_rows}

            day_expr = func.date(col(Event.created_at))
            date_rows = db.exec(_apply_filters(select(day_expr, func.count())).where(active).group_by(day_expr)).all()
            by_date = {str(row[0]): int(row[1]) for row in date_rows if row[0] is not None}

            bounds = db.exec(
                _apply_filters(select(func.min(col(Event.created_at)), func.max(col(Event.created_at)))).where(active)
            ).first()
            first_at, last_at = (bounds[0], bounds[1]) if bounds is not None else (None, None)

            total = sum(by_type.values())
            return {
                "total": total,
                "by_type": by_type,
                "by_agent": by_agent,
                "by_date": by_date,
                "first_event_at": first_at,
                "last_event_at": last_at,
            }

    def list_events_after(
        self,
        *,
        project_path: str | Path | None,
        event_cursor: str | None,
        through_cursor: str | None = None,
        limit: int | None = None,
    ) -> list[EventRead]:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        with open_session(self.engine) as db:
            statement = select(Event).where(Event.project_id == project.id, _active_clause(db))
            if event_cursor is not None:
                cursor_position = self._cursor_stream_position(
                    db,
                    project_id=project.id or 0,
                    event_cursor=event_cursor,
                    cursor_name="event_cursor",
                )
                statement = statement.where(col(Event.stream_position) > cursor_position)
            if through_cursor is not None:
                through_position = self._cursor_stream_position(
                    db,
                    project_id=project.id or 0,
                    event_cursor=through_cursor,
                    cursor_name="through_cursor",
                )
                statement = statement.where(col(Event.stream_position) <= through_position)
            statement = statement.order_by(col(Event.stream_position), col(Event.id))
            if limit is not None:
                statement = statement.limit(limit)
            events = db.exec(statement).all()
            return [event_to_read(event) for event in events]

    def count_events_after(self, *, project_path: str | Path | None, event_cursor: str | None) -> int:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_session(self.engine) as db:
            statement = select(func.count(col(Event.id))).where(
                Event.project_id == project.id,
                _active_clause(db),
            )
            if event_cursor is not None:
                cursor_position = self._cursor_stream_position(
                    db,
                    project_id=project.id or 0,
                    event_cursor=event_cursor,
                    cursor_name="event_cursor",
                )
                statement = statement.where(col(Event.stream_position) > cursor_position)
            return int(db.exec(statement).one())

    def event_type_counts_after(self, *, project_id: int, event_cursor: str | None) -> dict[str, int]:
        """Count events after a cursor without materializing their payloads."""
        with open_session(self.engine) as db:
            statement = select(Event.type, func.count()).where(
                Event.project_id == project_id,
                _active_clause(db),
            )
            if event_cursor is not None:
                cursor_position = self._cursor_stream_position(
                    db,
                    project_id=project_id,
                    event_cursor=event_cursor,
                    cursor_name="event_cursor",
                )
                statement = statement.where(col(Event.stream_position) > cursor_position)
            rows = db.exec(statement.group_by(Event.type)).all()
            return {event_type: int(count) for event_type, count in rows}

    def _cursor_stream_position(
        self,
        db: DbSession,
        *,
        project_id: int,
        event_cursor: str,
        cursor_name: str,
    ) -> int:
        row = db.exec(
            select(Event.project_id, Event.stream_position).where(
                Event.id == event_cursor,
                _active_clause(db),
            )
        ).first()
        if row is None:
            raise UserInputError(f"{cursor_name} {event_cursor} does not exist")
        cursor_project_id, stream_position = row
        if cursor_project_id != project_id:
            raise UserInputError(f"{cursor_name} {event_cursor} does not belong to project")
        if stream_position is None:
            raise UserInputError(f"{cursor_name} {event_cursor} has no stream_position")
        return stream_position

    def get_event(self, event_id: str) -> EventRead | None:
        with open_session(self.engine) as db:
            event = _event_row_by_id(db, event_id)
            if event is None or (_status_column_available(db) and event.status != "active"):
                return None
            return event_to_read(event)

    def get_events(
        self,
        *,
        project_path: str | Path | None,
        event_ids: list[str],
        _session: DbSession | None = None,
    ) -> list[EventRead]:
        """Return existing events by ID in caller-supplied order, project-scoped.

        Missing IDs are silently skipped; order always matches *event_ids*.
        """
        project = self.projects.get_project_by_path(project_path, _session=_session)
        if project is None or not event_ids:
            return []
        with read_session(self.engine, _session) as db:
            rows = db.exec(
                select(Event).where(
                    Event.project_id == project.id,
                    _active_clause(db),
                    col(Event.id).in_(event_ids),
                )
            ).all()
        by_id = {row.id: row for row in rows}
        return [event_to_read(by_id[event_id]) for event_id in event_ids if event_id in by_id]

    def list_events_by_agents(
        self, *, project_path: str | Path | None, limit: int = 5000
    ) -> dict[str, list[EventRead]]:
        events = self.list_events(project_path=project_path, limit=limit)
        grouped: dict[str, list[EventRead]] = {}
        for event in events:
            grouped.setdefault(event.agent_id or "unknown", []).append(event)
        return grouped

    def session_event_counts(self, session_ids: list[int]) -> dict[int, int]:
        """Return event counts per session, omitting empty sessions.

        Batched replacement for per-session ``list_session_events`` loops so
        report building stays O(sessions) instead of O(sessions * events).
        """
        if not session_ids:
            return {}
        with open_session(self.engine) as db:
            rows = db.exec(
                select(Event.session_id, func.count())
                .where(col(Event.session_id).in_(session_ids), _active_clause(db))
                .group_by(col(Event.session_id))
            ).all()
            return {int(session_id): int(count) for session_id, count in rows}

    def latest_session_summaries(
        self, session_ids: list[int], *, promoted_ids: set[str] | None = None
    ) -> dict[int, EventRead]:
        """Return the most recent visible SESSION_SUMMARY per session; quarantined ones need promotion first."""
        if not session_ids:
            return {}
        with open_session(self.engine) as db:
            statement = (
                select(Event)
                .where(
                    col(Event.session_id).in_(session_ids),
                    _active_clause(db),
                    Event.type == EventType.SESSION_SUMMARY.value,
                )
                .order_by(col(Event.stream_position).desc(), col(Event.id).desc())
            )
            latest: dict[int, EventRead] = {}
            for event in db.exec(statement).all():
                session_id = event.session_id or 0
                if session_id not in latest:
                    read = event_to_read(event)
                    if not is_effectively_quarantined(read, promoted_ids):
                        latest[session_id] = read
            return latest

    def _integrity_rows(self, project_id: int | None, page_size: int = 500) -> Iterator[Mapping[str, Any]]:
        """Yield what the integrity check needs of every event, oldest first, one page in memory at a time."""
        names = (*ROW_DIGEST_COLUMNS, "payload_json", "stream_position")
        columns = [
            # Read the time as stored: a damaged one must be reported, not stop the query.
            type_coerce(Event.created_at, String).label(name) if name == "created_at" else getattr(Event, name)
            for name in names
        ]
        after: tuple[Any, Any] | None = None
        with open_session(self.engine) as db:
            while True:
                statement = select(*columns).where(Event.project_id == project_id)
                if after is not None:
                    position, event_id = after
                    statement = statement.where(
                        or_(
                            Event.stream_position > position,
                            and_(Event.stream_position == position, Event.id > event_id),
                        )
                    )
                page = db.exec(statement.order_by(col(Event.stream_position), col(Event.id)).limit(page_size)).all()
                if not page:
                    return
                yield from (row._mapping for row in page)
                after = (page[-1].stream_position or 0, page[-1].id)

    def verify_integrity(self, project_path: str | Path | None) -> dict[str, Any]:
        """Verify the hash chain and stable row digests in bounded pages."""
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return {
                "ok": True,
                "total_events": 0,
                "mismatches": [],
                "row_mismatches": [],
                "unhashed_events": 0,
                "unsealed_events": 0,
            }
        total_events = unhashed_events = unsealed_events = 0
        mismatches: list[int] = []
        row_mismatches: list[int] = []
        prev_hash = GENESIS
        for row in self._integrity_rows(project.id):
            position = int(row["stream_position"] or 0)
            total_events += 1
            try:
                payload = _loads_json(row["payload_json"])
            except Exception:
                payload = None
            stored = extract_integrity_hash(payload) if isinstance(payload, dict) else None
            row_digest = extract_row_digest(payload)
            unhashed_events += stored is None
            unsealed_events += row_digest is None
            if not isinstance(payload, dict) or (
                stored is not None and stored != compute_integrity_hash(prev_hash, payload)
            ):
                mismatches.append(position)
            if row_digest is not None and not _row_matches_digest(row, row_digest):
                row_mismatches.append(position)
            prev_hash = stored or GENESIS

        return {
            "ok": not mismatches and not row_mismatches,
            "total_events": total_events,
            "mismatches": mismatches,
            "row_mismatches": row_mismatches,
            "unhashed_events": unhashed_events,
            "unsealed_events": unsealed_events,
        }
