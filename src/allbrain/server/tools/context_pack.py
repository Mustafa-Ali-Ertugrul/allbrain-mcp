"""Domain module: compact agent context pack."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import Field

from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.models.schemas import ContextPackInput, ToolResult
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.knowledge_graph import capture_knowledge_graph
from allbrain.server.tools.memory import retrieve_memory_impl
from allbrain.server.tools.sessions import build_session_report
from allbrain.server.tools.snapshots import resume_project_impl
from allbrain.server.tools.tasks import get_task_graph_impl

_AUDIT_EVENT_TYPES: frozenset[str] = frozenset({"tool_call", "tool_call_outcome"})
_PREVIEW_MAX_CHARS = 180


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
    parts: list[str] = []
    running = 0
    for key, value in payload.items():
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
        return f"{joined[: max_chars - 1]}…"
    return joined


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
            {
                "id": event.get("id"),
                "type": event.get("type"),
                "created_at": event.get("created_at"),
                "source": event.get("source"),
                "task_hint": event.get("task_hint"),
                "file_path": event.get("file_path"),
                "payload_preview": _payload_preview(event.get("payload")),
            }
        )
        if len(filtered) >= limit:
            break
    return filtered


def _filter_session_details(details: Any, *, cutoff: datetime) -> list[dict[str, Any]]:
    if not isinstance(details, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in details:
        if not isinstance(item, dict):
            continue
        started = item.get("started_at")
        if started is not None and (not _within_window(started, cutoff=cutoff)):
            continue
        kept.append(
            {
                "session_id": item.get("session_id"),
                "agent": item.get("agent"),
                "status": item.get("status"),
                "started_at": item.get("started_at"),
                "event_count": item.get("event_count"),
                "close_reason": item.get("close_reason"),
            }
        )
    return kept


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


def _memory_query(*, explicit: str | None, task: dict[str, Any] | None, project: dict[str, Any] | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    if task and isinstance(task.get("goal"), str) and task["goal"].strip():
        return task["goal"].strip()
    if project:
        for key in ("goal", "next_step"):
            value = project.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return "recent project work"


def _load_recent_events(
    context: BrainContext,
    *,
    cutoff: datetime,
    event_limit: int,
    exclude_audit: bool,
) -> tuple[list[Any], bool]:
    exclude_types = set(_AUDIT_EVENT_TYPES) if exclude_audit else None
    events = context.repository.list_visible_events(
        project_path=context.project_path,
        since=cutoff,
        exclude_types=exclude_types,
        limit=event_limit,
    )
    if any(getattr(event, "source", None) != "git_observer" for event in events):
        return events, False
    fallback_limit = min(max(event_limit * 5, 100), 500)
    fallback_pool = context.repository.list_visible_events(
        project_path=context.project_path,
        exclude_types=exclude_types,
        limit=fallback_limit,
    )
    meaningful = [event for event in fallback_pool if getattr(event, "source", None) != "git_observer"]
    if meaningful:
        return meaningful[-event_limit:], True
    if fallback_pool:
        return fallback_pool[-event_limit:], True
    return events, False


def _dirty_git_files(context: BrainContext, *, include_git: bool) -> list[str]:
    if not include_git:
        return []
    try:
        fingerprint = GitBrain(context.project_path).build_fingerprint()
    except Exception:
        return []
    if not isinstance(fingerprint, dict) or not fingerprint.get("is_repo"):
        return []
    files = fingerprint.get("files")
    if not isinstance(files, dict):
        return []
    return sorted(str(path) for path in files)


def _build_staleness(
    context: BrainContext,
    *,
    events: list[Any],
    include_git: bool,
    window_hours: int,
    window_fallback: bool,
    now: datetime,
) -> dict[str, Any]:
    dirty = _dirty_git_files(context, include_git=include_git)
    timestamps = [parsed for event in events if (parsed := _parse_iso(getattr(event, "created_at", None))) is not None]
    latest_dt = max(timestamps) if timestamps else None
    hours_since = round(max(0.0, (now - latest_dt).total_seconds()) / 3600.0, 2) if latest_dt else None
    reasons: list[str] = []
    if dirty:
        reasons.append("dirty_git_files")
    if window_fallback:
        reasons.append("window_fallback")
    if hours_since is not None and hours_since > window_hours:
        reasons.append("latest_event_stale")
    return {
        "is_stale": bool(reasons),
        "reasons": reasons,
        "dirty_git_count": len(dirty),
        "dirty_git_files": dirty[:20],
        "latest_event_at": latest_dt.isoformat() if latest_dt else None,
        "hours_since_last_event": hours_since,
    }


def _pack_size(pack: dict[str, Any]) -> int:
    return len(json.dumps(pack, ensure_ascii=False, default=str))


_FILE_HISTORY_MAX_FILES = 8
_FILE_HISTORY_MAX_EVENTS_PER_FILE = 5


def _file_history(
    events: list[Any],
    *,
    max_files: int = _FILE_HISTORY_MAX_FILES,
    max_events_per_file: int = _FILE_HISTORY_MAX_EVENTS_PER_FILE,
) -> list[dict[str, Any]]:
    """File history derived from visible events only. Real ids only, never fabricated."""
    by_file: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        file_path = getattr(event, "file_path", None)
        if not file_path:
            continue
        created_at = getattr(event, "created_at", None)
        created_at_str = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)
        entry = {
            "id": event.id,
            "type": event.type,
            "source": event.source,
            "created_at": created_at_str,
            "task_hint": event.task_hint,
            "payload_preview": _payload_preview(event.payload),
        }
        by_file.setdefault(str(file_path), []).append(entry)
    history: list[dict[str, Any]] = []
    for file_path, file_events in by_file.items():
        history.append(
            {
                "file_path": file_path,
                "event_count": len(file_events),
                "events": file_events[:max_events_per_file],
                "latest_event_id": file_events[0]["id"] if file_events else None,
            }
        )
    history.sort(
        key=lambda item: item["events"][0]["created_at"] if item["events"] else "",
        reverse=True,
    )
    return history[:max_files]


def _next_step_provenance(
    *,
    task: dict[str, Any] | None,
    project: dict[str, Any] | None,
    sessions: dict[str, Any] | None,
    memory: dict[str, Any] | None,
    events: list[Any],
) -> dict[str, Any]:
    """Next-step provenance.

    ``source`` names where the next-step suggestion comes from when known.
    ``event_id`` is a real observable event id only when certain; otherwise None.
    Never fabricates ids or suggestions.
    """
    provenance: dict[str, Any] = {
        "source": None,
        "explicit_task": None,
        "blocker": None,
        "event_id": None,
    }
    latest_event_id = events[0].id if events else None

    if task:
        provenance["source"] = "task_graph"
        provenance["event_id"] = latest_event_id
        task_id = task.get("task_id")
        goal = task.get("goal")
        if isinstance(task_id, str) and task_id.strip():
            provenance["explicit_task"] = task_id.strip()
        elif isinstance(goal, str) and goal.strip():
            provenance["explicit_task"] = goal.strip()
        if task.get("status") == "blocked":
            provenance["blocker"] = "task is blocked"
        else:
            blocked = project.get("blocked") if isinstance(project, dict) else None
            if isinstance(blocked, list) and blocked:
                first = blocked[0]
                if isinstance(first, dict):
                    provenance["blocker"] = first.get("goal") or first.get("task_id") or "blocked"
                else:
                    provenance["blocker"] = str(first)
        return provenance

    if isinstance(sessions, dict):
        details = sessions.get("details")
        if isinstance(details, list) and details:
            latest_session = details[0]
            provenance["source"] = "session_report"
            provenance["event_id"] = latest_event_id
            summary = latest_session.get("summary")
            if isinstance(summary, dict):
                goal = summary.get("goal")
                if isinstance(goal, str) and goal.strip():
                    provenance["explicit_task"] = goal.strip()
            return provenance

    if isinstance(memory, dict):
        hits = memory.get("hits")
        if isinstance(hits, list) and hits:
            provenance["source"] = "memory"
            provenance["event_id"] = latest_event_id
            return provenance

    if events:
        provenance["source"] = "events"
        provenance["event_id"] = latest_event_id

    return provenance


def _verification_evidence(*, events: list[Any]) -> dict[str, Any]:
    """Verification evidence pointing at a real event, or None when nothing is certain."""
    latest = events[0] if events else None
    created_at = getattr(latest, "created_at", None) if latest else None
    if created_at is not None and hasattr(created_at, "isoformat"):
        created_at_str = created_at.isoformat()
    else:
        created_at_str = str(created_at) if created_at is not None else None
    return {
        "evidence_event_id": latest.id if latest else None,
        "evidence_source": "recent_events" if latest else None,
        "evidence_created_at": created_at_str,
    }


def _shrink_memory_section(memory: Any, *, max_items: int, max_content_chars: int) -> None:
    if not isinstance(memory, dict):
        return
    for key in ("similar_workflows", "failure_patterns", "memories"):
        items = memory.get(key)
        if not isinstance(items, list):
            continue
        trimmed_items: list[Any] = []
        for entry in items[:max_items]:
            if isinstance(entry, dict) and isinstance(entry.get("content"), str):
                copy = dict(entry)
                if len(copy["content"]) > max_content_chars:
                    copy["content"] = f"{copy['content'][: max_content_chars - 1]}…"
                trimmed_items.append(copy)
            else:
                trimmed_items.append(entry)
        memory[key] = trimmed_items


def _shrink_project_lists(project: Any, *, max_items: int) -> None:
    if not isinstance(project, dict):
        return
    for key in ("open_tasks", "completed", "blocked", "failures", "working_files"):
        items = project.get(key)
        if isinstance(items, list) and len(items) > max_items:
            project[key] = items[:max_items]


def _apply_trim_stage(pack: dict[str, Any], stage: int) -> None:
    if stage == 0:
        for ev in pack.get("recent_events", []):
            if isinstance(ev, dict):
                ev.pop("payload_preview", None)
        pack["recent_events"] = pack.get("recent_events", [])[:10]
    elif stage == 1:
        pack["recent_events"] = pack.get("recent_events", [])[:3]
        if isinstance(pack.get("sessions"), dict):
            pack["sessions"]["details"] = pack["sessions"].get("details", [])[:2]
    elif stage == 2:
        kg = pack.get("knowledge_graph")
        if isinstance(kg, dict):
            kg["relations"] = kg.get("relations", [])[:5]
            kg["conflicts"] = kg.get("conflicts", [])[:3]
        _shrink_memory_section(pack.get("memory"), max_items=2, max_content_chars=160)
        pack["file_history"] = pack.get("file_history", [])[:4]
    elif stage == 3:
        pack["recent_events"] = []
        pack["file_history"] = []
        if isinstance(pack.get("sessions"), dict):
            pack["sessions"]["details"] = []
        kg = pack.get("knowledge_graph")
        if isinstance(kg, dict):
            kg["relations"] = []
            kg["conflicts"] = []
        _shrink_memory_section(pack.get("memory"), max_items=1, max_content_chars=100)
        pack["pinned_memories"] = pack.get("pinned_memories", [])[:3]
    elif stage == 4:
        _shrink_memory_section(pack.get("memory"), max_items=0, max_content_chars=80)
        pack["pinned_memories"] = []
        pack["active_locks"] = []
        staleness = pack.get("staleness")
        if isinstance(staleness, dict):
            staleness["dirty_git_files"] = staleness.get("dirty_git_files", [])[:3]
        _shrink_project_lists(pack.get("project"), max_items=2)
    else:
        _shrink_project_lists(pack.get("project"), max_items=0)


def _trim_pack_to_budget(pack: dict[str, Any], max_tokens: int) -> dict[str, Any]:
    budget_chars = max_tokens * 4
    if _pack_size(pack) <= budget_chars:
        return pack
    for stage in range(6):
        _apply_trim_stage(pack, stage)
        if _pack_size(pack) <= budget_chars:
            break
    pack["trimmed"] = True
    pack["token_budget"] = max_tokens
    return pack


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
def get_context_pack_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = GraphContextPackInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    now = datetime.now(UTC)
    cutoff = now - timedelta(hours=data.window_hours)
    knowledge_graph = capture_knowledge_graph(
        context,
        limit=data.limit,
        full_history=data.full_history,
        exclude_audit=data.exclude_audit,
    )
    events, window_fallback = _load_recent_events(
        context,
        cutoff=cutoff,
        event_limit=data.event_limit,
        exclude_audit=data.exclude_audit,
    )
    resume = resume_project_impl(
        context, detail="slim", include_git=data.include_git, use_snapshot=True, limit=data.limit
    )
    project = resume.data if resume.ok and isinstance(resume.data, dict) else None
    task = _resolve_task_focus(context, data.task_id, data.limit)
    query = _memory_query(explicit=data.query, task=task, project=project)
    mem_scope = "all" if data.include_global_memory else "project"
    memory = retrieve_memory_impl(
        context,
        query=query,
        limit=data.limit,
        top_k=data.top_k,
        scope=mem_scope,
        include_embeddings=False,
    )
    sessions = build_session_report(
        context, limit=data.session_limit, include_empty=False, detail_limit=data.session_detail_limit
    )
    pinned_memories, active_locks, unread_messages_count, pending_approvals_count = _collect_signal_fields(
        context,
        include_global_memory=data.include_global_memory,
    )
    staleness = _build_staleness(
        context,
        events=events,
        include_git=data.include_git,
        window_hours=data.window_hours,
        window_fallback=window_fallback,
        now=now,
    )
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
        "project": project,
        "pinned_memories": pinned_memories,
        "active_locks": active_locks,
        "unread_messages_count": unread_messages_count,
        "pending_approvals_count": pending_approvals_count,
        "staleness": staleness,
        "sessions": {
            "session_count": sessions.get("session_count"),
            "agents": sessions.get("agents"),
            "statuses": sessions.get("statuses"),
            "details": _filter_session_details(sessions.get("details"), cutoff=cutoff),
        },
        "memory": memory.data if memory.ok else {"error": memory.error, "error_code": memory.error_code},
        "knowledge_graph": knowledge_graph,
        "recent_events": _filter_events(
            [event.model_dump(mode="json") for event in events],
            cutoff=None if window_fallback else cutoff,
            limit=data.event_limit,
        ),
        "sources": {"resume_ok": resume.ok, "memory_ok": memory.ok, "events_ok": True},
    }
    memory_data = memory.data if memory.ok and isinstance(memory.data, dict) else None
    pack["file_history"] = _file_history(events)
    pack["next_step_provenance"] = _next_step_provenance(
        task=task,
        project=project,
        sessions=sessions,
        memory=memory_data,
        events=events,
    )
    pack["verification"] = _verification_evidence(events=events)
    if data.max_tokens is not None:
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
        limit: int = 500,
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
        ``max_tokens`` budget trimming.
        """
        result = get_context_pack_impl(
            context,
            task_id=task_id,
            query=query,
            window_hours=window_hours,
            limit=limit,
            include_git=include_git,
            top_k=top_k,
            event_limit=event_limit,
            session_limit=session_limit,
            session_detail_limit=session_detail_limit,
            full_history=full_history,
            max_tokens=max_tokens,
            exclude_audit=exclude_audit,
            include_global_memory=include_global_memory,
        )
        return result.model_dump(mode="json")
