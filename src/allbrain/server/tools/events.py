"""Domain module: events."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterator
from itertools import chain
from typing import Any

from pydantic import ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError

from allbrain.models.batch_receipt import BatchReceiptRecord
from allbrain.models.schemas import (
    BaseInputModel,
    ListEventsInput,
    ListEventsPage,
    ListEventsSummary,
    SaveEventInput,
    ToolResult,
    UserInputError,
)
from allbrain.security.quarantine import (
    is_quarantined,
    mark_quarantined,
    quarantine_if_suspicious,
    scan_prompt_injection,
)
from allbrain.security.rate_limit import check_tool_rate
from allbrain.server.context import BrainContext
from allbrain.server.tools._events import load_task_projection
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
    brief_event,
)
from allbrain.server.tools._snapshot import maybe_auto_snapshot
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.projections import canonical_open_task_ids
from allbrain.storage._json import loads as _loads_json
from allbrain.storage.database import open_session, open_write_session
from allbrain.storage.event_read import redact_event_answer
from allbrain.storage.repository import event_to_read

logger = logging.getLogger(__name__)

_MAX_KEYED_RETRIES = 3


class SaveEventsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    events: list[dict[str, Any]] = Field(min_length=1, max_length=100)
    # Optional typed, bounded, opaque idempotency key at batch level. When
    # provided, the same project + agent + key + identical ordered request is
    # written exactly once; the same key with a different request conflicts.
    batch_key: str | None = Field(default=None, max_length=255)

    @field_validator("batch_key")
    @classmethod
    def _validate_batch_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("batch_key must be non-empty when provided")
        return value


class ReviewQuarantinedInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=50, ge=1, le=100)


class PromoteEventInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str = Field(min_length=1, max_length=255)


class GetEventInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    event_id: str = Field(min_length=1, max_length=255)


_AUDIT_EVENT_TYPES: frozenset[str] = frozenset({"tool_call", "tool_call_outcome"})


def _effective_exclude_types(data: ListEventsInput) -> set[str] | None:
    excluded: set[str] = set(data.exclude_types or ())
    if not data.include_audit:
        excluded.update(_AUDIT_EVENT_TYPES)
    return excluded or None


_SUMMARY_PAGE_SIZE = 5000


def _needs_filtered_summary(data: ListEventsInput, promoted_ids: set[str] | None) -> bool:
    return (
        (not data.include_quarantined and promoted_ids is not None)
        or data.types is not None
        or data.exclude_types is not None
        or not data.include_audit
        or data.file_path is not None
        or data.text_query is not None
    )


def _filter_visible_page(events: list[Any], *, include_quarantined: bool, promoted_ids: set[str] | None) -> list[Any]:
    if include_quarantined or promoted_ids is None:
        return events
    return [e for e in events if not e.quarantined or e.id in promoted_ids]


def _validate_batch_size(kwargs: dict[str, Any]) -> None:
    lower_bound = 0
    pending: list[Iterator[Any]] = [iter((kwargs,))]
    while pending:
        value = next(pending[-1], pending)
        if value is pending:
            pending.pop()
            continue
        lower_bound += 1 + (len(value) if isinstance(value, str) else 0)
        if lower_bound > 1_000_000:
            raise UserInputError("Batch exceeds maximum size of 1000000 bytes")
        if isinstance(value, dict):
            pending.append(iter(chain(value.keys(), value.values())))
        elif isinstance(value, (list, tuple)):
            pending.append(iter(value))
    encoded_bytes = 0
    for chunk in json.JSONEncoder(ensure_ascii=False).iterencode(kwargs):
        encoded_bytes += len(chunk.encode("utf-8"))
        if encoded_bytes > 1_000_000:
            raise UserInputError("Batch exceeds maximum size of 1000000 bytes")


_QUARANTINE_SCAN_FIELDS = ("payload", "task_hint", "file_path", "branch", "agent_id")


def _quarantine_scan_fields(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    return {field: raw.get(field) for field in _QUARANTINE_SCAN_FIELDS if raw.get(field) is not None}


def _scan_raw_batch_quarantine(raw_events: Any) -> set[int]:
    if not isinstance(raw_events, list):
        return set()
    return {
        idx
        for idx, raw in enumerate(raw_events)
        if isinstance(raw, dict) and scan_prompt_injection(_quarantine_scan_fields(raw))
    }


def _writer_session_id(context: BrainContext, data: SaveEventInput) -> int:
    """Return the session an event is stored under; a quarantined one always stays with its real writer.

    ``promote_event`` refuses the author. Under another agent's session the author could release it.
    """
    session_id = bind_session_id(context, data.session_id)
    return bind_session_id(context, None) if is_quarantined(data.payload) else session_id


def _prepare_batch_events(
    context: BrainContext,
    events_list: list[dict[str, Any]],
    quarantined_indices: set[int],
) -> list[tuple[SaveEventInput, int]]:
    prepared: list[tuple[SaveEventInput, int]] = []
    for idx, raw in enumerate(events_list):
        candidate = dict(raw)
        data = SaveEventInput.model_validate(candidate)
        if idx in quarantined_indices:
            data.payload = mark_quarantined(data.payload)
        if data.type == "knowledge_relation_asserted":
            from allbrain.events.relations import KnowledgeRelation

            KnowledgeRelation.model_validate(data.payload)
        elif data.type == "knowledge_relation_retracted":
            from allbrain.events.relations import KnowledgeRelationRetraction

            KnowledgeRelationRetraction.model_validate(data.payload)
        prepared.append((data, _writer_session_id(context, data)))
    return prepared


@handle_tool_errors
def save_events_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    check_tool_rate("save_events")
    sized = kwargs
    if kwargs.get("batch_key") is None:
        sized = {key: value for key, value in kwargs.items() if key != "batch_key"}
    _validate_batch_size(sized)
    quarantined_indices = _scan_raw_batch_quarantine(kwargs.get("events"))
    request = SaveEventsInput.model_validate(kwargs)
    if request.batch_key is not None:
        return _save_events_keyed(context, request, quarantined_indices)
    return _save_events_legacy(context, request, quarantined_indices)


def _canonical_request_hash(prepared: list[tuple[SaveEventInput, int]]) -> str:
    """Canonical SHA-256 over the ordered, validated batch request.

    The hash is taken over the prepared items: after default normalization
    (an omitted ``source`` equals ``source="agent"``) and after quarantine
    marking, so retries that normalize to the same stored outcome match
    while requests whose quarantine outcome differs conflict. ``session_id``
    is excluded: a retry may resurface from a different session of the same
    agent while the ordered event contents remain the authority.
    """
    canonical = [
        {key: value for key, value in data.model_dump(mode="json").items() if key != "session_id"}
        for data, _session_id in prepared
    ]
    blob = json.dumps(canonical, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _release_completed_task_locks(
    context: BrainContext, db: Any, event: Any, data: SaveEventInput
) -> list[dict[str, Any]]:
    """Release the writer's own path locks for a task it reports as completed."""
    task_id = data.payload.get("task_id")
    if data.type != "task_completed" or is_quarantined(data.payload) or not isinstance(task_id, str) or not task_id:
        return []
    return context.repository.collab.release_task_locks(
        db, project_id=event.project_id, task_id=task_id, owner_agent=context.agent_name
    )


