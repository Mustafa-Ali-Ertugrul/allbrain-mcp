"""Rollback must preserve event hash-chain integrity under concurrency.

Approach: rollback marks events ``aborted`` instead of unlinking rows, so
concurrent appends never point ``prev_hash`` at a deleted row.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from allbrain.domains.memory.runtime_core import SystemDecisionPipeline
from allbrain.events import EventType
from allbrain.models.entities import Event
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from tests._helpers import make_context, make_repo


def objective():
    return {
        "objective_id": "obj_rollback_integrity",
        "task_id": "task_rollback_integrity",
        "goal": "rollback chain integrity",
        "kind": "implementation",
        "priority": 3,
        "risk_level": "low",
        "expected_value": 10,
        "estimated_cost": 1,
        "confidence": 0.9,
        "agent_id": "codex",
    }


def _failing_step_execute(state, _services):
    state.publish(EventType.TASK_CREATED.value, {"task_id": "task_rollback_integrity"})
    raise RuntimeError("pipeline step exploded")


def _session_id(context) -> int:
    return context.active_session.id or 0


def _capture_status(repo: BrainRepository, event_id: str) -> str | None:
    with open_session(repo.engine) as db:
        row = db.exec(select(Event.status).where(Event.id == event_id)).first()
    return None if row is None else row[0]


def test_rollback_concurrent_append_keeps_chain_valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path)
    repo: BrainRepository = context.repository
    session_id = _session_id(context)

    captured_ids: list[str] = []
    concurrent_id: list[str] = []

    original_abort = repo.events.abort_events

    def abort_spy(*, project_path, event_ids):
        captured_ids.extend(event_ids)
        # Another agent appends after this run's events, before rollback completes.
        event = repo.append_event_read(
            project_path=project_path,
            session_id=session_id,
            type="allbrain.test.concurrent_append",
            source="test",
            payload={"after_run": True},
        )
        concurrent_id.append(event.id)
        return original_abort(project_path=project_path, event_ids=event_ids)

    monkeypatch.setattr(repo.events, "abort_events", abort_spy)

    broken = type("BrokenStep", (), {"execute": staticmethod(_failing_step_execute)})()
    with pytest.raises(RuntimeError):
        SystemDecisionPipeline(steps=[broken]).run(context, objective())

    assert captured_ids, "rollback must have observed run events"
    assert concurrent_id, "concurrent append must have raced rollback"

    # Physical hash chain survives: no deleted row, so no dangling prev_hash.
    integrity = repo.verify_integrity(context.project_path)
    assert integrity["ok"] is True, integrity

    visible_ids = {event.id for event in repo.list_events(project_path=context.project_path, limit=5000)}
    overlap = set(captured_ids) & visible_ids
    assert not overlap, f"rolled-back events still visible: {overlap}"
    assert concurrent_id[0] in visible_ids
    for event_id in captured_ids:
        assert repo.get_event(event_id) is None
    assert repo.get_event(concurrent_id[0]) is not None

    # Projection/summary paths agree with active reads.
    summary = repo.summarize_events(project_path=context.project_path)
    visible_events = repo.list_events(project_path=context.project_path, limit=5000)
    visible_ids = {event.id for event in visible_events}
    assert summary["total"] == len(visible_events)
    assert EventType.TASK_CREATED.value not in summary.get("by_type", {})
    assert "allbrain.test.concurrent_append" in summary.get("by_type", {})

    # Second rollback of the same run is a no-op: nothing active left to abort.
    assert repo.events.abort_events(project_path=context.project_path, event_ids=captured_ids) == 0
    integrity = repo.verify_integrity(context.project_path)
    assert integrity["ok"] is True, integrity

    # No dangling visible references.
    ids = {event.id for event in repo.list_events(project_path=context.project_path, limit=5000)}
    for event in repo.list_events(project_path=context.project_path, limit=5000):
        assert event.caused_by is None or event.caused_by in ids

    # The row remains as a chain link with the aborted marker.
    assert _capture_status(repo, captured_ids[0]) == "aborted"


def test_abort_events_is_idempotent_and_project_scoped(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    repo = context.repository
    session_id = _session_id(context)
    event = repo.append_event_read(
        project_path=context.project_path,
        session_id=session_id,
        type="file_modified",
        source="test",
        payload={"note": "temporary"},
    )

    assert repo.events.abort_events(project_path=context.project_path, event_ids=[event.id]) == 1
    assert repo.events.abort_events(project_path=context.project_path, event_ids=[event.id]) == 0
    assert repo.get_event(event.id) is None
    assert repo.list_events(project_path=context.project_path, limit=10) == []
    assert repo.verify_integrity(context.project_path)["ok"] is True

    assert repo.events.abort_events(project_path=tmp_path / "other_project", event_ids=[event.id]) == 0
    assert repo.events.abort_events(project_path=context.project_path, event_ids=["does-not-exist"]) == 0


def test_abort_events_requires_existing_project(tmp_path: Path) -> None:
    repo, _project_root = make_repo(tmp_path / "other")
    assert repo.events.abort_events(project_path=tmp_path / "missing", event_ids=["any"]) == 0
