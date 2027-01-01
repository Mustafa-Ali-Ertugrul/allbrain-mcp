from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from allbrain.domains.memory.foundations import current_payload_version
from allbrain.domains.memory.memory.memory_builder import MemoryBuilder
from allbrain.domains.memory.replay.event_replay_engine import EventReplayEngine
from allbrain.events import EventType
from allbrain.models.schemas import EventRead
from allbrain.orchestrator.task_state import TASK_EVENT_TYPES, TaskStateReducer
from allbrain.server.tools.queue import claim_task_impl, fail_task_impl
from allbrain.server.tools.tasks import create_task_impl, get_task_graph_impl
from tests._helpers import make_context


def _event(index: int, event_type: str, task_id: str, **payload: object) -> EventRead:
    return EventRead(
        id=str(uuid4()),
        project_id=1,
        session_id=1,
        type=event_type,
        source="test",
        file_path=None,
        payload={"task_id": task_id, **payload},
        task_hint=None,
        agent_id="tester",
        importance=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(microseconds=index),
        payload_version=current_payload_version(),
        stream_position=index,
    )


def _memory_status(status: str) -> str:
    return {"completed": "success", "failed": "failed", "blocked": "blocked"}.get(status, "active")


def test_requeue_and_expiry_reopen_failed_tasks_but_not_terminal_tasks() -> None:
    requeued = [
        _event(0, EventType.TASK_CREATED.value, "retry", goal="retry work"),
        _event(1, EventType.TASK_FAILED.value, "retry", reason="transient"),
        _event(2, EventType.TASK_REQUEUED.value, "retry"),
        _event(3, EventType.LEASE_EXPIRED.value, "retry"),
        _event(4, EventType.TASK_COMPLETED.value, "done"),
        _event(5, EventType.TASK_REQUEUED.value, "done"),
        _event(6, EventType.TASK_DELETED.value, "removed"),
        _event(7, EventType.LEASE_EXPIRED.value, "removed"),
        _event(8, EventType.TASK_CREATED.value, "agent-failure", goal="work"),
        _event(9, EventType.AGENT_EXECUTION_FAILED.value, "agent-failure", error="worker crashed"),
    ]

    state = TaskStateReducer().build(requeued)

    assert EventType.TASK_REQUEUED.value in TASK_EVENT_TYPES
    assert EventType.LEASE_EXPIRED.value in TASK_EVENT_TYPES
    assert state["tasks"]["retry"]["status"] == "started"
    assert state["tasks"]["retry"]["failure"] is None
    assert state["tasks"]["done"]["status"] == "completed"
    assert state["tasks"]["removed"]["status"] == "deleted"
    assert state["tasks"]["agent-failure"]["status"] == "created"
    memory = {item.id: item for item in MemoryBuilder().build(requeued)}
    assert memory["workflow:agent-failure"].tags["status"] == "active"


def test_reopened_and_deleted_task_memory_statuses_follow_reducer() -> None:
    events = [
        _event(0, EventType.TASK_STARTED.value, "reopened", goal="work"),
        _event(1, EventType.TASK_COMPLETED.value, "reopened"),
        _event(2, EventType.TASK_UPDATED.value, "reopened", goal="work | next: again"),
        _event(3, EventType.TASK_CREATED.value, "deleted", goal="old work"),
        _event(4, EventType.TASK_DELETED.value, "deleted"),
        _event(5, EventType.TASK_STARTED.value, "deleted", goal="late worker event"),
    ]

    task_state = TaskStateReducer().build(events)["tasks"]
    memory = {item.id: item for item in MemoryBuilder().build(events)}

    assert task_state["reopened"]["status"] == "started"
    assert memory["workflow:reopened"].tags["status"] == "active"
    assert task_state["deleted"]["status"] == "deleted"
    assert "workflow:deleted" not in memory


def test_queue_requeue_event_reopens_task_projection(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    assert create_task_impl(context, task_id="queued", goal="retry", agent_id="codex", enqueue=True).ok
    claimed = claim_task_impl(context)
    assert claimed.ok and claimed.data is not None
    failed = fail_task_impl(
        context,
        queue_item_id=claimed.data["queue_item_id"],
        lease_id=claimed.data["lease_id"],
        reason="transient",
        requeue=True,
    )
    assert failed.ok

    graph = get_task_graph_impl(context)
    assert graph.ok and graph.data is not None
    task_view = graph.data["task_view"]
    assert task_view["tasks"]["queued"]["status"] == "started"
    assert "queued" in task_view["open_task_ids"]


def test_random_task_sequences_match_reducer_replay_and_memory_statuses() -> None:
    rng = random.Random(0xA11B)
    event_types = [
        EventType.TASK_CREATED.value,
        EventType.TASK_ASSIGNED.value,
        EventType.TASK_STARTED.value,
        EventType.TASK_BLOCKED.value,
        EventType.TASK_COMPLETED.value,
        EventType.TASK_FAILED.value,
        EventType.TASK_UPDATED.value,
        EventType.TASK_DELETED.value,
        EventType.TASK_REQUEUED.value,
        EventType.LEASE_EXPIRED.value,
        EventType.AGENT_EXECUTION_STARTED.value,
        EventType.AGENT_EXECUTION_COMPLETED.value,
        EventType.AGENT_EXECUTION_FAILED.value,
    ]
    events: list[EventRead] = []
    index = 0
    for sequence in range(64):
        for _ in range(20):
            event_type = rng.choice(event_types)
            payload: dict[str, object] = {}
            if event_type in {EventType.TASK_CREATED.value, EventType.TASK_STARTED.value, EventType.TASK_UPDATED.value}:
                payload["goal"] = f"goal {sequence} | next: step {rng.randrange(8)}"
            if event_type == EventType.TASK_FAILED.value:
                payload["reason"] = f"failure {rng.randrange(5)}"
            if event_type == EventType.AGENT_EXECUTION_FAILED.value:
                payload["error"] = f"execution {rng.randrange(5)}"
            events.append(_event(index, event_type, f"task-{sequence}", **payload))
            index += 1

    reducer_tasks = TaskStateReducer().build(events)["tasks"]
    replay_tasks = EventReplayEngine().replay(events, cursor=len(events))["final_state"]["tasks"]
    memory_items = {item.id: item for item in MemoryBuilder().build(events) if item.id.startswith("workflow:")}

    assert set(reducer_tasks) == set(replay_tasks)
    for task_id, task in reducer_tasks.items():
        status = task["status"]
        assert replay_tasks[task_id]["status"] == status
        assert set(replay_tasks[task_id]) == {"task_id", "status", "goal", "agent_id", "failure"}
        memory_item = memory_items.get(f"workflow:{task_id}")
        if status == "deleted":
            assert memory_item is None
        else:
            assert memory_item is not None
            assert memory_item.tags["status"] == _memory_status(status)
