from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session as DbSession
from sqlmodel import col, select

from allbrain.events import EventType
from allbrain.models.entities import CLAUDE_HOOK_CLIENT_NAME, Event, Session, utc_now
from allbrain.models.schemas import EventRead, UserInputError
from allbrain.storage.database import open_light_write_session, open_session, open_write_session
from allbrain.storage.event_read import event_to_read
from allbrain.storage.project_repository import ProjectRepository

logger = logging.getLogger(__name__)


def _with_active_events(db: DbSession, statement: Any) -> Any:
    from allbrain.storage.event_repository import _status_column_available

    return statement.where(Event.status == "active") if _status_column_available(db) else statement


def _has_active_events(db: DbSession, session_id: int) -> bool:
    statement = _with_active_events(db, select(Event.id).where(Event.session_id == session_id))
    return db.exec(statement.limit(1)).first() is not None


def _active_session_events(db: DbSession, session_id: int) -> list[EventRead]:
    statement = _with_active_events(db, select(Event).where(Event.session_id == session_id))
    statement = statement.order_by(col(Event.stream_position), col(Event.id))
    return [event_to_read(event) for event in db.exec(statement).all()]


def _session_expired(
    session: Session,
    *,
    stale_before: datetime,
    hook_stale_before: datetime | None,
) -> bool:
    cutoff = stale_before
    if hook_stale_before is not None and session.client_name == CLAUDE_HOOK_CLIENT_NAME:
        cutoff = hook_stale_before
    comparable_cutoff = cutoff if cutoff.tzinfo is not None else cutoff.replace(tzinfo=UTC)
    heartbeat = session.last_heartbeat_at or session.started_at
    comparable_heartbeat = heartbeat if heartbeat.tzinfo is not None else heartbeat.replace(tzinfo=UTC)
    return comparable_heartbeat < comparable_cutoff


