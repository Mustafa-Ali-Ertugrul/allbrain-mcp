from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session as DbSession
from sqlmodel import col, select

from allbrain.config import PathTraversalError
from allbrain.events import EventType
from allbrain.events.integrity import (
    attach_integrity_hash,
    attach_row_digest,
    compute_integrity_hash,
    compute_row_digest,
    extract_integrity_hash,
    extract_row_digest,
)
from allbrain.models.entities import Event, MemoryRecord, Project, Session, utc_now
from allbrain.models.schemas import UserInputError
from allbrain.models.session_summary import build_session_summary
from allbrain.security.quarantine import (
    classify_memory_payload,
    is_quarantined,
    mark_quarantined,
    scan_prompt_injection,
)
from allbrain.security.redaction import sanitize_payload, sanitize_text
from allbrain.snapshot import SnapshotBuilder, SnapshotEngine
from allbrain.storage._json import dumps as _dumps_json
from allbrain.storage.database import open_session, open_write_session
from allbrain.storage.jsonl_controls import load_validated_jsonl_records
from allbrain.storage.memory_repository import _parse_json_list, upsert_memory_fts
from allbrain.storage.project_repository import (
    ProjectRepository,
    _compute_project_key,
    resolve_project_by_key,
)
from allbrain.storage.repository import BrainRepository
from allbrain.storage.snapshot_repo import SnapshotRepo

logger = logging.getLogger(__name__)


class _HashChain:
    """Continues a project's hash chain over events copied from another database."""

    def __init__(self, last_hash: str | None) -> None:
        self._last = last_hash

    def link(self, event: Event) -> Event:
        """Make *event* follow the previous one, rewriting its hash only when it does not fit.

        A replaced hash stays in ``_meta.source_integrity_hash``, so the event can
        still be checked against the database it came from.
        """
        try:
            payload = json.loads(event.payload_json)
        except (TypeError, ValueError):
            payload = None
        stored = extract_integrity_hash(payload)
        if stored is None:  # Legacy or unreadable: the chain starts over after it.
            event.integrity_hash = None
            self._last = None
            return event
        if stored != compute_integrity_hash(self._last, payload):
            meta = payload.get("_meta")
            payload["_meta"] = {"source_integrity_hash": stored, **(meta if isinstance(meta, dict) else {})}
            payload = attach_integrity_hash(payload, self._last)
            stored = payload["_meta"]["integrity_hash"]
            event.payload_json = json.dumps(payload, ensure_ascii=True, sort_keys=True)
            event.meta_json = json.dumps(payload["_meta"], ensure_ascii=True, sort_keys=True)
        event.integrity_hash = stored
        self._last = stored
        return event


