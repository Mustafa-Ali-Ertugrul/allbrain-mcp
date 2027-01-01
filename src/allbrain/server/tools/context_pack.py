"""Domain module: compact agent context pack."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import Field

from allbrain.core.tokens import estimate_tokens
from allbrain.models.schemas import ContextPackInput, ToolResult
from allbrain.security.redaction import mask_before_cut, sanitize_payload
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import cache_project_lookups, handle_tool_errors
from allbrain.server.tools.knowledge_graph import capture_knowledge_graph
from allbrain.server.tools.memory import retrieve_memory_impl
from allbrain.server.tools.projections import build_resume_point, shorten
from allbrain.server.tools.sessions import build_session_report
from allbrain.server.tools.snapshots import resume_project_impl
from allbrain.server.tools.tasks import get_task_graph_impl

_AUDIT_EVENT_TYPES: frozenset[str] = frozenset({"tool_call", "tool_call_outcome"})
# Bookkeeping of the queue and the scheduler: it says nothing about the work itself.
_PLUMBING_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "lease_acquired",
        "lease_renewed",
        "lease_released",
        "queue_item_enqueued",
        "queue_item_dequeued",
        "selection_decision",
    }
)
# Notes were written to be read, so they get more room than the texts put together from events.
_MEMORY_TEXT_CAPS = {"memories": 2000, "similar_workflows": 600, "failure_patterns": 600}
_COMPLETED_CAP = 5
_EVIDENCE_EVENT_TYPES: frozenset[str] = frozenset({"task_completed", "evidence_recorded"})
_PREVIEW_MAX_CHARS = 180
_PREVIEWS = 10  # Only the newest events show their payload; list_events and get_event have the rest.
_RESUME_TEXTS = frozenset({"goal", "blocked_reason", "next_step", "progress"})
_MEMORY_EVENT_LIMIT = 2000


class GraphContextPackInput(ContextPackInput):
    full_history: bool = Field(default=False, strict=True)


def _parse_iso(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _within_window(iso_ts: Any, *, cutoff: datetime) -> bool:
    parsed = _parse_iso(iso_ts)
    return parsed is not None and parsed >= cutoff


def _event_records(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        events = data.get("events")
        if isinstance(events, list):
            return events
    return []


def _payload_preview(payload: Any, *, max_chars: int = _PREVIEW_MAX_CHARS) -> str | None:
    if not isinstance(payload, dict) or not payload:
        return None
    payload = sanitize_payload(payload)
    parts: list[str] = []
    running = 0
    # Stored payloads have sorted keys, so a long nested value could hide the short facts after it.
    for key, value in sorted(payload.items(), key=lambda item: isinstance(item[1], dict)):
        if str(key).startswith("_"):
            continue
        rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        part = f"{key}={rendered}"
        parts.append(part)
        running += len(part) + 2
        if running >= max_chars:
            break
    if not parts:
        return None
    joined = "; ".join(parts)
    if len(joined) > max_chars:
        return f"{mask_before_cut(joined, max_chars - 1)}…"
    return joined


def _without_nulls(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if value is not None}


def _filter_events(
    events: Any,
    *,
    cutoff: datetime | None,
    limit: int,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for event in _event_records(events):
        if not isinstance(event, dict):
            continue
        created = event.get("created_at")
        if cutoff is not None and created is not None and not _within_window(created, cutoff=cutoff):
            continue
        filtered.append(
            _without_nulls(
                {
                    "id": event.get("id"),
                    "type": event.get("type"),
                    "created_at": event.get("created_at"),
                    "source": event.get("source"),
                    "task_hint": event.get("task_hint"),
                    "file_path": event.get("file_path"),
                    "payload_preview": _payload_preview(event.get("payload")) if len(filtered) < _PREVIEWS else None,
                }
            )
        )
        if len(filtered) >= limit:
            break
    return filtered


def _session_detail_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": item.get("session_id"),
        "agent": item.get("agent"),
        "status": item.get("status"),
        "started_at": item.get("started_at"),
        "event_count": item.get("event_count"),
        "close_reason": item.get("close_reason"),
    }


def _session_detail_within_window(item: dict[str, Any], *, cutoff: datetime) -> bool:
    started = item.get("started_at")
    return started is None or _within_window(started, cutoff=cutoff)


def _filter_session_details(details: Any, *, cutoff: datetime) -> list[dict[str, Any]]:
    if not isinstance(details, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in details:
        if not isinstance(item, dict):
            continue
        if not _session_detail_within_window(item, cutoff=cutoff):
            continue
        kept.append(_session_detail_row(item))
    return kept


def _select_session_details(
    sessions: Any,
    *,
    cutoff: datetime,
    requested: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select session details from a candidate pool that is not capped by ``session_limit``.

    The caller must pass a pool holding every candidate session (or at least
    ``requested`` rows). Rows outside ``window_hours`` are counted as
    ``out_of_window``; when there are not enough in-window rows, older ones are
    used as backfill, so ``backfilled_from_outside_window`` marks that the
    returned details include sessions older than the window.
    """
    details = sessions.get("details") if isinstance(sessions, dict) else None
    rows: list[dict[str, Any]] = []
    if isinstance(details, list):
        for item in details:
            if isinstance(item, dict):
                rows.append(_session_detail_row(item))
    recent = [row for row in rows if _session_detail_within_window(row, cutoff=cutoff)]
    older = [row for row in rows if not _session_detail_within_window(row, cutoff=cutoff)]
    selected = recent[:requested]
    backfilled = 0
    for row in older:
        if len(selected) >= requested:
            break
        selected.append(row)
        backfilled += 1
    selection: dict[str, Any] = {
        "requested": requested,
        "returned": len(selected),
        "available": len(rows),
        "out_of_window": len(older),
        "backfilled": backfilled,
        "backfilled_from_outside_window": backfilled > 0,
        "shortfall_reason": None,
    }
    if len(selected) < requested:
        selection["shortfall_reason"] = "no_sessions" if not rows else "not_enough_sessions"
    return selected, selection