def _save_events_legacy(context: BrainContext, request: SaveEventsInput, quarantined_indices: set[int]) -> ToolResult:
    """Non-idempotent batch write: legacy semantics, envelope preserved."""
    prepared = _prepare_batch_events(context, request.events, quarantined_indices)
    with open_write_session(context.repository.engine) as db:
        saved = []
        for data, session_id in prepared:
            fields = data.model_dump()
            fields["session_id"] = session_id
            event = context.repository.append_event(project_path=context.project_path, _session=db, **fields)
            _release_completed_task_locks(context, db, event, data)
            saved.append(brief_event(redact_event_answer(event_to_read(event)).model_dump(mode="json")))
        audit_tool_call(
            context,
            tool_name="save_events",
            tool_args={"count": len(saved)},
            session_id=bind_session_id(context, None),
            _session=db,
            transactional=True,
        )
        db.commit()
    context.invalidate_promoted_ids_cache()
    result_data: dict[str, Any] = {"events": saved, "count": len(saved)}
    try:
        maybe_auto_snapshot(context, project_path=context.project_path)
    except Exception:
        logger.warning("Auto snapshot failed after committed batch", exc_info=True)
        result_data["warnings"] = ["auto_snapshot_failed"]
    return ToolResult(ok=True, data=result_data)


