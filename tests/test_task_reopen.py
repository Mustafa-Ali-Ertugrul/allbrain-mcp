"""A task_updated on a completed task reopens it (reducer, resume_project, warnings)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from allbrain.models.schemas import EventRead
from allbrain.orchestrator.task_state import TaskStateReducer
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.snapshots import resume_project_impl
from tests._helpers import make_context


def _event(event_id: str, event_type: str, payload: dict) -> EventRead:
    return EventRead(
        id=event_id,
        project_id=1,
        session_id=1,
        type=event_type,
        source="test",
        file_path=None,
        payload=payload,
        task_hint=None,
        importance=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _save(context, type_: str, payload: dict) -> dict:
    res = save_event_impl(context, type=type_, payload=payload)
    assert res.ok is True, res.error
    return res.data


def test_reducer_reopens_completed_task_on_update_and_recompletes() -> None:
    reducer = TaskStateReducer()
    events = [
        _event("1", "task_started", {"task_id": "t1", "goal": "t1: build"}),
        _event("2", "task_completed", {"task_id": "t1", "summary": "ok"}),
    ]
    state = reducer.build(events)
    assert state["tasks"]["t1"]["status"] == "completed"
    assert state["open_task_ids"] == []

    events.append(_event("3", "task_updated", {"task_id": "t1", "goal": "t1: build | next: fix tests"}))
    state = reducer.build(events)
    assert state["tasks"]["t1"]["status"] == "started"
    assert state["open_task_ids"] == ["t1"]
    assert state["completed_task_ids"] == []
    assert state["tasks"]["t1"]["goal"] == "t1: build | next: fix tests"

    events.append(_event("4", "task_completed", {"task_id": "t1", "summary": "again"}))
    state = reducer.build(events)
    assert state["tasks"]["t1"]["status"] == "completed"
    assert state["open_task_ids"] == []
    assert state["completed_task_ids"] == ["t1"]


def test_reducer_reopen_is_deterministic_under_incremental_apply() -> None:
    reducer = TaskStateReducer()
    events = [
        _event("1", "task_started", {"task_id": "t1", "goal": "t1"}),
        _event("2", "task_completed", {"task_id": "t1"}),
        _event("3", "task_updated", {"task_id": "t1", "goal": "t1 | next: x"}),
    ]
    full = reducer.build(events)
    incremental = reducer.apply_events(reducer.apply_events({}, events[:2]), events[2:])
    assert full == incremental


def test_resume_lists_reopened_task_with_new_next(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _save(context, "task_started", {"task_id": "p:reopen", "goal": "p: reopen"})
    _save(context, "task_completed", {"task_id": "p:reopen", "goal": "p: reopen", "summary": "ok"})
    _save(context, "task_updated", {"task_id": "p:reopen", "goal": "p: reopen | next: write the test"})

    result = resume_project_impl(context, include_git=False, use_snapshot=False, detail="full", limit=50)
    assert result.ok, result.error
    open_items = result.data["open_task_items"]
    assert {"task_id": "p:reopen", "goal": "p: reopen | next: write the test", "next": "write the test"} in open_items
    assert all(item["task_id"] != "p:reopen" for item in result.data.get("completed_items", []))


def test_reopen_warns_once_and_second_update_is_silent(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _save(context, "task_started", {"task_id": "p:twice", "goal": "p: twice"})
    _save(context, "task_completed", {"task_id": "p:twice", "goal": "p: twice", "summary": "ok"})

    first = _save(context, "task_updated", {"task_id": "p:twice", "goal": "p: twice | next: a"})
    assert first.get("warnings") == [
        "task_id 'p:twice' was already completed; this task_updated reopens it. "
        "If this is new work, start a new task_id with task_started instead."
    ]

    second = _save(context, "task_updated", {"task_id": "p:twice", "goal": "p: twice | next: b"})
    assert "warnings" not in second


def test_duplicate_completion_still_warns(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _save(context, "task_started", {"task_id": "p:dup", "goal": "p: dup"})
    _save(context, "task_completed", {"task_id": "p:dup", "goal": "p: dup", "summary": "ok"})
    second = _save(context, "task_completed", {"task_id": "p:dup", "goal": "p: dup", "summary": "again"})
    assert second.get("warnings") == ["task_id 'p:dup' was already completed; this task_completed is a duplicate."]
