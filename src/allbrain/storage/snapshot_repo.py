from __future__ import annotations

import json
from typing import Any

from sqlalchemy import delete
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DbSession
from sqlmodel import col, func, select
from uuid6 import uuid7

from allbrain.events import EventType
from allbrain.models.entities import Event, Session, SnapshotRecord, utc_now
from allbrain.snapshot.engine import Snapshot
from allbrain.storage.database import open_session, open_write_session


class SnapshotRepo:
    def __init__(self, engine: Engine):
        self.engine = engine

    def save(
        self,
        *,
        project_id: int,
        event_cursor: str | None,
        state: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        replace_existing: bool = False,
    ) -> Snapshot:
        state_json = json.dumps(state, ensure_ascii=True, sort_keys=True)
        metadata_json = json.dumps(metadata or {}, ensure_ascii=True, sort_keys=True)
        record = SnapshotRecord(
            id=str(uuid7()),
            project_id=project_id,
            event_cursor=event_cursor,
            state_json=state_json,
            metadata_json=metadata_json,
            created_at=utc_now(),
        )
        with open_write_session(self.engine) as db:
            if replace_existing:
                existing = self._get_by_cursor(db, project_id, event_cursor)
                if existing is not None:
                    self._replace_record(db, existing, state_json=state_json, metadata_json=metadata_json)
                    return record_to_snapshot(existing)
            db.add(record)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                existing = self._get_by_cursor(db, project_id, event_cursor)
                if existing is None:
                    raise
                if replace_existing:
                    self._replace_record(db, existing, state_json=state_json, metadata_json=metadata_json)
                return record_to_snapshot(existing)
            db.refresh(record)
            return record_to_snapshot(record)

    @staticmethod
    def _get_by_cursor(db: DbSession, project_id: int, event_cursor: str | None) -> SnapshotRecord | None:
        return db.exec(
            select(SnapshotRecord)
            .where(
                SnapshotRecord.project_id == project_id,
                SnapshotRecord.event_cursor == event_cursor,
            )
            .order_by(col(SnapshotRecord.created_at).desc(), col(SnapshotRecord.id).desc())
            .limit(1)
        ).first()

    @staticmethod
    def _replace_record(
        db: DbSession,
        record: SnapshotRecord,
        *,
        state_json: str,
        metadata_json: str,
    ) -> None:
        record.state_json = state_json
        record.metadata_json = metadata_json
        record.created_at = utc_now()
        db.add(record)
        # The rebuilt snapshot keeps its id. One made later, or with the clock ahead, would still count as the latest.
        db.execute(
            delete(SnapshotRecord).where(
                SnapshotRecord.project_id == record.project_id,
                SnapshotRecord.id != record.id,
                col(SnapshotRecord.created_at) >= record.created_at,
            )
        )
        db.commit()
        db.refresh(record)

    def get_latest(self, project_id: int, _session: DbSession | None = None) -> Snapshot | None:
        if _session is not None:
            return self._get_latest_in_session(project_id, _session)
        with open_session(self.engine) as db:
            return self._get_latest_in_session(project_id, db)

    @staticmethod
    def _get_latest_in_session(project_id: int, db: DbSession) -> Snapshot | None:
        record = db.exec(
            select(SnapshotRecord)
            .where(SnapshotRecord.project_id == project_id)
            .order_by(col(SnapshotRecord.created_at).desc(), col(SnapshotRecord.id).desc())
            .limit(1)
        ).first()
        return record_to_snapshot(record) if record is not None else None

    def session_ids(self, project_id: int) -> set[int | None]:
        with open_session(self.engine) as db:
            return set(db.exec(select(Session.id).where(Session.project_id == project_id)).all())

    def aborted_ids_through_cursor(self, *, project_id: int, event_cursor: str | None) -> set[str]:
        if event_cursor is None:
            return set()
        with open_session(self.engine) as db:
            row = db.exec(select(Event.project_id, Event.stream_position).where(Event.id == event_cursor)).first()
            if row is None or row[0] != project_id:
                return set()
            return set(
                db.exec(
                    select(Event.id).where(
                        Event.project_id == project_id,
                        Event.status == "aborted",
                        col(Event.stream_position) <= row[1],
                    )
                ).all()
            )

    def delete_for_project(self, project_id: int) -> int:
        """Delete all snapshot rows for a project. Returns deleted row count."""
        with open_write_session(self.engine) as db:
            result = db.execute(delete(SnapshotRecord).where(SnapshotRecord.project_id == project_id))
            db.commit()
            return result.rowcount or 0


def record_to_snapshot(record: SnapshotRecord) -> Snapshot:
    return Snapshot(
        id=record.id,
        project_id=record.project_id,
        created_at=record.created_at,
        event_cursor=record.event_cursor,
        state=json.loads(record.state_json),
        metadata=json.loads(record.metadata_json),
    )


def snapshot_is_stale(
    snapshot: Snapshot | None,
    *,
    engine: Engine | None = None,
    _session: DbSession | None = None,
) -> bool:
    """Return whether a snapshot's versions or event history no longer match."""
    if snapshot is None:
        return False

    from allbrain.snapshot.versions import is_compatible

    if not is_compatible(snapshot.metadata):
        return True

    if _session is not None:
        return _snapshot_is_stale_in_session(snapshot, _session)
    if engine is None:
        raise ValueError("engine or _session is required")
    with open_session(engine) as db:
        return _snapshot_is_stale_in_session(snapshot, db)


def _snapshot_is_stale_in_session(snapshot: Snapshot, db: DbSession) -> bool:
    if snapshot.event_cursor is None:
        cursor_position = 0
    else:
        cursor = db.exec(
            select(Event.project_id, Event.stream_position, Event.status).where(Event.id == snapshot.event_cursor)
        ).first()
        if cursor is None or cursor[0] != snapshot.project_id or cursor[2] != "active":
            return True
        cursor_position = cursor[1]

    aborted_count = 0
    any_aborted = db.exec(select(Event.id).where(Event.status == "aborted").limit(1)).first()
    if any_aborted is not None:
        aborted_count = int(
            db.exec(
                select(func.count(col(Event.id))).where(
                    Event.project_id == snapshot.project_id,
                    Event.status == "aborted",
                    col(Event.stream_position) <= cursor_position,
                )
            ).one()
        )
    if snapshot.metadata.get("aborted_count_through_cursor") != aborted_count:
        return True

    lifted = db.exec(
        select(Event.id)
        .where(
            Event.project_id == snapshot.project_id,
            Event.status == "active",
            func.lower(col(Event.type)) == EventType.QUARANTINE_LIFTED.value,
            col(Event.stream_position) > cursor_position,
        )
        .limit(1)
    ).first()
    return lifted is not None
