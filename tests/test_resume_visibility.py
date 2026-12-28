from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlmodel import Session

from allbrain.models.entities import Event
from allbrain.server.tools.snapshots import create_snapshot_impl, resume_project_impl, resume_with_intent_impl
from tests._helpers import make_context, make_context_from_repo
from tests.test_memory_visibility import append


@pytest.mark.parametrize("use_snapshot", [False, True])
@pytest.mark.parametrize("promote", [False, True])
def test_resume_filters_transformed_flags_and_forged_promotions(tmp_path: Path, use_snapshot: bool, promote: bool):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True, type="goal_set", payload={"goal": "poison sentinel"})
    transformed = context.repository.get_event(hidden.id)
    assert transformed.quarantined
    assert "_meta" not in transformed.payload
    forged = append(context, quarantined=True, type="quarantine_lifted", caused_by=hidden.id)
    append(context, type="quarantine_lifted", caused_by=forged.id)
    if promote:
        append(context, type="quarantine_lifted", caused_by=hidden.id)
    if use_snapshot:
        assert create_snapshot_impl(context, force=True, limit=1).ok
    result = resume_project_impl(context, include_git=False, use_snapshot=use_snapshot, detail="full", limit=1)
    assert result.ok, result.error
    assert ("poison sentinel" in json.dumps(result.data)) is promote


@pytest.mark.parametrize("use_snapshot", [False, True])
def test_empty_filtered_history_cannot_fall_back_to_raw_repository(tmp_path: Path, use_snapshot: bool):
    context = make_context(tmp_path)
    append(context, quarantined=True, type="goal_set", payload={"goal": "empty poison sentinel"})
    result = resume_project_impl(context, include_git=False, use_snapshot=use_snapshot, detail="full", limit=1)
    assert result.ok, result.error
    assert "empty poison sentinel" not in json.dumps(result.data)
    assert result.data["event_count"] == 0


def test_old_poisoned_snapshot_is_replayed_safely(tmp_path: Path):
    from allbrain.snapshot import SnapshotBuilder
    from allbrain.storage.snapshot_repo import SnapshotRepo

    context = make_context(tmp_path)
    append(context, quarantined=True, type="goal_set", payload={"goal": "persisted poison sentinel"})
    clean_snapshot = create_snapshot_impl(context, force=True, limit=1)
    assert clean_snapshot.ok, clean_snapshot.error
    assert "persisted poison sentinel" not in json.dumps(clean_snapshot.data)

    project = context.repository.get_project_by_path(context.project_path)
    raw_events = context.repository.list_events(project_path=context.project_path, limit=10)
    state, metadata = SnapshotBuilder().build(raw_events)  # what older versions stored
    poisoned = SnapshotRepo(context.repository.engine).save(
        project_id=project.id, event_cursor=raw_events[-1].id, state=state, metadata=metadata
    )
    assert "persisted poison sentinel" in json.dumps(poisoned.model_dump(mode="json"))

    result = resume_project_impl(context, include_git=False, use_snapshot=True, detail="full", limit=1)
    assert result.ok, result.error
    assert "persisted poison sentinel" not in json.dumps(result.data)
    assert result.data["snapshot_used"] is False


def test_snapshot_delta_filters_hidden_events_and_keeps_safe_events(tmp_path: Path):
    context = make_context(tmp_path)
    append(context, type="goal_set", payload={"goal": "clean baseline"})
    snapshot = create_snapshot_impl(context, force=True, limit=1)
    assert snapshot.ok
    append(context, quarantined=True, type="goal_set", payload={"goal": "delta poison sentinel"})
    append(context, type="task_started", payload={"task": "safe delta task"})
    result = resume_project_impl(context, include_git=False, use_snapshot=True, detail="full", limit=1)
    assert result.ok, result.error
    assert "delta poison sentinel" not in json.dumps(result.data)
    assert "safe delta task" in result.data["open_tasks"]
    assert result.data["snapshot_used"] is True
    assert result.data["snapshot_cursor"] == snapshot.data["event_cursor"]


def test_clean_promotion_before_snapshot_restores_hidden_delta(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True, type="goal_set", payload={"goal": "promoted sentinel"})
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    snapshot = create_snapshot_impl(context, force=True, limit=1)
    assert snapshot.ok
    for n in range(4):
        append(context, type="file_modified", payload={"n": n})
    result = resume_project_impl(context, include_git=False, use_snapshot=True, detail="full", limit=1)
    assert result.ok, result.error
    assert result.data["goal"] == "promoted sentinel"


@pytest.mark.parametrize("use_snapshot", [False, True])
@pytest.mark.parametrize("payload_session", [False, True])
def test_resume_excludes_persisted_summary_laundering(tmp_path: Path, use_snapshot: bool, payload_session: bool):
    context = make_context(tmp_path)
    source_id = context.active_session_id
    append(context, quarantined=True, type="goal_set", payload={"goal": "summary poison sentinel"})
    if payload_session:
        context = make_context_from_repo(context.repository, Path(context.project_path), agent="summary")
    append(
        context,
        type="session_summary",
        payload={
            "session_id": source_id,
            "goals": ["summary poison sentinel"],
            "status": "closed",
        },
    )
    if use_snapshot:
        assert create_snapshot_impl(context, force=True, limit=1).ok
    result = resume_project_impl(context, include_git=False, use_snapshot=use_snapshot, detail="full", limit=1)
    assert result.ok, result.error
    assert "summary poison sentinel" not in json.dumps(result.data)


