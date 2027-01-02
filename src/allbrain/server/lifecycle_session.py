from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from allbrain.events import EventType
from allbrain.models.entities import Session, utc_now
from allbrain.models.session_summary import build_session_summary
from allbrain.server.constants import CLAUDE_HOOK_STALE_AFTER_SECONDS, STALE_AFTER_SECONDS
from allbrain.server.context import BrainContext, GitState

logger = logging.getLogger(__name__)

_SESSION_START_ATTEMPTS = 5


def _active_git_state(context: BrainContext) -> tuple[Session | None, Any, bool]:
    with context._session_lock:
        session = context._active_session
        if session is None or session.status != "active" or session.id is None:
            return None, None, False
        state = context._git_state
        if state.session_id != session.id:
            state = GitState(session.id)
            context._git_state = state
        return session, state, state.started


def _write_session_started(context: BrainContext, session: Session, state: Any) -> bool:
    from allbrain.domains.memory.gitbrain.parser import GitBrain, fingerprint_is_complete, git_time_budget

    with git_time_budget():
        git_baseline = GitBrain(context.project_path).build_fingerprint()
    complete = fingerprint_is_complete(git_baseline)
    real_branch = git_baseline.get("branch") if isinstance(git_baseline, dict) else None
    effective_branch = str(real_branch) if real_branch else None
    with context._session_lock:
        if context._git_state is not state or context._active_session is not session:
            return False
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id or 0,
        type=EventType.SESSION_STARTED.value,
        source="allbrain",
        payload={
            "session_id": session.id,
            "agent": context.agent_name,
            "client_name": context.client_name,
            "client_version": context.client_version,
            "server_instance_id": context.server_instance_id,
            "git": git_baseline,
        },
        agent_id=context.agent_name,
        branch=effective_branch,
    )
    with context._session_lock:
        if context._git_state is not state or context._active_session is not session:
            return False
        if complete:
            state.baseline = git_baseline
        state.started = True
        return True


def ensure_session_started(context: BrainContext) -> Session:
    for _ in range(_SESSION_START_ATTEMPTS):
        context.ensure_active_session()
        session, state, started = _active_git_state(context)
        if session is None:
            continue
        if started:
            return session
        with context._session_init_lock:
            context.ensure_active_session()
            session, state, started = _active_git_state(context)
            if session is None:
                continue
            if started:
                return session
            if _write_session_started(context, session, state):
                return session
    raise RuntimeError("Active session kept changing while starting")


def _build_summary(
    context: BrainContext,
    session: Session,
    events: list[Any],
    *,
    status: str,
    reason: str,
    git: dict[str, Any] | None,
    ended_at: datetime,
    project_path: str | None = None,
) -> dict[str, Any] | None:
    try:
        return build_session_summary(
            session,
            events,
            status=status,
            reason=reason,
            git=git,
            ended_at=ended_at,
            promoted_ids=context.repository.get_promoted_event_ids(project_path=project_path or context.project_path),
        )
    except Exception:
        logger.exception("Session summary could not be built for session %s", session.id)
        return None


def _active_session_state(context: BrainContext) -> tuple[Session | None, Any]:
    with context._session_lock:
        session = context.active_session
        if session is None or session.id is None or session.status != "active":
            return session, None
        return session, context._git_state


def _adopt_session(context: BrainContext, state: Any, session: Session) -> None:
    with context._session_lock:
        if context._git_state is state:
            context.active_session = session


def _finalize_git_checkpoint(context: BrainContext, session: Session, status: str) -> dict[str, Any]:
    try:
        return record_git_changes(
            context,
            session,
            confidence="low" if status == "stale" else "medium",
        )
    except Exception:
        logger.exception("Final git checkpoint failed for session %s", session.id)
        return {}


def _finalize_summary(
    context: BrainContext,
    session: Session,
    *,
    status: str,
    reason: str,
    final_fingerprint: dict[str, Any],
    ended_at: datetime,
) -> dict[str, Any] | None:
    try:
        events = context.repository.list_session_events(session.id or 0)
        if any(event.type == EventType.SESSION_SUMMARY.value for event in events):
            return None
        return _build_summary(
            context,
            session,
            events,
            status=status,
            reason=reason,
            git=final_fingerprint,
            ended_at=ended_at,
        )
    except Exception:
        logger.exception("Session summary could not be built for session %s", session.id)
        return None


