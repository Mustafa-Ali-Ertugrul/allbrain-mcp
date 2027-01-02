"""Multi-agent collaboration primitives: path locks, inbox messaging, approvals, and event waits."""

from __future__ import annotations

import fnmatch
import re
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DbSession
from sqlmodel import col, select
from uuid6 import uuid7

from allbrain.models.entities import (
    AgentMessageReceiptRecord,
    AgentMessageRecord,
    ApprovalCheckpointRecord,
    Event,
    PathLockRecord,
    utc_now,
)
from allbrain.models.schemas import EventRead, UserInputError
from allbrain.security.input_guard import sanitize_input_value, sanitize_user_text, validate_relative_project_path
from allbrain.security.quarantine import filter_quarantined, is_flagged_text
from allbrain.security.redaction import redact_strings, sanitize_payload, sanitize_text
from allbrain.storage._json import dumps as _dumps_json
from allbrain.storage._json import loads as _loads_json
from allbrain.storage.database import open_session, open_write_session
from allbrain.storage.event_read import event_to_read
from allbrain.storage.event_repository import EventRepository, _active_clause, _canonical_event_type
from allbrain.storage.project_repository import ProjectRepository
from allbrain.storage.session_repository import SessionRepository

_GLOB_CHARS = re.compile(r"[*?\[]")