def _sync_session_detail_selection(pack: dict[str, Any]) -> None:
    """Keep ``detail_selection.returned`` consistent with the trimmed ``details`` list.

    Only ``returned`` and ``shortfall_reason`` are refreshed. ``available``,
    ``out_of_window`` and ``backfilled`` describe the pre-trim selection pool
    and are intentionally preserved.
    """
    sessions = pack.get("sessions")
    if not isinstance(sessions, dict):
        return
    selection = sessions.get("detail_selection")
    details = sessions.get("details")
    if not isinstance(selection, dict) or not isinstance(details, list):
        return
    previous_returned = selection.get("returned")
    selection["returned"] = len(details)
    if isinstance(previous_returned, int) and len(details) < previous_returned:
        selection["shortfall_reason"] = "trimmed_by_budget"


def _session_summary_from_pool(pool: Any, *, limit: int) -> tuple[int, dict[str, int], dict[str, int]]:
    """Recompute the summary counts for the first ``limit`` pool rows.

    The detail pool is sized independently of ``session_limit``, so the reported
    summary keeps the ``session_limit`` semantics (newest sessions first).
    """
    details = pool.get("details") if isinstance(pool, dict) else None
    rows = [row for row in details[:limit] if isinstance(row, dict)] if isinstance(details, list) else []
    agents = Counter(row.get("agent") for row in rows)
    statuses = Counter(row.get("status") for row in rows)
    return len(rows), dict(sorted(agents.items())), dict(sorted(statuses.items()))


def _resolve_task_focus(context: BrainContext, task_id: str | None, limit: int) -> dict[str, Any] | None:
    if not task_id:
        return None
    graph = get_task_graph_impl(context, limit=limit)
    if not graph.ok or not isinstance(graph.data, dict):
        return None
    task_view = graph.data.get("task_view")
    if not isinstance(task_view, dict):
        return None
    tasks = task_view.get("tasks")
    if not isinstance(tasks, dict):
        return None
    task = tasks.get(task_id)
    return task if isinstance(task, dict) else None


def _search_text(goal: Any) -> str | None:
    """Return a goal as search words, without its ``| next:`` marker but with the step after it."""
    return " ".join(goal.replace("| next:", " ").split()) or None if isinstance(goal, str) else None


def _next_open_goal(project: dict[str, Any]) -> str | None:
    """Return the goal of the open task ``next_step`` points to, else of the newest open task."""
    goals = project.get("open_tasks")
    if not isinstance(goals, list):
        return None
    ids = project.get("open_task_ids")
    if isinstance(ids, list) and len(ids) == len(goals):
        for task_id, goal in zip(ids, goals, strict=True):
            if project.get("next_step") == f"continue task {task_id}" and _search_text(goal):
                return _search_text(goal)
    return next(filter(None, map(_search_text, reversed(goals))), None)


