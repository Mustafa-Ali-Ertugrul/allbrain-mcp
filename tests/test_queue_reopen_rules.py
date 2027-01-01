"""Reopening finished queue rows: completed steps stay completed, deleted rows stay deleted."""

from __future__ import annotations

from pathlib import Path

from sqlmodel import select

from allbrain.models.entities import QueueItemRecord
from allbrain.server.queueing import QueueManager
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.queue import claim_task_impl
from allbrain.server.tools.tasks import (
    assign_task_impl,
    create_task_impl,
    delete_task_impl,
    get_task_graph_impl,
    handoff_task_impl,
)
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context


def _add_steps(context, task_id: str, states: tuple[str, ...], *, agent: str = "agent-a") -> list[str]:
    assert create_task_impl(context, task_id=task_id, goal="Multi", agent_id=agent, enqueue=False).ok
    manager = QueueManager(context)
    ids: list[str] = []
    for index in range(1, len(states) + 1):
        item = manager.enqueue_task(
            task_id=task_id,
            node_id=f"step-{index}",
            workflow_id=f"wf-{index}",
            goal=f"Work step-{index}",
            agent_id=agent,
        )
        ids.append(item["queue_item_id"])
    with open_write_session(context.repository.engine) as db:
        for item_id, state in zip(ids, states, strict=True):
            row = db.get(QueueItemRecord, item_id)
            assert row is not None
            row.state = state
            row.attempts = 1 if state == "completed" else 3
            db.add(row)
    return ids


def _rows(context, ids: list[str]) -> list[tuple[str, str]]:
    with open_session(context.repository.engine) as db:
        rows = [db.get(QueueItemRecord, item_id) for item_id in ids]
    return [(row.state, row.agent_id) for row in rows if row is not None]


def _task(context, task_id: str) -> dict:
    return get_task_graph_impl(context).data["task_view"]["tasks"][task_id]


def test_targeted_claim_reopens_only_the_failed_step(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    ids = _add_steps(context, "t-step", ("completed", "failed"))

    answer = claim_task_impl(context, task_id="t-step").model_dump(mode="json")

    assert answer["ok"] is True and answer["data"]
    assert answer["data"]["node_id"] == "step-2"
    assert answer["data"]["attempts"] == 1
    assert _rows(context, ids) == [("completed", "agent-a"), ("leased", "agent-a")]
    task = _task(context, "t-step")
    assert (task["status"], task["owner"]) == ("in_progress", "agent-a")


def test_assign_task_reopens_only_the_failed_step(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    ids = _add_steps(context, "t-step", ("completed", "failed"))

    result = assign_task_impl(context, task_id="t-step", agent_id="agent-b")

    assert result.ok, result.error
    assert _rows(context, ids) == [("completed", "agent-a"), ("queued", "agent-b")]
    with open_session(context.repository.engine) as db:
        attempts = [db.get(QueueItemRecord, item_id).attempts for item_id in ids]
    assert attempts == [1, 0]
    task = _task(context, "t-step")
    assert (task["status"], task["owner"]) == ("assigned", "agent-b")


def test_handoff_after_recreate_replaces_a_deleted_row(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    assert create_task_impl(context, task_id="t-del", goal="V1", agent_id="agent-a", enqueue=True).ok
    with open_session(context.repository.engine) as db:
        old = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "t-del")).one()
        old_id = old.id
    assert delete_task_impl(context, task_id="t-del", reason="gone").ok
    assert save_event_impl(context, type="task_created", payload={"task_id": "t-del", "goal": "V2"}).ok

    result = handoff_task_impl(context, task_id="t-del", from_agent="agent-a", to_agent="agent-b", reason="pass")

    assert result.ok, result.error
    queue = result.data["queue"]
    assert (queue["state"], queue["agent_id"]) == ("queued", "agent-b")
    assert queue["queue_item_id"] != old_id
    with open_session(context.repository.engine) as db:
        rows = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "t-del")).all()
        assert {row.id: (row.state, row.agent_id) for row in rows} == {
            old_id: ("deleted", "agent-a"),
            queue["queue_item_id"]: ("queued", "agent-b"),
        }
    task = _task(context, "t-del")
    assert (task["status"], task["owner"]) == ("assigned", "agent-b")