def _snapshot_after_close(context: BrainContext) -> None:
    try:
        from allbrain.server.tools._snapshot import maybe_auto_snapshot

        maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)
    except Exception:
        logger.exception("Final snapshot check failed")


def finalize_active_session(
    context: BrainContext,
    *,
    status: str = "closed",
    reason: str = "stdio_eof",
) -> Session | None:
    with context._git_record_lock:
        session, state = _active_session_state(context)
        if state is None:
            if session is None or session.id is None:
                return None
            return session
        assert session is not None and session.id is not None
        # Another process may have reconciled this session as stale while
        # this one was hung (zombie-EOF race). The in-memory copy can still
        # read "active", so re-read the authoritative row before writing a
        # summary; a terminal row means the summary already belongs to the
        # reconciler and must not be duplicated here.
        fresh = _load_session(context, session.id)
        if fresh is not None and fresh.status != "active":
            _adopt_session(context, state, fresh)
            return fresh
        final_fingerprint = _finalize_git_checkpoint(context, session, status)
        ended_at = utc_now()
        summary = _finalize_summary(
            context,
            session,
            status=status,
            reason=reason,
            final_fingerprint=final_fingerprint,
            ended_at=ended_at,
        )
        summary_branch = final_fingerprint.get("branch") if isinstance(final_fingerprint, dict) else None
        closed, _summary_created, changed = context.repository.sessions.close_session_with_summary(
            session.id,
            status=status,
            reason=reason,
            ended_at=ended_at,
            summary=summary,
            summary_project_path=context.project_path,
            summary_agent=context.agent_name,
            summary_branch=str(summary_branch) if summary_branch else None,
            summary_source="allbrain",
        )
        if closed is not None:
            _adopt_session(context, state, closed)
            if changed:
                _snapshot_after_close(context)
        return closed


def reconcile_stale_sessions(
    context: BrainContext,
    *,
    stale_after_seconds: int = STALE_AFTER_SECONDS,
    hook_stale_after_seconds: int = CLAUDE_HOOK_STALE_AFTER_SECONDS,
) -> list[Session]:
    """Close expired active sessions of this context's project only (never other projects)."""
    now = utc_now()
    stale_before = now - timedelta(seconds=stale_after_seconds)
    hook_stale_before = now - timedelta(seconds=hook_stale_after_seconds)
    candidates = context.repository.sessions.list_expired_active_sessions(
        project_path=context.project_path,
        stale_before=stale_before,
        hook_stale_before=hook_stale_before,
    )
    reconciled: list[Session] = []
    for session in candidates:
        if session.status != "active" or session.id is None:
            continue
        project_path = _project_path_for_session(context, session)
        try:
            events = context.repository.list_session_events(session.id)
        except Exception:
            logger.exception("Session summary could not be built for session %s", session.id)
            events = None
        if events:
            ended_at = max(event.created_at for event in events)
            summary = None
            if not any(event.type == EventType.SESSION_SUMMARY.value for event in events):
                summary = _build_summary(
                    context,
                    session,
                    events,
                    status="stale",
                    reason="heartbeat_expired",
                    git={},
                    ended_at=ended_at,
                    project_path=project_path,
                )
        else:
            ended_at = session.started_at if events is not None else utc_now()
            summary = None
        closed, _summary_created, changed = context.repository.sessions.close_session_with_summary(
            session.id,
            status="stale",
            reason="heartbeat_expired",
            ended_at=ended_at,
            summary=summary,
            summary_project_path=project_path,
            summary_agent=session.agent_name,
            summary_branch=session.agent_name,
            summary_source="allbrain",
            stale_before=stale_before,
            hook_stale_before=hook_stale_before,
        )
        if changed and closed is not None:
            reconciled.append(closed)
            _detach_if_active(context, closed.id)
    return reconciled


def _detach_if_active(context: BrainContext, session_id: int | None) -> None:
    with context._session_lock:
        active = context._active_session
        if active is not None and active.id == session_id:
            context.active_session = None


def _load_git_state(context: BrainContext, session_id: int) -> tuple[Any, dict[str, Any] | None, Any] | None:
    with context._session_lock:
        active = context._active_session
        if active is None or active.id != session_id:
            return None
        state = context._git_state
        return state, state.baseline, state.recorded