class SessionRepository:
    """Session-scoped storage: create/touch/close sessions and session queries."""

    def __init__(
        self,
        engine: Engine,
        *,
        owns_engine: bool = False,
        projects: ProjectRepository,
    ):
        self.engine = engine
        self.owns_engine = owns_engine
        self.projects = projects

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def create_session(
        self,
        project_path: str | Path | None,
        agent_name: str,
        *,
        server_instance_id: str | None = None,
        client_name: str | None = None,
        client_version: str | None = None,
    ) -> Session:
        """Create new active session for an agent.

        Sessions track agent activity within a project and are used
        for event attribution and session-scoped queries.
        """
        with open_write_session(self.engine) as db:
            project = self.projects.get_or_create_project(db, project_path)
            session = Session(
                project_id=project.id or 0,
                agent_name=agent_name,
                server_instance_id=server_instance_id,
                client_name=client_name,
                client_version=client_version,
                last_heartbeat_at=utc_now(),
            )
            db.add(session)
            db.commit()
            db.refresh(session)
            return session

    def get_session(self, db: DbSession, session_id: int) -> Session | None:
        return db.get(Session, session_id)

    def touch_session(self, session_id: int, *, at: datetime | None = None) -> Session | None:
        # Heartbeats are low-contention single-row UPDATEs, so they keep the
        # DEFERRED light-write transaction and do not pre-acquire SQLite's
        # writer lock the way bulk event appends do.  The conditional UPDATE
        # must nevertheless be the *first* statement: a DEFERRED transaction
        # that reads the row and then mutates it has to upgrade its read
        # snapshot to a write lock, and SQLite refuses that upgrade with an
        # immediate "database is locked" instead of invoking busy_timeout.
        # Mutating first lets the busy handler wait for a concurrent writer.
        stamp = at or utc_now()
        with open_light_write_session(self.engine) as db:
            db.execute(
                update(Session)
                .where(col(Session.id) == session_id, col(Session.status) == "active")
                .values(last_heartbeat_at=stamp)
                .execution_options(synchronize_session=False)
            )
            session = db.get(Session, session_id)
            if session is None:
                return None
            if session.status != "active":
                # Terminal sessions (closed/stale/empty) were skipped by the
                # UPDATE predicate, so this returns their stored row unchanged
                # instead of resurrecting it: a hung/zombie process that wakes
                # up after another instance reconciled its session must not push
                # last_heartbeat_at past ended_at. These rows stay exactly as
                # stored (naive timestamps included) because callers compare
                # them against the equally naive ended_at; only the active row
                # below is normalized. Row state, not the UPDATE's rowcount, is
                # authoritative because DBAPIs disagree on matched-versus-
                # changed counts.
                return session
            if session.last_heartbeat_at is not None and session.last_heartbeat_at.tzinfo is None:
                # Persisted datetimes are naive; normalize the refreshed value so
                # callers keep the timezone-aware contract they had before the
                # conditional-UPDATE rewrite. set_committed_value avoids marking
                # the instance dirty, which would flush a redundant UPDATE when
                # the context manager commits.
                set_committed_value(
                    session,
                    "last_heartbeat_at",
                    session.last_heartbeat_at.replace(tzinfo=UTC),
                )
            return session

    def close_session(
        self,
        session_id: int,
        *,
        status: str = "closed",
        reason: str | None = None,
        ended_at: datetime | None = None,
    ) -> Session | None:
        if status not in {"closed", "failed", "stale", "empty"}:
            raise UserInputError("invalid terminal session status")
        with open_write_session(self.engine) as db:
            session = db.get(Session, session_id)
            if session is None:
                return None
            if session.status != "active":
                return session
            session.status = status
            session.ended_at = ended_at or utc_now()
            session.last_heartbeat_at = session.ended_at
            session.close_reason = reason
            db.add(session)
            db.commit()
            db.refresh(session)
            return session

    def _reconcile_status_and_summary(
        self,
        db: DbSession,
        session: Session,
        *,
        status: str,
        session_id: int,
        reason: str | None,
        ended_at: datetime | None,
        summary: dict[str, Any] | None,
        project_path: str | Path | None,
    ) -> tuple[str, dict[str, Any] | None]:
        if status not in {"stale", "empty"}:
            return status, summary
        if not _has_active_events(db, session_id):
            return "empty", None
        if summary is None:
            summary = self._build_reconcile_summary(
                db,
                session,
                session_id=session_id,
                reason=reason or "heartbeat_expired",
                ended_at=ended_at,
                project_path=project_path,
            )
        return "stale", summary

    def _build_reconcile_summary(
        self,
        db: DbSession,
        session: Session,
        *,
        session_id: int,
        reason: str,
        ended_at: datetime | None,
        project_path: str | Path | None,
    ) -> dict[str, Any] | None:
        from allbrain.models.session_summary import build_session_summary
        from allbrain.storage.event_repository import EventRepository

        try:
            events = _active_session_events(db, session_id)
            event_repository = EventRepository(self.engine, owns_engine=False, projects=self.projects, sessions=self)
            promoted_ids = event_repository.get_promoted_event_ids(project_path=project_path, _session=db)
            return build_session_summary(
                session,
                events,
                status="stale",
                reason=reason,
                git={},
                ended_at=ended_at,
                promoted_ids=promoted_ids,
            )
        except Exception:
            logger.exception("Session summary could not be built for session %s", session_id)
            return None

    def close_session_with_summary(
        self,
        session_id: int,
        *,
        status: str = "closed",
        reason: str | None = None,
        ended_at: datetime | None = None,
        summary: dict[str, Any] | None = None,
        summary_project_path: str | Path | None = None,
        summary_agent: str | None = None,
        summary_branch: str | None = None,
        summary_source: str = "allbrain",
        stale_before: datetime | None = None,
        hook_stale_before: datetime | None = None,
    ) -> tuple[Session | None, bool, bool]:
        """Close an active session and write its missing summary in one transaction.

        Returns ``(session, summary_created, changed)``. A session that is gone
        returns ``(None, False, False)``; one that is no longer active (or, for
        a reconciliation call, no longer stale) is returned unchanged without
        writing a summary. Slow work (git, promotions, building the summary)
        belongs to the caller and runs before this transaction.
        """
        if status not in {"closed", "failed", "stale", "empty"}:
            raise UserInputError("invalid terminal session status")
        with open_write_session(self.engine) as db:
            session = db.get(Session, session_id)
            if session is None:
                return None, False, False
            if session.status != "active":
                return session, False, False
            if stale_before is not None and not _session_expired(
                session,
                stale_before=stale_before,
                hook_stale_before=hook_stale_before,
            ):
                return session, False, False
            status, summary = self._reconcile_status_and_summary(
                db,
                session,
                status=status,
                session_id=session_id,
                reason=reason,
                ended_at=ended_at,
                summary=summary,
                project_path=summary_project_path,
            )
            summary_created = False
            if summary is not None:
                from allbrain.storage.event_repository import EventRepository, _status_column_available

                summary_query = select(Event.id).where(
                    Event.session_id == session_id,
                    Event.type == EventType.SESSION_SUMMARY.value,
                )
                if _status_column_available(db):
                    summary_query = summary_query.where(Event.status == "active")
                if db.exec(summary_query.limit(1)).first() is None:
                    event_repository = EventRepository(
                        self.engine,
                        owns_engine=False,
                        projects=self.projects,
                        sessions=self,
                    )
                    event_repository.append_event(
                        project_path=summary_project_path,
                        session_id=session_id,
                        type=EventType.SESSION_SUMMARY.value,
                        source=summary_source,
                        payload=summary,
                        agent_id=summary_agent or session.agent_name,
                        branch=summary_branch,
                        importance=3,
                        _session=db,
                    )
                    summary_created = True
            ended = ended_at or utc_now()
            session.status = status
            session.ended_at = ended
            session.last_heartbeat_at = ended
            session.close_reason = reason
            db.add(session)
            db.commit()
            db.refresh(session)
            return session, summary_created, True

    def list_sessions(
        self,
        *,
        project_path: str | Path | None,
        limit: int = 150,
        status: str | None = None,
    ) -> list[Session]:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        with open_session(self.engine) as db:
            statement = select(Session).where(Session.project_id == project.id)
            if status is not None:
                statement = statement.where(Session.status == status)
            statement = statement.order_by(col(Session.started_at).desc(), col(Session.id).desc()).limit(limit)
            return list(db.exec(statement).all())

    def list_session_events(self, session_id: int) -> list[EventRead]:
        with open_session(self.engine) as db:
            statement = (
                select(Event)
                .where(Event.session_id == session_id, Event.status == "active")
                .order_by(col(Event.stream_position), col(Event.id))
            )
            return [event_to_read(event) for event in db.exec(statement).all()]

    def list_expired_active_sessions(
        self,
        *,
        project_path: str | Path | None,
        stale_before: datetime,
        hook_stale_before: datetime | None = None,
    ) -> list[Session]:
        """Return active heartbeat-expired sessions of one project without writing."""
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        with open_session(self.engine) as db:
            sessions = db.exec(
                select(Session).where(Session.project_id == project.id, Session.status == "active")
            ).all()
        return [
            session
            for session in sessions
            if _session_expired(session, stale_before=stale_before, hook_stale_before=hook_stale_before)
        ]

    def reconcile_stale_sessions(
        self,
        *,
        project_path: str | Path | None,
        stale_before: datetime,
        hook_stale_before: datetime | None = None,
    ) -> list[Session]:
        """Close heartbeat-expired sessions without deleting historical rows.

        ``hook_stale_before`` (optional) is a separate, usually older, cutoff for
        Claude hook rows; when omitted every row uses ``stale_before``.
        """
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        reconciled: list[Session] = []
        with open_write_session(self.engine) as db:
            # Heartbeats do not take the writer lock: on PostgreSQL, FOR UPDATE waits for a running
            # one and reads the row it committed. SQLite has one writer and ignores the clause.
            sessions = db.exec(
                select(Session).where(Session.project_id == project.id, Session.status == "active").with_for_update()
            ).all()
            expired: list[Session] = [
                session
                for session in sessions
                if _session_expired(session, stale_before=stale_before, hook_stale_before=hook_stale_before)
            ]
            last_event_at: dict[int, datetime] = {}
            if expired:
                session_ids = [session.id for session in expired if session.id is not None]
                if session_ids:
                    rows = db.exec(
                        select(Event.session_id, func.max(Event.created_at))
                        .where(col(Event.session_id).in_(session_ids))
                        .group_by(col(Event.session_id))
                    ).all()
                    last_event_at = {int(sid): ts for sid, ts in rows if sid is not None}
            for session in expired:
                latest = last_event_at.get(session.id or -1)
                session.status = "stale" if latest is not None else "empty"
                session.ended_at = latest if latest is not None else session.started_at
                session.last_heartbeat_at = session.ended_at
                session.close_reason = "heartbeat_expired"
                db.add(session)
                reconciled.append(session)
            db.commit()
            for session in reconciled:
                db.refresh(session)
        return reconciled

    def cleanup_empty_sessions(
        self,
        *,
        project_path: str | Path | None,
        before: datetime,
    ) -> int:
        """Physically delete empty sessions older than *before*.

        Returns the number of deleted sessions.  Runs inside a single
        transaction to avoid race conditions with concurrent inserts.
        """
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_write_session(self.engine) as db:
            empty_sessions = db.exec(
                select(Session).where(
                    Session.project_id == project.id,
                    Session.status == "empty",
                )
            ).all()
            deleted = 0
            for session in empty_sessions:
                started = session.started_at
                comparable_started = started if started.tzinfo is not None else started.replace(tzinfo=UTC)
                comparable_before = before if before.tzinfo is not None else before.replace(tzinfo=UTC)
                if comparable_started >= comparable_before:
                    continue
                if db.exec(select(Event.id).where(Event.session_id == session.id).limit(1)).first() is not None:
                    continue  # it received an event after it was marked empty
                db.delete(session)
                deleted += 1
            db.commit()
        return deleted

    def count_sessions(
        self,
        *,
        project_path: str | Path | None,
        status: str | None = None,
    ) -> int:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_session(self.engine) as db:
            statement = select(func.count()).select_from(Session).where(Session.project_id == project.id)
            if status is not None:
                statement = statement.where(Session.status == status)
            return int(db.exec(statement).one())