class HistoryRepairer:
    def __init__(self, engine: Engine, *, project_path: str, target_path: Path):
        self.engine = engine
        self.repository = BrainRepository(engine, owns_engine=False)
        self.project_path = project_path
        self.target_path = target_path

    def inspect(self, sources: list[Path]) -> dict[str, Any]:
        with open_session(self.engine) as db:
            sessions = db.exec(select(Session)).all()
            events = db.exec(select(Event)).all()
        active = [session for session in sessions if session.status == "active"]
        event_session_ids = {event.session_id for event in events}
        source_counts = []
        for source in sources:
            if not source.exists() or source.resolve() == self.target_path.resolve():
                continue
            with sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True) as connection:
                source_counts.append(
                    {
                        "path": str(source),
                        "sessions": connection.execute("SELECT COUNT(*) FROM session").fetchone()[0],
                        "events": connection.execute("SELECT COUNT(*) FROM event").fetchone()[0],
                    }
                )
        return {
            "target": str(self.target_path),
            "sessions": len(sessions),
            "events": len(events),
            "active_sessions": len(active),
            "active_empty_sessions": sum((session.id or 0) not in event_session_ids for session in active),
            "active_eventful_sessions": sum((session.id or 0) in event_session_ids for session in active),
            "sources": source_counts,
        }

    def apply(self, sources: list[Path]) -> dict[str, Any]:
        merged = self._merge_sources(sources)
        repaired = self._repair_sessions()
        snapshot_created = self._ensure_baseline_snapshot()
        return {"merged": merged, "repaired": repaired, "baseline_snapshot_created": snapshot_created}

    def _merge_sources(self, sources: list[Path]) -> dict[str, int]:
        imported_sessions = 0
        imported_events = 0
        position_counters: dict[int, int] = {}
        chains: dict[int, _HashChain] = {}
        with open_session(self.engine) as target:
            known_event_ids = {
                str(value[0] if isinstance(value, tuple) else value) for value in target.exec(select(Event.id)).all()
            }

            def _claim_stream_position(project_id: int) -> int:
                if project_id not in position_counters:
                    project = target.get(Project, project_id)
                    position_counters[project_id] = project.next_event_position if project is not None else 1
                position = position_counters[project_id]
                position_counters[project_id] = position + 1
                return position

            def _chain(project_id: int) -> _HashChain:
                if project_id not in chains:
                    last = self.repository.events._latest_integrity_hash(target, project_id=project_id)
                    chains[project_id] = _HashChain(last)
                return chains[project_id]

            for source_path in sources:
                if not source_path.exists() or source_path.resolve() == self.target_path.resolve():
                    continue
                source = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
                source.row_factory = sqlite3.Row
                try:
                    project_map: dict[int, int] = {}
                    for row in source.execute("SELECT * FROM project WHERE canonical_project_path <> ''"):
                        source_path = row["canonical_project_path"]
                        existing = resolve_project_by_key(target, source_path)
                        if existing is None:
                            existing = Project(
                                canonical_project_path=source_path,
                                key=_compute_project_key(source_path),
                                name=row["name"],
                                created_at=_datetime(row["created_at"]),
                                updated_at=_datetime(row["updated_at"]),
                            )
                            target.add(existing)
                            target.flush()
                        project_map[int(row["id"])] = existing.id or 0
                    session_map: dict[int, int] = {}
                    source_columns = {row[1] for row in source.execute("PRAGMA table_info(session)")}
                    for row in source.execute("SELECT * FROM session"):
                        project_id = project_map[int(row["project_id"])]
                        existing = target.exec(
                            select(Session).where(
                                Session.project_id == project_id,
                                Session.agent_name == row["agent_name"],
                                Session.started_at == row["started_at"],
                            )
                        ).first()
                        if existing is None:
                            existing = Session(
                                project_id=project_id,
                                agent_name=row["agent_name"],
                                server_instance_id=(
                                    row["server_instance_id"] if "server_instance_id" in source_columns else None
                                ),
                                client_name=row["client_name"] if "client_name" in source_columns else None,
                                client_version=row["client_version"] if "client_version" in source_columns else None,
                                started_at=_datetime(row["started_at"]),
                                last_heartbeat_at=(
                                    _datetime(row["last_heartbeat_at"])
                                    if "last_heartbeat_at" in source_columns and row["last_heartbeat_at"]
                                    else _datetime(row["started_at"])
                                ),
                                ended_at=_datetime(row["ended_at"]) if row["ended_at"] else None,
                                status=row["status"],
                                close_reason=row["close_reason"] if "close_reason" in source_columns else None,
                            )
                            target.add(existing)
                            target.flush()
                            imported_sessions += 1
                        session_map[int(row["id"])] = existing.id or 0
                    event_columns = {row[1] for row in source.execute("PRAGMA table_info(event)")}
                    order = "stream_position, id" if "stream_position" in event_columns else "id"
                    for row in _readable_events(source.execute(f"SELECT * FROM event ORDER BY {order}")):  # nosec B608
                        if row["id"] in known_event_ids:
                            continue
                        _screen_event_row(row)
                        payload = _remap_payload_session_id(
                            row["payload_json"],
                            source_session_id=int(row["session_id"]),
                            target_session_id=session_map[int(row["session_id"])],
                        )
                        project_id = project_map[int(row["project_id"])]
                        chain = _chain(project_id)
                        merged = _build_merged_event(
                            row,
                            event_columns=event_columns,
                            project_id=project_id,
                            session_id=session_map[int(row["session_id"])],
                            payload_json=payload,
                            stream_position=_claim_stream_position(project_id),
                        )
                        target.add(chain.link(merged))
                        known_event_ids.add(row["id"])
                        imported_events += 1
                finally:
                    source.close()
            for project_id, next_position in position_counters.items():
                project = target.get(Project, project_id)
                if project is not None:
                    project.next_event_position = next_position
                    target.add(project)
            target.commit()
        return {"sessions": imported_sessions, "events": imported_events}

    def _repair_sessions(self) -> dict[str, int]:
        counts = {
            "empty": 0,
            "stale": 0,
            "summaries": 0,
            "fresh_active_skipped": 0,
            "skipped_outside_allowed_roots": 0,
        }
        cutoff = utc_now() - timedelta(seconds=120)
        with open_session(self.engine) as db:
            active = db.exec(select(Session).where(Session.status == "active")).all()
        for session in active:
            heartbeat = session.last_heartbeat_at
            comparable = (
                heartbeat.replace(tzinfo=UTC) if heartbeat is not None and heartbeat.tzinfo is None else heartbeat
            )
            if comparable is not None and comparable >= cutoff:
                counts["fresh_active_skipped"] += 1
                continue
            events = self.repository.list_session_events(session.id or 0)
            if not events:
                self.repository.close_session(
                    session.id or 0,
                    status="empty",
                    reason="legacy_repair",
                    ended_at=session.started_at,
                )
                counts["empty"] += 1
                continue
            if not any(event.type == EventType.SESSION_SUMMARY.value for event in events):
                payload = build_session_summary(
                    session,
                    events,
                    status="stale",
                    reason="legacy_repair",
                    git={},
                    ended_at=max(event.created_at for event in events),
                    promoted_ids=self.repository.get_promoted_event_ids(
                        project_path=self._project_path_for_id(session.project_id)
                    ),
                )
                project = self._project_path_for_id(session.project_id)
                try:
                    self.repository.append_event(
                        project_path=project,
                        session_id=session.id or 0,
                        type=EventType.SESSION_SUMMARY.value,
                        source="history_repair",
                        payload=payload,
                        agent_id=session.agent_name,
                        branch=session.agent_name,
                        importance=3,
                    )
                except PathTraversalError:  # Another project's folder; do not stop this repair halfway.
                    counts["skipped_outside_allowed_roots"] += 1
                    continue
                counts["summaries"] += 1
            ended_at = max(event.created_at for event in events)
            self.repository.close_session(
                session.id or 0,
                status="stale",
                reason="legacy_repair",
                ended_at=ended_at,
            )
            counts["stale"] += 1
        return counts

    def _ensure_baseline_snapshot(self) -> bool:
        project = self.repository.get_project_by_path(self.project_path)
        if project is None or project.id is None:
            return False
        snapshot_repo = SnapshotRepo(self.engine)
        if snapshot_repo.get_latest(project.id) is not None:
            return False
        events = self.repository.list_events(project_path=self.project_path, limit=50000)
        semantic = [
            event
            for event in events
            if event.type
            not in {
                EventType.TOOL_CALL.value,
                EventType.TOOL_CALL_OUTCOME.value,
                EventType.SESSION_STARTED.value,
            }
        ]
        if not semantic:
            return False
        SnapshotEngine(SnapshotBuilder(include_derived=False), snapshot_repo).build_snapshot(
            project_id=project.id,
            events=events,
        )
        return True

    def _project_path_for_id(self, project_id: int) -> str:
        with open_session(self.engine) as db:
            project = db.get(Project, project_id)
            if project is None:
                raise ValueError("project not found")
            return project.canonical_project_path


