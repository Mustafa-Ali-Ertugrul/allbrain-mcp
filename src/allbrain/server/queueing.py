from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select
from uuid6 import uuid7

from allbrain.events import EventType
from allbrain.models.entities import PathLockRecord, QueueItemRecord, WorkerLeaseRecord, utc_now
from allbrain.models.schemas import UserInputError
from allbrain.security.redaction import sanitize_payload
from allbrain.server.context import BrainContext
from allbrain.server.tools.projections import has_actionable_goal, queue_task_retired
from allbrain.storage._json import dumps as _dumps_json
from allbrain.storage._json import loads as _loads_json
from allbrain.storage.database import open_session, open_write_session, read_session

_NEVER_QUEUED_HINT = ", or save_event task_completed if the task was never queued"


def _current_project_id(context: BrainContext, session: Session | None = None) -> int | None:
    """Resolve the current project id, or ``None`` when it does not exist.

    ``None`` is the fail-closed signal: queue reads, recovery, and lease
    operations treat an unresolvable project as "no eligible rows" rather
    than falling back to an unscoped scan.
    """
    project = context.repository.get_project_by_path(context.project_path, _session=session)
    return project.id if project is not None else None


def _write_session(context: BrainContext, session: Session | None) -> AbstractContextManager[Session]:
    """Join the caller's write transaction, or open one that commits at the end of the block."""
    return nullcontext(session) if session is not None else open_write_session(context.repository.engine)


def _session_id_for_write(
    context: BrainContext, session: Session | None, explicit: int | None, operation: str
) -> int | None:
    """Resolve the event session before a transaction opens, never from inside the write lock."""
    if session is not None:
        if explicit is None:
            raise ValueError(f"session id is required when {operation} joins a transaction")
        return explicit
    return explicit if explicit is not None else context.active_session_id


def _find_existing_queue_item(db, key: str, project_id: int) -> QueueItemRecord | None:
    existing = db.exec(select(QueueItemRecord).where(QueueItemRecord.idempotency_key == key)).first()
    if existing is not None and existing.project_id == project_id and existing.state != "deleted":
        return existing
    return None


def _free_deleted_idempotency_key(db, key: str, project_id: int) -> None:
    """Move a deleted row off *key* so a recreated task can be enqueued under the same key."""
    deleted = db.exec(
        select(QueueItemRecord).where(
            QueueItemRecord.idempotency_key == key,
            QueueItemRecord.project_id == project_id,
            QueueItemRecord.state == "deleted",
        )
    ).first()
    if deleted is not None:
        deleted.idempotency_key = f"{key}:deleted:{deleted.id}"
        db.add(deleted)
        db.flush()


