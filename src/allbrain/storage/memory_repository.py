"""Structured memory storage with FTS5 code-aware search and fallback scoring."""

from __future__ import annotations

import logging
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Float, String, and_, func, or_, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session as DbSession
from sqlmodel import col, select
from uuid6 import uuid7

from allbrain.domains.memory.memory.semantic_memory import filter_query_tokens, normalize_search_text
from allbrain.models.entities import MemoryRecord, Project, utc_now
from allbrain.models.schemas import UserInputError
from allbrain.security.quarantine import classify_memory_payload
from allbrain.security.redaction import sanitize_text
from allbrain.storage._json import dumps as _dumps_json
from allbrain.storage._json import loads as _loads_json
from allbrain.storage.database import open_session, open_write_session
from allbrain.storage.project_repository import ProjectRepository, resolve_project_by_key

logger = logging.getLogger(__name__)

VALID_MEMORY_KINDS: frozenset[str] = frozenset(
    {
        "decision",
        "gotcha",
        "bug_root_cause",
        "convention",
        "preference",
        "rejected_alternative",
        "fact",
    }
)
VALID_MEMORY_SCOPES: frozenset[str] = frozenset({"project", "global"})
_QUERY_SCOPES: frozenset[str] = frozenset({"project", "global", "all"})
# Word stored in every index row. Rows without it were written by an older tokenizer and are indexed again.
_FTS_TOKENIZER_MARK = "allbrainindexv2"