def _create_hard_link(temp_path: Path, candidate: Path) -> None:
    """Hard-link *temp_path* at *candidate*; fails if *candidate* already exists."""
    os.link(temp_path, candidate)


def _remove_backup_artifacts(temp_path: Path) -> None:
    """Remove a leftover temporary backup file and its WAL/SHM sidecars."""
    for artifact in (temp_path, Path(f"{temp_path}-wal"), Path(f"{temp_path}-shm")):
        with contextlib.suppress(OSError):
            artifact.unlink(missing_ok=True)


def _publish_backup(temp_path: Path, base: Path) -> Path:
    """Publish the finished backup without ever replacing an existing file."""
    for attempt in range(1000):
        candidate = base if attempt == 0 else base.with_name(f"{base.name}-{attempt}")
        try:
            _create_hard_link(temp_path, candidate)
        except FileExistsError:
            continue
        os.unlink(temp_path)
        return candidate
    raise FileExistsError(f"no free backup name for {base}")


def backup_sqlite(path: Path) -> Path:
    """Create a consistent SQLite backup beside *path*.

    Writes through the SQLite online backup API into an exclusive, owner-only
    temporary file in the same directory, then publishes it with a hard link so
    an existing backup is never replaced and readers never observe a partial
    file. Returns the path of the published backup. The POSIX 0o600 mode of the
    temp file restricts access on POSIX filesystems only; it is not an
    access-control mechanism on Windows ACLs.
    """
    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    base = path.with_name(f"{path.name}.bak-{stamp}")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.bak-", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    os.close(fd)
    published: Path | None = None
    try:
        source = sqlite3.connect(str(path))
        target = sqlite3.connect(str(temp_path))
        try:
            source.backup(target)
            # ``source.backup`` copies page 1 verbatim, so a WAL-mode source
            # would stamp the copy with a WAL header. Leave the published copy
            # in rollback-journal mode so it is a self-contained file whose
            # readers never create sidecars.
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()
            source.close()
        published = _publish_backup(temp_path, base)
        return published
    finally:
        if published is None:
            _remove_backup_artifacts(temp_path)


