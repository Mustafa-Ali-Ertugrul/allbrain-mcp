"""A handoff decides and writes in one transaction, so a claim or delete just before it counts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import select

from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord
from allbrain.server import BrainContext
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools import tasks as tasks_module
from allbrain.server.tools.tasks import create_task_impl, delete_task_impl, handoff_task_impl
from allbrain.storage.database import open_session
from tests._helpers import make_context


def _handoff_events(context: BrainContext) -> list[Any]:
    return context.repository.list_events(
        project_path=context.project_path, types=[EventType.HANDOFF_CREATED.value], limit=10
    )


def _before_first_write(monkeypatch: pytest.MonkeyPatch, compete: Callable[[], Any]) -> list[Any]:
    """Run *compete* right before the first atomic_write opens; returns a list that receives its result."""
    real_atomic_write = tasks_module.atomic_write
    results: list[Any] = []
    state = {"armed": True}

    def racing_atomic_write(context: Any) -> Any:
        if state["armed"]:
            state["armed"] = False
            results.append(compete())
        return real_atomic_write(context)

    monkeypatch.setattr(tasks_module, "atomic_write", racing_atomic_write)
    return results


def _create(context: BrainContext, *, enqueue: bool = True) -> None:
    created = create_task_impl(context, task_id="t", goal="g", agent_id="any", enqueue=enqueue)
    assert created.ok, created.error


def _handoff(context: BrainContext) -> Any:
    return handoff_task_impl(context, task_id="t", from_agent="agent_0", to_agent="agent_2", reason="r")


def test_claim_just_before_a_handoff_keeps_its_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path)
    _create(context)
    claims = _before_first_write(
        monkeypatch,
        lambda: QueueCoordinator(context).claim(
            agent_id="agent_1", server_instance_id="srv_1", task_id="t", lease_ttl_seconds=300
        ),
    )

    result = _handoff(context)

    assert claims and claims[0]["lease_id"]
    assert not result.ok
    assert "agent_1 is working on t" in (result.error or "")
    assert QueueCoordinator(context).manager.lease_holders("t") == ["agent_1"]
    assert _handoff_events(context) == []


def test_delete_just_before_a_handoff_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path)
    _create(context)
    deletes = _before_first_write(monkeypatch, lambda: delete_task_impl(context, task_id="t", reason="drop"))

    result = _handoff(context)

    assert deletes and deletes[0].ok
    assert not result.ok
    assert "was deleted" in (result.error or "")
    assert _handoff_events(context) == []


@pytest.mark.parametrize("enqueue", [True, False])
def test_failed_queue_change_leaves_no_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enqueue: bool) -> None:
    context = make_context(tmp_path)
    _create(context, enqueue=enqueue)
    original = QueueCoordinator.reassign_task_queue_item

    def fail_after_change(self: QueueCoordinator, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        raise RuntimeError("queue failed")

    monkeypatch.setattr(QueueCoordinator, "reassign_task_queue_item", fail_after_change)

    assert not _handoff(context).ok
    assert _handoff_events(context) == []
    with open_session(context.repository.engine) as db:
        owners = [row.agent_id for row in db.exec(select(QueueItemRecord)).all()]
    assert owners == (["any"] if enqueue else [])


def test_handoff_creates_a_missing_queue_row(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _create(context, enqueue=False)

    result = _handoff(context)

    assert result.ok, result.error
    assert result.data["queue"]["agent_id"] == "agent_2"
    with open_session(context.repository.engine) as db:
        assert [row.agent_id for row in db.exec(select(QueueItemRecord)).all()] == ["agent_2"]