VALID_APPROVAL_DECISIONS: frozenset[str] = frozenset({"approved", "rejected"})
VALID_APPROVAL_STATUSES: frozenset[str] = frozenset({"pending", "approved", "rejected"})
_FLAG_NOTE = "Prompt-injection text was replaced with [REDACTED]; the rest of the text is still delivered."
APPROVAL_ADVISORY_NOTE = (
    "Advisory only: any agent other than the requester can resolve this approval, "
    "so it does not prove a human approved and is not enforced."
)


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_or_none(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _as_utc(dt).isoformat()


def _normalize_lock_path(path: str) -> str:
    return validate_relative_project_path(path)


def _strip_glob_suffix(path: str) -> str:
    stripped = path
    while stripped.endswith("/**") or stripped.endswith("/*"):
        stripped = stripped.rsplit("/", 1)[0]
    return stripped or "/"


def _paths_overlap(first: str, second: str) -> bool:
    """Return True when two locked paths or patterns can name the same file.

    Case and Unicode form are ignored: on Windows and macOS such paths are one
    file, and elsewhere a needless conflict costs less than two agents editing
    the same file. When a pattern leaves it open, the answer is True.
    """
    first, second = (unicodedata.normalize("NFC", path).casefold() for path in (first, second))
    a = _strip_glob_suffix(first)
    b = _strip_glob_suffix(second)
    if a == b or a in {"*", "**", ".", "/"} or b in {"*", "**", ".", "/"}:
        return True
    if fnmatch.fnmatchcase(first, second) or fnmatch.fnmatchcase(second, first):
        return True
    return _segments_overlap(a.split("/"), b.split("/"))


def _segments_overlap(first: list[str], second: list[str]) -> bool:
    """Compare two patterns folder by folder; a pattern that ends covers everything below it."""
    if not first or not second:
        return True
    if second[0] == "**" and first[0] != "**":
        first, second = second, first
    if first[0] == "**":
        rest = first[1:]
        if not rest or _segments_overlap(rest, second):
            return True
        if len(second) == 1 and "." in second[0][1:]:
            return False  # "src/**/*.py" does not cover the file "src/notes.txt"
        return _segments_overlap(first, second[1:])
    return _segment_overlap(first[0], second[0]) and _segments_overlap(first[1:], second[1:])


def _segment_overlap(first: str, second: str) -> bool:
    if fnmatch.fnmatchcase(first, second) or fnmatch.fnmatchcase(second, first):
        return True
    if not (_GLOB_CHARS.search(first) and _GLOB_CHARS.search(second)):
        return False
    # Two patterns: only their fixed beginnings and endings can rule a common name out.
    heads = [_GLOB_CHARS.split(part)[0] for part in (first, second)]
    tails = [re.split(r"[*?\]]", part)[-1] for part in (first, second)]
    heads.sort(key=len)
    tails.sort(key=len)
    return heads[1].startswith(heads[0]) and tails[1].endswith(tails[0])


def _lock_to_dict(lock: PathLockRecord) -> dict[str, Any]:
    return {
        "id": lock.id,
        "project_id": lock.project_id,
        "path_pattern": lock.path_pattern,
        "owner_agent": lock.owner_agent,
        "task_id": lock.task_id,
        "reason": lock.reason,
        "acquired_at": _iso_or_none(lock.acquired_at),
        "expires_at": _iso_or_none(lock.expires_at),
        "released_at": _iso_or_none(lock.released_at),
    }


def _answer_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return sanitize_text(sanitize_user_text(value))


def _message_to_dict(
    msg: AgentMessageRecord,
    receipt: AgentMessageReceiptRecord | None = None,
) -> dict[str, Any]:
    read_at = receipt.read_at if msg.to_agent == "*" and receipt is not None else msg.read_at
    acked_at = receipt.acked_at if msg.to_agent == "*" and receipt is not None else msg.acked_at
    subject = _answer_text(msg.subject)
    body = _answer_text(msg.body)
    result = {
        "id": msg.id,
        "project_id": msg.project_id,
        "from_agent": msg.from_agent,
        "to_agent": msg.to_agent,
        "channel": msg.channel,
        "thread_id": msg.thread_id,
        "task_id": msg.task_id,
        "subject": subject,
        "body": body,
        "requires_ack": bool(msg.requires_ack),
        "read_at": _iso_or_none(read_at),
        "acked_at": _iso_or_none(acked_at),
        "created_at": _iso_or_none(msg.created_at),
    }
    if is_flagged_text({"subject": subject, "body": body}):
        result["flagged"] = True
        result["note"] = _FLAG_NOTE
    return result


def _clean_message_agent_id(agent_id: str) -> str:
    clean_agent = sanitize_text(agent_id).strip()
    if not clean_agent:
        raise UserInputError("agent_id must be non-empty")
    if len(clean_agent) > 255:
        raise UserInputError("agent_id must be at most 255 characters")
    return clean_agent


def _find_message_receipt(
    db: DbSession,
    *,
    project_id: int,
    message_id: str,
    agent_id: str,
) -> AgentMessageReceiptRecord | None:
    return db.exec(
        select(AgentMessageReceiptRecord).where(
            AgentMessageReceiptRecord.project_id == project_id,
            AgentMessageReceiptRecord.message_id == message_id,
            AgentMessageReceiptRecord.agent_id == agent_id,
        )
    ).one_or_none()


def _insert_message_receipt(
    db: DbSession,
    receipt: AgentMessageReceiptRecord,
) -> AgentMessageReceiptRecord:
    try:
        with db.begin_nested():
            db.add(receipt)
            db.flush()
    except IntegrityError:
        if receipt in db:
            db.expunge(receipt)
        existing = _find_message_receipt(
            db,
            project_id=receipt.project_id,
            message_id=receipt.message_id,
            agent_id=receipt.agent_id,
        )
        if existing is None:
            raise
        return existing
    return receipt


def _inbox_rows_need_marking(
    rows: list[tuple[AgentMessageRecord, AgentMessageReceiptRecord | None]],
) -> bool:
    return any(
        (row.to_agent == "*" and (receipt is None or receipt.read_at is None))
        or (row.to_agent != "*" and row.read_at is None)
        for row, receipt in rows
    )


def _mark_inbox_rows_read(
    db: DbSession,
    rows: list[tuple[AgentMessageRecord, AgentMessageReceiptRecord | None]],
    agent_id: str,
    now: datetime,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row, receipt in rows:
        if row.to_agent == "*":
            if receipt is None:
                receipt = _insert_message_receipt(
                    db,
                    AgentMessageReceiptRecord(
                        id=str(uuid7()),
                        project_id=row.project_id,
                        message_id=row.id,
                        agent_id=agent_id,
                        read_at=now,
                        created_at=now,
                    ),
                )
            if receipt.read_at is None:
                receipt.read_at = now
                db.add(receipt)
        elif row.read_at is None:
            row.read_at = now
            db.add(row)
        result.append(_message_to_dict(row, receipt))
    db.flush()
    return result


def _approval_to_dict(record: ApprovalCheckpointRecord) -> dict[str, Any]:
    try:
        details = _loads_json(record.details_json) if record.details_json else {}
    except Exception:
        details = {}
    details = details if isinstance(details, dict) else {"value": details}
    action = _answer_text(record.action)
    summary = _answer_text(record.summary)
    comment = _answer_text(record.comment)
    details = sanitize_payload(sanitize_input_value(details))
    note = APPROVAL_ADVISORY_NOTE
    flagged = is_flagged_text({"action": action, "summary": summary, "comment": comment, "details": details})
    if flagged:
        note = f"{note} {_FLAG_NOTE}"
    result = {
        "id": record.id,
        "project_id": record.project_id,
        "task_id": record.task_id,
        "requested_by": record.requested_by,
        "action": action,
        "summary": summary,
        "details": details,
        "status": record.status,
        "decided_by": record.decided_by,
        "decided_at": _iso_or_none(record.decided_at),
        "comment": comment,
        "created_at": _iso_or_none(record.created_at),
        "enforced": False,
        "note": note,
    }
    if flagged:
        result["flagged"] = True
    return result


def _event_matches_task(event: EventRead, task_id: str) -> bool:
    if event.task_hint == task_id:
        return True
    payload_task = event.payload.get("task_id") if isinstance(event.payload, dict) else None
    return payload_task == task_id


def _normalize_claim_paths(paths: list[str]) -> list[str]:
    if not paths:
        raise UserInputError("paths must contain at least one path")
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in paths:
        norm = _normalize_lock_path(str(raw))
        if not norm:
            raise UserInputError("lock paths must be non-empty")
        if norm not in seen:
            seen.add(norm)
            normalized.append(norm)
    return normalized


def _matches_release_criteria(
    lock: PathLockRecord,
    *,
    owner_agent: str | None,
    norm_paths: set[str] | None,
    id_set: set[str] | None,
    force: bool,
) -> bool:
    if id_set is not None and lock.id not in id_set:
        return False
    if norm_paths is not None and lock.path_pattern not in norm_paths:
        return False
    if owner_agent is not None:
        if not force and lock.owner_agent != owner_agent:
            return False
        if force and id_set is None and norm_paths is None and lock.owner_agent != owner_agent:
            return False
    return True


def _skipped_requests(
    active: list[PathLockRecord],
    released_ids: set[str],
    *,
    owner_agent: str | None,
    paths: list[str] | None,
    lock_ids: list[str] | None,
    force: bool,
) -> list[dict[str, Any]]:
    """Say for every requested path or lock id that was not released why it was not."""
    requests = [("path", path) for path in dict.fromkeys(_normalize_lock_path(str(path)) for path in paths or [])]
    requests.extend(("lock_id", lock_id) for lock_id in dict.fromkeys(lock_ids or []))
    skipped: list[dict[str, Any]] = []
    for key, value in requests:
        matches = [lock for lock in active if (lock.path_pattern if key == "path" else lock.id) == value]
        if any(lock.id in released_ids for lock in matches):
            continue
        entry: dict[str, Any] = {key: value}
        if not matches:
            entry["reason"] = "not_found_or_expired"
        elif owner_agent is not None and not force and all(lock.owner_agent != owner_agent for lock in matches):
            entry["reason"] = "held_by_other_agent"
            entry["held_by"] = matches[0].owner_agent
        else:
            entry["reason"] = "does_not_match_both"
        skipped.append(entry)
    return skipped


class CollabRepository:
    """Repository for path locks, agent messages, human approvals, and blocking event waits."""

    def __init__(
        self,
        engine: Engine,
        *,
        owns_engine: bool = False,
        projects: ProjectRepository | None = None,
        events: EventRepository | None = None,
    ):
        self.engine = engine
        self.owns_engine = owns_engine
        self.projects = projects if projects is not None else ProjectRepository(engine, owns_engine=False)
        self._events = events

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def _event_repo(self) -> EventRepository:
        if self._events is None:
            sessions = SessionRepository(self.engine, owns_engine=False, projects=self.projects)
            self._events = EventRepository(
                self.engine,
                owns_engine=False,
                projects=self.projects,
                sessions=sessions,
            )
        return self._events

    # -- path locks -------------------------------------------------------

    def _expire_stale_locks(self, db: DbSession, *, project_id: int, now: datetime) -> list[PathLockRecord]:
        unreleased = db.exec(
            select(PathLockRecord).where(
                PathLockRecord.project_id == project_id,
                col(PathLockRecord.released_at).is_(None),
            )
        ).all()
        active: list[PathLockRecord] = []
        for lock in unreleased:
            if _as_utc(lock.expires_at) <= now:
                lock.released_at = now
                db.add(lock)
            else:
                active.append(lock)
        return active

    def claim_paths(
        self,
        project_path: str | Path | None,
        *,
        paths: list[str],
        owner_agent: str,
        task_id: str | None = None,
        reason: str | None = None,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        clean_owner = owner_agent.strip()
        if not clean_owner:
            raise UserInputError("owner_agent must be non-empty")
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise UserInputError("ttl_seconds must be a positive integer")
        normalized_paths = _normalize_claim_paths(paths)
        clean_reason = sanitize_text(reason).strip() if reason is not None else None

        with open_write_session(self.engine) as db:
            project = self.projects.get_or_create_project(db, project_path)
            now = utc_now()
            new_expires = now + timedelta(seconds=ttl_seconds)
            active_locks = self._expire_stale_locks(db, project_id=project.id or 0, now=now)

            acquired: list[dict[str, Any]] = []
            conflicts: list[dict[str, Any]] = []
            for path in normalized_paths:
                other_conflict = next(
                    (
                        lock
                        for lock in active_locks
                        if lock.owner_agent != clean_owner and _paths_overlap(path, lock.path_pattern)
                    ),
                    None,
                )
                if other_conflict is not None:
                    conflicts.append(
                        {
                            "path": path,
                            "held_by": other_conflict.owner_agent,
                            "lock_id": other_conflict.id,
                            "path_pattern": other_conflict.path_pattern,
                            "task_id": other_conflict.task_id,
                            "reason": other_conflict.reason,
                            "expires_at": _iso_or_none(other_conflict.expires_at),
                        }
                    )
                    continue

                own_existing = next(
                    (lock for lock in active_locks if lock.owner_agent == clean_owner and lock.path_pattern == path),
                    None,
                )
                if own_existing is not None:
                    own_existing.expires_at = new_expires
                    if task_id is not None:
                        own_existing.task_id = task_id
                    if clean_reason is not None:
                        own_existing.reason = clean_reason
                    db.add(own_existing)
                    acquired.append(_lock_to_dict(own_existing))
                else:
                    created = PathLockRecord(
                        id=str(uuid7()),
                        project_id=project.id or 0,
                        path_pattern=path,
                        owner_agent=clean_owner,
                        task_id=task_id,
                        reason=clean_reason,
                        acquired_at=now,
                        expires_at=new_expires,
                    )
                    db.add(created)
                    active_locks.append(created)
                    acquired.append(_lock_to_dict(created))

            db.flush()
            return {"acquired": acquired, "conflicts": conflicts}

    def release_paths(
        self,
        project_path: str | Path | None,
        *,
        owner_agent: str | None = None,
        paths: list[str] | None = None,
        lock_ids: list[str] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if not force and owner_agent is None and not paths and not lock_ids:
            raise UserInputError("provide owner_agent, paths, lock_ids, or force=True")
        norm_paths = {_normalize_lock_path(str(p)) for p in paths} if paths is not None else None
        clean_owner = owner_agent.strip() if owner_agent is not None else None
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            skipped = _skipped_requests([], set(), owner_agent=clean_owner, paths=paths, lock_ids=lock_ids, force=force)
            return {"released": [], "released_count": 0, "skipped": skipped}
        id_set = set(lock_ids) if lock_ids is not None else None

        with open_write_session(self.engine) as db:
            now = utc_now()
            active = self._expire_stale_locks(db, project_id=project.id or 0, now=now)
            released: list[dict[str, Any]] = []
            for lock in active:
                if not _matches_release_criteria(
                    lock,
                    owner_agent=clean_owner,
                    norm_paths=norm_paths,
                    id_set=id_set,
                    force=force,
                ):
                    continue
                lock.released_at = now
                db.add(lock)
                released.append(_lock_to_dict(lock))
            skipped = _skipped_requests(
                active,
                {lock["id"] for lock in released},
                owner_agent=clean_owner,
                paths=paths,
                lock_ids=lock_ids,
                force=force,
            )
            db.flush()
            return {"released": released, "released_count": len(released), "skipped": skipped}

    def _active_owner_locks(self, db: DbSession, *, project_id: int, owner_agent: str) -> list[PathLockRecord]:
        locks = db.exec(
            select(PathLockRecord)
            .where(
                PathLockRecord.project_id == project_id,
                PathLockRecord.owner_agent == owner_agent.strip(),  # as claim_paths stores it
                col(PathLockRecord.released_at).is_(None),
            )
            .order_by(col(PathLockRecord.path_pattern), col(PathLockRecord.id))
        ).all()
        now = utc_now()
        return [lock for lock in locks if _as_utc(lock.expires_at) > now]

    def release_task_locks(
        self, db: DbSession, *, project_id: int, task_id: str, owner_agent: str
    ) -> list[dict[str, Any]]:
        """Release the owner's active locks for one task; the caller owns the transaction and commits it."""
        locks = [
            lock
            for lock in self._active_owner_locks(db, project_id=project_id, owner_agent=owner_agent)
            if lock.task_id == task_id
        ]
        now = utc_now()
        for lock in locks:
            lock.released_at = now
            db.add(lock)
        db.flush()
        return [_lock_to_dict(lock) for lock in locks]

    def untagged_lock_paths(self, db: DbSession, *, project_id: int, owner_agent: str) -> list[str]:
        """Return the paths of the owner's active locks that name no task; nothing releases those with a task."""
        return [
            lock.path_pattern
            for lock in self._active_owner_locks(db, project_id=project_id, owner_agent=owner_agent)
            if lock.task_id is None
        ]

    def list_active_locks(
        self,
        project_path: str | Path | None,
        *,
        path_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_prefix = _normalize_lock_path(path_prefix) if path_prefix else None
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        now = utc_now()
        with open_session(self.engine) as db:
            rows = db.exec(
                select(PathLockRecord)
                .where(
                    PathLockRecord.project_id == project.id,
                    col(PathLockRecord.released_at).is_(None),
                )
                .order_by(col(PathLockRecord.acquired_at), col(PathLockRecord.id))
            ).all()
        result: list[dict[str, Any]] = []
        for lock in rows:
            if _as_utc(lock.expires_at) <= now:
                continue
            if norm_prefix and not _paths_overlap(lock.path_pattern, norm_prefix):
                continue
            result.append(_lock_to_dict(lock))
        return result

    # -- agent messages / inbox -------------------------------------------

    def send_message(
        self,
        project_path: str | Path | None,
        *,
        from_agent: str,
        to_agent: str,
        body: str,
        subject: str | None = None,
        channel: str = "direct",
        thread_id: str | None = None,
        task_id: str | None = None,
        requires_ack: bool = False,
    ) -> dict[str, Any]:
        clean_from = from_agent.strip()
        clean_to = to_agent.strip()
        clean_body = sanitize_text(body).strip()
        clean_channel = sanitize_text(channel).strip()
        if not clean_from or not clean_to or not clean_body or not clean_channel:
            raise UserInputError("from_agent, to_agent, body, and channel must be non-empty")
        clean_subject = sanitize_text(subject).strip() if subject is not None else None

        with open_write_session(self.engine) as db:
            project = self.projects.get_or_create_project(db, project_path)
            msg = AgentMessageRecord(
                id=str(uuid7()),
                project_id=project.id or 0,
                from_agent=clean_from,
                to_agent=clean_to,
                channel=clean_channel,
                thread_id=sanitize_text(thread_id) if thread_id is not None else None,
                task_id=sanitize_text(task_id) if task_id is not None else None,
                subject=clean_subject,
                body=clean_body,
                requires_ack=bool(requires_ack),
                created_at=utc_now(),
            )
            db.add(msg)
            db.flush()
            return _message_to_dict(msg)

    def _query_inbox_rows(
        self,
        db: DbSession,
        *,
        project_id: int,
        agent_id: str,
        unread_only: bool,
        channel: str | None,
        thread_id: str | None,
        limit: int,
    ) -> list[tuple[AgentMessageRecord, AgentMessageReceiptRecord | None]]:
        statement = (
            select(AgentMessageRecord, AgentMessageReceiptRecord)
            .outerjoin(
                AgentMessageReceiptRecord,
                and_(
                    AgentMessageReceiptRecord.message_id == AgentMessageRecord.id,
                    AgentMessageReceiptRecord.project_id == AgentMessageRecord.project_id,
                    AgentMessageReceiptRecord.agent_id == agent_id,
                ),
            )
            .where(
                AgentMessageRecord.project_id == project_id,
                col(AgentMessageRecord.to_agent).in_([agent_id, "*"]),
            )
        )
        if unread_only:
            statement = statement.where(
                or_(
                    and_(
                        AgentMessageRecord.to_agent == "*",
                        or_(
                            and_(
                                col(AgentMessageReceiptRecord.id).is_(None),
                                col(AgentMessageRecord.read_at).is_(None),
                            ),
                            and_(
                                col(AgentMessageReceiptRecord.id).is_not(None),
                                col(AgentMessageReceiptRecord.read_at).is_(None),
                            ),
                        ),
                    ),
                    and_(
                        AgentMessageRecord.to_agent != "*",
                        col(AgentMessageRecord.read_at).is_(None),
                    ),
                )
            )
        if channel is not None:
            statement = statement.where(AgentMessageRecord.channel == channel)
        if thread_id is not None:
            statement = statement.where(AgentMessageRecord.thread_id == thread_id)
        statement = statement.order_by(
            col(AgentMessageRecord.created_at).desc(),
            col(AgentMessageRecord.id).desc(),
        ).limit(limit)
        return list(reversed(db.exec(statement).all()))

    def read_inbox(
        self,
        project_path: str | Path | None,
        *,
        agent_id: str,
        unread_only: bool = False,
        channel: str | None = None,
        thread_id: str | None = None,
        limit: int = 50,
        mark_read: bool = False,
    ) -> list[dict[str, Any]]:
        clean_agent = _clean_message_agent_id(agent_id)
        # Compared in the spelling send_message stores.
        channel = sanitize_text(channel).strip() if channel is not None else None
        thread_id = sanitize_text(thread_id) if thread_id is not None else None
        if limit < 1:
            raise UserInputError("limit must be positive")
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []

        with open_session(self.engine) as db:
            rows = self._query_inbox_rows(
                db,
                project_id=project.id or 0,
                agent_id=clean_agent,
                unread_only=unread_only,
                channel=channel,
                thread_id=thread_id,
                limit=limit,
            )
            if not mark_read or not _inbox_rows_need_marking(rows):
                return [_message_to_dict(row, receipt) for row, receipt in rows]

        with open_write_session(self.engine) as db:
            rows = self._query_inbox_rows(
                db,
                project_id=project.id or 0,
                agent_id=clean_agent,
                unread_only=unread_only,
                channel=channel,
                thread_id=thread_id,
                limit=limit,
            )
            return _mark_inbox_rows_read(db, rows, clean_agent, utc_now())

    def ack_message(
        self,
        project_path: str | Path | None,
        *,
        message_id: str,
        agent_id: str,
    ) -> dict[str, Any] | None:
        clean_agent = _clean_message_agent_id(agent_id)
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return None
        with open_write_session(self.engine) as db:
            msg = db.get(AgentMessageRecord, message_id)
            if msg is None or msg.project_id != project.id:
                return None
            if msg.to_agent not in {clean_agent, "*"}:
                return None
            now = utc_now()
            if msg.to_agent == "*":
                receipt = _find_message_receipt(
                    db,
                    project_id=msg.project_id,
                    message_id=message_id,
                    agent_id=clean_agent,
                )
                if receipt is None:
                    receipt = _insert_message_receipt(
                        db,
                        AgentMessageReceiptRecord(
                            id=str(uuid7()),
                            project_id=msg.project_id,
                            message_id=msg.id,
                            agent_id=clean_agent,
                            read_at=now,
                            acked_at=now,
                            created_at=now,
                        ),
                    )
                if receipt.read_at is None:
                    receipt.read_at = now
                receipt.acked_at = receipt.acked_at or now
                db.add(receipt)
                db.flush()
                return _message_to_dict(msg, receipt)
            if msg.read_at is None:
                msg.read_at = now
            msg.acked_at = msg.acked_at or now
            db.add(msg)
            db.flush()
            return _message_to_dict(msg)

    # -- human approvals --------------------------------------------------

    def create_approval(
        self,
        project_path: str | Path | None,
        *,
        requested_by: str,
        action: str,
        summary: str,
        task_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_requester = requested_by.strip()
        clean_action = sanitize_text(action).strip()
        clean_summary = sanitize_text(summary).strip()
        if not clean_requester or not clean_action or not clean_summary:
            raise UserInputError("requested_by, action, and summary must be non-empty")
        clean_details = sanitize_payload(details if details is not None else {})

        with open_write_session(self.engine) as db:
            project = self.projects.get_or_create_project(db, project_path)
            record = ApprovalCheckpointRecord(
                id=str(uuid7()),
                project_id=project.id or 0,
                task_id=task_id,
                requested_by=clean_requester,
                action=clean_action,
                summary=clean_summary,
                details_json=_dumps_json(clean_details),
                status="pending",
                created_at=utc_now(),
            )
            db.add(record)
            db.flush()
            return _approval_to_dict(record)

    def list_approvals(
        self,
        project_path: str | Path | None,
        *,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if limit < 1:
            raise UserInputError("limit must be positive")
        if status is not None and status not in VALID_APPROVAL_STATUSES:
            raise UserInputError(f"invalid approval status '{status}'")
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        with open_session(self.engine) as db:
            statement = select(ApprovalCheckpointRecord).where(ApprovalCheckpointRecord.project_id == project.id)
            if status is not None:
                statement = statement.where(ApprovalCheckpointRecord.status == status)
            statement = statement.order_by(
                col(ApprovalCheckpointRecord.created_at).desc(),
                col(ApprovalCheckpointRecord.id).desc(),
            ).limit(limit)
            rows = db.exec(statement).all()
        return [_approval_to_dict(row) for row in rows]

    def resolve_approval(
        self,
        project_path: str | Path | None,
        *,
        approval_id: str,
        decision: str,
        decided_by: str,
        comment: str | None = None,
    ) -> dict[str, Any] | None:
        if decision not in VALID_APPROVAL_DECISIONS:
            raise UserInputError("decision must be 'approved' or 'rejected'")
        clean_decider = decided_by.strip()
        if not clean_decider:
            raise UserInputError("decided_by must be non-empty")
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return None

        with open_write_session(self.engine) as db:
            record = db.get(ApprovalCheckpointRecord, approval_id)
            if record is None or record.project_id != project.id:
                return None
            if record.status != "pending":
                raise UserInputError(f"approval {approval_id} is already {record.status}")
            requester, decider = record.requested_by.casefold(), clean_decider.casefold()
            if requester == decider or (requester.startswith("dashboard") and decider.startswith("dashboard")):
                raise UserInputError(f"agent '{clean_decider}' cannot resolve their own approval request")
            record.status = decision
            record.decided_by = clean_decider
            record.decided_at = utc_now()
            record.comment = sanitize_text(comment).strip() if comment is not None else None
            db.add(record)
            db.flush()
            return _approval_to_dict(record)

    # -- blocking wait ----------------------------------------------------

    def _current_stream_position(self, project_path: str | Path | None) -> int:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_session(self.engine) as db:
            latest = db.exec(select(func.max(col(Event.stream_position))).where(Event.project_id == project.id)).one()
            return int(latest) if latest is not None else 0

    def _fetch_events_ascending(
        self,
        project_path: str | Path | None,
        since_position: int,
        *,
        types: list[str] | set[str] | None,
        limit: int,
    ) -> list[EventRead]:
        project = self.projects.get_project_by_path(project_path)
        if project is None:
            return []
        with open_session(self.engine) as db:
            statement = select(Event).where(
                Event.project_id == project.id,
                _active_clause(db),
                col(Event.stream_position) > since_position,
            )
            if types:
                canonical_types = sorted({_canonical_event_type(item) for item in types if item})
                statement = statement.where(col(Event.type).in_(canonical_types))
            statement = statement.order_by(col(Event.stream_position), col(Event.id)).limit(limit)
            rows = db.exec(statement).all()
            return [event_to_read(row) for row in rows]

    def wait_for_events(
        self,
        project_path: str | Path | None,
        *,
        since_position: int | None = None,
        types: list[str] | set[str] | None = None,
        task_id: str | None = None,
        timeout_seconds: float = 5.0,
        poll_interval: float = 0.1,
        sanitize: bool = True,
    ) -> dict[str, Any]:
        clamped_timeout = min(max(float(timeout_seconds), 0.0), 30.0)
        clamped_interval = min(max(float(poll_interval), 0.01), 1.0)
        cursor_pos = since_position if since_position is not None else self._current_stream_position(project_path)
        deadline = time.monotonic() + clamped_timeout
        batch_size = 100

        while True:
            batch = self._fetch_events_ascending(project_path, cursor_pos, types=types, limit=batch_size)
            visible = [evt for evt in batch if task_id is None or _event_matches_task(evt, task_id)]
            if any(evt.quarantined for evt in visible):
                promoted_ids = self._event_repo().get_promoted_event_ids(project_path=project_path)
                visible = filter_quarantined(visible, promoted_ids)
            if visible:
                positions = [evt.stream_position for evt in visible if evt.stream_position is not None]
                last_pos = max(positions) if positions else cursor_pos
                events = [evt.model_dump(mode="json") for evt in visible]
                return {
                    "events": redact_strings(events) if sanitize else events,
                    "last_position": last_pos,
                    "timed_out": False,
                }
            if batch:
                positions = [evt.stream_position for evt in batch if evt.stream_position is not None]
                cursor_pos = max(positions) if positions else cursor_pos
            if len(batch) == batch_size:
                continue  # More events are stored already; look at them before the time counts.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    "events": [],
                    "last_position": cursor_pos,
                    "timed_out": True,
                }
            time.sleep(min(clamped_interval, remaining))