def _datetime(value: str | datetime) -> datetime:
    return value if isinstance(value, datetime) else datetime.fromisoformat(value)


def _remap_payload_session_id(payload_json: str, *, source_session_id: int, target_session_id: int) -> str:
    """Keep imported payload session references aligned with their target row."""
    try:
        payload = json.loads(payload_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return payload_json
    if not isinstance(payload, dict):
        return payload_json
    existing = payload.get("session_id")
    if existing is not None and existing != target_session_id:
        payload["legacy_session_id"] = existing
    elif source_session_id != target_session_id:
        payload["legacy_session_id"] = source_session_id
    if "session_id" in payload:
        payload["session_id"] = target_session_id
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _build_merged_event(
    row: sqlite3.Row,
    *,
    event_columns: set[str],
    project_id: int,
    session_id: int,
    payload_json: str,
    stream_position: int,
) -> Event:
    return Event(
        id=row["id"],
        project_id=project_id,
        session_id=session_id,
        agent_id=row["agent_id"] if "agent_id" in event_columns else None,
        type=row["type"],
        source=row["source"],
        file_path=row["file_path"],
        payload_json=payload_json,
        payload_version=row["payload_version"] if "payload_version" in event_columns else 1,
        task_hint=row["task_hint"],
        importance=row["importance"],
        impact_score=row["impact_score"],
        caused_by=row["caused_by"],
        branch=row["branch"],
        created_at=_datetime(row["created_at"]),
        stream_position=stream_position,
        integrity_hash=row["integrity_hash"] if "integrity_hash" in event_columns else None,
        meta_json=row["meta_json"] if "meta_json" in event_columns else None,
        status=row["status"] if "status" in event_columns else "active",
    )


def _iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC).isoformat()
    return value.astimezone(UTC).isoformat()


def _parse_utc_naive(value: str | datetime) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def _serialize_session_record(session: Session, project_path: str) -> dict[str, Any]:
    return {
        "record_type": "session",
        "source_session_id": session.id,
        "project_path": project_path,
        "agent_name": session.agent_name,
        "server_instance_id": session.server_instance_id,
        "client_name": session.client_name,
        "client_version": session.client_version,
        "started_at": _iso_or_none(session.started_at),
        "last_heartbeat_at": _iso_or_none(session.last_heartbeat_at),
        "ended_at": _iso_or_none(session.ended_at),
        "status": session.status,
        "close_reason": session.close_reason,
    }


def _serialize_event_record(event: Event, project_path: str) -> dict[str, Any]:
    return {
        "record_type": "event",
        "id": event.id,
        "project_path": project_path,
        "session_id": event.session_id,
        "agent_id": event.agent_id,
        "type": event.type,
        "source": event.source,
        "file_path": event.file_path,
        "payload_json": event.payload_json,
        "payload_version": event.payload_version,
        "task_hint": event.task_hint,
        "importance": event.importance,
        "impact_score": event.impact_score,
        "caused_by": event.caused_by,
        "branch": event.branch,
        "created_at": _iso_or_none(event.created_at),
        "stream_position": event.stream_position,
        "integrity_hash": event.integrity_hash,
        "meta_json": event.meta_json,
        "status": event.status,
    }