def _save_events_keyed(context: BrainContext, request: SaveEventsInput, quarantined_indices: set[int]) -> ToolResult:
    """Idempotent keyed batch write.

    Claims a receipt row for ``(project, agent, batch_key)`` inside the write
    transaction before any event is written; the unique constraint decides
    which concurrent writer wins. The claim starts in the ``claimed``
    status and is finalized to ``completed`` with the produced event IDs in
    the same transaction. Same key plus the same canonical ordered request
    replays the original event IDs without duplicate writes; a receipt that
    is not completed, or does not record the complete original batch, never
    replays partially. Same key plus a different request conflicts with no
    writes. A failed batch rolls the receipt back, so the key is never
    poisoned.
    """
    batch_key = request.batch_key
    assert batch_key is not None
    agent_id = context.agent_name
    prepared = _prepare_batch_events(context, request.events, quarantined_indices)
    request_hash = _canonical_request_hash(prepared)
    saved: list[dict[str, Any]] | None = None
    for attempt in range(_MAX_KEYED_RETRIES):
        try:
            with open_write_session(context.repository.engine) as db:
                project = context.repository.projects.get_or_create_project(db, context.project_path)
                project_id = project.id
                if project_id is None:
                    raise RuntimeError(f"project id was not assigned for {context.project_path!r}")
                receipt = context.repository.batch_receipts.get_by_key(
                    db, project_id=project_id, agent_id=agent_id, batch_key=batch_key
                )
                if receipt is not None:
                    if receipt.request_hash == request_hash:
                        return _replay_stored_batch(context, receipt, expected_count=len(prepared), db=db)
                    raise UserInputError(f"Batch key {batch_key!r} is already bound to a different request")
                receipt = context.repository.batch_receipts.insert_receipt(
                    db,
                    project_id=project_id,
                    agent_id=agent_id,
                    batch_key=batch_key,
                    request_hash=request_hash,
                )
                saved = []
                for data, session_id in prepared:
                    fields = data.model_dump()
                    fields["session_id"] = session_id
                    event = context.repository.append_event(project_path=context.project_path, _session=db, **fields)
                    _release_completed_task_locks(context, db, event, data)
                    saved.append(brief_event(redact_event_answer(event_to_read(event)).model_dump(mode="json")))
                context.repository.batch_receipts.finalize_receipt(
                    db, receipt, event_ids=[event["id"] for event in saved]
                )
                audit_tool_call(
                    context,
                    tool_name="save_events",
                    tool_args={"count": len(saved), "batch_key": batch_key},
                    session_id=bind_session_id(context, None),
                    _session=db,
                    transactional=True,
                )
                db.commit()
        except IntegrityError:
            if attempt + 1 >= _MAX_KEYED_RETRIES:
                raise
            continue
        break
    if saved is None:
        raise RuntimeError("keyed batch write did not complete")
    context.invalidate_promoted_ids_cache()
    result_data: dict[str, Any] = {"events": saved, "count": len(saved), "batch_key": batch_key}
    try:
        maybe_auto_snapshot(context, project_path=context.project_path)
    except Exception:
        logger.warning("Auto snapshot failed after committed batch", exc_info=True)
        result_data["warnings"] = ["auto_snapshot_failed"]
    return ToolResult(ok=True, data=result_data)


def _replay_stored_batch(
    context: BrainContext,
    receipt: BatchReceiptRecord,
    *,
    expected_count: int,
    db: Any | None = None,
) -> ToolResult:
    """Return the original events of a completed receipt without writing.

    Replay is all-or-nothing: the receipt must be completed, must record
    exactly the expected number of original event IDs, and every recorded
    ID must still resolve in order. Anything less is an explicit error,
    never a partial ok.
    """
    batch_key = receipt.batch_key
    if receipt.status != "completed":
        raise UserInputError(f"Batch key {batch_key!r} is claimed but not completed")
    event_ids = _loads_json(receipt.event_ids_json) if receipt.event_ids_json else None
    if (
        not isinstance(event_ids, list)
        or len(event_ids) != expected_count
        or not all(isinstance(event_id, str) and event_id for event_id in event_ids)
    ):
        raise UserInputError(f"Batch key {batch_key!r} does not record a complete batch")
    stored = context.repository.events.get_events(
        project_path=context.project_path,
        event_ids=event_ids,
        _session=db,
    )
    if [event.id for event in stored] != event_ids:
        raise UserInputError(f"Batch key {batch_key!r} original events are no longer available")
    return ToolResult(
        ok=True,
        data={
            "events": [brief_event(redact_event_answer(event).model_dump(mode="json")) for event in stored],
            "count": len(stored),
            "batch_key": batch_key,
        },
    )