def _memory_query(*, explicit: str | None, task: dict[str, Any] | None, project: dict[str, Any] | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    goal = _search_text(task.get("goal")) if task else None
    if goal is None and project:
        goal = _search_text(project.get("goal")) or _next_open_goal(project) or _search_text(project.get("next_step"))
    return goal or "recent project work"


def _load_recent_events(
    context: BrainContext,
    *,
    cutoff: datetime,
    event_limit: int,
    exclude_audit: bool,
    session_safety: dict[int, bool] | None = None,
) -> tuple[list[Any], bool]:
    exclude_types = set(_AUDIT_EVENT_TYPES | _PLUMBING_EVENT_TYPES) if exclude_audit else None
    chronological = context.repository.list_visible_events(
        project_path=context.project_path,
        since=cutoff,
        exclude_types=exclude_types,
        limit=event_limit,
        exclude_unsafe_summaries=True,
        _session_safety=session_safety,
    )
    if any(getattr(event, "source", None) != "git_observer" for event in chronological):
        return list(reversed(chronological)), False
    fallback_limit = min(max(event_limit * 5, 100), 500)
    fallback_pool = context.repository.list_visible_events(
        project_path=context.project_path,
        exclude_types=exclude_types,
        limit=fallback_limit,
        exclude_unsafe_summaries=True,
        _session_safety=session_safety,
    )
    meaningful = [event for event in fallback_pool if getattr(event, "source", None) != "git_observer"]
    if meaningful:
        return list(reversed(meaningful[-event_limit:])), True
    if fallback_pool:
        return list(reversed(fallback_pool[-event_limit:])), True
    return list(reversed(chronological)), False


def _event_timestamp(value: Any) -> datetime | None:
    if isinstance(value, dict):
        return _parse_iso(value.get("created_at"))
    return _parse_iso(getattr(value, "created_at", None))


def _latest_timestamp(events: list[Any]) -> datetime | None:
    timestamps = [parsed for event in events if (parsed := _event_timestamp(event)) is not None]
    return max(timestamps) if timestamps else None


def _file_history_scan_limit(event_limit: int) -> int:
    """Bounded scan width for file-bearing events.

    The page used for ``recent_events`` can be fully consumed by session noise,
    so file history reads its own wider, still bounded slice. The bound keeps
    the lookup deterministic and independent of total project history.
    """
    return min(max(event_limit * 10, 200), 1000)


def _load_file_events(
    context: BrainContext,
    *,
    cutoff: datetime,
    event_limit: int,
    exclude_audit: bool,
    window_fallback: bool,
    session_safety: dict[int, bool] | None = None,
) -> list[Any]:
    exclude_types = set(_AUDIT_EVENT_TYPES) if exclude_audit else None
    events = context.repository.list_visible_events(
        project_path=context.project_path,
        since=None if window_fallback else cutoff,
        exclude_types=exclude_types,
        limit=_file_history_scan_limit(event_limit),
        exclude_unsafe_summaries=True,
        _session_safety=session_safety,
    )
    return [event for event in events if getattr(event, "file_path", None)]


def _build_staleness(
    *,
    source_events: list[Any],
    returned_events: list[Any],
    window_hours: int,
    window_fallback: bool,
    now: datetime,
) -> dict[str, Any]:
    """Distinguish the source store's latest event from the returned page's freshness.

    ``latest_event_at``/``source_latest_event_at`` describe the widest bounded
    event slice consulted (the event store), while ``returned_latest_event_at``
    and ``returned_event_count`` describe the events actually returned after
    filtering and budget trimming. A pack whose returned page was trimmed to
    zero therefore reports a source timestamp but no returned-page timestamp.
    """
    source_latest = _latest_timestamp(source_events)
    returned_latest = _latest_timestamp(returned_events)
    hours_since = round(max(0.0, (now - source_latest).total_seconds()) / 3600.0, 2) if source_latest else None
    reasons: list[str] = []
    if window_fallback:
        reasons.append("window_fallback")
    if hours_since is not None and hours_since > window_hours:
        reasons.append("latest_event_stale")
    source_iso = source_latest.isoformat() if source_latest else None
    return {
        "is_stale": bool(reasons),
        "reasons": reasons,
        "latest_event_at": source_iso,
        "hours_since_last_event": hours_since,
        "source_latest_event_at": source_iso,
        "returned_latest_event_at": returned_latest.isoformat() if returned_latest else None,
        "returned_event_count": len(returned_events),
    }


def _refresh_returned_page_freshness(pack: dict[str, Any]) -> None:
    """Recompute returned-page staleness fields after a trim stage drops events."""
    staleness = pack.get("staleness")
    if not isinstance(staleness, dict):
        return
    events = pack.get("recent_events")
    returned = events if isinstance(events, list) else []
    returned_latest = _latest_timestamp(returned)
    staleness["returned_latest_event_at"] = returned_latest.isoformat() if returned_latest else None
    staleness["returned_event_count"] = len(returned)


def _pack_text(pack: dict[str, Any]) -> str:
    return json.dumps(pack, ensure_ascii=False, default=str)


def _pack_size(pack: dict[str, Any]) -> int:
    return len(_pack_text(pack))


_FILE_HISTORY_MAX_FILES = 8
_FILE_HISTORY_MAX_EVENTS_PER_FILE = 3


def _file_history(
    events: list[Any],
    *,
    max_files: int = _FILE_HISTORY_MAX_FILES,
    max_events_per_file: int = _FILE_HISTORY_MAX_EVENTS_PER_FILE,
) -> list[dict[str, Any]]:
    """Latest-first per-file event history from visible events. Real ids only, never fabricated."""
    by_file: dict[str, list[dict[str, Any]]] = {}
    file_order: list[str] = []
    for event in reversed(events):
        file_path = getattr(event, "file_path", None)
        if not file_path:
            continue
        path = str(file_path)
        entries = by_file.get(path)
        if entries is None:
            entries = by_file[path] = []
            file_order.append(path)
        entries.append(
            _without_nulls(
                {
                    "id": event.id,
                    "type": event.type,
                    "source": event.source,
                    "created_at": event.created_at.isoformat(),
                    "task_hint": event.task_hint,
                }
            )
        )
    history: list[dict[str, Any]] = []
    for path in file_order[:max_files]:
        entries = by_file[path]
        history.append(
            {
                "file_path": path,
                "event_count": len(entries),
                "events": entries[:max_events_per_file],
                "latest_event_id": max((entry["id"] for entry in entries), default=None),
            }
        )
    return history


def _task_matching_events(events: list[Any], task_id: str | None) -> list[Any]:
    if not task_id:
        return []
    matched: list[Any] = []
    for event in events:
        payload = getattr(event, "payload", None)
        if isinstance(payload, dict) and payload.get("task_id") == task_id:
            matched.append(event)
    return matched


def _next_step_provenance(
    *,
    task_id: str | None,
    task: dict[str, Any] | None,
    task_events: list[Any],
    project: dict[str, Any] | None,
) -> dict[str, Any]:
    """Next-step provenance matching the real selection logic.

    ``scope``/``source`` name what actually drives the next step: the explicit
    task focus (``task_graph``), the resume project state (``resume_project``),
    or ``unknown`` when the requested task is missing. Project blockers are
    never attributed to an explicit task. ``event_id`` is a real observable
    event id only when certain; otherwise None. Never fabricates ids.
    """
    if task_id:
        if task is not None or task_events:
            latest = task_events[0] if task_events else None
            task_blocked = isinstance(task, dict) and task.get("status") == "blocked"
            event_blocked = latest is not None and getattr(latest, "type", None) == "task_blocked"
            return {
                "scope": "task",
                "source": "task_graph",
                "explicit_task": task_id,
                "blocker": "task is blocked" if (task_blocked or event_blocked) else None,
                "event_id": latest.id if latest is not None else None,
            }
        return {
            "scope": "missing_task",
            "source": "unknown",
            "explicit_task": task_id,
            "blocker": None,
            "event_id": None,
        }
    project_blocked = (
        isinstance(project, dict) and isinstance(project.get("blocked"), list) and bool(project["blocked"])
    )
    return {
        "scope": "project",
        "source": "resume_project" if isinstance(project, dict) else "unknown",
        "explicit_task": None,
        "blocker": "project has blockers" if project_blocked else None,
        "event_id": None,
    }


def _verification_evidence(*, events: list[Any], task_id: str | None) -> dict[str, Any]:
    """Verification evidence from the latest visible completion/evidence event for the exact task.

    Points at a real event or returns None values; never guesses relevance
    without an explicit task.
    """
    no_evidence: dict[str, Any] = {
        "evidence_event_id": None,
        "evidence_source": None,
        "evidence_created_at": None,
    }
    if not task_id:
        return no_evidence
    latest = None
    latest_ts: datetime | None = None
    for event in events:
        if getattr(event, "type", None) not in _EVIDENCE_EVENT_TYPES:
            continue
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict) or payload.get("task_id") != task_id:
            continue
        parsed = _parse_iso(getattr(event, "created_at", None))
        if parsed is None or (latest_ts is not None and parsed <= latest_ts):
            continue
        latest = event
        latest_ts = parsed
    if latest is None:
        return no_evidence
    created_at = getattr(latest, "created_at", None)
    parsed_created = _parse_iso(created_at)
    created_at_str = (
        parsed_created.isoformat().replace("+00:00", "Z") if parsed_created is not None else str(created_at)
    )
    return {
        "evidence_event_id": latest.id,
        "evidence_source": "recent_events",
        "evidence_created_at": created_at_str,
    }