def _serialize_memory_record(memory: MemoryRecord, project_path: str) -> dict[str, Any]:
    return {
        "record_type": "memory",
        "id": memory.id,
        "project_path": project_path,
        "scope": memory.scope,
        "kind": memory.kind,
        "title": memory.title,
        "content": memory.content,
        "rationale": memory.rationale,
        "files_json": memory.files_json,
        "tags_json": memory.tags_json,
        "importance": memory.importance,
        "pinned": bool(memory.pinned),
        "status": memory.status,
        "superseded_by": memory.superseded_by,
        "source_event_id": memory.source_event_id,
        "agent_id": memory.agent_id,
        "embedding_json": memory.embedding_json,
        "created_at": _iso_or_none(memory.created_at),
        "updated_at": _iso_or_none(memory.updated_at),
        "expires_at": _iso_or_none(memory.expires_at),
    }


def export_project_jsonl(
    engine: Engine,
    project_path: str | Path | None,
    output_path: str | Path,
    *,
    include_memories: bool = True,
) -> dict[str, Any]:
    """Export a project's sessions, events, and optional memories to a JSONL file.

    Raises ``UserInputError`` for a project without history, and replaces an
    existing file only once the new one is complete.
    """
    out = Path(output_path)
    project_repo = ProjectRepository(engine, owns_engine=False)
    project = project_repo.get_project_by_path(project_path)
    if project is None:
        raise UserInputError(f"No history for project {project_repo.resolve_project_path(project_path)}")
    out.parent.mkdir(parents=True, exist_ok=True)

    with open_session(engine) as db:
        sessions = list(
            db.exec(select(Session).where(Session.project_id == project.id).order_by(col(Session.id))).all()
        )
        events = list(
            db.exec(
                select(Event).where(Event.project_id == project.id).order_by(col(Event.stream_position), col(Event.id))
            ).all()
        )
        memories = (
            list(
                db.exec(
                    select(MemoryRecord)
                    .where(MemoryRecord.project_id == project.id)
                    .order_by(col(MemoryRecord.created_at), col(MemoryRecord.id))
                ).all()
            )
            if include_memories
            else []
        )

    canonical = project.canonical_project_path
    temp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    try:
        temp.touch(mode=0o600)  # the history is as private as the database
        with temp.open("w", encoding="utf-8", newline="\n") as handle:
            for session in sessions:
                handle.write(json.dumps(_serialize_session_record(session, canonical), ensure_ascii=False) + "\n")
            for event in events:
                handle.write(json.dumps(_serialize_event_record(event, canonical), ensure_ascii=False) + "\n")
            for memory in memories:
                handle.write(json.dumps(_serialize_memory_record(memory, canonical), ensure_ascii=False) + "\n")
        os.replace(temp, out)
    finally:
        temp.unlink(missing_ok=True)

    return {
        "project_path": canonical,
        "output_path": str(out),
        "exported_sessions": len(sessions),
        "exported_events": len(events),
        "exported_memories": len(memories),
    }


def _import_session_line(
    db: DbSession,
    row: dict[str, Any],
    *,
    project_id: int,
    session_map: dict[int, int],
) -> bool:
    started_at = _parse_utc_naive(row["started_at"])
    agent_name = str(row.get("agent_name") or "jsonl_import")
    existing = db.exec(
        select(Session).where(
            Session.project_id == project_id,
            Session.agent_name == agent_name,
            Session.started_at == started_at,
        )
    ).first()
    created = False
    if existing is None:
        existing = Session(
            project_id=project_id,
            agent_name=agent_name,
            server_instance_id=row.get("server_instance_id"),
            client_name=row.get("client_name"),
            client_version=row.get("client_version"),
            started_at=started_at,
            last_heartbeat_at=(
                _parse_utc_naive(row["last_heartbeat_at"]) if row.get("last_heartbeat_at") else started_at
            ),
            ended_at=_parse_utc_naive(row["ended_at"]) if row.get("ended_at") else None,
            status=str(row.get("status") or "closed"),
            close_reason=row.get("close_reason"),
        )
        db.add(existing)
        db.flush()
        created = True
    source_sid = row.get("source_session_id")
    if isinstance(source_sid, int):
        session_map[source_sid] = existing.id or 0
    return created