_TASK_TAG_PREFIX = "task:"
_CHUNK_RE = re.compile(r"\w+")
_CAMEL_BOUNDARY_1 = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_BOUNDARY_2 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def tokenize_code_aware(text_value: str) -> list[str]:
    """Tokenize code and prose, splitting ``snake_case``, ``camelCase``, and path delimiters.

    Accents and Turkish letters are folded, and the extension of a file name
    is dropped (``auth.py`` gives ``auth``).
    """
    if not text_value:
        return []
    tokens: list[str] = []
    for chunk in _CHUNK_RE.findall(normalize_search_text(text_value)):
        for piece in chunk.split("_"):
            if not piece:
                continue
            if piece == piece.lower():  # no capital letter, so nothing to split
                tokens.append(piece)
                continue
            expanded = _CAMEL_BOUNDARY_2.sub(" ", _CAMEL_BOUNDARY_1.sub(r"\1 \2", piece))
            for part in expanded.split():
                lowered = part.lower()
                if lowered:
                    tokens.append(lowered)
    return tokens


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _iso_or_none(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _as_utc(dt).isoformat()


def _normalize_rel_path(path: str) -> str:
    cleaned = sanitize_text(path).strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def _normalize_files(files: list[str] | None) -> list[str]:
    if not files:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in files:
        norm = _normalize_rel_path(str(item))
        if norm and norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _normalize_tags(tags: list[str] | None) -> list[str]:
    if not tags:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in tags:
        cleaned = sanitize_text(str(item)).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _task_tag(task_id: str) -> str:
    """Return the stored tag that ties a note to a task (tags are sanitized when they are stored)."""
    return _normalize_tags([f"{_TASK_TAG_PREFIX}{task_id}"])[0]


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = _loads_json(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed]


def _matches_file_filter(files: list[str], file_filter: str) -> bool:
    windows = os.name == "nt"
    filter_key = file_filter.casefold() if windows else file_filter
    for item in files:
        norm_item = _normalize_rel_path(item)
        item_key = norm_item.casefold() if windows else norm_item
        if item_key == filter_key or item_key.startswith(f"{filter_key}/"):
            return True
    return False


def _memory_to_dict(record: MemoryRecord, *, include_embedding: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": record.id,
        "project_id": record.project_id,
        "scope": record.scope,
        "kind": record.kind,
        "title": record.title,
        "content": record.content,
        "rationale": record.rationale,
        "files": _parse_json_list(record.files_json),
        "tags": _parse_json_list(record.tags_json),
        "importance": record.importance,
        "pinned": bool(record.pinned),
        "status": record.status,
        "superseded_by": record.superseded_by,
        "source_event_id": record.source_event_id,
        "agent_id": record.agent_id,
        "created_at": _iso_or_none(record.created_at),
        "updated_at": _iso_or_none(record.updated_at),
        "expires_at": _iso_or_none(record.expires_at),
    }
    if include_embedding:
        embedding_val = None
        if record.embedding_json:
            try:
                embedding_val = _loads_json(record.embedding_json)
            except Exception:
                embedding_val = None
        data["embedding"] = embedding_val
    return data


def _fts_field_text(value: str | None) -> str:
    return " ".join(tokenize_code_aware(value or ""))


def upsert_memory_fts(db: DbSession, record: MemoryRecord) -> None:
    """Insert or refresh a ``memory_fts`` index row on SQLite dialects."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return
    files = _parse_json_list(record.files_json)
    tags = _parse_json_list(record.tags_json)
    try:
        with db.begin_nested():
            db.execute(text("DELETE FROM memory_fts WHERE memory_id = :mid"), {"mid": record.id})
            db.execute(
                text(
                    "INSERT INTO memory_fts (memory_id, title, content, rationale, files, tags) "
                    "VALUES (:mid, :title, :content, :rationale, :files, :tags)"
                ),
                {
                    "mid": record.id,
                    "title": _fts_field_text(record.title),
                    "content": _fts_field_text(record.content),
                    "rationale": _fts_field_text(record.rationale),
                    "files": _fts_field_text(" ".join(files)),
                    "tags": f"{_fts_field_text(' '.join(tags))} {_FTS_TOKENIZER_MARK}",
                },
            )
    except SQLAlchemyError:
        return


def delete_memory_fts(db: DbSession, memory_id: str) -> None:
    """Remove a row from ``memory_fts`` on SQLite dialects."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "sqlite":
        return
    try:
        with db.begin_nested():
            db.execute(text("DELETE FROM memory_fts WHERE memory_id = :mid"), {"mid": memory_id})
    except SQLAlchemyError:
        return


def _record_tokens(record: MemoryRecord) -> set[str]:
    files = " ".join(_parse_json_list(record.files_json))
    tags = " ".join(_parse_json_list(record.tags_json))
    parts = (record.title, record.content, record.rationale or "", files, tags)
    tokens: set[str] = set()
    for part in parts:
        tokens.update(tokenize_code_aware(part))
    return tokens


def _keep_task_tags(tags: list[str], old: MemoryRecord) -> list[str]:
    """Add the task ties of the note that is being replaced, so the new version stays with its task."""
    return _normalize_tags([*tags, *(t for t in _parse_json_list(old.tags_json) if t.startswith(_TASK_TAG_PREFIX))])


def _require_replaceable(old: MemoryRecord) -> None:
    if old.status in ("forgotten", "quarantined"):
        raise UserInputError(f"memory {old.id} is {old.status} and cannot be superseded")
    if old.status == "superseded":
        raise UserInputError(f"memory {old.id} was already superseded by {old.superseded_by}; supersede that one")


def _validate_memory_fields(
    *,
    kind: str,
    title: str,
    content: str,
    importance: int,
    scope: str,
) -> tuple[str, str]:
    if kind not in VALID_MEMORY_KINDS:
        allowed = ", ".join(sorted(VALID_MEMORY_KINDS))
        raise UserInputError(f"invalid memory kind '{kind}'; allowed: {allowed}")
    if scope not in VALID_MEMORY_SCOPES:
        raise UserInputError(f"invalid memory scope '{scope}'; allowed: global, project")
    if type(importance) is not int or not 1 <= importance <= 5:
        raise UserInputError("importance must be an integer between 1 and 5")
    clean_title = sanitize_text(title).strip()
    clean_content = sanitize_text(content).strip()
    if not clean_title:
        raise UserInputError("title must be non-empty")
    if not clean_content:
        raise UserInputError("content must be non-empty")
    return clean_title, clean_content


def _score_memory_candidate(
    record: MemoryRecord,
    *,
    unique_query_tokens: list[str],
    fts_rank: float | None,
    used_fts: bool,
    file_filter: str | None,
    now: datetime,
) -> tuple[float, list[str]] | None:
    doc_tokens = _record_tokens(record)
    matched_tokens = [tok for tok in unique_query_tokens if tok in doc_tokens]

    if unique_query_tokens:
        if used_fts:
            if fts_rank is None:
                return None
            bm25_pos = max(0.0, -fts_rank)
            bm25_norm = bm25_pos / (1.0 + bm25_pos)
            overlap_ratio = len(matched_tokens) / len(unique_query_tokens)
            base_score = 0.6 * overlap_ratio + 0.4 * bm25_norm
            reasons = ["fts5:bm25"]
        else:
            if not matched_tokens:
                return None
            overlap_ratio = len(matched_tokens) / len(unique_query_tokens)
            title_tokens = set(tokenize_code_aware(record.title))
            title_hits = sum(1 for tok in unique_query_tokens if tok in title_tokens)
            base_score = overlap_ratio + 0.15 * (title_hits / len(unique_query_tokens))
            reasons = [f"token_overlap:{len(matched_tokens)}/{len(unique_query_tokens)}"]
        if matched_tokens:
            reasons.append(f"matched:{','.join(matched_tokens[:8])}")
    else:
        base_score = 0.0
        reasons = ["filter_match"]

    pinned_boost = 0.25 if record.pinned else 0.0
    if record.pinned:
        reasons.append("pinned_boost")
    importance_boost = 0.05 * int(record.importance)
    reasons.append(f"importance:{record.importance}")
    age_days = max(0.0, (now - _as_utc(record.updated_at)).total_seconds()) / 86400.0
    recency_boost = 0.10 / (1.0 + age_days / 7.0)
    if age_days < 7.0:
        reasons.append("recency_boost")
    if file_filter:
        reasons.append(f"file_match:{file_filter}")
    superseded_penalty = -0.05 if record.status == "superseded" else 0.0
    if record.status == "superseded":
        reasons.append("superseded")

    total = base_score + pinned_boost + importance_boost + recency_boost + superseded_penalty
    return total, reasons


class MemoryRepository:
    """First-class structured memory storage with FTS5 search and lifecycle operations."""

    def __init__(
        self,
        engine: Engine,
        *,
        owns_engine: bool = False,
        projects: ProjectRepository | None = None,
    ):
        self.engine = engine
        self.owns_engine = owns_engine
        self.projects = projects if projects is not None else ProjectRepository(engine, owns_engine=False)

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def _lookup_project_in_session(self, db: DbSession, project_path: str | Path | None) -> Project | None:
        canonical = self.projects.resolve_project_path(project_path)
        return resolve_project_by_key(db, canonical)

    def _check_record_ownership(
        self,
        db: DbSession,
        record: MemoryRecord,
        project_path: str | Path | None,
    ) -> bool:
        if record.scope != "project":
            return True
        project = self._lookup_project_in_session(db, project_path)
        return project is not None and record.project_id == project.id

    def create_memory(
        self,
        project_path: str | Path | None,
        *,
        kind: str,
        title: str,
        content: str,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int = 3,
        pinned: bool = False,
        scope: str = "project",
        agent_id: str | None = None,
        source_event_id: str | None = None,
        supersedes: str | None = None,
        embedding: list[float] | None = None,
        expires_at: datetime | None = None,
        quarantined: bool = False,
    ) -> dict[str, Any]:
        clean_title, clean_content = _validate_memory_fields(
            kind=kind,
            title=title,
            content=content,
            importance=importance,
            scope=scope,
        )
        clean_rationale = sanitize_text(rationale).strip() if rationale is not None else None
        norm_files = _normalize_files(files)
        norm_tags = _normalize_tags(tags)
        embedding_json = _dumps_json(embedding) if embedding is not None else None
        norm_expires = _as_utc(expires_at) if expires_at is not None else None

        with open_write_session(self.engine) as db:
            project_id: int | None = None
            if scope in ("project", "global"):
                project = self.projects.get_or_create_project(db, project_path)
                project_id = project.id
            now = utc_now()
            memory_id = str(uuid7())

            if supersedes is not None:
                old = db.get(MemoryRecord, supersedes)
                if old is None or not self._check_record_ownership(db, old, project_path):
                    raise UserInputError(f"memory {supersedes} does not exist in project")
                _require_replaceable(old)
                norm_tags = _keep_task_tags(norm_tags, old)
                # Suspicious text waits for review, so it must not hide the memory it wants to replace.
                if not quarantined:
                    old.status = "superseded"
                    old.superseded_by = memory_id
                    old.updated_at = now
                    db.add(old)

            record = MemoryRecord(
                id=memory_id,
                project_id=project_id,
                scope=scope,
                kind=kind,
                title=clean_title,
                content=clean_content,
                rationale=clean_rationale,
                files_json=_dumps_json(norm_files),
                tags_json=_dumps_json(norm_tags),
                importance=importance,
                pinned=bool(pinned),
                status="quarantined" if quarantined else "active",
                source_event_id=source_event_id,
                agent_id=agent_id,
                embedding_json=embedding_json,
                created_at=now,
                updated_at=now,
                expires_at=norm_expires,
            )
            db.add(record)
            db.flush()
            upsert_memory_fts(db, record)
            return _memory_to_dict(record)

    def get_memory(
        self,
        memory_id: str,
        *,
        project_path: str | Path | None = None,
    ) -> dict[str, Any] | None:
        with open_session(self.engine) as db:
            record = db.get(MemoryRecord, memory_id)
            if record is None:
                return None
            if (
                record.scope == "project"
                and project_path is not None
                and not self._check_record_ownership(db, record, project_path)
            ):
                return None
            return _memory_to_dict(record)

    def get_statuses(self, memory_ids: set[str]) -> dict[str, str]:
        """Return the status of each stored memory id."""
        if not memory_ids:
            return {}
        with open_session(self.engine) as db:
            rows = db.exec(
                select(MemoryRecord.id, MemoryRecord.status).where(col(MemoryRecord.id).in_(memory_ids))
            ).all()
        return {memory_id: status for memory_id, status in rows}

    def _build_scope_statement(
        self,
        db: DbSession,
        *,
        project_path: str | Path | None,
        scope: str,
    ) -> Any | None:
        if scope not in _QUERY_SCOPES:
            raise UserInputError(f"invalid scope '{scope}'; allowed: project, global, all")
        if scope == "global":
            return select(MemoryRecord).where(MemoryRecord.scope == "global")
        project = self._lookup_project_in_session(db, project_path)
        if scope == "project":
            if project is None:
                return None
            return select(MemoryRecord).where(
                MemoryRecord.scope == "project",
                MemoryRecord.project_id == project.id,
            )
        if project is None:
            return select(MemoryRecord).where(MemoryRecord.scope == "global")
        return select(MemoryRecord).where(
            or_(
                and_(MemoryRecord.scope == "project", MemoryRecord.project_id == project.id),
                MemoryRecord.scope == "global",
            )
        )

    @staticmethod
    def _filter_listed_rows(
        rows: list[MemoryRecord],
        *,
        status: str | None,
        file_filter: str | None,
        now: datetime,
        limit: int,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for row in rows:
            if status == "active" and row.expires_at is not None and _as_utc(row.expires_at) <= now:
                continue
            if file_filter and not _matches_file_filter(_parse_json_list(row.files_json), file_filter):
                continue
            results.append(_memory_to_dict(row))
            if len(results) >= limit:
                break
        return results

    def count_memories_by_scope(
        self,
        project_path: str | Path | None,
        *,
        scope: str = "all",
        status: str | None = "active",
    ) -> dict[str, int]:
        """Count stored records per searched scope, ignoring query filters.

        Used by retrieval diagnostics so callers can distinguish "the global
        store is empty" from "no global record matched this query".
        """
        if scope not in _QUERY_SCOPES:
            raise UserInputError(f"invalid scope '{scope}'; allowed: project, global, all")
        targets = ("project", "global") if scope == "all" else (scope,)
        counts = {target: 0 for target in targets}
        now = utc_now()
        with open_session(self.engine) as db:
            for target in targets:
                statement = self._build_scope_statement(db, project_path=project_path, scope=target)
                if statement is None:
                    continue
                if status is not None:
                    statement = statement.where(MemoryRecord.status == status)
                if status == "active":
                    statement = statement.where(
                        or_(
                            col(MemoryRecord.expires_at).is_(None),
                            col(MemoryRecord.expires_at) > now,
                        )
                    )
                counts[target] = int(db.scalar(select(func.count()).select_from(statement.subquery())) or 0)
        return counts

    def list_memories(
        self,
        project_path: str | Path | None,
        *,
        scope: str = "project",
        kind: str | None = None,
        status: str | None = "active",
        file_path: str | None = None,
        pinned_only: bool = False,
        tag: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List notes; ``tag`` keeps rows whose stored tags contain it, upper and lower case may be mixed up."""
        if limit < 1:
            raise UserInputError("limit must be positive")
        if kind is not None and kind not in VALID_MEMORY_KINDS:
            raise UserInputError(f"invalid memory kind '{kind}'")
        file_filter = _normalize_rel_path(file_path) if file_path else None
        now = utc_now()

        with open_session(self.engine) as db:
            statement = self._build_scope_statement(db, project_path=project_path, scope=scope)
            if statement is None:
                return []
            if kind is not None:
                statement = statement.where(MemoryRecord.kind == kind)
            if status is not None:
                statement = statement.where(MemoryRecord.status == status)
            if pinned_only:
                statement = statement.where(col(MemoryRecord.pinned).is_(True))
            if tag is not None:
                statement = statement.where(col(MemoryRecord.tags_json).contains(_dumps_json(tag), autoescape=True))
            statement = statement.order_by(
                col(MemoryRecord.pinned).desc(),
                col(MemoryRecord.importance).desc(),
                col(MemoryRecord.updated_at).desc(),
                col(MemoryRecord.id).desc(),
            )
            if file_filter is None:
                if status == "active":
                    statement = statement.where(
                        or_(col(MemoryRecord.expires_at).is_(None), col(MemoryRecord.expires_at) > now)
                    )
                statement = statement.limit(limit)
            rows = list(db.exec(statement).all())
        return self._filter_listed_rows(rows, status=status, file_filter=file_filter, now=now, limit=limit)

    def list_task_notes(self, project_path: str | Path | None, task_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
        """Return the project's active notes that were stored for exactly this task."""
        tag = _task_tag(task_id)
        notes = self.list_memories(project_path, tag=tag, limit=sys.maxsize)
        return [note for note in notes if tag in note["tags"]][:limit]

    def list_quarantined_memories(
        self,
        project_path: str | Path | None,
        *,
        scope: str = "project",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List quarantined memories for security review.

        Quarantined memories are excluded from normal ``search_memories`` and
        ``list_memories`` (which default to ``status="active"``). This reviewer
        path returns them so a reviewer can inspect and explicitly promote.
        """
        if limit < 1:
            raise UserInputError("limit must be positive")
        if scope not in _QUERY_SCOPES:
            raise UserInputError(f"invalid scope '{scope}'; allowed: project, global, all")

        with open_session(self.engine) as db:
            statement = self._build_scope_statement(db, project_path=project_path, scope=scope)
            if statement is None:
                return []
            # Only the origin project may promote a global memory, so only it sees the unreviewed text.
            project = self._lookup_project_in_session(db, project_path)
            statement = statement.where(
                MemoryRecord.status == "quarantined",
                MemoryRecord.project_id == (project.id if project is not None else None),
            )
            statement = statement.order_by(
                col(MemoryRecord.updated_at).desc(),
                col(MemoryRecord.id).desc(),
            )
            rows = list(db.exec(statement).all())
        return [_memory_to_dict(row) for row in rows[:limit]]

    def promote_memory(
        self,
        project_path: str | Path | None,
        memory_id: str,
        *,
        agent_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Promote a quarantined memory back to active status.

        Fail-closed: only a quarantined memory in scope is promoted. Self
        promotion is not allowed: the promoting agent must differ from the
        memory's creating agent (``agent_id``).
        """
        if agent_id is None:
            return None
        with open_write_session(self.engine) as db:
            record = db.get(MemoryRecord, memory_id)
            if record is None or record.status != "quarantined":
                return None
            if not self._check_record_ownership(db, record, project_path):
                return None
            if record.agent_id == agent_id:
                return None
            if record.scope == "global":
                origin_project = self._lookup_project_in_session(db, project_path)
                if origin_project is None or record.project_id != origin_project.id:
                    return None
            record.status = "active"
            record.updated_at = utc_now()
            db.add(record)
            db.flush()
            upsert_memory_fts(db, record)
            return _memory_to_dict(record)

    def supersede_memory(
        self,
        project_path: str | Path | None,
        *,
        old_memory_id: str,
        title: str,
        content: str,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
        agent_id: str | None = None,
        source_event_id: str | None = None,
        raw_title: str | None = None,
        raw_content: str | None = None,
        raw_rationale: str | None = None,
        raw_labels: list[Any] | None = None,
    ) -> dict[str, Any]:
        with open_write_session(self.engine) as db:
            old = db.get(MemoryRecord, old_memory_id)
            if old is None or not self._check_record_ownership(db, old, project_path):
                raise UserInputError(f"memory {old_memory_id} does not exist in project")
            _require_replaceable(old)

            quarantined = classify_memory_payload(
                title=raw_title if raw_title is not None else title,
                content=raw_content if raw_content is not None else content,
                rationale=raw_rationale if raw_rationale is not None else rationale,
                labels=raw_labels if raw_labels is not None else [tags, files],
                tool_name="supersede_memory",
            )
            effective_importance = old.importance if importance is None else importance
            clean_title, clean_content = _validate_memory_fields(
                kind=old.kind,
                title=title,
                content=content,
                importance=effective_importance,
                scope=old.scope,
            )
            clean_rationale = sanitize_text(rationale).strip() if rationale is not None else old.rationale
            norm_files = _normalize_files(files) if files is not None else _parse_json_list(old.files_json)
            norm_tags = _keep_task_tags(tags, old) if tags is not None else _parse_json_list(old.tags_json)
            effective_pinned = old.pinned if pinned is None else bool(pinned)

            now = utc_now()
            new_id = str(uuid7())
            if not quarantined:
                old.status = "superseded"
                old.superseded_by = new_id
                old.updated_at = now
                db.add(old)

            record = MemoryRecord(
                id=new_id,
                project_id=old.project_id,
                scope=old.scope,
                kind=old.kind,
                title=clean_title,
                content=clean_content,
                rationale=clean_rationale,
                files_json=_dumps_json(norm_files),
                tags_json=_dumps_json(norm_tags),
                importance=effective_importance,
                pinned=effective_pinned,
                status="quarantined" if quarantined else "active",
                source_event_id=source_event_id,
                agent_id=agent_id or old.agent_id,
                created_at=now,
                updated_at=now,
            )
            db.add(record)
            db.flush()
            upsert_memory_fts(db, record)
            return _memory_to_dict(record)

    def pin_memory(
        self,
        project_path: str | Path | None,
        memory_id: str,
        *,
        pinned: bool = True,
    ) -> dict[str, Any] | None:
        with open_write_session(self.engine) as db:
            record = db.get(MemoryRecord, memory_id)
            if record is None or record.status != "active":
                return None
            if not self._check_record_ownership(db, record, project_path):
                return None
            record.pinned = bool(pinned)
            record.updated_at = utc_now()
            db.add(record)
            db.flush()
            return _memory_to_dict(record)

    def forget_memory(
        self,
        project_path: str | Path | None,
        memory_id: str,
    ) -> dict[str, Any] | None:
        with open_write_session(self.engine) as db:
            record = db.get(MemoryRecord, memory_id)
            if record is None:
                return None
            if record.status == "quarantined":
                return None
            if not self._check_record_ownership(db, record, project_path):
                return None
            record.status = "forgotten"
            record.updated_at = utc_now()
            db.add(record)
            db.flush()
            delete_memory_fts(db, memory_id)
            return _memory_to_dict(record)

    def _refresh_fts_index(self) -> bool:
        """Index memories whose row is missing or old; return whether the index can answer a search."""
        if self.engine.dialect.name != "sqlite":
            return False
        outdated = text(
            "SELECT id FROM memoryrecord WHERE status IN ('active', 'superseded') "
            "AND id NOT IN (SELECT memory_id FROM memory_fts WHERE memory_fts MATCH :mark)"
        ).bindparams(mark=_FTS_TOKENIZER_MARK)
        try:
            with open_session(self.engine) as db:
                if db.execute(outdated).first() is None:
                    return True
            with open_write_session(self.engine) as db:
                for (memory_id,) in db.execute(outdated).fetchall():
                    record = db.get(MemoryRecord, memory_id)
                    if record is not None:
                        upsert_memory_fts(db, record)
                return db.execute(outdated).first() is None
        except SQLAlchemyError:
            logger.debug("Memory search index is not usable; scanning memories instead", exc_info=True)
            return False

    def _fetch_search_candidates(
        self,
        *,
        project_path: str | Path | None,
        scope: str,
        kind: str | None,
        allowed_statuses: tuple[str, ...],
        unique_tokens: list[str],
        since_utc: datetime | None,
        now: datetime,
    ) -> tuple[list[MemoryRecord], dict[str, float] | None]:
        use_fts = bool(unique_tokens) and self._refresh_fts_index()
        with open_session(self.engine) as db:
            statement = self._build_scope_statement(db, project_path=project_path, scope=scope)
            if statement is None:
                return [], None
            statement = statement.where(
                col(MemoryRecord.status).in_(allowed_statuses),
                or_(col(MemoryRecord.expires_at).is_(None), col(MemoryRecord.expires_at) > now),
            )
            if kind is not None:
                statement = statement.where(MemoryRecord.kind == kind)
            if since_utc is not None:
                statement = statement.where(col(MemoryRecord.created_at) >= since_utc)
            if use_fts:
                # Filter first and cut last, so other projects' memories cannot push out this project's matches.
                hits = (
                    text(
                        "SELECT memory_id, bm25(memory_fts) AS rank FROM memory_fts "
                        "WHERE memory_fts MATCH :expr LIMIT -1"
                    )
                    .bindparams(expr=" OR ".join(f'"{token}"' for token in unique_tokens))
                    .columns(memory_id=String, rank=Float)
                    .subquery("hits")
                )
                ranked = (
                    statement.add_columns(hits.c.rank)
                    .join(hits, hits.c.memory_id == MemoryRecord.id)
                    .order_by(hits.c.rank)
                )
                try:
                    rows = db.execute(ranked).all()
                    return [row[0] for row in rows], {row[0].id: float(row[1]) for row in rows}
                except SQLAlchemyError:
                    logger.debug("Memory search query failed; scanning memories instead", exc_info=True)
            return list(db.exec(statement).all()), None

    @staticmethod
    def _rank_candidates(
        candidates: list[MemoryRecord],
        *,
        unique_tokens: list[str],
        fts_scores: dict[str, float] | None,
        file_filter: str | None,
        since_utc: datetime | None,
        now: datetime,
        top_k: int,
        include_embeddings: bool,
    ) -> list[dict[str, Any]]:
        used_fts = fts_scores is not None
        scored: list[tuple[float, MemoryRecord, list[str]]] = []
        for row in candidates:
            if row.expires_at is not None and _as_utc(row.expires_at) <= now:
                continue
            if since_utc is not None and _as_utc(row.created_at) < since_utc:
                continue
            if file_filter and not _matches_file_filter(_parse_json_list(row.files_json), file_filter):
                continue
            fts_rank = fts_scores.get(row.id) if fts_scores is not None else None
            outcome = _score_memory_candidate(
                row,
                unique_query_tokens=unique_tokens,
                fts_rank=fts_rank,
                used_fts=used_fts,
                file_filter=file_filter,
                now=now,
            )
            if outcome is not None:
                scored.append((outcome[0], row, outcome[1]))

        scored.sort(
            key=lambda item: (item[0], item[1].pinned, item[1].importance, _as_utc(item[1].updated_at), item[1].id),
            reverse=True,
        )
        output: list[dict[str, Any]] = []
        for score, row, why_matched in scored[:top_k]:
            item = _memory_to_dict(row, include_embedding=include_embeddings)
            item["score"] = round(score, 4)
            item["why_matched"] = why_matched
            output.append(item)
        return output

    def search_memories(
        self,
        project_path: str | Path | None,
        query: str,
        *,
        scope: str = "project",
        kind: str | None = None,
        file_path: str | None = None,
        since: datetime | None = None,
        top_k: int = 5,
        include_superseded: bool = False,
        include_embeddings: bool = False,
    ) -> list[dict[str, Any]]:
        if top_k < 1:
            raise UserInputError("top_k must be positive")
        if kind is not None and kind not in VALID_MEMORY_KINDS:
            raise UserInputError(f"invalid memory kind '{kind}'")

        unique_tokens = list(dict.fromkeys(filter_query_tokens(tokenize_code_aware(query))))
        if query.strip() and not unique_tokens:
            return []
        file_filter = _normalize_rel_path(file_path) if file_path else None
        since_utc = _as_utc(since) if since is not None else None
        now = utc_now()
        allowed_statuses = ("active", "superseded") if include_superseded else ("active",)

        candidates, fts_scores = self._fetch_search_candidates(
            project_path=project_path,
            scope=scope,
            kind=kind,
            allowed_statuses=allowed_statuses,
            unique_tokens=unique_tokens,
            since_utc=since_utc,
            now=now,
        )
        if not candidates:
            return []
        return self._rank_candidates(
            candidates,
            unique_tokens=unique_tokens,
            fts_scores=fts_scores,
            file_filter=file_filter,
            since_utc=since_utc,
            now=now,
            top_k=top_k,
            include_embeddings=include_embeddings,
        )