def test_only_deleted_rows_answer_like_a_task_without_rows(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    assert create_task_impl(context, task_id="t-revived", goal="V1", agent_id="agent-a", enqueue=True).ok
    assert delete_task_impl(context, task_id="t-revived", reason="gone").ok
    assert save_event_impl(context, type="task_created", payload={"task_id": "t-revived", "goal": "V2"}).ok
    assert create_task_impl(context, task_id="t-plain", goal="V2", agent_id="agent-a", enqueue=False).ok

    revived = claim_task_impl(context, task_id="t-revived").model_dump(mode="json")
    plain = claim_task_impl(context, task_id="t-plain").model_dump(mode="json")

    assert revived["ok"] is True and revived["data"] is None
    assert revived["reason"] == plain["reason"]
    assert revived["reason"]["code"] == "not_queued"


def test_handoff_to_the_same_agent_after_recreate_creates_a_fresh_row(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    assert create_task_impl(context, task_id="t-same", goal="V1", agent_id="agent-a", enqueue=True).ok
    with open_session(context.repository.engine) as db:
        old_id = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "t-same")).one().id
    assert delete_task_impl(context, task_id="t-same", reason="gone").ok
    assert save_event_impl(context, type="task_created", payload={"task_id": "t-same", "goal": "V2"}).ok

    result = handoff_task_impl(context, task_id="t-same", from_agent="agent-a", to_agent="agent-a", reason="again")

    assert result.ok, result.error
    queue = result.data["queue"]
    assert (queue["state"], queue["agent_id"]) == ("queued", "agent-a")
    assert queue["queue_item_id"] != old_id
    with open_session(context.repository.engine) as db:
        rows = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "t-same")).all()
        assert {row.id: row.state for row in rows} == {
            old_id: "deleted",
            queue["queue_item_id"]: "queued",
        }
    assert _task(context, "t-same")["status"] == "assigned"


def test_a_task_with_only_completed_rows_keeps_the_existing_reopen_rules(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    claim_ids = _add_steps(context, "t-claim", ("completed", "completed"))
    assigned = claim_task_impl(context, task_id="t-claim").model_dump(mode="json")
    assert assigned["ok"] and assigned["data"]
    assert assigned["data"]["node_id"] == "step-1"
    assert _rows(context, claim_ids) == [("leased", "agent-a"), ("completed", "agent-a")]

    assign_ids = _add_steps(context, "t-assign", ("completed", "completed"))
    result = assign_task_impl(context, task_id="t-assign", agent_id="agent-b")
    assert result.ok, result.error
    assert _rows(context, assign_ids) == [("queued", "agent-b"), ("queued", "agent-b")]

    handoff_ids = _add_steps(context, "t-handoff", ("completed", "completed"))
    result = handoff_task_impl(context, task_id="t-handoff", from_agent="agent-a", to_agent="agent-b", reason="move")
    assert result.ok, result.error
    assert _rows(context, handoff_ids) == [("completed", "agent-a"), ("queued", "agent-b")]
    assert _task(context, "t-handoff")["owner"] == "agent-b"


def test_a_task_with_only_failed_rows_keeps_the_existing_reopen_rules(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="agent-a", server_instance_id="w-a")
    claim_ids = _add_steps(context, "t-claim", ("failed", "failed"))
    claimed = claim_task_impl(context, task_id="t-claim").model_dump(mode="json")
    assert claimed["ok"] and claimed["data"]
    assert claimed["data"]["node_id"] == "step-1"
    assert _rows(context, claim_ids) == [("leased", "agent-a"), ("failed", "agent-a")]

    assign_ids = _add_steps(context, "t-assign", ("failed", "failed"))
    result = assign_task_impl(context, task_id="t-assign", agent_id="agent-b")
    assert result.ok, result.error
    assert _rows(context, assign_ids) == [("queued", "agent-b"), ("queued", "agent-b")]
    with open_session(context.repository.engine) as db:
        assert [db.get(QueueItemRecord, item_id).attempts for item_id in assign_ids] == [0, 0]

    handoff_ids = _add_steps(context, "t-handoff", ("failed", "failed"))
    result = handoff_task_impl(context, task_id="t-handoff", from_agent="agent-a", to_agent="agent-b", reason="move")
    assert result.ok, result.error
    assert _rows(context, handoff_ids) == [("queued", "agent-b"), ("queued", "agent-b")]
    assert _task(context, "t-handoff")["owner"] == "agent-b"
