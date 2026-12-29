"""Queue and task tools: one truth for priority, owner, goal and attempts."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from allbrain.models.entities import QueueItemRecord, utc_now
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.queue import claim_task_impl
from allbrain.server.tools.tasks import (
    add_task_dependency_impl,
    assign_task_impl,
    change_task_priority_impl,
    create_task_impl,
    delete_task_impl,
    get_task_graph_impl,
    handoff_task_impl,
    update_task_impl,
)
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context


@pytest.fixture
def context(tmp_path: Path) -> Any:
    return make_context(tmp_path)


def _create(context: Any, task_id: str, goal: str = "Build the thing", **extra: Any) -> None:
    result = create_task_impl(context, task_id=task_id, goal=goal, kind="implementation", **extra)
    assert result.ok, result.error


def _enqueue(context: Any, task_id: str, **extra: Any) -> dict[str, Any]:
    extra.setdefault("goal", "Build the thing")
    extra.setdefault("agent_id", context.agent_name)
    return QueueCoordinator(context).enqueue_task(task_id=task_id, **extra)


def _row(context: Any, item_id: str) -> QueueItemRecord:
    with open_session(context.repository.engine) as db:
        return db.get(QueueItemRecord, item_id)


def _events(context: Any, event_type: str) -> list[Any]:
    return context.repository.list_events(project_path=context.project_path, types=[event_type], limit=100)


def test_a_priority_change_reaches_the_waiting_queue_row(context) -> None:
    _create(context, "t:a")
    _create(context, "t:b")
    _enqueue(context, "t:a")
    _enqueue(context, "t:b")
    assert change_task_priority_impl(context, task_id="t:b", old=3, new=5).ok

    preview = QueueCoordinator(context).preview_claimable_tasks(agent_id=context.agent_name)
    assert [item["task_id"] for item in preview["items"]] == ["t:b", "t:a"]
    assert claim_task_impl(context).data["task_id"] == "t:b"


def test_assigning_a_task_moves_its_waiting_queue_row(context) -> None:
    _create(context, "t:a")
    item = _enqueue(context, "t:a", agent_id="someone-else")

    assert assign_task_impl(context, task_id="t:a", agent_id=context.agent_name).ok

    assert _row(context, item["queue_item_id"]).agent_id == context.agent_name
    assert claim_task_impl(context).data["task_id"] == "t:a"


def test_a_claim_keeps_the_current_goal(context) -> None:
    _create(context, "t:a", goal="Old goal")
    _enqueue(context, "t:a", goal="Old goal")
    assert update_task_impl(context, task_id="t:a", goal="New goal").ok

    assert claim_task_impl(context).ok

    started = _events(context, "task_started")
    assert [event.payload["goal"] for event in started] == ["New goal"]
    graph = get_task_graph_impl(context).data
    assert "New goal" in str(graph)


def test_the_same_task_is_not_leased_twice(context) -> None:
    _create(context, "t:a")
    _enqueue(context, "t:a", workflow_id="wf-1", node_id="t:a")
    _enqueue(context, "t:a", workflow_id="wf-2", node_id="t:a")
    coordinator = QueueCoordinator(context)

    assert coordinator.claim(agent_id=context.agent_name, server_instance_id="one") is not None
    assert coordinator.claim(agent_id=context.agent_name, server_instance_id="two") is None


def test_only_the_lease_holder_can_hand_a_running_task_off(context) -> None:
    _create(context, "t:a")
    item = _enqueue(context, "t:a")
    assert claim_task_impl(context).ok

    refused = handoff_task_impl(context, task_id="t:a", from_agent="stranger", to_agent="other")
    assert not refused.ok
    assert context.agent_name in refused.error
    assert _row(context, item["queue_item_id"]).state == "leased"

    assert handoff_task_impl(context, task_id="t:a", from_agent=context.agent_name, to_agent="other").ok
    row = _row(context, item["queue_item_id"])
    assert (row.state, row.agent_id, row.attempts) == ("queued", "other", 0)


def test_a_task_that_used_all_attempts_is_reported_as_failed(context) -> None:
    _create(context, "t:a")
    item = _enqueue(context, "t:a")
    assert claim_task_impl(context).ok
    with open_write_session(context.repository.engine) as db:
        row = db.get(QueueItemRecord, item["queue_item_id"])
        row.attempts = 3
        row.lease_expires_at = utc_now() - timedelta(hours=1)
        db.add(row)
        db.commit()

    QueueCoordinator(context).recover_expired(grace_seconds=0)

    failed = _events(context, "task_failed")
    assert [event.payload["reason"] for event in failed] == ["max_attempts_exhausted"]


def test_a_reopened_prerequisite_blocks_the_claim_again(context) -> None:
    _create(context, "t:first")
    _create(context, "t:second")
    assert add_task_dependency_impl(context, task_id="t:second", depends_on="t:first").ok
    _enqueue(context, "t:second")
    done = {"task_id": "t:first", "goal": "Build the thing"}
    assert save_event_impl(context, type="task_completed", payload=done).ok
    assert save_event_impl(context, type="task_started", payload=done).ok

    assert claim_task_impl(context).data is None


def test_dependencies_must_exist_and_stay_free_of_cycles(context) -> None:
    for task_id in ("t:a", "t:b", "t:c"):
        _create(context, task_id)
    assert add_task_dependency_impl(context, task_id="t:a", depends_on="t:b").ok
    assert add_task_dependency_impl(context, task_id="t:b", depends_on="t:c").ok

    for task_id, depends_on in (("t:c", "t:a"), ("t:a", "t:a"), ("t:a", "t:none"), ("t:none", "t:a")):
        result = add_task_dependency_impl(context, task_id=task_id, depends_on=depends_on)
        assert (result.ok, result.error_code) == (False, "user_input_error"), (task_id, depends_on)
    assert len(_events(context, "task_dependency_added")) == 2


def test_changing_an_unknown_task_does_not_create_one(context) -> None:
    calls = (
        (update_task_impl, {"goal": "x"}),
        (change_task_priority_impl, {"old": 3, "new": 5}),
        (delete_task_impl, {"reason": "x"}),
    )
    for tool, arguments in calls:
        result = tool(context, task_id="t:none", **arguments)
        assert (result.ok, result.error_code) == (False, "user_input_error"), tool.__name__


@pytest.mark.parametrize("arguments", [{}, {"kind": "no-such-kind"}])
def test_an_update_needs_a_valid_change(context, arguments) -> None:
    _create(context, "t:a")
    assert not update_task_impl(context, task_id="t:a", **arguments).ok
    assert _events(context, "task_updated") == []