def _shorten_entries(items: list[Any], *, max_items: int, max_chars: int) -> list[Any]:
    """Return the first entries with ``content`` and ``rationale`` cut; the originals stay as they are."""
    shortened: list[Any] = []
    for entry in items[:max_items]:
        if isinstance(entry, dict):
            entry = dict(entry)
            for key in ("content", "rationale"):
                value = entry.get(key)
                if isinstance(value, str) and len(value) > max_chars:
                    entry[key] = shorten(value, max_chars)
        shortened.append(entry)
    return shortened


def _shrink_memory_section(memory: Any, *, max_items: int, max_content_chars: int) -> list[str]:
    changed: list[str] = []
    if not isinstance(memory, dict):
        return changed
    for key in ("similar_workflows", "failure_patterns", "memories"):
        items = memory.get(key)
        if not isinstance(items, list):
            continue
        trimmed_items = _shorten_entries(items, max_items=max_items, max_chars=max_content_chars)
        if trimmed_items != items:
            memory[key] = trimmed_items
            changed.append(f"memory.{key}")
    return changed


def _shrink_pinned_memories(pack: dict[str, Any], *, max_items: int, max_chars: int) -> list[str]:
    pinned = pack.get("pinned_memories")
    if not isinstance(pinned, list):
        return []
    pack["pinned_memories"] = _shorten_entries(pinned, max_items=max_items, max_chars=max_chars)
    return ["pinned_memories"] if pack["pinned_memories"] != pinned else []


