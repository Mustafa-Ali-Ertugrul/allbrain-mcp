"""Read-only MCP resources for AllBrain project state."""

from __future__ import annotations

import json
import logging
from typing import Any

from allbrain.security.redaction import sanitize_payload
from allbrain.server.context import BrainContext
from allbrain.server.tools._events import load_task_projection
from allbrain.storage.database import open_session

logger = logging.getLogger(__name__)

_ERROR_RESPONSE = {"ok": False, "error": ""}


def _json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, default=str, sort_keys=True)


def _project_resume(context: BrainContext) -> dict[str, Any]:
    project = context.repository.get_project_by_path(context.project_path)
    if project is None:
        return {**_ERROR_RESPONSE, "error": "Project not found"}
    events = context.repository.list_visible_events(
        project_path=context.project_path,
        limit=5000,
        exclude_unsafe_summaries=True,
    )
    latest_event_at = (
        events[-1].created_at.isoformat()
        if events and hasattr(events[-1].created_at, "isoformat")
        else (str(events[-1].created_at) if events else None)
    )
    try:
        active_locks = len(context.repository.collab.list_active_locks(context.project_path))
    except Exception:
        active_locks = 0
    try:
        pending_approvals = len(context.repository.collab.list_approvals(context.project_path, status="pending"))
    except Exception:
        pending_approvals = 0

    return {
        "ok": True,
        "project_id": project.id,
        "project_path": context.project_path,
        "event_count": len(events),
        "session_count": len({e.session_id for e in events}),
        "agent_count": len({e.agent_id for e in events if e.agent_id}),
        "latest_event_at": latest_event_at,
        "active_lock_count": active_locks,
        "pending_approval_count": pending_approvals,
    }


def _tasks_graph(context: BrainContext) -> dict[str, Any]:
    project = context.repository.get_project_by_path(context.project_path)
    if project is None:
        return {**_ERROR_RESPONSE, "error": "Project not found"}
    task_state, metrics = load_task_projection(
        context,
        project_id=project.id,
        batch_size=5000,
    )
    return {
        "ok": True,
        "task_view": task_state,
        "agent_state": metrics,
    }


def _git_fingerprint(context: BrainContext) -> dict[str, Any]:
    baseline = context.git_baseline
    if baseline is None:
        try:
            from allbrain.domains.memory.gitbrain.parser import GitBrain

            fp = GitBrain(context.project_path).build_fingerprint()
            if fp.get("is_repo"):
                baseline = fp
                context.git_baseline = baseline
        except Exception:
            baseline = None
    if baseline is None:
        return {
            "ok": True,
            "fingerprint": None,
            "message": "No git fingerprint available",
        }
    return {
        "ok": True,
        "fingerprint": baseline,
    }


def _session_summary(context: BrainContext, session_id: int) -> dict[str, Any]:
    project = context.repository.get_project_by_path(context.project_path)
    if project is None:
        return {**_ERROR_RESPONSE, "error": "Project not found"}
    with open_session(context.repository.engine) as db:
        session = context.repository.get_session(db, session_id)
        if session is None or session.project_id != project.id:
            return {**_ERROR_RESPONSE, "error": "Session not found"}
        agent_name = session.agent_name
        status = session.status
    events = [
        e
        for e in context.repository.list_visible_events(
            project_path=context.project_path,
            limit=5000,
            exclude_unsafe_summaries=True,
        )
        if e.session_id == session_id
    ]
    summary_data: dict[str, Any] = {}
    summary_event = next(
        (e for e in events if e.type == "session_summary" and isinstance(e.payload, dict)),
        None,
    )
    if summary_event is not None and isinstance(summary_event.payload, dict):
        sp = summary_event.payload
        summary_data = {
            "goals": sp.get("goals", []),
            "files": sp.get("files", []),
            "errors": sp.get("errors", []),
            "task_ids": sp.get("task_ids", []),
            "close_reason": sp.get("close_reason"),
        }
    return {
        "ok": True,
        "session_id": session_id,
        "agent_name": agent_name,
        "status": status,
        "event_count": len(events),
        "event_types": sorted({e.type for e in events}),
        **summary_data,
    }