_TASK_KNOWN_EVENT_TYPES = ("task_created", "task_started", "task_updated")
_ORPHAN_TASK_OPEN_HINT_LIMIT = 3


def _has_prior_task_event(context: BrainContext, task_id: str, types: tuple[str, ...]) -> bool:
    """Return True when an event of ``types`` already names ``task_id`` in this project.

    A type-indexed ``list_events`` narrowed by a payload text match, then
    confirmed by exact ``task_id`` equality. A text match that exceeds the limit
    can only produce a spurious warning, never hide a real orphan.
    """
    known = context.repository.list_events(
        project_path=context.project_path,
        types=types,
        text_query=task_id,
        limit=1000,
    )
    return any(event.payload.get("task_id") == task_id for event in known)


def _load_task_view(context: BrainContext) -> dict[str, Any]:
    """Return the task projection resume_project reads, or {} when the project is unknown."""
    project = context.repository.get_project_by_path(context.project_path)
    if project is None or project.id is None:
        return {}
    task_view, _metrics = load_task_projection(context, project_id=project.id, batch_size=5000)
    return task_view


def _open_task_hint(open_ids: list[str]) -> str:
    return f"Open tasks in this project: {', '.join(open_ids)}. " if open_ids else ""


def _orphan_task_warning(event_type: str, task_id: str, open_ids: list[str]) -> str:
    """Build the warning text for a task event whose task_id no earlier event introduced."""
    base = (
        f"task_id {task_id!r} has no prior task_created/task_started/task_updated event in this project; "
        f"the {event_type} event was stored"
    )
    if open_ids:
        return f"{base}. {_open_task_hint(open_ids)}If you are continuing one of them, reuse its task_id instead."
    return f"{base}, but call save_event with task_started first"


def _completed_task_warning(event_type: str, task_id: str, task_view: dict[str, Any]) -> str | None:
    """Warn when a completed task gets task_completed again, or task_updated (which reopens it).

    Projection status "completed" is read before the new event is stored, so the
    warning fires only on the update that reopens the task; later updates see
    the reopened status and get no warning.
    """
    tasks = task_view.get("tasks")
    task = tasks.get(task_id) if isinstance(tasks, dict) else None
    if not isinstance(task, dict) or task.get("status") != "completed":
        return None
    if event_type == "task_completed":
        return f"task_id {task_id!r} was already completed; this task_completed is a duplicate."
    base = (
        f"task_id {task_id!r} was already completed; this task_updated reopens it. "
        "If this is new work, start a new task_id with task_started instead."
    )
    open_ids = canonical_open_task_ids(task_view)[-_ORPHAN_TASK_OPEN_HINT_LIMIT:]
    if open_ids:
        return f"{base} {_open_task_hint(open_ids)}If you are continuing one of them, reuse its task_id instead."
    return base


def _task_event_warnings(context: BrainContext, data: SaveEventInput) -> list[str]:
    """Warn on task_updated/task_completed whose task_id is already completed or was never introduced.

    The event is still stored; the warning only tells the caller. A task with a
    prior task_completed is never an orphan, so the two checks are exclusive.
    The projection is loaded only when such a prior completion exists.
    """
    if data.type not in ("task_started", "task_completed", "task_updated"):
        return []
    task_id = data.payload.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return []
    if _has_prior_task_event(context, task_id, ("task_deleted",)):
        task = (_load_task_view(context).get("tasks") or {}).get(task_id)
        if isinstance(task, dict) and task.get("status") == "deleted":
            return [f"task_id {task_id!r} was deleted and stays deleted; use a new task_id for this work"]
    if data.type == "task_started":
        return []
    if _has_prior_task_event(context, task_id, ("task_completed",)):
        task_view = _load_task_view(context)
        warning = _completed_task_warning(data.type, task_id, task_view)
        return [warning] if warning else []
    if _has_prior_task_event(context, task_id, _TASK_KNOWN_EVENT_TYPES):
        return []
    return [_orphan_task_warning(data.type, task_id, _open_task_hint_ids(context))]