def _shrink_active_locks(pack: dict[str, Any], *, max_items: int) -> list[str]:
    locks = pack.get("active_locks")
    if not isinstance(locks, list) or len(locks) <= max_items:
        return []
    pack["active_locks"] = locks[:max_items]
    return ["active_locks"]


def _shrink_project_lists(project: Any, *, max_items: int) -> list[str]:
    changed: list[str] = []
    if not isinstance(project, dict):
        return changed
    for key in (
        "open_tasks",
        "open_task_ids",
        "invalid_open_task_ids",
        "completed",
        "blocked",
        "failures",
        "working_files",
    ):
        items = project.get(key)
        if isinstance(items, list) and len(items) > max_items:
            # Newest entries come last.
            project[key] = items[len(items) - max_items :]
            changed.append(f"project.{key}")
            if key == "open_tasks" and "open_tasks_truncated" in project:
                project["open_tasks_truncated"] = True
            if key == "completed":
                project["completed_truncated"] = True
    stale = project.get("stale_open_tasks")
    if isinstance(stale, list) and len(stale) > max_items:
        project["stale_open_tasks"] = stale[:max_items]  # Oldest first here: the front matters.
        changed.append("project.stale_open_tasks")
    return changed


def _trim_stage_0_recent_events(pack: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    stripped = False
    for ev in pack.get("recent_events", []):
        if isinstance(ev, dict) and "payload_preview" in ev:
            ev.pop("payload_preview", None)
            stripped = True
    if stripped:
        changed.append("recent_events.payload_preview")
    events = pack.get("recent_events", [])
    pack["recent_events"] = events[:10]
    if len(pack["recent_events"]) != len(events):
        changed.append("recent_events")
    return changed


def _trim_stage_1_events_and_session_details(pack: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    events = pack.get("recent_events", [])
    pack["recent_events"] = events[:3]
    if len(pack["recent_events"]) != len(events):
        changed.append("recent_events")
    if isinstance(pack.get("sessions"), dict):
        details = pack["sessions"].get("details", [])
        pack["sessions"]["details"] = details[:2]
        if len(pack["sessions"]["details"]) != len(details):
            changed.append("sessions.details")
    return changed


def _trim_stage_2_knowledge_graph_memory_file_history(pack: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    kg = pack.get("knowledge_graph")
    if isinstance(kg, dict):
        relations = kg.get("relations", [])
        kg["relations"] = relations[:5]
        if len(kg["relations"]) != len(relations):
            changed.append("knowledge_graph.relations")
        conflicts = kg.get("conflicts", [])
        kg["conflicts"] = conflicts[:3]
        if len(kg["conflicts"]) != len(conflicts):
            changed.append("knowledge_graph.conflicts")
    changed.extend(_shrink_memory_section(pack.get("memory"), max_items=2, max_content_chars=160))
    file_history = pack.get("file_history", [])
    pack["file_history"] = file_history[:4]
    if len(pack["file_history"]) != len(file_history):
        changed.append("file_history")
    return changed


def _trim_stage_3_clear_events_and_shrink_memory(pack: dict[str, Any]) -> list[str]:
    changed: list[str] = []
    if pack.get("recent_events"):
        pack["recent_events"] = []
        changed.append("recent_events")
    if pack.get("file_history"):
        pack["file_history"] = []
        changed.append("file_history")
    if isinstance(pack.get("sessions"), dict) and pack["sessions"].get("details"):
        pack["sessions"]["details"] = []
        changed.append("sessions.details")
    kg = pack.get("knowledge_graph")
    if isinstance(kg, dict):
        if kg.get("relations"):
            kg["relations"] = []
            changed.append("knowledge_graph.relations")
        if kg.get("conflicts"):
            kg["conflicts"] = []
            changed.append("knowledge_graph.conflicts")
    changed.extend(_shrink_memory_section(pack.get("memory"), max_items=1, max_content_chars=100))
    return changed


def _trim_stage_4_shorten_pinned(pack: dict[str, Any]) -> list[str]:
    return _shrink_pinned_memories(pack, max_items=3, max_chars=160)


def _trim_stage_5_drop_memory_and_shrink_project(pack: dict[str, Any]) -> list[str]:
    changed = _shrink_memory_section(pack.get("memory"), max_items=0, max_content_chars=80)
    return changed + _shrink_project_lists(pack.get("project"), max_items=2)


def _trim_stage_6_shorten_resume_point(pack: dict[str, Any]) -> list[str]:
    """Keep where to continue in short form; the lists of the handoff can be read from its event."""
    point = pack.get("resume_point")
    if not isinstance(point, dict):
        return []
    short = {key: shorten(value, 120) if key in _RESUME_TEXTS else value for key, value in point.items()}
    if "handoff" in point:
        short["handoff"] = {k: shorten(v, 120) for k, v in point["handoff"].items() if not isinstance(v, list)}
    pack["resume_point"] = short
    return ["resume_point"] if short != point else []


def _trim_stage_7_shrink_pinned_and_locks(pack: dict[str, Any]) -> list[str]:
    return _shrink_pinned_memories(pack, max_items=1, max_chars=100) + _shrink_active_locks(pack, max_items=3)


def _trim_stage_8_drop_pinned(pack: dict[str, Any]) -> list[str]:
    return _shrink_pinned_memories(pack, max_items=0, max_chars=100)


def _trim_stage_9_drop_project_lists(pack: dict[str, Any]) -> list[str]:
    return _shrink_project_lists(pack.get("project"), max_items=0)


def _trim_stage_10_drop_locks(pack: dict[str, Any]) -> list[str]:
    """Locks protect files another agent is working on, so they go last."""
    return _shrink_active_locks(pack, max_items=0)


_TRIM_STAGES = (
    _trim_stage_0_recent_events,
    _trim_stage_1_events_and_session_details,
    _trim_stage_2_knowledge_graph_memory_file_history,
    _trim_stage_3_clear_events_and_shrink_memory,
    _trim_stage_4_shorten_pinned,
    _trim_stage_5_drop_memory_and_shrink_project,
    _trim_stage_6_shorten_resume_point,
    _trim_stage_7_shrink_pinned_and_locks,
    _trim_stage_8_drop_pinned,
    _trim_stage_9_drop_project_lists,
    _trim_stage_10_drop_locks,
)


def _sync_token_count(pack: dict[str, Any]) -> int:
    """Set ``token_count`` from the serialized pack size, including the field itself."""
    pack["token_count"] = 0
    for _ in range(8):
        estimated = estimate_tokens(_pack_text(pack))
        if estimated == pack["token_count"]:
            return estimated
        pack["token_count"] = estimated
    return pack["token_count"]


def _trim_pack_to_budget(pack: dict[str, Any], max_tokens: int | None) -> dict[str, Any]:
    """Apply deterministic trim stages and report final-size budget metadata.

    The trim decision and ``trimmed_sections`` are a pure function of the input
    pack and ``max_tokens``: the same input yields the same trim decision. The
    whole response is not byte-identical across calls because the caller sets
    ``generated_at`` each time; that field is deliberately left untouched here.

    All budget fields are written before ``token_count`` is fixed, and
    ``token_count`` is recomputed from the final serialized pack. Therefore
    ``token_budget_exceeded`` is True exactly when ``token_count > token_budget``.
    When the pack is still over budget after every trim stage,
    ``budget_exceeded_reason`` explains why: ``no_trimmable_sections`` when no
    section could be trimmed, ``trimmable_sections_exhausted`` otherwise.
    """
    trimmed_sections: list[str] = []
    pack["trimmed"] = False
    pack["token_budget"] = max_tokens
    pack["trimmed_sections"] = []
    pack["token_budget_exceeded"] = False
    pack["budget_exceeded_reason"] = None
    _sync_token_count(pack)
    for trim in _TRIM_STAGES:
        if max_tokens is None or pack["token_count"] <= max_tokens:
            break
        trimmed_sections.extend(trim(pack))
        _refresh_returned_page_freshness(pack)
        pack["trimmed"] = bool(trimmed_sections)
        pack["trimmed_sections"] = sorted(set(trimmed_sections))
        _sync_session_detail_selection(pack)
        _sync_token_count(pack)
    _sync_session_detail_selection(pack)
    _sync_token_count(pack)
    if max_tokens is not None and pack["token_count"] > max_tokens:
        pack["token_budget_exceeded"] = True
        pack["budget_exceeded_reason"] = "trimmable_sections_exhausted" if trimmed_sections else "no_trimmable_sections"
        _sync_token_count(pack)
    return pack


def _assemble_context_pack(
    *,
    data: GraphContextPackInput,
    now: datetime,
    cutoff: datetime,
    window_fallback: bool,
    query: str,
    task: dict[str, Any] | None,
    project: dict[str, Any] | None,
    pinned_memories: Any,
    active_locks: Any,
    unread_messages_count: int,
    pending_approvals_count: int,
    staleness: dict[str, Any],
    session_count: int,
    session_agents: dict[str, int],
    session_statuses: dict[str, int],
    selected_details: list[dict[str, Any]],
    detail_selection: dict[str, Any],
    memory: ToolResult,
    knowledge_graph: Any,
    recent_events: list[dict[str, Any]],
    resume: ToolResult,
    file_events: list[Any],
    events: list[Any],
) -> dict[str, Any]:
    """Assemble the context pack dict from already-loaded source data."""
    project_point = project.get("resume_point") if project else None
    resume_point = build_resume_point(task) if data.task_id else project_point
    if project:
        project = {key: value for key, value in project.items() if key != "resume_point"}
        completed = project.get("completed")
        if isinstance(completed, list) and len(completed) > _COMPLETED_CAP:
            project |= {"completed": completed[-_COMPLETED_CAP:], "completed_truncated": True}
    pack: dict[str, Any] = {
        "pack_version": 1,
        "generated_at": now.isoformat(),
        "window_hours": data.window_hours,
        "window_fallback": window_fallback,
        "query": query,
        "task_id": data.task_id,
        "task": {
            "task_id": task.get("task_id") or data.task_id,
            "goal": task.get("goal"),
            "status": task.get("status"),
            "owner": task.get("owner"),
            "priority": task.get("priority"),
        }
        if task
        else None,
        "resume_point": resume_point,
        "project": project,
        "pinned_memories": pinned_memories,
        "active_locks": active_locks,
        "unread_messages_count": unread_messages_count,
        "pending_approvals_count": pending_approvals_count,
        "staleness": staleness,
        "sessions": {
            "session_count": session_count,
            "agents": session_agents,
            "statuses": session_statuses,
            "details": selected_details,
            "detail_selection": detail_selection,
        },
        "memory": memory.data if memory.ok else {"error": memory.error, "error_code": memory.error_code},
        "knowledge_graph": knowledge_graph,
        "recent_events": recent_events,
        "sources": {"resume_ok": resume.ok, "memory_ok": memory.ok, "events_ok": True},
    }
    pack["file_history"] = _file_history(file_events)
    pack["next_step_provenance"] = _next_step_provenance(
        task_id=data.task_id,
        task=task,
        task_events=_task_matching_events(events, data.task_id),
        project=project,
    )
    pack["verification"] = _verification_evidence(events=events, task_id=data.task_id)
    return pack


def _focus_task_id(pack: dict[str, Any]) -> str | None:
    """Return the requested task, else the one the project continues with."""
    point = pack.get("resume_point")
    return pack.get("task_id") or (point.get("task_id") if isinstance(point, dict) else None)


def _pack_memory(context: BrainContext, found: dict[str, Any], task_id: str | None) -> dict[str, Any]:
    """Put the notes tied to the task first and cut long texts; ``retrieve_memory`` returns them whole."""
    memory = dict(found)
    if task_id:
        notes = context.repository.memories.list_task_notes(context.project_path, task_id)
        hits = memory.get("memories") or []
        by_id = {hit["id"]: hit for hit in hits}
        bound = {note["id"]: {**by_id.get(note["id"], note), "bound_to_task": True} for note in notes}
        memory["memories"] = [*bound.values(), *(hit for hit in hits if hit["id"] not in bound)]
    for key, cap in _MEMORY_TEXT_CAPS.items():
        items = memory.get(key) or []
        memory[key] = _shorten_entries(items, max_items=len(items), max_chars=cap)
    return memory


def _collect_signal_fields(
    context: BrainContext,
    *,
    include_global_memory: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    mem_scope = "all" if include_global_memory else "project"
    pinned = context.repository.memories.list_memories(
        context.project_path,
        scope=mem_scope,
        status="active",
        pinned_only=True,
        limit=20,
    )
    active_locks = context.repository.collab.list_active_locks(context.project_path)
    unread_count = len(
        context.repository.collab.read_inbox(
            context.project_path,
            agent_id=context.agent_name,
            unread_only=True,
            limit=100,
            mark_read=False,
        )
    )
    pending_approvals = len(
        context.repository.collab.list_approvals(
            context.project_path,
            status="pending",
            limit=100,
        )
    )
    return pinned, active_locks, unread_count, pending_approvals


@handle_tool_errors
@cache_project_lookups
def get_context_pack_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = GraphContextPackInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=data.window_hours)
    knowledge_graph = capture_knowledge_graph(
        context,
        limit=data.limit,
        full_history=True,
        exclude_audit=data.exclude_audit,
    )
    session_safety: dict[int, bool] = {}
    events, window_fallback = _load_recent_events(
        context,
        cutoff=cutoff,
        event_limit=data.event_limit,
        exclude_audit=data.exclude_audit,
        session_safety=session_safety,
    )
    resume = resume_project_impl(
        context, detail="slim", include_git=data.include_git, use_snapshot=True, limit=data.limit
    )
    project = resume.data if resume.ok and isinstance(resume.data, dict) else None
    task = _resolve_task_focus(context, data.task_id, data.limit)
    query = _memory_query(explicit=data.query, task=task, project=project)
    mem_scope = "all" if data.include_global_memory else "project"
    memory_limit = _MEMORY_EVENT_LIMIT if "limit" not in data.model_fields_set else data.limit
    memory = retrieve_memory_impl(
        context,
        query=query,
        limit=memory_limit,
        top_k=data.top_k,
        scope=mem_scope,
        include_embeddings=False,
        _session_safety=session_safety,
    )
    session_pool_limit = max(data.session_limit, data.session_detail_limit)
    session_pool = build_session_report(
        context, limit=session_pool_limit, include_empty=False, detail_limit=session_pool_limit
    )
    selected_details, detail_selection = _select_session_details(
        session_pool, cutoff=cutoff, requested=data.session_detail_limit
    )
    session_count, session_agents, session_statuses = _session_summary_from_pool(session_pool, limit=data.session_limit)
    pinned_memories, active_locks, unread_messages_count, pending_approvals_count = _collect_signal_fields(
        context,
        include_global_memory=data.include_global_memory,
    )
    recent_events = _filter_events(
        [event.model_dump(mode="json") for event in events],
        cutoff=None if window_fallback else cutoff,
        limit=data.event_limit,
    )
    file_events = _load_file_events(
        context,
        cutoff=cutoff,
        event_limit=data.event_limit,
        exclude_audit=data.exclude_audit,
        window_fallback=window_fallback,
        session_safety=session_safety,
    )
    staleness = _build_staleness(
        source_events=events,
        returned_events=recent_events,
        window_hours=data.window_hours,
        window_fallback=window_fallback,
        now=now,
    )
    pack = _assemble_context_pack(
        data=data,
        now=now,
        cutoff=cutoff,
        window_fallback=window_fallback,
        query=query,
        task=task,
        project=project,
        pinned_memories=pinned_memories,
        active_locks=active_locks,
        unread_messages_count=unread_messages_count,
        pending_approvals_count=pending_approvals_count,
        staleness=staleness,
        session_count=session_count,
        session_agents=session_agents,
        session_statuses=session_statuses,
        selected_details=selected_details,
        detail_selection=detail_selection,
        memory=memory,
        knowledge_graph=knowledge_graph,
        recent_events=recent_events,
        resume=resume,
        file_events=file_events,
        events=events,
    )
    if memory.ok and isinstance(memory.data, dict):
        pack["memory"] = _pack_memory(context, memory.data, _focus_task_id(pack))
    pack = _trim_pack_to_budget(pack, data.max_tokens)
    audit_tool_call(
        context, tool_name="get_context_pack", tool_args=data.model_dump(mode="json"), session_id=bound_session_id
    )
    return ToolResult(ok=True, data=pack)


def register_tools(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def get_context_pack(
        task_id: str | None = None,
        query: str | None = None,
        window_hours: int = 24,
        limit: int | None = None,
        include_git: bool = True,
        top_k: int = 5,
        event_limit: int = 30,
        session_limit: int = 20,
        session_detail_limit: int = 8,
        full_history: bool = False,
        max_tokens: int | None = None,
        exclude_audit: bool = True,
        include_global_memory: bool = True,
    ) -> dict[str, Any]:
        """Build a signal-first compact multi-source context pack for agent work.

        Combines slim project resume, pinned durable memories, active locks,
        inbox/approval counts, staleness indicators, recent sessions, memory hits,
        temporal knowledge graph, and recent meaningful events. Supports optional
        ``max_tokens`` budget trimming; when even full trimming cannot reach the
        budget the response reports ``token_budget_exceeded: true``.

        ``exclude_audit`` (default) leaves tool audit events and queue, lease and
        selection bookkeeping out of ``recent_events``; its newest 10 entries show a
        payload preview. Long memory texts are cut; ``retrieve_memory`` returns them whole.
        """
        args: dict[str, Any] = {
            "task_id": task_id,
            "query": query,
            "window_hours": window_hours,
            "include_git": include_git,
            "top_k": top_k,
            "event_limit": event_limit,
            "session_limit": session_limit,
            "session_detail_limit": session_detail_limit,
            "full_history": full_history,
            "max_tokens": max_tokens,
            "exclude_audit": exclude_audit,
            "include_global_memory": include_global_memory,
        }
        if limit is not None:
            args["limit"] = limit
        result = get_context_pack_impl(context, **args)
        return result.model_dump(mode="json")
