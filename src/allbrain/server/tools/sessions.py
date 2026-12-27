from __future__ import annotations

import logging
from collections import Counter
from contextlib import suppress
from datetime import datetime, timedelta
from typing import Any

from allbrain.events import EventType
from allbrain.models.entities import Session, utc_now
from allbrain.models.schemas import ToolResult, UserInputError
from allbrain.models.session_summary import build_session_summary
from allbrain.server.constants import EMPTY_SESSION_TTL_HOURS
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools._tasks import whole_number
from allbrain.server.tools.decorators import handle_tool_errors

logger = logging.getLogger(__name__)


def build_session_report(
    context: BrainContext, *, limit: int = 150, include_empty: bool = False, detail_limit: int = 20
) -> dict[str, Any]:
    if limit < 1 or limit > 5000:
        raise UserInputError("limit must be between 1 and 5000")
    if detail_limit < 0 or detail_limit > 500:
        raise UserInputError("detail_limit must be between 0 and 500")
    candidates = context.repository.list_sessions(project_path=context.project_path, limit=5000)
    if not include_empty:
        candidates = [session for session in candidates if session.status != "empty"]
    sessions = candidates[:limit]
    agents = Counter(session.agent_name for session in sessions)
    statuses = Counter(session.status for session in sessions)
    coverage = 0
    details: list[dict[str, Any]] = []
    previous_by_agent: dict[str, datetime] = {}
    rapid_reconnects = 0
    for session in reversed(sessions):
        previous = previous_by_agent.get(session.agent_name)
        if previous is not None and (session.started_at - previous).total_seconds() < 60:
            rapid_reconnects += 1
        previous_by_agent[session.agent_name] = session.started_at
    session_ids = [session.id or 0 for session in sessions]
    counts = context.repository.session_event_counts(session_ids)
    summaries = context.repository.latest_session_summaries(
        session_ids, promoted_ids=context.repository.get_promoted_event_ids(project_path=context.project_path)
    )
    for session in sessions:
        session_id = session.id or 0
        if counts.get(session_id):
            coverage += 1
        if len(details) >= detail_limit:
            continue
        summary_event = summaries.get(session_id)
        details.append(
            {
                "session_id": session.id,
                "agent": session.agent_name,
                "client_name": session.client_name,
                "status": session.status,
                "started_at": session.started_at.isoformat(),
                "ended_at": session.ended_at.isoformat() if session.ended_at else None,
                "close_reason": session.close_reason,
                "event_count": counts.get(session_id, 0),
                "summary": summary_event.payload if summary_event is not None else None,
            }
        )
    return {
        "session_count": len(sessions),
        "eventful_sessions": coverage,
        "empty_event_sessions": len(sessions) - coverage,
        "event_coverage_rate": round(coverage / len(sessions), 6) if sessions else 0.0,
        "agents": dict(sorted(agents.items())),
        "statuses": dict(sorted(statuses.items())),
        "rapid_reconnects_under_60s": rapid_reconnects,
        "snapshot_count": context.repository.count_snapshots(project_path=context.project_path),
        "queue_states": context.repository.queue_state_counts(project_path=context.project_path),
        "details": details,
    }


@handle_tool_errors
def summarize_sessions_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    bound_session_id = bind_session_id(context, None)
    raw_limit = kwargs.get("limit")
    limit = 150 if raw_limit is None or raw_limit == "" else whole_number(raw_limit, "limit")
    include_empty = bool(kwargs.get("include_empty", False))
    detail_limit = int(kwargs.get("detail_limit", 20) or 0)
    report = build_session_report(context, limit=limit, include_empty=include_empty, detail_limit=detail_limit)
    audit_tool_call(
        context,
        tool_name="summarize_sessions",
        tool_args={"limit": limit, "include_empty": include_empty, "detail_limit": detail_limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=report)


def _load_project_session(context: BrainContext, session_id: int) -> Session | None:
    """Return the Session if *session_id* exists and belongs to the bound project."""
    from allbrain.storage.database import open_session

    project = context.repository.get_project_by_path(context.project_path)
    if project is None:
        return None
    with open_session(context.repository.engine) as db:
        session = context.repository.get_session(db, session_id)
    if session is None or session.project_id != project.id:
        return None
    return session


def _verify_project_session(context: BrainContext, session_id: int) -> bool:
    """Return True if *session_id* exists and belongs to the bound project."""
    return _load_project_session(context, session_id) is not None


def _ensure_session_summary_before_close(
    context: BrainContext,
    session: Session,
    *,
    reason: str,
    ended_at: datetime,
) -> bool:
    """Append a deterministic SESSION_SUMMARY if the active session does not have one yet."""
    if session.status != "active" or session.id is None:
        return False
    events = context.repository.list_session_events(session.id)
    if any(event.type == EventType.SESSION_SUMMARY.value for event in events):
        return False
    summary = build_session_summary(
        session,
        events,
        status="closed",
        reason=reason,
        git={},
        ended_at=ended_at,
        promoted_ids=context.repository.get_promoted_event_ids(project_path=context.project_path),
    )
    agent = session.agent_name or context.agent_name
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type=EventType.SESSION_SUMMARY.value,
        source="allbrain",
        payload=summary,
        agent_id=agent,
        branch=agent,
        importance=3,
    )
    return True