def _open_task_hint_ids(context: BrainContext) -> list[str]:
    """Return the few most recently active open task IDs, from the same projection resume_project reads."""
    return canonical_open_task_ids(_load_task_view(context))[-_ORPHAN_TASK_OPEN_HINT_LIMIT:]


@handle_tool_errors
def save_event_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Save event to project history with validation and rate limiting.

    Validates input, applies rate limits, scans for prompt injection
    (quarantining suspicious payloads), appends event to storage with
    redaction/sanitization, and triggers auto-snapshot if configured.

    Returns:
        ToolResult with saved event data or error message.
    """
    check_tool_rate("save_event")

    # §1 Memory poisoning defense: scan the raw metadata and payload for
    # prompt injection BEFORE validation/sanitization, then mark the validated
    # server-owned copy so clients never supply _meta themselves.
    raw_fields = _quarantine_scan_fields(kwargs)
    data = SaveEventInput.model_validate(kwargs)
    data.payload = quarantine_if_suspicious(data.payload, raw_fields, tool_name="save_event")
    if data.type == "knowledge_relation_asserted":
        from allbrain.events.relations import KnowledgeRelation

        KnowledgeRelation.model_validate(data.payload)
    elif data.type == "knowledge_relation_retracted":
        from allbrain.events.relations import KnowledgeRelationRetraction

        KnowledgeRelationRetraction.model_validate(data.payload)
    bound_session_id = _writer_session_id(context, data)
    warnings = _task_event_warnings(context, data)

    with open_write_session(context.repository.engine) as db:
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=data.type,
            source=data.source,
            payload=data.payload,
            file_path=data.file_path,
            agent_id=data.agent_id,
            task_hint=data.task_hint,
            importance=data.importance,
            impact_score=data.impact_score,
            caused_by=data.caused_by,
            branch=data.branch,
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="save_event",
            tool_args=data.model_dump(mode="json"),
            session_id=bound_session_id,
            _session=db,
        )
        released_locks = _release_completed_task_locks(context, db, event, data)
        db.commit()
        # A saved event may be a quarantine_lifted promotion (or any type),
        # so drop the promoted-ids cache instead of risking stale visibility.
        context.invalidate_promoted_ids_cache()
        result_data = brief_event(redact_event_answer(event_to_read(event)).model_dump(mode="json"))
    if released_locks:
        result_data["released_locks"] = released_locks
    if warnings:
        result_data["warnings"] = warnings
    try:
        maybe_auto_snapshot(context, project_path=context.project_path)
    except Exception:  # The event is stored; reporting a failure would make the agent save it again.
        logger.warning("Automatic snapshot failed after save_event", exc_info=True)
        result_data.setdefault("warnings", []).append("auto_snapshot_failed")
    return ToolResult(ok=True, data=result_data)


def _read_event_page(
    context: BrainContext, data: ListEventsInput, promoted_ids: set[str] | None, **page: Any
) -> tuple[list[Any], bool, str | None]:
    """Return the visible events of one stored page, whether more follow, and where the next page starts."""
    events, more = context.repository.list_events_paginated(
        project_path=context.project_path,
        session_id=data.session_id,
        agent_id=data.agent_id,
        type=data.type,
        types=data.types,
        exclude_types=_effective_exclude_types(data),
        file_path=data.file_path,
        text_query=data.text_query,
        branch=data.branch,
        since=data.since,
        until=data.until,
        **page,
    )
    next_cursor = events[-1].id if (more and events) else None
    visible = _filter_visible_page(events, include_quarantined=data.include_quarantined, promoted_ids=promoted_ids)
    return visible, more, next_cursor


def _filtered_summary(context: BrainContext, data: ListEventsInput, promoted_ids: set[str] | None) -> dict[str, Any]:
    """Count events page by page, so quarantine and every filter apply to the whole history."""
    total = 0
    by_type: dict[str, int] = {}
    by_agent: dict[str, int] = {}
    by_date: dict[str, int] = {}
    first_at = last_at = cursor = None
    more = True
    while more:
        events, more, cursor = _read_event_page(context, data, promoted_ids, cursor=cursor, limit=_SUMMARY_PAGE_SIZE)
        for event in events:
            total += 1
            by_type[event.type] = by_type.get(event.type, 0) + 1
            agent = event.agent_id or "unknown"
            by_agent[agent] = by_agent.get(agent, 0) + 1
            day = event.created_at.date().isoformat()
            by_date[day] = by_date.get(day, 0) + 1
            first_at = first_at or event.created_at
            last_at = event.created_at
    return {
        "total": total,
        "by_type": by_type,
        "by_agent": by_agent,
        "by_date": by_date,
        "first_event_at": first_at,
        "last_event_at": last_at,
    }


@handle_tool_errors
def list_events_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """List events from project history with optional filtering.

    Supports filtering by session_id, type/types/exclude_types, include_audit,
    file_path, text_query, agent_id, branch, since, until, and limit.
    Returns a ListEventsPage (or ListEventsSummary when ``summary`` is true).
    """
    check_tool_rate("list_events")
    data = ListEventsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)

    promoted_ids = (
        context.repository.get_promoted_event_ids(project_path=context.project_path)
        if not data.include_quarantined
        else None
    )
    if data.summary:
        if _needs_filtered_summary(data, promoted_ids):
            summary = _filtered_summary(context, data, promoted_ids)
        else:
            summary = context.repository.summarize_events(
                project_path=context.project_path,
                session_id=data.session_id,
                agent_id=data.agent_id,
                type=data.type,
                branch=data.branch,
                since=data.since,
                until=data.until,
            )
        result_data: Any = ListEventsSummary.model_validate(summary).model_dump(mode="json")
    else:
        # A page of hidden events comes back empty with has_more=True; its cursor still moves on.
        events, has_more, next_cursor = _read_event_page(
            context, data, promoted_ids, cursor=data.cursor, limit=data.limit, order=data.order
        )
        # Defense-in-depth: redact any secrets that may exist in stored
        # payloads (legacy or otherwise) before emitting the page, mirroring
        # get_event and the resource layer so list_events cannot leak existing
        # stored secrets.
        events = [redact_event_answer(event) for event in events]
        page = ListEventsPage(
            events=events,
            next_cursor=next_cursor,
            has_more=has_more,
            truncated=has_more,
        )
        result_data = page.model_dump(mode="json")

    audit_tool_call(
        context,
        tool_name="list_events",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result_data)


@handle_tool_errors
def get_event_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Fetch a single visible event by ID within the bound project."""
    check_tool_rate("list_events")
    data = GetEventInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    project = context.repository.get_project_by_path(context.project_path)
    event = context.repository.get_event(data.event_id)
    if project is None or event is None or event.project_id != project.id:
        return ToolResult(ok=False, error=f"Event {data.event_id} not found", error_code="not_found")
    if event.quarantined and event.id not in context.repository.get_promoted_event_ids(
        project_path=context.project_path
    ):
        return ToolResult(ok=False, error=f"Event {data.event_id} not found", error_code="not_found")
    event_data = redact_event_answer(event).model_dump(mode="json")
    audit_tool_call(
        context,
        tool_name="get_event",
        tool_args={"event_id": data.event_id},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=event_data)


