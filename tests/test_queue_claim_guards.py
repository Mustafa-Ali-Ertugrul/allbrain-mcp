from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import select

from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord, utc_now
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.tasks import create_task_impl, delete_task_impl
from allbrain.storage.database import open_write_session
from tests._helpers import make_context


def _event_types(context, limit: int = 200) -> set[str]:
    return {e.type for e in context.repository.list_events(project_path=context.project_path, limit=limit)}


def test_claim_returns_none_for_deleted_task_queue_item(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    create_task_impl(context, task_id="task-del", goal="To be deleted", kind="implementation", priority=3, enqueue=True)
    assert delete_task_impl(context, task_id="task-del", reason="obsolete").ok

    coordinator = QueueCoordinator(context)
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")

    assert claimed is None
    types = _event_types(context)
    assert EventType.LEASE_ACQUIRED.value not in types
    assert EventType.QUEUE_ITEM_DEQUEUED.value not in types
    assert EventType.TASK_STARTED.value not in types


def test_claim_prefers_valid_item_over_deleted_item_same_queue(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    create_task_impl(context, task_id="task-del", goal="Deleted", kind="implementation", priority=3, enqueue=True)
    assert delete_task_impl(context, task_id="task-del", reason="obsolete").ok
    create_task_impl(context, task_id="task-valid", goal="Valid", kind="implementation", priority=3, enqueue=True)

    coordinator = QueueCoordinator(context)
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")

    assert claimed is not None
    assert claimed["task_id"] == "task-valid"


def test_claim_works_for_stale_non_deleted_queued_item(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    create_task_impl(context, task_id="task-stale", goal="Stale", kind="implementation", priority=3, enqueue=True)

    old = utc_now() - timedelta(days=120)
    with open_write_session(context.repository.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-stale")).first()
        assert record is not None
        record.created_at = old
        record.updated_at = old
        db.add(record)

    coordinator = QueueCoordinator(context)
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")

    assert claimed is not None
    assert claimed["state"] == "leased"
    assert claimed["task_id"] == "task-stale"


def _make_list_visible_events_spy(context, deleted_task_id: str, original):
    def spy(
        project_path=None,
        *,
        since=None,
        since_position=None,
        types=None,
        exclude_types=None,
        file_path=None,
        text_query=None,
        limit=50,
        exclude_unsafe_summaries=False,
    ):
        events = original(
            project_path=project_path,
            since=since,
            since_position=since_position,
            types=types,
            exclude_types=exclude_types,
            file_path=file_path,
            text_query=text_query,
            limit=limit,
            exclude_unsafe_summaries=exclude_unsafe_summaries,
        )
        if limit == 5000:
            return [
                e
                for e in events
                if not (
                    e.type == EventType.TASK_DELETED.value
                    and e.payload.get("task_id") == deleted_task_id
                )
            ]
        return events

    return spy


def test_deleted_task_outside_legacy_window_cannot_be_claimed(tmp_path: Path, monkeypatch) -> None:
    context = make_context(tmp_path)
    create_task_impl(context, task_id="task-del", goal="Deleted", kind="implementation", priority=3, enqueue=True)
    assert delete_task_impl(context, task_id="task-del", reason="obsolete").ok

    original = context.repository.list_visible_events
    monkeypatch.setattr(
        context.repository,
        "list_visible_events",
        _make_list_visible_events_spy(context, "task-del", original),
    )
    coordinator = QueueCoordinator(context)
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")

    assert claimed is None
    types = _event_types(context)
    assert EventType.LEASE_ACQUIRED.value not in types
    assert EventType.QUEUE_ITEM_DEQUEUED.value not in types
    assert EventType.TASK_STARTED.value not in types