def _ensure_fallback_session(db: DbSession, *, project_id: int, fallback_session_id: int | None) -> int:
    if fallback_session_id is not None:
        return fallback_session_id
    fallback = Session(
        project_id=project_id,
        agent_name="jsonl_import",
        status="closed",
        close_reason="jsonl_import",
    )
    db.add(fallback)
    db.flush()
    return fallback.id or 0


def _import_event_line(
    db: DbSession,
    row: dict[str, Any],
    *,
    project_id: int,
    session_map: dict[int, int],
    known_event_ids: set[str],
    project_event_ids: set[str],
    next_position: int,
    fallback_session_id: int | None,
    chain: _HashChain,
) -> tuple[bool, int, int | None]:
    event_id = str(row["id"])
    if event_id in known_event_ids:
        return False, next_position, fallback_session_id

    source_sid = row.get("session_id")
    target_sid = session_map.get(source_sid) if isinstance(source_sid, int) else None
    if target_sid is None:
        fallback_session_id = _ensure_fallback_session(
            db, project_id=project_id, fallback_session_id=fallback_session_id
        )
        target_sid = fallback_session_id

    caused_by = row.get("caused_by")
    if caused_by is not None and str(caused_by) not in project_event_ids:
        caused_by = None

    event = Event(
        id=event_id,
        project_id=project_id,
        session_id=target_sid,
        agent_id=row.get("agent_id"),
        type=str(row["type"]),
        source=str(row.get("source") or "jsonl_import"),
        file_path=row.get("file_path"),
        payload_json=str(row.get("payload_json") or "{}"),
        payload_version=int(row.get("payload_version") or 1),
        task_hint=row.get("task_hint"),
        importance=row.get("importance"),
        impact_score=row.get("impact_score"),
        caused_by=caused_by,
        branch=row.get("branch"),
        created_at=_parse_utc_naive(row["created_at"]) if row.get("created_at") else utc_now(),
        stream_position=next_position,
        integrity_hash=row.get("integrity_hash"),
        meta_json=row.get("meta_json"),
        status=row.get("status") or "active",
    )
    db.add(chain.link(event))
    known_event_ids.add(event_id)
    project_event_ids.add(event_id)
    return True, next_position + 1, fallback_session_id


def _readable_events(rows: Iterable[sqlite3.Row]) -> Iterator[dict[str, Any]]:
    """Yield the events of a merged database, without damaged ones: a single one breaks every later read."""
    for row in map(dict, rows):
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            yield row
        else:
            logger.warning("event %r was not merged: its payload is not a JSON object", row["id"])


def _screen_event_row(row: dict[str, Any]) -> bool:
    """Give an event from a file the checks ``save_event`` applies; return True when it was quarantined here."""
    payload = json.loads(str(row.get("payload_json") or "{}"))
    old_row_digest = extract_row_digest(payload)
    row_digest_was_valid = old_row_digest is not None and old_row_digest == compute_row_digest(row)
    texts = {name: row.get(name) for name in ("agent_id", "source", "file_path", "task_hint", "branch")}
    meta = payload.pop("_meta", None)
    suspicious = bool(scan_prompt_injection([payload, meta, texts, row.get("type")]))
    clean = sanitize_payload(payload)
    row.update({name: sanitize_text(text) for name, text in texts.items() if isinstance(text, str)})
    if meta is not None:
        clean["_meta"] = meta
    suspicious = suspicious and not is_quarantined(clean)
    if suspicious:
        clean = mark_quarantined(clean)
    row_changed = any(row.get(name) != value for name, value in texts.items())
    if row_digest_was_valid and row_changed:
        clean = attach_row_digest(clean, row)
    original = {**payload, **({} if meta is None else {"_meta": meta})}
    if suspicious or row_digest_was_valid and row_changed or clean != original:
        row["payload_json"] = _dumps_json(clean)
        row["meta_json"] = _dumps_json(clean["_meta"]) if "_meta" in clean else None
    return suspicious