@handle_tool_errors
def review_quarantined_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """List quarantined events for security review with bounded limit."""
    check_tool_rate("list_events")
    data = ReviewQuarantinedInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    quarantined: list[Any] = []
    cursor = None
    more = True
    while more and len(quarantined) < data.limit:
        page, more = context.repository.list_events_paginated(
            project_path=context.project_path,
            text_query='"quarantined"',  # every quarantined payload holds this key; the flag itself decides below
            cursor=cursor,
            limit=500,
            order="desc",
        )
        cursor = page[-1].id if page else None
        quarantined.extend(e for e in page if e.quarantined)
    quarantined = list(reversed(quarantined[: data.limit]))
    promoted_ids = context.repository.get_promoted_event_ids(project_path=context.project_path)
    for e in quarantined:
        e.quarantined = e.id not in promoted_ids
    audit_tool_call(
        context,
        tool_name="review_quarantined",
        tool_args={"limit": data.limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=[redact_event_answer(e).model_dump(mode="json") for e in quarantined])


@handle_tool_errors
def promote_event_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Promote a project-scoped quarantined event by appending quarantine_lifted."""
    check_tool_rate("save_event")
    data = PromoteEventInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    project = context.repository.get_project_by_path(context.project_path)
    target = context.repository.get_event(data.event_id)
    if project is None or target is None or target.project_id != project.id:
        return ToolResult(ok=False, error=f"Event {data.event_id} not found")
    # agent_id is free text from the writer, so the session that wrote the event decides as well.
    with open_session(context.repository.engine) as db:
        author = context.repository.get_session(db, target.session_id) if target.session_id is not None else None
    if context.agent_name in (target.agent_id, author.agent_name if author else None):
        return ToolResult(ok=False, error=f"Event {data.event_id} not found")
    from allbrain.events.schemas import EventType

    with open_write_session(context.repository.engine) as db:
        event = context.repository.append_event(
            project_path=context.project_path,
            session_id=bound_session_id,
            type=EventType.QUARANTINE_LIFTED.value,
            source="security_review",
            payload={"promoted_event_id": data.event_id, "reason": "manual_promotion"},
            caused_by=data.event_id,
            importance=5,
            _session=db,
        )
        audit_tool_call(
            context,
            tool_name="promote_event",
            tool_args={"event_id": data.event_id},
            session_id=bound_session_id,
            _session=db,
        )
        db.commit()
        context.invalidate_promoted_ids_cache()
        result_data = redact_event_answer(event_to_read(event)).model_dump(mode="json")
    logger.warning(
        "security_event",
        extra={
            "event": "quarantine_lifted",
            "promoted_event_id": data.event_id,
        },
    )
    return ToolResult(ok=True, data=result_data)


def _register_save_event(mcp, context: BrainContext) -> None:
    @mcp.tool
    def save_event(
        type: str,
        payload: dict[str, Any],
        file_path: str | None = None,
        source: str = "agent",
        session_id: int | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        caused_by: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        """Append an event to the shared event log with optional metadata.

        Records agent actions, decisions, and state changes. All events are
        append-only with stable UUIDv7 ordering for deterministic replay.

        Args:
            type: Event type identifier in snake_case (e.g., "task_created",
                "task_assigned", "tool_call", "file_modified"). SCREAMING_SNAKE
                aliases such as "TASK_CREATED" are also accepted.
            payload: Event data as a JSON-serializable dict. For task_started and
                task_updated: "task_id", "goal", "next_step" (what to do next;
                replaces only the step) and, for task_updated, "done" (what is
                finished). The next agent gets them in `resume_point`.
            file_path: Optional source file path (for code-related events).
            source: Event source label (default "agent").
            session_id: Optional session ID to associate with.
            agent_id: Optional agent identifier for traceability.
            task_hint: Optional task hint string (helps with memory building).
            importance: Optional importance rating (1-5).
            impact_score: Optional impact score for decision events.
            caused_by: Optional causal event reference.
            branch: Optional branch name (for git-based project tracking).

        Returns:
            The created event as a JSON-serializable dict. A task_updated or
            task_completed for a task_id with no prior task event is still
            stored, and the dict then carries a "warnings" list.
        """
        result = save_event_impl(
            context,
            type=type,
            payload=payload,
            file_path=file_path,
            source=source,
            session_id=session_id,
            agent_id=agent_id,
            task_hint=task_hint,
            importance=importance,
            impact_score=impact_score,
            caused_by=caused_by,
            branch=branch,
        )
        return result.model_dump(mode="json")


def _register_list_events(mcp, context: BrainContext) -> None:
    @mcp.tool
    def list_events(
        session_id: int | None = None,
        type: str | None = None,
        types: list[str] | None = None,
        exclude_types: list[str] | None = None,
        include_audit: bool = True,
        file_path: str | None = None,
        text_query: str | None = None,
        agent_id: str | None = None,
        branch: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        summary: bool = False,
        include_quarantined: bool = False,
        order: str = "asc",
    ) -> dict[str, Any]:
        """Query and filter recorded events from the append-only event log.

        Use this to inspect the history of agent actions and system state changes.
        Events are ordered by the database-authoritative stream position for
        consistent replay.

        Side effects: Read-only operation; no data is modified.

        Args:
            session_id: Optional session ID to filter by (useful for multi-agent
                debugging and isolation).
            type: Optional event type filter in snake_case (e.g., "task_created",
                "task_assigned", "tool_call"). SCREAMING_SNAKE aliases accepted.
            types: Optional list of event types to include (SQL IN filter).
            exclude_types: Optional list of event types to exclude (SQL NOT IN).
            include_audit: When false, exclude tool_call/tool_call_outcome audit events.
            file_path: Optional file path or directory prefix filter.
            text_query: Optional case-insensitive text substring filter across payload/hints.
            agent_id: Optional agent id filter (same length rules as save_event).
            branch: Optional branch name filter.
            since: Optional ISO-8601 lower bound on event created_at (inclusive).
            until: Optional ISO-8601 upper bound on event created_at (inclusive).
            limit: Maximum number of events to return (default 50, max 1000).
            cursor: Optional pagination cursor (from previous next_cursor).
            summary: When true, return aggregate counts instead of event records.
            include_quarantined: When true, include events flagged as
                quarantined for prompt injection (default False — quarantined
                events are excluded from normal context for safety).

        Returns:
            A page object with ``events``, ``next_cursor``, ``has_more``,
            and ``truncated``. When ``summary`` is true, returns aggregate
            counts instead of full event records.
        """
        result = list_events_impl(
            context,
            session_id=session_id,
            type=type,
            types=types,
            exclude_types=exclude_types,
            include_audit=include_audit,
            file_path=file_path,
            text_query=text_query,
            agent_id=agent_id,
            branch=branch,
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
            summary=summary,
            include_quarantined=include_quarantined,
            order=order,
        )
        return result.model_dump(mode="json")


def _register_get_event(mcp, context: BrainContext) -> None:
    @mcp.tool
    def get_event(event_id: str) -> dict[str, Any]:
        """Fetch a single visible event by ID within the current project.

        Enforces project ownership and quarantine visibility checks.
        """
        return get_event_impl(context, event_id=event_id).model_dump(mode="json")


def _register_review_quarantined(mcp, context: BrainContext) -> None:
    @mcp.tool
    def review_quarantined(
        limit: int = 50,
    ) -> dict[str, Any]:
        """List events that were quarantined for prompt injection detection.

        Returns events whose payload triggered prompt injection patterns.
        These events are stored but excluded from default ``list_events`` and
        ``resume_project`` output for safety. Use this tool to audit
        quarantined content.

        Side effects: Read-only operation.

        Args:
            limit: Maximum number of quarantined events to return (default 50, max 100).

        Returns:
            A list of quarantined event records with their quarantine status.
        """
        return review_quarantined_impl(context, limit=limit).model_dump(mode="json")


def _register_promote_event(mcp, context: BrainContext) -> None:
    @mcp.tool
    def promote_event(
        event_id: str,
    ) -> dict[str, Any]:
        """Promote a quarantined event by appending a quarantine_lifted event.

        This does NOT mutate the original event. Instead, a new
        ``quarantine_lifted`` event is appended to the event log with
        ``caused_by`` pointing to the quarantined event. After promotion,
        the event reappears in default ``list_events`` and ``resume_project``
        output.

        Side effects: Appends a new event to the SQLite event log.

        Args:
            event_id: The ID of the quarantined event to promote.

        Returns:
            The created quarantine_lifted event record.
        """
        return promote_event_impl(context, event_id=event_id).model_dump(mode="json")


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def save_events(events: list[dict[str, Any]], batch_key: str | None = None) -> dict[str, Any]:
        """Atomically append 1–100 events, at most 1 MB total, with save_event validation.

        Invalid input or a storage failure rolls back the complete batch.
        Returns events in input order. Each item accepts save_event fields.

        ``batch_key`` is an optional, typed, bounded, opaque idempotency key at
        batch level. When provided, the same project plus the same trusted
        agent (server context) plus the same key plus the same canonical
        ordered request is written exactly once: a retry replays the original
        event IDs and order with no duplicate writes. The same key with a
        different request is rejected explicitly and writes nothing. Key
        conflicts never overwrite the original receipt. Omit ``batch_key`` for
        legacy non-idempotent batches; retries are not idempotent then.
        """
        return save_events_impl(context, events=events, batch_key=batch_key).model_dump(mode="json")

    _register_save_event(mcp, context)
    _register_list_events(mcp, context)
    _register_get_event(mcp, context)
    _register_review_quarantined(mcp, context)
    _register_promote_event(mcp, context)