def _event_by_id(context: BrainContext, event_id: str) -> dict[str, Any]:
    project = context.repository.get_project_by_path(context.project_path)
    if project is None:
        return {**_ERROR_RESPONSE, "error": "Event not found"}
    event = context.repository.get_event(event_id)
    if event is None or event.project_id != project.id:
        return {**_ERROR_RESPONSE, "error": "Event not found"}
    if event.quarantined and event.id not in context.repository.get_promoted_event_ids(
        project_path=context.project_path
    ):
        return {**_ERROR_RESPONSE, "error": "Event not found"}
    return {
        "ok": True,
        "id": event.id,
        "project_id": event.project_id,
        "session_id": event.session_id,
        "agent_id": event.agent_id,
        "type": event.type,
        "source": event.source,
        # Defense-in-depth: re-sanitize the persisted payload before it is
        # surfaced through the resource endpoint, so any secret that slipped
        # past the storage-layer redaction cannot leak to clients.
        "payload": sanitize_payload(event.payload),
        "created_at": event.created_at,
    }


_EVENT_GROUPS: dict[str, list[dict[str, Any]]] = {
    "lifecycle": [
        {
            "type": "session_started",
            "description": "Session initialized for an agent",
            "recommended_payload": ["session_id", "agent", "client_name", "git"],
        },
        {
            "type": "session_summary",
            "description": "Structured session retrospective and outcome",
            "recommended_payload": [
                "session_id",
                "status",
                "goals",
                "task_ids",
                "files",
                "errors",
                "close_reason",
            ],
        },
        {
            "type": "snapshot_created",
            "description": "Point-in-time state checkpoint",
            "recommended_payload": ["snapshot_id", "event_cursor"],
        },
    ],
    "tasks": [
        {
            "type": "task_created",
            "description": "New task registered in the orchestrator",
            "recommended_payload": ["task_id", "goal", "kind", "priority", "related_files"],
        },
        {
            "type": "task_started",
            "description": "Agent claimed or began working on a task",
            "recommended_payload": ["task_id", "owner", "started_at"],
        },
        {
            "type": "task_completed",
            "description": "Task successfully finished",
            "recommended_payload": ["task_id", "outcome", "files_modified"],
        },
        {
            "type": "task_blocked",
            "description": "Task progress blocked on dependency or resource",
            "recommended_payload": ["task_id", "reason", "blocked_on"],
        },
        {
            "type": "task_failed",
            "description": "Task attempt ended in failure",
            "recommended_payload": ["task_id", "error", "error_type"],
        },
        {
            "type": "handoff_created",
            "description": "Task handed off from one agent to another",
            "recommended_payload": ["task_id", "from_agent", "to_agent", "summary", "notes"],
        },
    ],
    "collaboration": [
        {
            "type": "file_modified",
            "description": "File added, modified, or deleted",
            "recommended_payload": ["file_path", "change_kind", "attribution"],
        },
        {
            "type": "path_locked",
            "description": "Path lock acquired by an agent",
            "recommended_payload": ["paths", "owner_agent", "ttl_seconds"],
        },
        {
            "type": "agent_message",
            "description": "Direct or broadcast agent-to-agent message",
            "recommended_payload": ["from_agent", "to_agent", "channel", "body"],
        },
        {
            "type": "approval_checkpoint",
            "description": "Action awaiting human or coordinator review",
            "recommended_payload": ["action", "summary", "requested_by"],
        },
    ],
    "memory_and_knowledge": [
        {
            "type": "memory_created",
            "description": "Durable knowledge record stored via remember",
            "recommended_payload": ["memory_id", "kind", "title", "content", "scope", "importance"],
        },
        {
            "type": "knowledge_relation_asserted",
            "description": "Edge asserted in the knowledge graph",
            "recommended_payload": ["source", "target", "relation"],
        },
    ],
}

_REMEMBER_KINDS: list[str] = [
    "decision",
    "gotcha",
    "bug_root_cause",
    "convention",
    "preference",
    "rejected_alternative",
    "fact",
]

_SCOPES: list[str] = ["project", "global"]


def _events_schema() -> dict[str, Any]:
    return {
        "ok": True,
        "event_groups": _EVENT_GROUPS,
        "remember_kinds": _REMEMBER_KINDS,
        "scopes": _SCOPES,
    }


def register_resources(mcp: Any, context: BrainContext) -> None:
    @mcp.resource("project://resume")
    def project_resume() -> str:
        return _json(_project_resume(context))

    @mcp.resource("tasks://graph")
    def tasks_graph() -> str:
        return _json(_tasks_graph(context))

    @mcp.resource("git://fingerprint")
    def git_fingerprint() -> str:
        return _json(_git_fingerprint(context))

    @mcp.resource("session://{session_id}/summary")
    def session_summary(session_id: int) -> str:
        return _json(_session_summary(context, session_id))

    @mcp.resource("event://{event_id}")
    def event_by_id(event_id: str) -> str:
        return _json(_event_by_id(context, event_id))

    @mcp.resource("allbrain://schema/events")
    def events_schema() -> str:
        return _json(_events_schema())
