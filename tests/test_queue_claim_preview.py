from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlmodel import select

from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord, WorkerLeaseRecord
from allbrain.server.queueing import QueueCoordinator
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context


def _enqueue(context, task_id, *, goal="goal", agent="codex", workflow="wf", priority=3):
    return QueueCoordinator(context).enqueue_task(
        task_id=task_id,
        goal=goal,
        agent_id=agent,
        workflow_id=workflow,
        priority=priority,
    )


def _event_types(context, limit: int = 200) -> set[str]:
    return {e.type for e in context.repository.list_events(project_path=context.project_path, limit=limit)}


def _lease_count(context) -> int:
    with open_session(context.repository.engine) as db:
        return len(db.exec(select(WorkerLeaseRecord)).all())


def _record_states(context) -> dict[str, tuple]:
    with open_session(context.repository.engine) as db:
        return {
            record.task_id: (record.state, record.attempts, record.lease_id, record.lease_expires_at)
            for record in db.exec(select(QueueItemRecord)).all()
        }


# --- legacy behavior preserved ---------------------------------------------


def test_claim_without_task_id_preserves_legacy_pool_behavior(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")
    _enqueue(context, "task-b")

    first = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert first is not None
    assert first["state"] == "leased"
    assert first["attempts"] == 1

    second = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert second is not None
    assert second["task_id"] != first["task_id"]


# --- exact match: missing -----------------------------------------------------


def test_claim_exact_task_id_missing_returns_none_no_side_effects(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")

    events_before = _event_types(context)
    leases_before = _lease_count(context)

    claimed = QueueCoordinator(context).claim(
        agent_id="codex", server_instance_id="instance-a", task_id="does-not-exist"
    )
    assert claimed is None

    assert _event_types(context) == events_before
    assert _lease_count(context) == leases_before

    claimed = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert claimed is not None
    assert claimed["task_id"] == "task-a"


# --- exact match: wrong workflow ----------------------------------------------


def test_claim_exact_task_id_wrong_workflow_returns_none(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a", workflow="wf-one")

    assert (
        QueueCoordinator(context).claim(
            agent_id="codex", server_instance_id="instance-a", task_id="task-a", workflow_id="wf-two"
        )
        is None
    )

    claimed = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", workflow_id="wf-one")
    assert claimed is not None
    assert claimed["task_id"] == "task-a"


# --- exact match: wrong owner -------------------------------------------------


def test_claim_exact_task_id_wrong_owner_returns_none(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a", agent="codex")

    wrong_owner = QueueCoordinator(context).claim(
        agent_id="other-agent", server_instance_id="instance-a", task_id="task-a"
    )
    assert wrong_owner is None

    claimed = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert claimed is not None
    assert claimed["task_id"] == "task-a"


# --- exact match: deleted -----------------------------------------------------


def test_claim_exact_task_id_deleted_not_claimable(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")

    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).first()
        assert record is not None
        record.state = "deleted"
        db.add(record)

    assert QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None
    assert EventType.LEASE_ACQUIRED.value not in _event_types(context)


# --- exact match: successful, no recovery of others, no fallback --------------


def test_claim_exact_task_id_successful_does_not_recover_others(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")
    _enqueue(context, "task-b")

    claimed_b = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-b")
    assert claimed_b is not None

    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-b")).first()
        record.lease_expires_at = datetime(2020, 1, 1, tzinfo=UTC)
        db.add(record)

    claimed_a = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed_a is not None
    assert claimed_a["task_id"] == "task-a"

    with open_session(context.repository.engine) as db:
        record_b = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-b")).first()
        assert record_b.state == "leased"

    recovered = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert recovered is not None
    assert recovered["task_id"] == "task-b"


def test_claim_exact_task_id_exhausted_returns_none_no_fallback(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")
    _enqueue(context, "task-b")

    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).first()
        record.attempts = 3
        db.add(record)

    assert QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None
    assert (
        QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-b") is not None
    )


# --- preview ------------------------------------------------------------------


def test_preview_returns_eligible_items_ordered_by_priority(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-low", priority=1)
    _enqueue(context, "task-high", priority=5)
    _enqueue(context, "task-mid", priority=3)

    preview = QueueCoordinator(context).preview_claimable_tasks(agent_id="codex")

    assert preview["count"] == 3
    assert [item["task_id"] for item in preview["items"]] == ["task-high", "task-mid", "task-low"]
    for item in preview["items"]:
        assert item["state"] == "queued"
        assert item["expired_lease"] is False


def test_preview_excludes_completed_deleted_exhausted(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-ok")
    _enqueue(context, "task-done")
    _enqueue(context, "task-gone")
    _enqueue(context, "task-exhausted")

    claimed = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-done")
    QueueCoordinator(context).complete(
        queue_item_id=claimed["queue_item_id"],
        lease_id=claimed["lease_id"],
        server_instance_id="instance-a",
        output="x",
        artifacts=[],
    )

    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-gone")).first()
        record.state = "deleted"
        db.add(record)
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-exhausted")).first()
        record.attempts = 3
        db.add(record)

    preview = QueueCoordinator(context).preview_claimable_tasks(agent_id="codex")
    assert [item["task_id"] for item in preview["items"]] == ["task-ok"]


def test_preview_respects_workflow_and_shared_pool(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a", workflow="wf-one", agent="codex")
    _enqueue(context, "task-b", workflow="wf-two", agent="codex")
    _enqueue(context, "task-shared", workflow="wf-one", agent="any")

    preview = QueueCoordinator(context).preview_claimable_tasks(
        agent_id="codex", workflow_id="wf-one", include_shared_pool=True
    )
    assert {item["task_id"] for item in preview["items"]} == {"task-a", "task-shared"}

    preview = QueueCoordinator(context).preview_claimable_tasks(
        agent_id="codex", workflow_id="wf-one", include_shared_pool=False
    )
    assert {item["task_id"] for item in preview["items"]} == {"task-a"}


def test_preview_is_read_only_no_side_effects(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")

    events_before = _event_types(context)
    leases_before = _lease_count(context)
    states_before = _record_states(context)

    preview = QueueCoordinator(context).preview_claimable_tasks(agent_id="codex")
    assert len(preview["items"]) == 1
    assert preview["items"][0]["task_id"] == "task-a"

    assert _event_types(context) == events_before
    assert _lease_count(context) == leases_before
    assert _record_states(context) == states_before


def test_preview_does_not_recover_expired_leases(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _enqueue(context, "task-a")
    QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")

    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).first()
        record.lease_expires_at = datetime(2020, 1, 1, tzinfo=UTC)
        db.add(record)

    preview = QueueCoordinator(context).preview_claimable_tasks(agent_id="codex")
    assert preview["items"] == []

    recovered = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
    assert recovered is not None
    assert recovered["task_id"] == "task-a"