def _import_memory_line(
    db: DbSession,
    row: dict[str, Any],
    *,
    project_id: int,
    known_memory_ids: set[str],
) -> bool:
    memory_id = str(row["id"])
    if memory_id in known_memory_ids:
        return False
    scope = str(row.get("scope") or "project")
    title, content, rationale = str(row["title"]), str(row["content"]), row.get("rationale")
    status = str(row.get("status") or "active")
    files, tags = (_parse_json_list(row.get(name)) for name in ("files_json", "tags_json"))
    if status not in ("forgotten", "quarantined") and (
        classify_memory_payload(title=title, content=content, rationale=rationale, tool_name="import")
        or scan_prompt_injection([files, tags, row.get("kind"), row.get("agent_id")])
    ):
        status = "quarantined"
    record = MemoryRecord(
        id=memory_id,
        project_id=project_id,
        scope=scope,
        kind=str(row.get("kind") or "fact"),
        title=sanitize_text(title),
        content=sanitize_text(content),
        rationale=sanitize_text(rationale) if rationale else rationale,
        files_json=_dumps_json([sanitize_text(str(item)) for item in files]),
        tags_json=_dumps_json([sanitize_text(str(item)) for item in tags]),
        importance=int(row.get("importance") or 3),
        pinned=bool(row.get("pinned", False)),
        status=status,
        superseded_by=row.get("superseded_by"),
        source_event_id=row.get("source_event_id"),
        agent_id=row.get("agent_id"),
        embedding_json=row.get("embedding_json"),
        created_at=_parse_utc_naive(row["created_at"]) if row.get("created_at") else utc_now(),
        updated_at=_parse_utc_naive(row["updated_at"]) if row.get("updated_at") else utc_now(),
        expires_at=_parse_utc_naive(row["expires_at"]) if row.get("expires_at") else None,
    )
    db.add(record)
    db.flush()
    if record.status not in ("forgotten", "quarantined"):
        upsert_memory_fts(db, record)
    known_memory_ids.add(memory_id)
    return True


def import_project_jsonl(
    engine: Engine,
    input_path: str | Path,
    target_project_path: str | Path | None,
    *,
    records: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Import sessions, events, and memories from JSONL into *target_project_path*.

    Records are validated before any write session is opened.  When *records*
    is supplied it is used directly; otherwise the JSONL file is loaded and
    validated first.

    The file is not trusted: events and memories get the checks a tool call gets,
    and approvals in it (``quarantine_lifted``) are not taken over.
    """
    record_list = list(records) if records is not None else load_validated_jsonl_records(Path(input_path))
    project_repo = ProjectRepository(engine, owns_engine=False)
    counts = {
        "imported_sessions": 0,
        "imported_events": 0,
        "skipped_events": 0,
        "quarantined_events": 0,
        "skipped_approvals": 0,
        "imported_memories": 0,
        "skipped_memories": 0,
    }

    with open_write_session(engine) as db:
        project = project_repo.get_or_create_project(db, target_project_path)
        project_id = project.id or 0
        next_pos = project.next_event_position
        known_event_ids = {str(val) for val in db.exec(select(Event.id)).all()}
        project_event_ids = {str(val) for val in db.exec(select(Event.id).where(Event.project_id == project_id)).all()}
        known_memory_ids = {str(val) for val in db.exec(select(MemoryRecord.id)).all()}
        chain = _HashChain(
            BrainRepository(engine, owns_engine=False).events._latest_integrity_hash(db, project_id=project_id)
        )
        session_map: dict[int, int] = {}
        fallback_sid: int | None = None

        for row in record_list:
            record_type = str(row.get("record_type") or "event")
            if record_type == "session":
                if _import_session_line(db, row, project_id=project_id, session_map=session_map):
                    counts["imported_sessions"] += 1
            elif record_type == "memory":
                if _import_memory_line(db, row, project_id=project_id, known_memory_ids=known_memory_ids):
                    counts["imported_memories"] += 1
                else:
                    counts["skipped_memories"] += 1
            elif record_type == "event":
                if str(row["type"]).strip().lower() == EventType.QUARANTINE_LIFTED.value:
                    counts["skipped_approvals"] += 1
                    continue
                quarantined = _screen_event_row(row)
                imported, next_pos, fallback_sid = _import_event_line(
                    db,
                    row,
                    project_id=project_id,
                    session_map=session_map,
                    known_event_ids=known_event_ids,
                    project_event_ids=project_event_ids,
                    next_position=next_pos,
                    fallback_session_id=fallback_sid,
                    chain=chain,
                )
                counts["quarantined_events"] += imported and quarantined
                counts["imported_events" if imported else "skipped_events"] += 1

        project.next_event_position = next_pos
        db.add(project)
        db.flush()
        canonical_target = project.canonical_project_path

    return {"target_project_path": canonical_target, **counts}