class QueueManager:
    """Handles enqueue operations and idempotency."""

    def __init__(self, context: BrainContext, *, max_attempts: int = 3):
        self.context = context
        self.max_attempts = max_attempts

    def enqueue_pipeline_result(self, result: dict[str, Any]) -> dict[str, Any]:
        scheduler = result.get("scheduler") or {}
        assignment = scheduler.get("assignment") or {}
        decomposition = result.get("decomposition") or {}
        objective = result.get("objective") or {}
        task_id = str(scheduler.get("summary", {}).get("task_id") or decomposition.get("task_id") or result["run_id"])
        node_id = str(decomposition.get("node_id") or task_id)
        agent_id = str(assignment.get("agent_id") or objective.get("agent_id") or "unknown")
        workflow_id = str(result.get("run_id") or task_id)
        goal = objective.get("goal") or objective.get("description") or decomposition.get("goal") or task_id
        return self.enqueue_task(
            task_id=task_id,
            goal=str(goal),
            kind=str(objective.get("kind") or "implementation"),
            priority=int(objective.get("priority", 3) or 3),
            agent_id=agent_id,
            workflow_id=workflow_id,
            node_id=node_id,
            metadata={"pipeline_run_id": workflow_id},
            idempotency_prefix="pipeline",
        )

    def enqueue_task(
        self,
        *,
        task_id: str,
        goal: str,
        agent_id: str,
        kind: str = "implementation",
        priority: int = 3,
        workflow_id: str | None = None,
        node_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_prefix: str = "task",
        _session: Session | None = None,
        _session_id: int | None = None,
    ) -> dict[str, Any]:
        """Enqueue a worker-claimable item scoped to *agent_id* and the current project.

        New rows always carry the current project id; legacy rows without a
        project scope are never returned from the idempotency lookup.
        """
        if not task_id or not agent_id:
            raise ValueError("task_id and agent_id are required")
        session_id = _session_id_for_write(self.context, _session, _session_id, "enqueue_task")
        project_id = _current_project_id(self.context, _session)
        if project_id is None:
            raise ValueError("project does not exist")
        resolved_workflow = str(workflow_id or task_id)
        resolved_node = str(node_id or task_id)
        meta = dict(metadata or {})
        payload = {
            "node": {
                "node_id": resolved_node,
                "task_id": task_id,
                "goal": str(goal),
                "kind": str(kind or "implementation"),
                "status": "pending",
                "agent_id": agent_id,
                "priority": int(priority or 3),
                "parent_id": None,
                "depth": 0,
                "result": None,
                "retry_count": 0,
                "max_retries": self.max_attempts,
                "metadata": meta,
            },
            "agent_id": agent_id,
            "workflow_id": resolved_workflow,
            "enqueued_at": utc_now().isoformat(),
            "parent_results": {},
            "metadata": meta,
        }
        key = f"{idempotency_prefix}:p{project_id}:{resolved_workflow}:{task_id}:{agent_id}"
        try:
            with _write_session(self.context, _session) as db:
                existing = _find_existing_queue_item(db, key, project_id)
                if existing is not None:
                    return _record_data(existing)
                _free_deleted_idempotency_key(db, key, project_id)
                record = QueueItemRecord(
                    id=str(uuid7()),
                    project_id=project_id,
                    idempotency_key=key,
                    workflow_id=resolved_workflow,
                    task_id=task_id,
                    node_id=resolved_node,
                    agent_id=agent_id,
                    state="queued",
                    payload_json=_dumps_json(sanitize_payload(payload)),
                )
                db.add(record)
                _event(
                    self.context,
                    db,
                    EventType.QUEUE_ITEM_ENQUEUED.value,
                    record,
                    {"queue_backend": "sqlite", "idempotency_key": key},
                    session_id=session_id,
                )
                db.flush()
                db.refresh(record)
                return _record_data(record)
        except IntegrityError:
            if _session is not None:
                raise
            with open_session(self.context.repository.engine) as db:
                existing = _find_existing_queue_item(db, key, project_id)
                if existing is not None:
                    return _record_data(existing)
                raise

    def lease_holders(self, task_id: str, *, _session: Session | None = None) -> list[str]:
        """Return the agents whose unexpired leases cover *task_id*; its steps can have different ones."""
        with read_session(self.context.repository.engine, _session) as db:
            rows = db.exec(
                select(QueueItemRecord.agent_id).where(
                    QueueItemRecord.task_id == task_id,
                    QueueItemRecord.project_id == _current_project_id(self.context, db),
                    QueueItemRecord.state == "leased",
                    col(QueueItemRecord.lease_expires_at) > utc_now(),
                )
            ).all()
            return sorted(set(rows))

    def route_queued_task(self, db, task_id: str, to_agent: str, *, session_id: int | None = None) -> None:
        """Give queue rows of an open task to its assigned agent; a running row keeps its lease."""
        now = utc_now()
        for record in self._task_rows(db, task_id, ("queued",)):
            _apply_reassignment(record, to_agent, now, None, None)
            db.add(record)
        self.reopen_task_rows(db, task_id, owner_agent=to_agent, session_id=session_id, now=now)

    def reopen_task_rows(
        self,
        db,
        task_id: str,
        *,
        owner_agent: str | None = None,
        session_id: int | None = None,
        now: datetime | None = None,
    ) -> list[QueueItemRecord]:
        """Reopen the finished rows of *task_id* in the caller's transaction.

        While another row is still open the task never ended, so its finished steps stay finished.
        """
        records = self._task_rows(db, task_id, (*_OPEN_ROW_STATES, "completed", "failed"))
        if any(record.state in _OPEN_ROW_STATES for record in records):
            return []
        return [
            record
            for record in _reopenable_rows(records)
            if self.reopen_completed_row(db, record, owner_agent=owner_agent, session_id=session_id, now=now)
        ]

    def reopen_completed_row(
        self,
        db,
        record: QueueItemRecord,
        *,
        owner_agent: str | None = None,
        session_id: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Reopen one finished row, clearing its prior attempt and lease state."""
        project_id = _current_project_id(self.context, db)
        if project_id is None or record.project_id != project_id:
            return False
        active_leases = _active_row_leases(db, record.id)
        if active_leases and session_id is None:
            raise ValueError("session id is required to release a lease while reopening a row")
        now = now or utc_now()
        values: dict[str, Any] = {
            "state": "queued",
            "attempts": 0,
            "lease_id": None,
            "leased_by": None,
            "lease_expires_at": None,
            "updated_at": now,
        }
        if owner_agent:
            values["agent_id"] = owner_agent
        updated = db.exec(
            update(QueueItemRecord)
            .where(
                QueueItemRecord.id == record.id,
                QueueItemRecord.project_id == project_id,
                col(QueueItemRecord.state).in_(("completed", "failed")),
            )
            .values(**values)
        )
        if getattr(updated, "rowcount", 0) != 1:
            return False
        db.expire(record)
        db.refresh(record)
        _set_reopened_payload(record, owner_agent)
        db.add(record)
        _release_row_leases(self.context, db, record, active_leases, now=now, session_id=session_id)
        return True

    def close_task_rows(self, db, task_id: str, *, session_id: int) -> list[dict[str, Any]]:
        """Delete queue rows and release their leases and task locks in one transaction."""
        project_id = _current_project_id(self.context, db)
        if project_id is None:
            return []
        rows = list(
            db.exec(
                select(QueueItemRecord).where(
                    QueueItemRecord.project_id == project_id,
                    QueueItemRecord.task_id == task_id,
                )
            ).all()
        )
        now = utc_now()
        closed: list[dict[str, Any]] = []
        for record in rows:
            active_leases = _active_row_leases(db, record.id)
            record.state = "deleted"
            record.lease_id = None
            record.leased_by = None
            record.lease_expires_at = None
            record.updated_at = now
            db.add(record)
            _release_row_leases(self.context, db, record, active_leases, now=now, session_id=session_id)
            closed.append(_record_data(record))
        locks = db.exec(
            select(PathLockRecord).where(
                PathLockRecord.project_id == project_id,
                PathLockRecord.task_id == task_id,
                col(PathLockRecord.released_at).is_(None),
            )
        ).all()
        for lock in locks:
            lock.released_at = now
            db.add(lock)
        return closed

    def set_queued_priority(self, db, task_id: str, priority: int) -> None:
        """Copy a changed task priority into its unfinished queue rows; claims are ordered by the row."""
        for record in self._task_rows(db, task_id, _OPEN_ROW_STATES):
            payload = _loads_json(record.payload_json)
            if isinstance(payload, dict) and isinstance(payload.get("node"), dict):
                payload["node"]["priority"] = priority
                record.payload_json = _dumps_json(sanitize_payload(payload))
                db.add(record)

    def _task_rows(self, db, task_id: str, states: tuple[str, ...]) -> list[QueueItemRecord]:
        return list(
            db.exec(
                select(QueueItemRecord).where(
                    QueueItemRecord.task_id == task_id,
                    QueueItemRecord.project_id == _current_project_id(self.context, db),
                    col(QueueItemRecord.state).in_(states),
                )
            ).all()
        )

    def reassign_task_queue_item(
        self,
        task_id: str,
        to_agent: str,
        *,
        goal: str | None = None,
        metadata_update: dict[str, Any] | None = None,
        enqueue_if_missing: bool = True,
        _session: Session | None = None,
        _session_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Release any active lease for *task_id* and requeue it for *to_agent*.

        Only rows of the current project are reassigned; rows of other
        projects and legacy NULL-project rows are left untouched.  When no
        scoped row exists and *enqueue_if_missing* is set, a fresh scoped row
        is enqueued for the current project.
        """
        if not task_id or not to_agent:
            raise ValueError("task_id and to_agent are required")
        session_id = _session_id_for_write(self.context, _session, _session_id, "reassign_task_queue_item")
        now = utc_now()
        project_id = _current_project_id(self.context, _session)
        if project_id is not None:
            with _write_session(self.context, _session) as db:
                records = list(
                    db.exec(
                        select(QueueItemRecord)
                        .where(QueueItemRecord.task_id == task_id, QueueItemRecord.project_id == project_id)
                        .order_by(col(QueueItemRecord.created_at), col(QueueItemRecord.id))
                    ).all()
                )
                live = [record for record in records if record.state != "deleted"]
                if live:
                    for record in live:
                        _release_active_leases(db, record.id, now)
                    targets = _reassign_targets(live)
                    for record in targets:
                        old_lease = record.lease_id if record.state == "leased" else None
                        _apply_reassignment(record, to_agent, now, goal, metadata_update)
                        db.add(record)
                        if old_lease and session_id is not None:
                            _event(
                                self.context,
                                db,
                                EventType.LEASE_RELEASED.value,
                                record,
                                {"lease_id": old_lease, "reassigned_to": to_agent, "queue_backend": "sqlite"},
                                session_id=session_id,
                            )
                    db.flush()
                    db.refresh(targets[-1])
                    return _record_data(targets[-1])
        if not enqueue_if_missing:
            return None
        return self.enqueue_task(
            task_id=task_id,
            goal=goal or task_id,
            agent_id=to_agent,
            workflow_id=task_id,
            metadata=_merge_metadata(None, metadata_update or {}),
            idempotency_prefix="task",
            _session=_session,
            _session_id=session_id,
        )


class QueueProcessor:
    """Handles lease lifecycle: claim, renew, complete, fail, recovery."""

    def __init__(self, context: BrainContext, *, max_attempts: int = 3):
        self.context = context
        self.max_attempts = max_attempts

    def claim(self, **kwargs: Any) -> dict[str, Any] | None:
        """Claim a queue item, or return None; see :meth:`claim_with_reason`."""
        return self.claim_with_reason(**kwargs)[0]

    def claim_with_reason(
        self,
        *,
        agent_id: str,
        server_instance_id: str,
        workflow_id: str | None = None,
        lease_ttl_seconds: int = 120,
        include_shared_pool: bool = True,
        rescue_expired: bool = True,
        task_id: str | None = None,
        record_start: bool = False,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Claim a queue item; returns ``(claimed, None)`` or ``(None, reason)``.

        When *task_id* is given the match is exact: only that task (in the
        current project) is considered, only that task's expired lease is
        rescued (and only when *rescue_expired*), and there is no fallback
        to any other task.  Without *task_id* the legacy pool claim is
        preserved, with expired-lease recovery limited to the current
        project.

        Claim eligibility is computed from a dependency snapshot
        (blocked / completed / deleted tasks) read inside the claim write
        transaction, on its connection: a second one could wait for a full
        pool while the write lock is held.  Double-claim protection is the atomic
        ``UPDATE ... WHERE state = 'queued'`` rowcount check in
        ``_try_claim_record``, which rolls back and returns ``None`` when
        another claimant already transitioned the row to ``leased``.

        *record_start* also writes ``TASK_STARTED`` in the claim transaction,
        so a failed write leaves the item queued and its attempts unspent.
        """
        if lease_ttl_seconds < 30 or lease_ttl_seconds > 3600:
            raise ValueError("lease_ttl_seconds must be between 30 and 3600")
        event_session_id = self.context.active_session_id
        event_agent_name = self.context.agent_name
        nothing = _reason("no_claimable_task", "no queued task is available to this agent")
        project_id = _current_project_id(self.context)
        if project_id is None:
            return None, nothing if task_id is None else _missing_row_reason(None)
        for _ in range(5):
            with open_write_session(self.context.repository.engine) as db:
                if task_id is None:
                    self._recover_expired(db, project_id=project_id, session_id=event_session_id)
                elif rescue_expired:
                    self._recover_expired(db, project_id=project_id, task_id=task_id, session_id=event_session_id)
                blocked_tasks, completed_tasks, deleted_tasks, task_projection = self._dependency_snapshot(_session=db)
                if task_id is not None:
                    record, reason = self._select_target_record(
                        db,
                        task_id=task_id,
                        project_id=project_id,
                        agent_id=agent_id,
                        workflow_id=workflow_id,
                        include_shared_pool=include_shared_pool,
                        rescue_expired=rescue_expired,
                        blocked_tasks=blocked_tasks,
                        completed_tasks=completed_tasks,
                        deleted_tasks=deleted_tasks,
                        task_projection=task_projection,
                    )
                else:
                    reason = nothing
                    record, selected_reason = self._select_claimable_record(
                        db,
                        project_id=project_id,
                        agent_id=agent_id,
                        workflow_id=workflow_id,
                        include_shared_pool=include_shared_pool,
                        rescue_expired=rescue_expired,
                        blocked_tasks=blocked_tasks,
                        completed_tasks=completed_tasks,
                        deleted_tasks=deleted_tasks,
                        task_projection=task_projection,
                    )
                    if selected_reason is not None:
                        reason = selected_reason
                if record is None:
                    db.commit()
                    return None, reason
                if not self._reopen_selected_record(db, record, task_projection, event_session_id):
                    continue
                claimed = self._try_claim_record(
                    db,
                    record,
                    agent_id=agent_id,
                    server_instance_id=server_instance_id,
                    lease_ttl_seconds=lease_ttl_seconds,
                    current_goal=(task_projection.get(record.task_id) or {}).get("goal"),
                    record_start=record_start,
                    event_session_id=event_session_id,
                    event_agent_name=event_agent_name,
                )
                if claimed is None:
                    continue
                return claimed, None
        return None, _reason("lost_race", "other agents claimed the work first; try again")

    def preview_claimable_tasks(
        self,
        *,
        agent_id: str,
        workflow_id: str | None = None,
        include_shared_pool: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Read-only preview of claimable queue items for the current project.

        No lease is acquired, no expired-lease recovery runs, and no events are
        written. Items whose lease expired are still recorded as ``leased`` and
        therefore do not appear here; they become claimable only after a regular
        ``claim`` recovers them (see ``_recover_expired``). This is the expired
        view: preview reflects the committed state, not a post-recovery state.
        Eligibility and ordering are reused from ``claim``. Rows without a
        proven project scope (legacy NULL project_id) are never shown.
        """
        project_id = _current_project_id(self.context)
        if project_id is None:
            return self._preview_page([], limit, {})
        blocked_tasks, completed_tasks, deleted_tasks, task_projection = self._dependency_snapshot()
        with open_session(self.context.repository.engine) as db:
            candidates = self._claimable_candidates(
                db,
                project_id=project_id,
                agent_id=agent_id,
                workflow_id=workflow_id,
                include_shared_pool=include_shared_pool,
                rescue_expired=True,
                blocked_tasks=blocked_tasks,
                completed_tasks=completed_tasks,
                deleted_tasks=deleted_tasks,
                task_projection=task_projection,
            )
        return self._preview_page(candidates, limit, task_projection)

    def _record_claimable(self, record: QueueItemRecord, *args: Any) -> bool:
        return self._unclaimable_reason(record, *args) is None

    def _unclaimable_reason(
        self,
        record: QueueItemRecord,
        agent_id: str,
        workflow_id: str | None,
        include_shared_pool: bool,
        rescue_expired: bool,
        blocked_tasks: set[str],
        completed_tasks: set[str],
        deleted_tasks: set[str],
        task_projection: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return why this agent cannot claim the row, or None when it can."""
        if workflow_id is not None and record.workflow_id != workflow_id:
            return _reason("workflow_mismatch", "the task belongs to another workflow")
        keys = {record.task_id, record.node_id}
        if (
            record.state != "queued"
            or record.attempts >= self.max_attempts
            or _record_is_unworkable(record, task_projection)
            or keys & deleted_tasks
        ):
            return self._closed_row_reason(record, _projected_statuses(record, task_projection))
        mismatch = _owner_reason(record, agent_id, include_shared_pool, rescue_expired)
        if mismatch is not None:
            return mismatch
        if keys & blocked_tasks and "blocked" in _projected_statuses(record, task_projection):
            return _reason("blocked", "the task is blocked")
        if keys & blocked_tasks or _payload_deps_blocked(record, completed_tasks, deleted_tasks):
            return _reason("waiting_for_dependencies", "the task waits for other tasks to be completed")
        return None

    def _closed_row_reason(self, record: QueueItemRecord, statuses: set[str]) -> dict[str, Any]:
        """Say why a row is out of the queue; the task's own status counts more than the state of its row."""
        if "completed" in statuses or (record.state == "completed" and not statuses):
            return _reason("already_completed", "the task is already completed")
        if "deleted" in statuses or record.state == "deleted":
            return _reason("deleted", "the task was deleted")
        if record.state == "leased":
            expires = record.lease_expires_at
            return _reason(
                "leased",
                "another worker holds the task",
                held_by=record.agent_id,
                lease_expires_at=expires.isoformat() if expires is not None else None,
            )
        if record.state not in ("queued", "failed"):
            return _missing_row_reason({})
        if record.attempts >= self.max_attempts:
            return _reason("attempts_exhausted", f"the task was tried {record.attempts} times and is not retried")
        if record.state == "failed":
            return _reason("failed", "the task failed and was not put back into the queue")
        return _reason("invalid_goal", "the task has no usable goal; set one with update_task")

    def _claimable_candidates(
        self,
        db,
        *,
        project_id: int | None,
        agent_id: str,
        workflow_id: str | None,
        include_shared_pool: bool,
        rescue_expired: bool,
        blocked_tasks: set[str],
        completed_tasks: set[str],
        deleted_tasks: set[str],
        task_projection: dict[str, Any],
    ) -> list[QueueItemRecord]:
        return [
            record
            for record, reason in self._evaluated_claimable_candidates(
                db,
                project_id=project_id,
                agent_id=agent_id,
                workflow_id=workflow_id,
                include_shared_pool=include_shared_pool,
                rescue_expired=rescue_expired,
                blocked_tasks=blocked_tasks,
                completed_tasks=completed_tasks,
                deleted_tasks=deleted_tasks,
                task_projection=task_projection,
            )
            if reason is None
        ]

    def _evaluated_claimable_candidates(
        self,
        db,
        *,
        project_id: int | None,
        agent_id: str,
        workflow_id: str | None,
        include_shared_pool: bool,
        rescue_expired: bool,
        blocked_tasks: set[str],
        completed_tasks: set[str],
        deleted_tasks: set[str],
        task_projection: dict[str, Any],
    ) -> list[tuple[QueueItemRecord, dict[str, Any] | None]]:
        if project_id is None:
            return []
        agent_clauses: list[Any] = [col(QueueItemRecord.agent_id) == agent_id]
        if include_shared_pool:
            agent_clauses.append(col(QueueItemRecord.agent_id) == "any")
        if rescue_expired:
            agent_clauses.append(col(QueueItemRecord.attempts) >= 1)
        statement = select(QueueItemRecord).where(
            QueueItemRecord.project_id == project_id,
            QueueItemRecord.state == "queued",
            QueueItemRecord.attempts < self.max_attempts,
            or_(*agent_clauses),
        )
        if workflow_id is not None:
            statement = statement.where(QueueItemRecord.workflow_id == workflow_id)
        busy = _leased_work(db, project_id)
        candidates = [item for item in db.exec(statement).all() if (item.task_id, item.node_id) not in busy]
        candidates.sort(key=_claim_sort_key)
        return [
            (
                candidate,
                self._unclaimable_reason(
                    candidate,
                    agent_id,
                    workflow_id,
                    include_shared_pool,
                    rescue_expired,
                    blocked_tasks,
                    completed_tasks,
                    deleted_tasks,
                    task_projection,
                ),
            )
            for candidate in candidates
        ]

    def _select_claimable_record(
        self,
        db,
        *,
        project_id: int | None,
        agent_id: str,
        workflow_id: str | None,
        include_shared_pool: bool,
        rescue_expired: bool,
        blocked_tasks: set[str],
        completed_tasks: set[str],
        deleted_tasks: set[str],
        task_projection: dict[str, Any],
    ) -> tuple[QueueItemRecord | None, dict[str, Any] | None]:
        evaluated = self._evaluated_claimable_candidates(
            db,
            project_id=project_id,
            agent_id=agent_id,
            workflow_id=workflow_id,
            include_shared_pool=include_shared_pool,
            rescue_expired=rescue_expired,
            blocked_tasks=blocked_tasks,
            completed_tasks=completed_tasks,
            deleted_tasks=deleted_tasks,
            task_projection=task_projection,
        )
        for record, reason in evaluated:
            if reason is None:
                return record, None
        if not evaluated:
            return None, None
        return None, min((reason for _, reason in evaluated), key=lambda reason: _REASON_ORDER.index(reason["code"]))

    def _select_target_record(
        self,
        db,
        *,
        task_id: str,
        project_id: int | None,
        agent_id: str,
        workflow_id: str | None,
        include_shared_pool: bool,
        rescue_expired: bool,
        blocked_tasks: set[str],
        completed_tasks: set[str],
        deleted_tasks: set[str],
        task_projection: dict[str, Any],
    ) -> tuple[QueueItemRecord | None, dict[str, Any] | None]:
        """Select the exact *task_id* across all of its rows for the project, or say why none is claimable.

        Duplicate task rows are scanned in the common claim ordering and the
        first eligible row wins; an arbitrary ``.first()`` row must never
        strand an eligible duplicate. There is no fallback to other tasks.
        """
        if project_id is None:
            return None, _missing_row_reason(None)
        records = [
            record
            for record in db.exec(
                select(QueueItemRecord).where(
                    QueueItemRecord.task_id == task_id,
                    QueueItemRecord.project_id == project_id,
                )
            ).all()
            if record.state != "deleted"
        ]
        if not records:
            return None, _missing_row_reason(task_projection.get(task_id))
        leased = {(record.task_id, record.node_id): record for record in records if record.state == "leased"}
        has_open_row = any(record.state in _OPEN_ROW_STATES for record in records)
        reopenable = set() if has_open_row else {record.id for record in _reopenable_rows(records)}
        reasons: list[dict[str, Any]] = []
        for record in sorted(records, key=_claim_sort_key):
            # While another row is open the task never ended, so a finished step is not done again.
            candidate = (_reopen_candidate(record, task_projection) if record.id in reopenable else None) or record
            reason = self._unclaimable_reason(
                candidate,
                agent_id,
                workflow_id,
                include_shared_pool,
                rescue_expired,
                blocked_tasks,
                completed_tasks,
                deleted_tasks,
                task_projection,
            )
            holder = leased.get((record.task_id, record.node_id))
            if reason is None and holder is None:
                return record, None
            # A second row for work in progress waits for the one that is leased.
            reasons.append(reason or self._closed_row_reason(holder or record, set()))
        if not reasons:
            return None, _missing_row_reason(task_projection.get(task_id))
        return None, min(reasons, key=lambda reason: _REASON_ORDER.index(reason["code"]))

    def _reopen_selected_record(
        self, db, record: QueueItemRecord, task_projection: dict[str, Any], session_id: int | None
    ) -> bool:
        """Reopen the chosen finished row only now, in the same transaction as its claim."""
        if record.state not in {"completed", "failed"}:
            return True
        return QueueManager(self.context, max_attempts=self.max_attempts).reopen_completed_row(
            db, record, owner_agent=_projected_owner(record, task_projection), session_id=session_id
        )

    def _try_claim_record(
        self,
        db,
        record: QueueItemRecord,
        *,
        agent_id: str,
        server_instance_id: str,
        lease_ttl_seconds: int,
        current_goal: str | None,
        record_start: bool,
        event_session_id: int | None,
        event_agent_name: str,
    ) -> dict[str, Any] | None:
        lease_id = str(uuid7())
        expires_at = utc_now() + timedelta(seconds=lease_ttl_seconds)
        result = db.exec(
            update(QueueItemRecord)
            .where(col(QueueItemRecord.id) == record.id, col(QueueItemRecord.state) == "queued")
            .values(
                agent_id=agent_id,
                state="leased",
                attempts=record.attempts + 1,
                lease_id=lease_id,
                leased_by=server_instance_id,
                lease_expires_at=expires_at,
                updated_at=utc_now(),
            )
        )
        if getattr(result, "rowcount", 0) != 1:
            db.rollback()
            return None
        db.expire(record)
        db.refresh(record)
        db.add(
            WorkerLeaseRecord(
                id=lease_id,
                queue_item_id=record.id,
                worker_id=server_instance_id,
                expires_at=expires_at,
            )
        )
        _event(
            self.context,
            db,
            EventType.LEASE_ACQUIRED.value,
            record,
            {"lease_id": lease_id, "worker_id": server_instance_id, "queue_backend": "sqlite"},
            session_id=event_session_id,
        )
        _event(
            self.context,
            db,
            EventType.QUEUE_ITEM_DEQUEUED.value,
            record,
            {"queue_backend": "sqlite"},
            session_id=event_session_id,
        )
        payload = _loads_json(record.payload_json)
        if isinstance(payload, dict) and "kept_for_owner" in payload:
            payload.pop("kept_for_owner")
            record.payload_json = _dumps_json(sanitize_payload(payload))
            db.add(record)
        node = payload.get("node") if isinstance(payload, dict) else None
        if isinstance(node, dict) and record.node_id == record.task_id and current_goal:
            node["goal"] = current_goal  # update_task may have changed it after the item was queued
        if record_start:
            self._append_task_started(
                db,
                record,
                node.get("goal") if isinstance(node, dict) else None,
                session_id=event_session_id,
                agent_name=event_agent_name,
            )
        db.commit()
        data = _record_data(record)
        data["payload"] = payload
        return data

    def _append_task_started(
        self, db, record: QueueItemRecord, goal: Any, *, session_id: int | None, agent_name: str
    ) -> None:
        if session_id is None:
            return
        has_goal = isinstance(goal, str) and bool(goal)
        self.context.repository.append_event(
            project_path=self.context.project_path,
            session_id=session_id,
            type=EventType.TASK_STARTED.value,
            source="queue",
            agent_id=agent_name,
            task_hint=goal if has_goal else record.task_id,
            payload={
                "task_id": record.task_id,
                "agent_id": agent_name,
                "queue_item_id": record.id,
                "lease_id": record.lease_id,
                **({"goal": goal} if has_goal else {}),
            },
            _session=db,
        )

    def _preview_page(
        self, candidates: list[QueueItemRecord], limit: int, task_projection: dict[str, Any]
    ) -> dict[str, Any]:
        items = []
        for candidate in candidates[:limit]:
            data = _record_data(candidate)
            data["priority"] = _item_priority(candidate)
            data["expired_lease"] = False
            items.append(data)
        return {"items": items, "count": len(items)}

    def _dependency_snapshot(
        self, _session: Session | None = None
    ) -> tuple[set[str], set[str], set[str], dict[str, Any]]:
        from allbrain.server.tools._events import load_task_state

        project_id = _current_project_id(self.context, _session)
        if project_id is None:
            return set(), set(), set(), {"tasks": {}, "dependencies": [], "handoffs": []}
        task_state = load_task_state(self.context, project_id=project_id, _session=_session)
        tasks = task_state.get("tasks", {})
        completed = {task_id for task_id, task in tasks.items() if task.get("status") == "completed"}
        deleted = {task_id for task_id, task in tasks.items() if task.get("status") == "deleted"}
        blocked = {task_id for task_id, task in tasks.items() if task.get("status") == "blocked"}
        blocked.update(
            edge["task_id"]
            for edge in task_state.get("dependencies", [])
            if edge.get("task_id")
            and edge.get("depends_on")
            and edge["depends_on"] not in completed
            and edge["depends_on"] not in deleted
        )
        return blocked, completed, deleted, tasks

    def renew(
        self,
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        server_instance_id: str,
        lease_ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        if lease_ttl_seconds < 30 or lease_ttl_seconds > 3600:
            raise ValueError("lease_ttl_seconds must be between 30 and 3600")
        event_session_id = self.context.active_session_id
        event_agent_name = self.context.agent_name
        with open_write_session(self.context.repository.engine) as db:
            record = self._leased_record(
                db, queue_item_id, lease_id, server_instance_id, task_id, agent_name=event_agent_name
            )
            lease_id = record.lease_id
            now = utc_now()
            expires_at = now + timedelta(seconds=lease_ttl_seconds)
            record.leased_by = server_instance_id
            record.lease_expires_at = expires_at
            record.updated_at = utc_now()
            lease = db.get(WorkerLeaseRecord, lease_id)
            if lease is not None:
                lease.worker_id = server_instance_id
                lease.renewed_at = utc_now()
                lease.expires_at = expires_at
                db.add(lease)
            for lock in db.exec(
                select(PathLockRecord).where(
                    PathLockRecord.project_id == record.project_id,
                    PathLockRecord.task_id == record.task_id,
                    PathLockRecord.owner_agent == record.agent_id,
                    col(PathLockRecord.released_at).is_(None),
                )
            ).all():
                lock_expiry = lock.expires_at
                if lock_expiry.tzinfo is None:
                    lock_expiry = lock_expiry.replace(tzinfo=UTC)
                if now < lock_expiry < expires_at:  # a lock that ran out is gone; others may rely on that
                    lock.expires_at = expires_at
                    db.add(lock)
            db.add(record)
            _event(
                self.context,
                db,
                EventType.LEASE_RENEWED.value,
                record,
                {"lease_id": lease_id, "worker_id": server_instance_id, "queue_backend": "sqlite"},
                session_id=event_session_id,
            )
            db.commit()
            return _record_data(record)

    def complete(
        self,
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        server_instance_id: str,
        output: str,
        artifacts: list[str],
    ) -> dict[str, Any]:
        event_session_id = self.context.active_session_id
        event_agent_name = self.context.agent_name
        with open_write_session(self.context.repository.engine) as db:
            record = self._leased_record(
                db,
                queue_item_id,
                lease_id,
                server_instance_id,
                task_id,
                _NEVER_QUEUED_HINT,
                agent_name=event_agent_name,
            )
            lease_id = record.lease_id
            record.state = "completed"
            record.updated_at = utc_now()
            lease = db.get(WorkerLeaseRecord, lease_id)
            if lease is not None:
                lease.state = "released"
                lease.released_at = utc_now()
                db.add(lease)
            db.add(record)
            _event(
                self.context,
                db,
                EventType.TASK_COMPLETED.value,
                record,
                {"output": output, "artifacts": artifacts, "lease_id": lease_id},
                session_id=event_session_id,
            )
            _event(
                self.context,
                db,
                EventType.LEASE_RELEASED.value,
                record,
                {"lease_id": lease_id, "worker_id": server_instance_id, "queue_backend": "sqlite"},
                session_id=event_session_id,
            )
            released = self._release_locks(db, record)
            db.commit()
            return {**_record_data(record), "released_locks": released}

    def fail(
        self,
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        server_instance_id: str,
        reason: str,
        requeue: bool,
    ) -> dict[str, Any]:
        event_session_id = self.context.active_session_id
        event_agent_name = self.context.agent_name
        with open_write_session(self.context.repository.engine) as db:
            record = self._leased_record(
                db, queue_item_id, lease_id, server_instance_id, task_id, agent_name=event_agent_name
            )
            lease_id = record.lease_id
            will_requeue = requeue and record.attempts < self.max_attempts
            record.state = "queued" if will_requeue else "failed"
            record.lease_id = None
            record.leased_by = None
            record.lease_expires_at = None
            record.updated_at = utc_now()
            lease = db.get(WorkerLeaseRecord, lease_id)
            if lease is not None:
                lease.state = "released"
                lease.released_at = utc_now()
                db.add(lease)
            if will_requeue:
                _mark_kept_for_owner(record)
            else:
                _clear_kept_for_owner(record)
            db.add(record)
            _event(
                self.context,
                db,
                EventType.TASK_FAILED.value,
                record,
                {"reason": reason, "lease_id": lease_id},
                session_id=event_session_id,
            )
            if will_requeue:
                _event(
                    self.context,
                    db,
                    EventType.TASK_REQUEUED.value,
                    record,
                    {"reason": reason, "queue_backend": "sqlite"},
                    session_id=event_session_id,
                )
            released = self._release_locks(db, record)
            db.commit()
            return {**_record_data(record), "released_locks": released}

    def _release_locks(self, db, record: QueueItemRecord) -> list[dict[str, Any]]:
        """Release the path locks the worker took for this task, in the caller's transaction.

        Locks name the task but not its node, so they stay while the worker still holds another node of it.
        """
        if not record.agent_id or record.agent_id == "any" or record.project_id is None:
            return []
        other_node = db.exec(
            select(QueueItemRecord.id).where(
                QueueItemRecord.project_id == record.project_id,
                QueueItemRecord.task_id == record.task_id,
                QueueItemRecord.agent_id == record.agent_id,
                QueueItemRecord.state == "leased",
                QueueItemRecord.id != record.id,
            )
        ).first()
        if other_node is not None:
            return []
        return self.context.repository.collab.release_task_locks(
            db, project_id=record.project_id, task_id=record.task_id, owner_agent=record.agent_id
        )

    def recover_expired(self, *, grace_seconds: int) -> None:
        """Requeue this project's expired leases and record it, so the task view agrees with the queue."""
        project_id = _current_project_id(self.context)
        event_session_id = self.context.active_session_id
        if project_id is None or event_session_id is None:
            return
        with open_write_session(self.context.repository.engine) as db:
            self._recover_expired(
                db,
                project_id=project_id,
                grace=timedelta(seconds=grace_seconds),
                session_id=event_session_id,
            )
            db.commit()

    def _recover_expired(
        self,
        db,
        *,
        project_id: int | None = None,
        task_id: str | None = None,
        grace: timedelta = timedelta(),
        session_id: int | None = None,
    ) -> None:
        """Requeue rows whose lease expired, restricted to one project.

        With *task_id* the rescue is limited to that exact task (targeted
        claim); otherwise every expired lease of *project_id* is rescued.
        Rows without a proven project scope are never recovered.
        """
        if project_id is None:
            return
        now = utc_now()
        statement = select(QueueItemRecord).where(
            QueueItemRecord.state == "leased",
            col(QueueItemRecord.lease_expires_at) <= now - grace,
            QueueItemRecord.project_id == project_id,
        )
        if task_id is not None:
            statement = statement.where(QueueItemRecord.task_id == task_id)
        records = db.exec(statement).all()
        for record in records:
            old_lease = record.lease_id
            record.state = "queued" if record.attempts < self.max_attempts else "failed"
            record.lease_id = None
            record.leased_by = None
            record.lease_expires_at = None
            record.updated_at = now
            db.add(record)
            active_leases = db.exec(
                select(WorkerLeaseRecord).where(
                    WorkerLeaseRecord.queue_item_id == record.id,
                    WorkerLeaseRecord.state == "active",
                )
            ).all()
            for lease in active_leases:
                lease.state = "expired"
                lease.released_at = now
                db.add(lease)
            _event(
                self.context,
                db,
                EventType.LEASE_EXPIRED.value,
                record,
                {"lease_id": old_lease, "queue_backend": "sqlite"},
                session_id=session_id,
            )
            if record.state == "queued":
                _event(
                    self.context,
                    db,
                    EventType.TASK_REQUEUED.value,
                    record,
                    {"reason": "lease_expired", "queue_backend": "sqlite"},
                    session_id=session_id,
                )
            else:  # no attempt left: without this the task would stay "in progress" for good
                _event(
                    self.context,
                    db,
                    EventType.TASK_FAILED.value,
                    record,
                    {"reason": "max_attempts_exhausted", "lease_id": old_lease},
                    session_id=session_id,
                )

    def _held_lease(self, db, task_id: str | None, server_instance_id: str, hint: str) -> tuple[str, str | None]:
        """Find the one lease this server holds for the task.

        The agent name is not enough here: two sessions of one agent must not close each other's work.
        """
        project_id = _current_project_id(self.context, db)
        rows = []
        if project_id is not None and server_instance_id:
            statement = select(QueueItemRecord).where(
                QueueItemRecord.project_id == project_id,
                QueueItemRecord.task_id == task_id,
                QueueItemRecord.state == "leased",
                QueueItemRecord.leased_by == server_instance_id,
                col(QueueItemRecord.lease_id).is_not(None),
            )
            rows = db.exec(statement).all()
        if not rows:
            raise UserInputError(f"this session holds no lease for task {task_id}; call claim_task first{hint}")
        if len(rows) > 1:
            ids = ", ".join(sorted(row.id for row in rows))
            raise UserInputError(
                f"this session holds {len(rows)} leases for task {task_id}; give queue_item_id and lease_id: {ids}"
            )
        return rows[0].id, rows[0].lease_id

    def _leased_record(
        self,
        db,
        queue_item_id: str | None,
        lease_id: str | None,
        server_instance_id: str,
        task_id: str | None = None,
        hint: str = "",
        *,
        agent_name: str,
    ) -> QueueItemRecord:
        if queue_item_id is None:
            queue_item_id, lease_id = self._held_lease(db, task_id, server_instance_id, hint)
        record = db.get(QueueItemRecord, queue_item_id)
        if record is None:
            raise ValueError("queue item not found")
        project_id = _current_project_id(self.context, db)
        # Fail closed: rows of other projects and legacy NULL-project rows are
        # treated as unknown ids rather than leaseable items.
        if project_id is None or record.project_id != project_id:
            raise ValueError("queue item not found")
        owner_matches = record.leased_by == server_instance_id or (
            server_instance_id == self.context.server_instance_id and record.agent_id == agent_name
        )
        if record.state != "leased" or record.lease_id != lease_id or not owner_matches:
            raise ValueError("invalid or expired lease")
        if record.lease_expires_at is not None:
            expires = (
                record.lease_expires_at
                if record.lease_expires_at.tzinfo is not None
                else record.lease_expires_at.replace(tzinfo=UTC)
            )
            if utc_now() > expires:
                raise ValueError("lease has expired")
        if task_id is not None and record.task_id != task_id:
            raise UserInputError(f"queue item {queue_item_id} belongs to another task than {task_id}")
        return record


class QueueCoordinator:
    """Facade over QueueManager + QueueProcessor for backward compatibility.

    Delegates to the appropriate sub-component. New code should inject
    QueueManager or QueueProcessor directly.
    """

    def __init__(self, context: BrainContext, *, max_attempts: int = 3):
        self.manager = QueueManager(context, max_attempts=max_attempts)
        self.processor = QueueProcessor(context, max_attempts=max_attempts)
        self.context = context
        self.max_attempts = max_attempts

    def enqueue_pipeline_result(self, result: dict[str, Any]) -> dict[str, Any]:
        return self.manager.enqueue_pipeline_result(result)

    def enqueue_task(self, **kwargs: Any) -> dict[str, Any]:
        return self.manager.enqueue_task(**kwargs)

    def reassign_task_queue_item(
        self,
        task_id: str,
        to_agent: str,
        *,
        goal: str | None = None,
        metadata_update: dict[str, Any] | None = None,
        enqueue_if_missing: bool = True,
        _session: Session | None = None,
        _session_id: int | None = None,
    ) -> dict[str, Any] | None:
        return self.manager.reassign_task_queue_item(
            task_id,
            to_agent,
            goal=goal,
            metadata_update=metadata_update,
            enqueue_if_missing=enqueue_if_missing,
            _session=_session,
            _session_id=_session_id,
        )

    def claim(self, **kwargs: Any) -> dict[str, Any] | None:
        return self.processor.claim(**kwargs)

    def claim_with_reason(self, **kwargs: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        return self.processor.claim_with_reason(**kwargs)

    def preview_claimable_tasks(self, **kwargs: Any) -> dict[str, Any]:
        return self.processor.preview_claimable_tasks(**kwargs)

    def renew(self, **kwargs: Any) -> dict[str, Any]:
        return self.processor.renew(**kwargs)

    def complete(self, **kwargs: Any) -> dict[str, Any]:
        return self.processor.complete(**kwargs)

    def fail(self, **kwargs: Any) -> dict[str, Any]:
        return self.processor.fail(**kwargs)

    def recover_expired(self, *, grace_seconds: int) -> None:
        self.processor.recover_expired(grace_seconds=grace_seconds)


# ── module-level helpers (shared by QueueManager + QueueProcessor) ──


def _event(
    context: BrainContext,
    db,
    event_type: str,
    record: QueueItemRecord,
    extra: dict[str, Any],
    *,
    session_id: int | None,
) -> None:
    if session_id is None:
        raise ValueError("No active session is available")
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session_id,
        type=event_type,
        source="queue",
        payload={
            "queue_item_id": record.id,
            "workflow_id": record.workflow_id,
            "task_id": record.task_id,
            "node_id": record.node_id,
            "agent_id": record.agent_id,
            "state": record.state,
            **extra,
        },
        agent_id=record.agent_id,
        task_hint=record.task_id,
        _session=db,
    )


def _record_data(record: QueueItemRecord) -> dict[str, Any]:
    return {
        "queue_item_id": record.id,
        "workflow_id": record.workflow_id,
        "task_id": record.task_id,
        "node_id": record.node_id,
        "agent_id": record.agent_id,
        "state": record.state,
        "attempts": record.attempts,
        "lease_id": record.lease_id,
        "lease_expires_at": record.lease_expires_at.isoformat() if record.lease_expires_at else None,
    }


def _active_row_leases(db, queue_item_id: str) -> list[WorkerLeaseRecord]:
    return list(
        db.exec(
            select(WorkerLeaseRecord).where(
                WorkerLeaseRecord.queue_item_id == queue_item_id,
                WorkerLeaseRecord.state == "active",
            )
        ).all()
    )


def _release_active_leases(db, queue_item_id: str, now: datetime) -> None:
    for lease in _active_row_leases(db, queue_item_id):
        lease.state = "released"
        lease.released_at = now
        db.add(lease)


def _release_row_leases(
    context: BrainContext,
    db,
    record: QueueItemRecord,
    leases: list[WorkerLeaseRecord],
    *,
    now: datetime,
    session_id: int | None,
) -> None:
    for lease in leases:
        lease.state = "released"
        lease.released_at = now
        db.add(lease)
        _event(
            context,
            db,
            EventType.LEASE_RELEASED.value,
            record,
            {"lease_id": lease.id, "worker_id": lease.worker_id, "queue_backend": "sqlite"},
            session_id=session_id,
        )


_OPEN_ROW_STATES = ("queued", "leased")
_OPEN_TASK_STATUSES = frozenset({"created", "assigned", "started", "in_progress"})


def _reopenable_rows(records: list[QueueItemRecord]) -> list[QueueItemRecord]:
    """Finished rows a caller may reopen: only failed rows when any failed exists, never deleted."""
    failed = [record for record in records if record.state == "failed"]
    if failed:
        return failed
    return [record for record in records if record.state == "completed"]


def _reassign_targets(records: list[QueueItemRecord]) -> list[QueueItemRecord]:
    """Rows a reassignment takes over, in their existing order; deleted rows never take part."""
    reopenable = _reopenable_rows(records)
    failed = {record.id for record in reopenable if record.state == "failed"}
    targets = [record for record in records if record.state in _OPEN_ROW_STATES or record.id in failed]
    if targets:
        return targets
    return reopenable[-1:] or records[-1:]


def _task_for_record(record: QueueItemRecord, task_projection: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(task_projection, dict):
        return None
    for key in (record.task_id, record.node_id):
        task = task_projection.get(key) if key else None
        if isinstance(task, dict):
            return task
    return None


def _projected_owner(record: QueueItemRecord, task_projection: dict[str, Any]) -> str | None:
    task = _task_for_record(record, task_projection)
    owner = task.get("owner") if isinstance(task, dict) else None
    return owner if isinstance(owner, str) and owner else None


def _reopen_candidate(record: QueueItemRecord, task_projection: dict[str, Any]) -> SimpleNamespace | None:
    """View a finished row of an open task as the queued row a targeted claim may reopen."""
    if record.state not in {"completed", "failed"}:
        return None
    task = _task_for_record(record, task_projection)
    if not isinstance(task, dict) or task.get("status") not in _OPEN_TASK_STATUSES:
        return None
    owner = task.get("owner")
    return SimpleNamespace(
        id=record.id,
        workflow_id=record.workflow_id,
        task_id=record.task_id,
        node_id=record.node_id,
        agent_id=owner if isinstance(owner, str) and owner else record.agent_id,
        state="queued",
        attempts=0,
        payload_json=record.payload_json,
        lease_expires_at=None,
    )


def _set_reopened_payload(record: QueueItemRecord, owner_agent: str | None) -> None:
    payload = _loads_json(record.payload_json)
    if not isinstance(payload, dict):
        payload = {}
    changed = "kept_for_owner" in payload
    payload.pop("kept_for_owner", None)
    if owner_agent:
        payload["agent_id"] = owner_agent
        node = payload.get("node")
        if isinstance(node, dict):
            node["agent_id"] = owner_agent
        changed = True
    if changed:
        record.payload_json = _dumps_json(sanitize_payload(payload))


def _mark_kept_for_owner(record: QueueItemRecord) -> None:
    payload = _loads_json(record.payload_json)
    if not isinstance(payload, dict):
        payload = {}
    payload["kept_for_owner"] = True
    record.payload_json = _dumps_json(sanitize_payload(payload))


def _clear_kept_for_owner(record: QueueItemRecord) -> bool:
    payload = _loads_json(record.payload_json)
    if not isinstance(payload, dict) or "kept_for_owner" not in payload:
        return False
    payload.pop("kept_for_owner")
    record.payload_json = _dumps_json(sanitize_payload(payload))
    return True


def _is_kept_for_owner(record: QueueItemRecord) -> bool:
    try:
        payload = _loads_json(record.payload_json)
    except Exception:
        return False
    return isinstance(payload, dict) and payload.get("kept_for_owner") is True


def _rescuable(record: QueueItemRecord) -> bool:
    return record.attempts >= 1 and not _is_kept_for_owner(record)


def _merge_metadata(old: Any, update: dict[str, Any]) -> dict[str, Any]:
    """Apply the update; a key set to None is removed, so an earlier handoff leaves nothing behind."""
    merged = {**(old if isinstance(old, dict) else {}), **update}
    return {key: value for key, value in merged.items() if value is not None}


def _apply_reassignment(
    record: QueueItemRecord,
    to_agent: str,
    now: datetime,
    goal: str | None,
    metadata_update: dict[str, Any] | None,
) -> None:
    record.agent_id = to_agent
    record.state = "queued"
    record.lease_id = None
    record.leased_by = None
    record.lease_expires_at = None
    record.attempts = 0  # a fresh start for the new owner; a used attempt would let any agent take it
    record.updated_at = now
    payload = _loads_json(record.payload_json)
    if not isinstance(payload, dict):
        payload = {}
    payload.pop("kept_for_owner", None)
    payload["agent_id"] = to_agent
    node = payload.get("node")
    if isinstance(node, dict):
        node["agent_id"] = to_agent
        if goal is not None:
            node["goal"] = goal
        if metadata_update:
            node["metadata"] = _merge_metadata(node.get("metadata"), metadata_update)
    if metadata_update:
        payload["metadata"] = _merge_metadata(payload.get("metadata"), metadata_update)
    record.payload_json = _dumps_json(sanitize_payload(payload))


def _item_priority(record: QueueItemRecord) -> int:
    try:
        payload = _loads_json(record.payload_json)
    except Exception:
        return 3
    if not isinstance(payload, dict):
        return 3
    node = payload.get("node")
    raw_priority = node.get("priority") if isinstance(node, dict) else None
    if raw_priority is None:
        raw_priority = payload.get("priority")
    if raw_priority is None:
        return 3
    try:
        return int(raw_priority)
    except (TypeError, ValueError):
        return 3


def _claim_sort_key(record: QueueItemRecord) -> tuple[int, datetime, str]:
    created = record.created_at.replace(tzinfo=None) if record.created_at else datetime.min
    return (-_item_priority(record), created, record.id)


def _leased_work(db, project_id: int) -> set[tuple[str, str]]:
    """Return the work somebody holds now; a second queue row for it must wait."""
    rows = db.exec(
        select(QueueItemRecord.task_id, QueueItemRecord.node_id).where(
            QueueItemRecord.project_id == project_id, QueueItemRecord.state == "leased"
        )
    ).all()
    return {(task_id, node_id) for task_id, node_id in rows}


# When a task has several queue rows, the first of these codes is reported.
_REASON_ORDER = (
    "leased",
    "assigned_to_other_agent",
    "shared_pool_excluded",
    "blocked",
    "waiting_for_dependencies",
    "already_completed",
    "deleted",
    "invalid_goal",
    "failed",
    "attempts_exhausted",
    "not_queued",
    "workflow_mismatch",
)


def _reason(code: str, message: str, **details: Any) -> dict[str, Any]:
    return {"code": code, "message": message, **details}


def _owner_reason(
    record: QueueItemRecord, agent_id: str, include_shared_pool: bool, rescue_expired: bool
) -> dict[str, Any] | None:
    """Return why an open row is not meant for this agent, or None when it is."""
    if record.agent_id == agent_id or (rescue_expired and _rescuable(record)):
        return None
    if record.agent_id != "any":
        return _reason("assigned_to_other_agent", "the task is assigned to another agent", assigned_to=record.agent_id)
    if not include_shared_pool:
        return _reason("shared_pool_excluded", "the task is in the shared pool; use include_shared_pool=true")
    return None


def _missing_row_reason(task: dict[str, Any] | None) -> dict[str, Any]:
    """Return the reason for a task without an open queue row; *task* is its projection, None when unknown."""
    if task is None:
        return _reason("unknown_task", "this project has no task with this id")
    if task.get("status") == "completed":
        return _reason("already_completed", "the task is already completed")
    if task.get("status") == "deleted":
        return _reason("deleted", "the task was deleted")
    return _reason("not_queued", "the task exists but is not waiting in the queue")


def _projected_statuses(record: QueueItemRecord, task_projection: dict[str, Any]) -> set[str]:
    tasks = [task_projection.get(key) for key in (record.task_id, record.node_id)]
    known = [task for task in tasks if isinstance(task, dict)]
    return {"deleted" if task.get("deleted_reason") else task["status"] for task in known if task.get("status")}


def _record_is_unworkable(record: QueueItemRecord, task_projection: dict[str, Any]) -> bool:
    tasks = task_projection if isinstance(task_projection, dict) else {}
    for key in (record.task_id, record.node_id):
        task = tasks.get(key) if key else None
        if not isinstance(task, dict):
            continue
        if queue_task_retired(task):
            return True
        goal = task.get("goal")
        if goal is None:
            # Claim/lease events synthesize a task projection without a goal;
            # the queue payload is then the only goal source.
            return _payload_goal_invalid(record)
        task_id = task.get("task_id") or record.task_id
        return not has_actionable_goal({**task, "task_id": task_id})
    return _payload_goal_invalid(record)


def _payload_goal(record: QueueItemRecord) -> str | None:
    try:
        payload = _loads_json(record.payload_json)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    node = payload.get("node") if isinstance(payload.get("node"), dict) else {}
    goal = node.get("goal") if isinstance(node, dict) else None
    if goal is None:
        goal = payload.get("goal")
    return goal if isinstance(goal, str) else None


def _payload_goal_invalid(record: QueueItemRecord) -> bool:
    goal = _payload_goal(record)
    if goal is None:
        return False
    if not goal.strip():
        return True
    task_id = record.task_id
    return bool(task_id) and goal.strip() == str(task_id).strip()


def _payload_deps_blocked(record: QueueItemRecord, completed_tasks: set[str], deleted_tasks: set[str]) -> bool:
    try:
        payload = _loads_json(record.payload_json)
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    node = payload.get("node") if isinstance(payload.get("node"), dict) else {}
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    deps = (node.get("depends_on") if isinstance(node, dict) else None) or (
        meta.get("depends_on") if isinstance(meta, dict) else None
    )
    if isinstance(deps, str):
        deps = [deps]
    if not isinstance(deps, list):
        return False
    return any(isinstance(dep, str) and dep and dep not in completed_tasks and dep not in deleted_tasks for dep in deps)