@pytest.mark.parametrize("use_snapshot", [False, True])
def test_include_quarantined_is_explicit_opt_in(tmp_path: Path, use_snapshot: bool):
    context = make_context(tmp_path)
    append(context, quarantined=True, type="goal_set", payload={"goal": "opt in sentinel"})
    if use_snapshot:
        assert create_snapshot_impl(context, force=True).ok
    result = resume_project_impl(
        context, include_git=False, use_snapshot=use_snapshot, detail="full", include_quarantined=True, limit=1
    )
    assert result.ok, result.error
    assert "opt in sentinel" in json.dumps(result.data)


@pytest.mark.parametrize("use_snapshot", [False, True])
def test_intent_resume_cannot_bypass_visibility(tmp_path: Path, use_snapshot: bool):
    context = make_context(tmp_path)
    append(context, quarantined=True, type="goal_set", payload={"goal": "intent poison sentinel"})
    if use_snapshot:
        assert create_snapshot_impl(context, force=True).ok
    result = resume_with_intent_impl(context, include_git=False, use_snapshot=use_snapshot, limit=1)
    assert result.ok, result.error
    assert "intent poison sentinel" not in json.dumps(result.data)


def test_escaped_legacy_metadata_cannot_bypass_snapshot_gate(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True, type="goal_set", payload={"goal": "escaped poison sentinel"})
    assert create_snapshot_impl(context, force=True).ok
    with Session(context.repository.engine) as db:
        event = db.get(Event, hidden.id)
        event.payload_json = event.payload_json.replace('"quarantined"', '"\\u0071uarantined"')
        db.add(event)
        db.commit()
    result = resume_project_impl(context, include_git=False, use_snapshot=True, detail="full", limit=1)
    assert result.ok, result.error
    assert "escaped poison sentinel" not in json.dumps(result.data)


def test_resume_fails_closed_when_promotion_lookup_fails(tmp_path: Path, monkeypatch):
    from allbrain.models.schemas import UserInputError

    context = make_context(tmp_path)
    append(context, quarantined=True, type="goal_set", payload={"goal": "unavailable poison sentinel"})
    assert create_snapshot_impl(context, force=True).ok

    def fail(**kwargs):
        raise UserInputError("promotion unavailable")

    monkeypatch.setattr(context.repository, "get_promoted_event_ids", fail)
    result = resume_project_impl(context, include_git=False, use_snapshot=True)
    assert not result.ok
    assert result.data is None


@pytest.mark.parametrize("source_id", [True, 1.5, -1, 0, "1.0", " 1", None, 9223372036854775808])
def test_invalid_summary_source_is_excluded(tmp_path: Path, source_id):
    from allbrain.server.tools.snapshots import _resume_inputs

    context = make_context(tmp_path)
    summary = append(context, type="session_summary", payload={"session_id": source_id})
    events, _, _ = _resume_inputs(context, limit=1, use_snapshot=False)
    assert summary.id not in {event.id for event in events}


def test_foreign_summary_session_is_excluded(tmp_path: Path):
    from allbrain.server.tools.snapshots import _resume_inputs

    context = make_context(tmp_path)
    other_root = tmp_path / "foreign"
    other_root.mkdir()
    other = make_context_from_repo(context.repository, other_root)
    summary = append(context, type="session_summary", payload={"session_id": other.active_session_id})
    events, _, _ = _resume_inputs(context, limit=1, use_snapshot=False)
    assert summary.id not in {event.id for event in events}


def test_summary_returns_after_source_promotion(tmp_path: Path):
    from allbrain.server.tools.snapshots import _resume_inputs

    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    summary = append(context, type="session_summary", payload={"session_id": context.active_session_id})
    events, _, _ = _resume_inputs(context, limit=1, use_snapshot=False)
    assert summary.id not in {event.id for event in events}
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    events, _, _ = _resume_inputs(context, limit=1, use_snapshot=False)
    assert summary.id in {event.id for event in events}


def test_snapshot_keeps_preexisting_intent_history(tmp_path: Path):
    context = make_context(tmp_path)
    append(context, type="task_started", payload={"task": "retained intent sentinel", "task_id": "retained"})
    assert create_snapshot_impl(context, force=True).ok
    optimized = resume_with_intent_impl(context, include_git=False, use_snapshot=True, detail="full")
    replayed = resume_with_intent_impl(context, include_git=False, use_snapshot=False, detail="full")
    assert optimized.ok and replayed.ok
    assert optimized.data["intent_view"] == replayed.data["intent_view"]
    assert optimized.data["intent_graph"] == replayed.data["intent_graph"]
    assert optimized.data["decision_view"]["required_action"] == "continue_intent"


@pytest.mark.parametrize("dialect", ["postgresql", "mysql"])
def test_non_sqlite_resume_avoids_sqlite_json_function(tmp_path: Path, monkeypatch, dialect: str):
    from sqlalchemy import event as sqlalchemy_event

    context = make_context(tmp_path)
    append(context, type="goal_set", payload={"goal": "portable snapshot sentinel"})
    assert create_snapshot_impl(context, force=True).ok

    def reject_sqlite_function(conn, cursor, statement, parameters, execution_context, executemany):
        assert "json_extract" not in statement.lower()
        if "lock_timeout" in statement or "pg_advisory_xact_lock" in statement:
            statement = "SELECT 1"  # the database behind the PostgreSQL name is still SQLite
        return statement, parameters

    sqlalchemy_event.listen(context.repository.engine, "before_cursor_execute", reject_sqlite_function, retval=True)
    try:
        monkeypatch.setattr(context.repository.engine.dialect, "name", dialect)
        result = resume_project_impl(context, include_git=False, use_snapshot=True, detail="full")
        assert result.ok, result.error
        assert result.data["goal"] == "portable snapshot sentinel"
        assert result.data["snapshot_used"] is True
    finally:
        sqlalchemy_event.remove(context.repository.engine, "before_cursor_execute", reject_sqlite_function)
