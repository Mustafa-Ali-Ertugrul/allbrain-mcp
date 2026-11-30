from datetime import timedelta
from pathlib import Path

from allbrain.models.entities import Session, utc_now
from allbrain.models.session_summary import build_session_summary
from allbrain.server.lifecycle_session import finalize_active_session, reconcile_stale_sessions
from allbrain.storage import open_session
from allbrain.storage.history_repair import HistoryRepairer
from tests._helpers import make_context


def test_summary_excludes_quarantined_content(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    event = context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "poisonneedle", "_meta": {"quarantined": True}},
        file_path="poisonneedle.py",
    )
    events = context.repository.list_session_events(session.id)
    summary = build_session_summary(session, events, status="closed", reason="test")
    assert "poisonneedle" not in str(summary)
    assert summary["semantic_event_count"] == 0
    promoted = build_session_summary(session, events, status="closed", reason="test", promoted_ids={event.id})
    assert promoted["goals"] == ["poisonneedle"]


def test_finalization_respects_project_promotions(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    event = context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "promotedneedle", "_meta": {"quarantined": True}},
    )
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="quarantine_lifted",
        source="test",
        payload={},
        caused_by=event.id,
    )
    finalize_active_session(context)
    events = context.repository.list_session_events(session.id)
    summary = next(event for event in events if event.type == "session_summary")
    assert summary.payload["goals"] == ["promotedneedle"]


def test_finalization_does_not_launder_quarantined_goals(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "poisonneedle", "_meta": {"quarantined": True}},
    )
    finalize_active_session(context)
    summary = next(
        event for event in context.repository.list_session_events(session.id) if event.type == "session_summary"
    )
    assert "poisonneedle" not in str(summary.payload)


def test_stale_summary_excludes_quarantined_goals(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "poisonneedle", "_meta": {"quarantined": True}},
    )
    with open_session(context.repository.engine) as db:
        stored = db.get(Session, session.id)
        stored.last_heartbeat_at = utc_now() - timedelta(minutes=10)
        db.add(stored)
        db.commit()
    reconcile_stale_sessions(context, stale_after_seconds=120)
    summary = next(
        event for event in context.repository.list_session_events(session.id) if event.type == "session_summary"
    )
    assert "poisonneedle" not in str(summary.payload)


def test_history_repair_summary_excludes_quarantined_goals(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "poisonneedle", "_meta": {"quarantined": True}},
    )
    with open_session(context.repository.engine) as db:
        stored = db.get(Session, session.id)
        stored.last_heartbeat_at = utc_now() - timedelta(minutes=10)
        db.add(stored)
        db.commit()
    repairer = HistoryRepairer(
        context.repository.engine, project_path=context.project_path, target_path=tmp_path / "unused.db"
    )
    assert repairer._repair_sessions()["summaries"] == 1
    summary = next(
        event for event in context.repository.list_session_events(session.id) if event.type == "session_summary"
    )
    assert "poisonneedle" not in str(summary.payload)


def test_summary_preserves_visible_fields_without_hidden_copies(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session = context.active_session
    records = [
        ("tool_call", {"tool_name": "pytest"}),
        ("tool_call_outcome", {"ok": False, "error": "visible error"}),
        ("goal_set", {"goal": {"description": "visible goal"}, "task_id": "visible task"}),
        ("file_modified", {"change_kind": "modified"}),
    ]
    for event_type, payload in records:
        context.repository.append_event(
            project_path=context.project_path,
            session_id=session.id,
            type=event_type,
            source="test",
            payload=payload,
        )
        context.repository.append_event(
            project_path=context.project_path,
            session_id=session.id,
            type=event_type,
            source="test",
            payload={**payload, "_meta": {"quarantined": True}},
        )
    summary = build_session_summary(
        session, context.repository.list_session_events(session.id), status="closed", reason="test"
    )
    assert summary["tools"] == ["pytest"]
    assert summary["errors"] == ["visible error"]
    assert summary["goals"] == ["visible goal"]
    assert summary["task_ids"] == ["visible task"]
    assert summary["file_changes"] == {"added": 0, "modified": 1, "deleted": 0}
    assert summary["event_count"] == 4