@handle_tool_errors
def close_session_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Manually close an active session."""
    session_id = kwargs.get("session_id")
    if session_id is None:
        raise UserInputError("session_id is required")
    if isinstance(session_id, bool):
        raise UserInputError("session_id must be an integer")
    try:
        session_id = int(session_id)
    except (TypeError, ValueError) as exc:
        raise UserInputError("session_id must be an integer") from exc
    reason = str(kwargs.get("reason", "manual"))
    if "\x00" in reason:
        raise UserInputError("null byte (\\x00) is not allowed in input")
    session = _load_project_session(context, session_id)
    if session is None:
        return ToolResult(ok=False, error=f"Session {session_id} not found")
    ended_at = utc_now()
    summary_created = _ensure_session_summary_before_close(
        context,
        session,
        reason=reason,
        ended_at=ended_at,
    )
    closed = context.repository.close_session(session_id, status="closed", reason=reason, ended_at=ended_at)
    if closed is None:
        return ToolResult(ok=False, error=f"Session {session_id} not found")
    with suppress(UserInputError):
        audit_tool_call(
            context,
            tool_name="close_session",
            tool_args={"session_id": session_id, "reason": reason},
            session_id=bind_session_id(context, None),
        )
    # If this process was using the closed session, detach it so the next
    # tool call starts a fresh session instead of writing into a terminal row.
    with context._session_lock:
        if context._active_session is not None and context._active_session.id == session_id:
            context.active_session = None
    return ToolResult(
        ok=True,
        data={
            "session_id": closed.id,
            "status": closed.status,
            "ended_at": closed.ended_at.isoformat() if closed.ended_at else None,
            "summary_created": summary_created,
        },
    )


@handle_tool_errors
def cleanup_stale_sessions_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Reconcile stale sessions and delete old empty ones."""
    from allbrain.server.lifecycle import reconcile_stale_sessions

    reconciled = reconcile_stale_sessions(context)
    before = utc_now() - timedelta(hours=EMPTY_SESSION_TTL_HOURS)
    deleted = context.repository.cleanup_empty_sessions(project_path=context.project_path, before=before)
    context.record_cleanup_run(len(reconciled), deleted)
    if deleted:
        logger.info("Cleaned up %d empty session(s)", deleted)
    with suppress(UserInputError):
        audit_tool_call(
            context,
            tool_name="cleanup_stale_sessions",
            tool_args={"reconciled": len(reconciled), "deleted": deleted},
            session_id=bind_session_id(context, None),
        )
    return ToolResult(ok=True, data={"reconciled": len(reconciled), "deleted": deleted})


def register_tools(mcp, context: BrainContext) -> None:

    @mcp.tool
    def summarize_sessions(limit: int = 150, include_empty: bool = False, detail_limit: int = 20) -> dict[str, Any]:
        """Summarize recent agent sessions for observability and debugging.

        Use this to analyze agent activity, detect rapid reconnects, and monitor
        session health across the project. Useful for operational oversight.

        Side effects: Read-only operation; no data is modified.

        Args:
            limit: Maximum number of sessions to include (default 150).
            include_empty: Whether to include empty sessions in the report (default False).
            detail_limit: Maximum number of session details to return (default 20).

        Returns:
            Session report with session_count, eventful_sessions, event_coverage_rate,
            agent activity breakdown, rapid_reconnects count, and session details.
        """
        return summarize_sessions_impl(
            context, limit=limit, include_empty=include_empty, detail_limit=detail_limit
        ).model_dump(mode="json")

    @mcp.tool
    def close_session(session_id: int, reason: str = "manual") -> dict[str, Any]:
        """Manually close an active session with a reason.

        Use this to explicitly end a session when an agent is done working.
        Sessions are also auto-closed based on timeout policies.

        Side effects: Marks the session as closed and records the close reason.
        Creates a SESSION_CLOSED event in the event log.

        Args:
            session_id: ID of the session to close (must be currently active).
            reason: Reason for closing (default "manual"). Other values include
                "timeout", "error", "completed", etc.

        Returns:
            Closed session info with session_id, status, and ended_at timestamp.
        """
        return close_session_impl(context, session_id=session_id, reason=reason).model_dump(mode="json")

    @mcp.tool
    def cleanup_stale_sessions() -> dict[str, Any]:
        """Clean up stale/expired sessions and delete old empty ones.

        Use this for maintenance to remove abandoned sessions and reclaim storage.
        Empty sessions with no events are automatically deleted if older than
        EMPTY_SESSION_TTL_HOURS.

        Side effects: Deletes stale sessions from the database. This is a write operation.

        Returns:
            Count of reconciled sessions and number of deleted empty sessions.
        """
        return cleanup_stale_sessions_impl(context).model_dump(mode="json")
