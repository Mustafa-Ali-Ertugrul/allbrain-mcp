"""Regression: a failed TASK_STARTED write must not strand a claimed queue item.

``claim_task_impl`` leases the item in one write session and then appends the
TASK_STARTED event in another. When that second write fails the caller sees an
error while the item is already leased, so no retry can claim it and other
workers cannot see it until the lease expires.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlmodel import select

from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord, WorkerLeaseRecord
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.queue import claim_task_impl
from allbrain.storage.database import open_session
from tests._helpers import make_context, make_context_from_repo, make_repo


def _fail_task_started_append(repository: Any) -> tuple[Any, list[dict[str, Any]]]:
    original = repository.append_event
    failed_payloads: list[dict[str, Any]] = []

    def append_event(**kwargs: Any) -> Any:
        if kwargs.get("type") == EventType.TASK_STARTED.value:
            failed_payloads.append(dict(kwargs["payload"]))
            raise RuntimeError("simulated TASK_STARTED write failure")
        return original(**kwargs)

    return append_event, failed_payloads


def _active_leases(context: Any, queue_item_id: str) -> list[WorkerLeaseRecord]:
    with open_session(context.repository.engine) as db:
        return list(
            db.exec(
                select(WorkerLeaseRecord).where(
                    WorkerLeaseRecord.queue_item_id == queue_item_id,
                    WorkerLeaseRecord.state == "active",
                )
            ).all()
        )


def test_failed_task_started_write_releases_lease_for_reclaim(tmp_path: Path, monkeypatch: Any) -> None:
    context = make_context(tmp_path)
    coordinator = QueueCoordinator(context)
    queued = coordinator.enqueue_task(task_id="task-comp", goal="Compensate failed event", agent_id="codex")
    spy, failed_payloads = _fail_task_started_append(context.repository)
    monkeypatch.setattr(context.repository, "append_event", spy)

    result = claim_task_impl(context)

    assert result.ok is False
    assert len(failed_payloads) == 1
    failed_lease_id = failed_payloads[0]["lease_id"]

    with open_session(context.repository.engine) as db:
        failed_lease = db.get(WorkerLeaseRecord, failed_lease_id)
        assert failed_lease is not None
        assert failed_lease.state != "active"
        record = db.get(QueueItemRecord, queued["queue_item_id"])
        assert record is not None
        assert record.state == "queued"
        assert record.lease_id is None

    assert _active_leases(context, queued["queue_item_id"]) == []

    reclaimed = coordinator.claim(agent_id="codex", server_instance_id=context.server_instance_id)
    assert reclaimed is not None
    assert reclaimed["queue_item_id"] == queued["queue_item_id"]
    assert reclaimed["state"] == "leased"
    assert reclaimed["lease_id"] != failed_lease_id


def test_failed_task_started_write_does_not_strand_item_for_other_worker(tmp_path: Path, monkeypatch: Any) -> None:
    repo, project_root = make_repo(tmp_path)
    worker_a = make_context_from_repo(repo, project_root, "worker-a")
    worker_b = make_context_from_repo(repo, project_root, "worker-b")
    queued = QueueCoordinator(worker_a).enqueue_task(task_id="task-shared", goal="Shared compensation", agent_id="any")
    spy, failed_payloads = _fail_task_started_append(worker_a.repository)
    monkeypatch.setattr(worker_a.repository, "append_event", spy)

    assert claim_task_impl(worker_a).ok is False
    assert len(failed_payloads) == 1

    claimed = QueueCoordinator(worker_b).claim(
        agent_id="worker-b",
        server_instance_id=worker_b.server_instance_id,
        include_shared_pool=True,
    )

    assert claimed is not None
    assert claimed["queue_item_id"] == queued["queue_item_id"]
    assert claimed["state"] == "leased"


def test_claim_success_leases_item_and_writes_task_started_once(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    coordinator = QueueCoordinator(context)
    queued = coordinator.enqueue_task(task_id="task-ok", goal="Happy path", agent_id="codex")

    result = claim_task_impl(context)

    assert result.ok, result.error
    claimed = result.data
    assert isinstance(claimed, dict)
    assert claimed["queue_item_id"] == queued["queue_item_id"]
    assert claimed["state"] == "leased"
    assert claimed["lease_id"]

    events = context.repository.list_events(project_path=context.project_path, limit=500)
    started = [event for event in events if event.type == EventType.TASK_STARTED.value]
    assert len(started) == 1
    assert started[0].payload["queue_item_id"] == queued["queue_item_id"]
    assert started[0].payload["lease_id"] == claimed["lease_id"]

    active = _active_leases(context, queued["queue_item_id"])
    assert len(active) == 1
    assert active[0].id == claimed["lease_id"]
