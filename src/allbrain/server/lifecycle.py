from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from functools import partial

import anyio
from sqlalchemy.engine import Engine
from sqlmodel import col, select

from allbrain.models.entities import (
    PathLockRecord,
    QueueItemRecord,
    Session,
    WorkerHeartbeatRecord,
    WorkerLeaseRecord,
    utc_now,
)
from allbrain.server.constants import (
    EMPTY_SESSION_TTL_HOURS,
    HEARTBEAT_INTERVAL_SECONDS,
    LEASE_EXPIRY_GRACE_SECONDS,
    SESSION_CLEANUP_INTERVAL_SECONDS,
    STALE_SESSION_CLOSE_TTL_SECONDS,
    WORKER_LIVENESS_SECONDS,
)
from allbrain.server.context import BrainContext
from allbrain.server.lifecycle_middleware import AllBrainMiddleware  # noqa: F401
from allbrain.server.lifecycle_session import (
    build_session_summary,  # noqa: F401
    ensure_session_started,  # noqa: F401
    finalize_active_session,  # noqa: F401
    reconcile_stale_sessions,  # noqa: F401
    record_git_changes,  # noqa: F401
)
from allbrain.server.queueing import QueueCoordinator
from allbrain.storage.database import open_write_session

logger = logging.getLogger(__name__)


def create_lifespan(context: BrainContext):
    @asynccontextmanager
    async def lifespan(_server):
        # FastMCP may enter and exit its lifespan context from different asyncio
        # tasks. AnyIO task groups require both operations in the same task and
        # raise a cancel-scope RuntimeError during otherwise clean stdio EOF.
        background = [
            asyncio.create_task(_heartbeat_loop(context)),
            asyncio.create_task(_cleanup_loop(context)),
        ]
        try:
            yield {"brain_context": context}
        except Exception:
            try:
                finalize_active_session(context, status="failed", reason="server_error")
            except Exception:
                logger.exception("Failed-session finalization failed")
            raise
        else:
            try:
                finalize_active_session(context, status="closed", reason="stdio_eof")
            except Exception:
                logger.exception("Session finalization failed")
        finally:
            for task in background:
                task.cancel()
            for task in background:
                with suppress(asyncio.CancelledError):
                    await task

    return lifespan


async def _heartbeat_loop(context: BrainContext) -> None:
    while True:
        await anyio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        # Acquire the lock once for atomic session+id read (avoid TOCTOU).
        with context._session_lock:
            session = context._active_session
            session_id = session.id if session is not None else None
        if session_id is None:
            continue
        try:
            # Touch first: it returns the authoritative stored row, so a
            # session reconciled by another process (or closed manually) is
            # detected before we write any more state against it.
            touched = await anyio.to_thread.run_sync(context.repository.touch_session, session_id)
        except Exception:
            logger.exception("Session heartbeat failed")
            continue
        if touched is None or touched.status != "active":
            # The row is terminal (stale/closed/empty) or gone. Stop
            # heartbeating it, skip git-change recording, and detach it so
            # the next tool call starts a fresh session instead of writing
            # events into a dead one (zombie-session defense).
            logger.warning(
                "Session %s no longer active (status=%s); detaching",
                session_id,
                getattr(touched, "status", "missing"),
            )
            with context._session_lock:
                if context._active_session is not None and context._active_session.id == session_id:
                    context.active_session = None
            continue
        try:
            await anyio.to_thread.run_sync(record_git_changes, context, touched)
        except Exception:
            logger.exception("Session heartbeat failed")


async def _cleanup_loop(context: BrainContext) -> None:
    """Periodically reconcile stale sessions and delete old empty ones."""
    last_wake = time.time()
    while True:
        await anyio.sleep(SESSION_CLEANUP_INTERVAL_SECONDS)
        now = time.time()
        overslept = now - last_wake > SESSION_CLEANUP_INTERVAL_SECONDS + 2 * HEARTBEAT_INTERVAL_SECONDS
        last_wake = now
        reconciled_count = 0
        deleted = 0
        if overslept:
            # Woke far later than scheduled: the host was suspended (laptop
            # sleep). Every live session's heartbeat is old at this instant,
            # so reconciling now would mark live sessions stale. Skip one
            # round; heartbeats catch up before the next run.
            # Worker heartbeats are just as old, so leases and locks wait as well.
            logger.info("Host suspend detected; skipping stale-session reconciliation this round")
        else:
            try:
                reconciled = await anyio.to_thread.run_sync(reconcile_stale_sessions, context)
                reconciled_count = len(reconciled)
                if reconciled:
                    logger.info("Reconciled %d stale session(s)", len(reconciled))
            except Exception:
                logger.exception("Session reconciliation failed")
        try:
            from allbrain.models.entities import utc_now

            before = utc_now() - timedelta(hours=EMPTY_SESSION_TTL_HOURS)
            deleted = await anyio.to_thread.run_sync(
                partial(
                    context.repository.cleanup_empty_sessions,
                    project_path=context.project_path,
                    before=before,
                )
            )
            if deleted:
                logger.info("Cleaned up %d empty session(s)", deleted)
        except Exception:
            logger.exception("Empty session cleanup failed")
        try:
            engine = getattr(context.repository, "engine", None)
            if engine is not None and not overslept:
                # This project first: that way the event log learns about it as well.
                await anyio.to_thread.run_sync(
                    partial(QueueCoordinator(context).recover_expired, grace_seconds=LEASE_EXPIRY_GRACE_SECONDS)
                )
                reaped = await anyio.to_thread.run_sync(_sweep_expired_state, engine)
                if any(reaped.values()):
                    logger.info("Reaped stale state: %s", reaped)
        except Exception:
            logger.exception("Stale state sweep failed")
        try:
            context.record_cleanup_run(reconciled_count, deleted)
        except Exception:
            logger.exception("Cleanup bookkeeping failed")


