"""A reopened task must not show the progress or outcome of its earlier attempt."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from allbrain.domains.memory.memory import MemoryBuilder
from allbrain.models.schemas import EventRead


def _event(index: int, event_type: str, task_id: str, **payload: Any) -> EventRead:
    return EventRead(
        id=f"event-{index}",
        project_id=1,
        session_id=1,
        type=event_type,
        source="test",
        file_path=None,
        payload={"task_id": task_id, **payload},
        task_hint=None,
        agent_id="builder",
        importance=3,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
    )


def _workflow(events: list[EventRead]):
    return next(item for item in MemoryBuilder().build(events) if item.id == "workflow:t1")


def test_reopened_task_hides_progress_and_outcome_from_before_closing() -> None:
    events = [
        _event(0, "task_started", "t1", goal="fix parser"),
        _event(1, "task_updated", "t1", done="old progress"),
        _event(2, "task_completed", "t1", solution="old fix"),
        _event(3, "task_updated", "t1", next_step="recheck"),
    ]

    item = _workflow(events)

    assert item.tags["status"] == "active"
    assert "old progress" not in item.content
    assert "old fix" not in item.content
    assert item.tags["has_done"] == "false"
    assert item.tags["outcome_fields"] == ""
    assert "outcome_event_id" not in item.tags


def test_reopening_update_done_note_is_shown() -> None:
    events = [
        _event(0, "task_started", "t1", goal="fix parser"),
        _event(1, "task_updated", "t1", done="old progress"),
        _event(2, "task_completed", "t1", solution="old fix"),
        _event(3, "task_updated", "t1", done="new progress", next_step="recheck"),
    ]

    item = _workflow(events)

    assert item.tags["status"] == "active"
    assert item.tags["has_done"] == "true"
    assert "done=new progress" in item.content
    assert "old progress" not in item.content
    assert "old fix" not in item.content
    assert item.tags["outcome_fields"] == ""


def test_never_closed_active_task_keeps_agent_execution_outcome() -> None:
    events = [
        _event(0, "task_started", "t1", goal="fix parser"),
        _event(1, "agent_execution_started", "t1"),
        _event(2, "agent_execution_completed", "t1", output="agent output"),
    ]

    item = _workflow(events)

    assert item.tags["status"] == "active"
    assert "output=agent output" in item.content
    assert item.tags["outcome_fields"] == "output"


def test_completed_task_with_late_worker_events_keeps_outcome() -> None:
    events = [
        _event(0, "task_started", "t1", goal="fix parser"),
        _event(1, "task_completed", "t1", solution="old fix"),
        _event(2, "task_requeued", "t1"),
        _event(3, "agent_execution_started", "t1"),
        _event(4, "agent_execution_failed", "t1", error="late worker failure"),
    ]

    item = _workflow(events)

    assert item.tags["status"] == "success"
    assert "solution=old fix" in item.content
    assert item.tags["outcome_fields"] == "solution"