def _recorded_git_keys(context: BrainContext, session_id: int, state: Any) -> set[Any] | None:
    events = context.repository.list_session_events(session_id)
    keys = {
        (event.file_path, event.payload.get("fingerprint"), event.payload.get("change_kind"))
        for event in events
        if event.type == EventType.FILE_MODIFIED.value
    }
    with context._session_lock:
        if context._git_state is not state:
            return None
        if state.recorded is None:
            state.recorded = keys
        return state.recorded


def _store_git_baseline(context: BrainContext, state: Any, fingerprint: dict[str, Any]) -> bool:
    with context._session_lock:
        if context._git_state is not state:
            return False
        state.baseline = fingerprint
        return True


def _append_git_change(
    context: BrainContext,
    session_id: int,
    state: Any,
    recorded: set[Any],
    change: dict[str, str],
    fingerprints: dict[str, str],
    branch: str | None,
    confidence: str,
) -> bool:
    path = change["path"]
    fingerprint = fingerprints.get(path, "missing")
    key = (path, fingerprint, change["change_kind"])
    with context._session_lock:
        if context._git_state is not state:
            return False
        if key in recorded:
            return True
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session_id,
        type=EventType.FILE_MODIFIED.value,
        source="git_observer",
        payload={
            "change_kind": change["change_kind"],
            "attribution": "observed",
            "confidence": confidence,
            "fingerprint": fingerprint,
            "observed_by_session": session_id,
            # Mirror the first-class event.file_path column so that
            # consumers reading only payload_json (SQL json_extract,
            # audit exports) can still attribute the file.
            "file_path": path,
        },
        file_path=path,
        agent_id=context.agent_name,
        branch=branch,
    )
    with context._session_lock:
        if context._git_state is not state:
            return False
        recorded.add(key)
        return True


def record_git_changes(
    context: BrainContext,
    session: Session,
    *,
    confidence: str = "low",
) -> dict[str, Any]:
    """Persist Git deltas observed since the previous session checkpoint."""
    from allbrain.domains.memory.gitbrain.parser import GitBrain, fingerprint_is_complete, git_time_budget

    with context._git_record_lock, git_time_budget():
        session_id = session.id
        if session_id is None:
            return {}
        loaded = _load_git_state(context, session_id)
        if loaded is None:
            return {}
        state, baseline, recorded = loaded
        if recorded is None:
            recorded = _recorded_git_keys(context, session_id, state)
            if recorded is None:
                return {}
        # Expensive I/O outside the lock: subprocess calls (~50-200ms).
        git = GitBrain(context.project_path)
        final_fingerprint = git.build_fingerprint()
        if not fingerprint_is_complete(final_fingerprint):
            return _git_record_failed(context, final_fingerprint)
        if baseline is None:
            return final_fingerprint if _store_git_baseline(context, state, final_fingerprint) else {}
        changes = git.changed_paths_between(baseline, final_fingerprint)
        if changes is None:
            return _git_record_failed(context, {**final_fingerprint, "complete": False})
        real_branch = final_fingerprint.get("branch") if isinstance(final_fingerprint, dict) else None
        branch = str(real_branch) if real_branch else None
        fingerprints = dict(final_fingerprint.get("files") or {})
        for change in changes:
            if not _append_git_change(context, session_id, state, recorded, change, fingerprints, branch, confidence):
                return {}
        if not _store_git_baseline(context, state, final_fingerprint):
            return {}
        return final_fingerprint


def _git_record_failed(context: BrainContext, fingerprint: dict[str, Any]) -> dict[str, Any]:
    count, should_log = context.note_failure("record_git_changes")
    if should_log:
        logger.warning("git changes not recorded: git did not answer completely, failures=%d", count)
    return fingerprint


def _project_path_for_session(context: BrainContext, session: Session) -> str:
    from allbrain.models.entities import Project
    from allbrain.storage.database import open_session

    with open_session(context.repository.engine) as db:
        project = db.get(Project, session.project_id)
        return project.canonical_project_path if project is not None else context.project_path


def _load_session(context: BrainContext, session_id: int) -> Session | None:
    """Re-read a session row from the database (authoritative cross-process state)."""
    from allbrain.storage.database import open_session

    with open_session(context.repository.engine) as db:
        return db.get(Session, session_id)