def _expire_worker_leases(db, *, stamp, reclaim_limit, liveness_limit, max_attempts):
    """Release expired worker leases and requeue their leased queue items.

    Safe to run concurrently: every mutation is a conditional update on a
    committed row, so two servers never reclaim the same row, and a second
    sweep is a no-op. A lease is reclaimed only when it is past its TTL by
    more than the grace buffer and its worker shows no recent heartbeat.
    """
    live_workers = set(
        db.exec(
            select(WorkerHeartbeatRecord.worker_id).where(col(WorkerHeartbeatRecord.last_seen_at) > liveness_limit)
        ).all()
    )
    expired = 0
    requeued = 0
    for lease in db.exec(
        select(WorkerLeaseRecord).where(
            WorkerLeaseRecord.state == "active",
            col(WorkerLeaseRecord.expires_at) <= reclaim_limit,
        )
    ).all():
        if lease.worker_id in live_workers:
            continue
        lease.state = "expired"
        lease.released_at = stamp
        db.add(lease)
        expired += 1
        record = db.get(QueueItemRecord, lease.queue_item_id)
        if record is None or record.state != "leased" or record.lease_id != lease.id:
            continue
        if record.lease_expires_at is not None:
            expires = record.lease_expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires > stamp:
                continue
        record.state = "queued" if record.attempts < max_attempts else "failed"
        record.lease_id = None
        record.leased_by = None
        record.lease_expires_at = None
        record.updated_at = stamp
        db.add(record)
        requeued += 1
    return expired, requeued


def _expire_path_locks(db, *, stamp):
    """Release unreleased path locks past their TTL."""
    expired = 0
    for lock in db.exec(
        select(PathLockRecord).where(
            col(PathLockRecord.released_at).is_(None),
            col(PathLockRecord.expires_at) <= stamp,
        )
    ).all():
        lock.released_at = stamp
        db.add(lock)
        expired += 1
    return expired


def _close_stale_sessions(db, *, cutoff):
    """Close long-stale sessions."""
    closed = 0
    for session in db.exec(select(Session).where(Session.status == "stale")).all():
        mark = session.ended_at or session.last_heartbeat_at or session.started_at
        if mark is None:
            continue
        comparable = mark if mark.tzinfo is not None else mark.replace(tzinfo=UTC)
        if comparable < cutoff:
            session.status = "closed"
            db.add(session)
            closed += 1
    return closed


def _sweep_expired_state(
    engine: Engine,
    *,
    now: datetime | None = None,
    max_attempts: int = 3,
    stale_ttl_seconds: int = STALE_SESSION_CLOSE_TTL_SECONDS,
) -> dict[str, int]:
    """Release expired leases/locks and close long-stale sessions in one write txn."""
    stamp = now or utc_now()
    reclaim_limit = stamp - timedelta(seconds=LEASE_EXPIRY_GRACE_SECONDS)
    liveness_limit = stamp - timedelta(seconds=WORKER_LIVENESS_SECONDS)
    cutoff = stamp - timedelta(seconds=stale_ttl_seconds)
    counts = {"leases_expired": 0, "items_requeued": 0, "locks_expired": 0, "sessions_closed": 0}
    with open_write_session(engine) as db:
        counts["leases_expired"], counts["items_requeued"] = _expire_worker_leases(
            db, stamp=stamp, reclaim_limit=reclaim_limit, liveness_limit=liveness_limit, max_attempts=max_attempts
        )
        counts["locks_expired"] = _expire_path_locks(db, stamp=stamp)
        counts["sessions_closed"] = _close_stale_sessions(db, cutoff=cutoff)
    return counts
