from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import insert
from sqlmodel import Session

import allbrain.storage.event_read as event_read
import allbrain.storage.event_repository as event_repository
from allbrain.models.entities import Event
from allbrain.server.tools.memory import build_memory_impl, retrieve_memory_impl
from tests._helpers import make_context, make_context_from_repo
from tests.test_memory_visibility import append


@pytest.mark.parametrize(
    "session_id",
    [True, False, 1.0, 1.75, 0, -1, "0", "-1", "1.75", " 1", "+1", "", None, [], {}],
)
def test_summary_rejects_non_positive_integer_provenance(tmp_path: Path, session_id):
    context = make_context(tmp_path)
    summary = append(context, type="session_summary", payload={"session_id": session_id})
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=1, exclude_unsafe_summaries=True
    )
    assert summary.id not in {event.id for event in events}


@pytest.mark.parametrize("provenance", ["integer", "digits", "missing"])
def test_summary_accepts_existing_positive_integer_provenance(tmp_path: Path, provenance: str):
    context = make_context(tmp_path)
    payload = {}
    if provenance != "missing":
        session_id = context.active_session_id
        payload["session_id"] = str(session_id) if provenance == "digits" else session_id
    summary = append(context, type="session_summary", payload=payload)
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=1, exclude_unsafe_summaries=True
    )
    assert [event.id for event in events] == [summary.id]


@pytest.mark.parametrize("session_id", [9223372036854775808, "9223372036854775808"])
def test_out_of_sqlite_range_provenance_does_not_break_healthy_memory(tmp_path: Path, session_id):
    context = make_context(tmp_path)
    append(context, payload={"task_id": "healthy", "goal": "healthy sentinel"})
    summary = append(context, type="session_summary", payload={"session_id": session_id, "goals": ["invalid sentinel"]})
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=10, exclude_unsafe_summaries=True
    )
    assert summary.id not in {event.id for event in events}
    assert build_memory_impl(context).ok
    result = retrieve_memory_impl(context, query="sentinel")
    assert result.ok
    assert [item["id"] for item in result.data["similar_workflows"]] == ["workflow:healthy"]


@pytest.mark.parametrize("provenance", ["missing", "foreign", "tainted"])
def test_summary_source_sessions_stay_fail_closed(tmp_path: Path, provenance: str):
    context = make_context(tmp_path)
    source_session_id = context.active_session_id
    assert source_session_id is not None
    if provenance == "foreign":
        root = tmp_path / "foreign"
        root.mkdir()
        foreign = make_context_from_repo(context.repository, root)
        source_session_id = foreign.active_session_id
    elif provenance == "missing":
        source_session_id += 999
    else:
        append(context, quarantined=True, type="goal_set", payload={"goal": "hidden source"})
        context = make_context_from_repo(context.repository, Path(context.project_path))
    summary = append(context, type="session_summary", payload={"session_id": source_session_id})
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=1, exclude_unsafe_summaries=True
    )
    assert summary.id not in {event.id for event in events}


def test_summary_safety_refreshes_between_calls(tmp_path: Path):
    context = make_context(tmp_path)
    summary = append(context, type="session_summary", payload={})

    def summary_visible():
        events = context.repository.list_visible_events(
            project_path=context.project_path, limit=10, exclude_unsafe_summaries=True
        )
        return summary.id in {event.id for event in events}

    assert summary_visible()
    hidden = append(context, quarantined=True)
    assert not summary_visible()
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    assert summary_visible()


def test_summary_source_scans_and_parses_scale_linearly(tmp_path: Path, monkeypatch):
    measurements = []
    for summary_count in (1000, 2000):
        root = tmp_path / str(summary_count)
        root.mkdir()
        context = make_context(root)
        hidden = append(context, quarantined=True, type="goal_set", payload={"goal": "old hidden source"})
        cutoff = datetime.now(UTC) - timedelta(hours=1)
        with Session(context.repository.engine) as db:
            source = db.get(Event, hidden.id)
            assert source is not None
            source.created_at = cutoff - timedelta(days=1)
            db.add(source)
            db.execute(
                insert(Event),
                [
                    {
                        "id": f"summary:{index}",
                        "project_id": source.project_id,
                        "session_id": context.active_session_id,
                        "type": "session_summary",
                        "payload_json": json.dumps({"session_id": context.active_session_id}),
                        "stream_position": 100 + index,
                    }
                    for index in range(summary_count)
                ],
            )
            db.commit()
        counts = {"source_scans": 0, "validity_scans": 0, "parses": 0}

        def count_statement(conn, cursor, statement, parameters, execution_context, executemany, counts=counts):
            normalized = " ".join(statement.split())
            if "SELECT event.id, event.session_id, event.payload_json" in normalized:
                counts["source_scans"] += 1
            if "SELECT session.id" in normalized:
                counts["validity_scans"] += 1

        def count_loader(original, counts=counts):
            def load(payload):
                counts["parses"] += 1
                return original(payload)

            return load

        sqlalchemy_event.listen(context.repository.engine, "before_cursor_execute", count_statement)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(event_repository, "_loads_json", count_loader(event_repository._loads_json))
                patch.setattr(event_read, "_loads_json", count_loader(event_read._loads_json))
                events = context.repository.list_visible_events(
                    project_path=context.project_path,
                    since=cutoff,
                    limit=1,
                    exclude_unsafe_summaries=True,
                )
        finally:
            sqlalchemy_event.remove(context.repository.engine, "before_cursor_execute", count_statement)
            context.repository.engine.dispose()
        assert events == []
        print(f"summaries={summary_count} counts={counts}")
        measurements.append((summary_count, counts))
    for summary_count, counts in measurements:
        assert counts["source_scans"] == 1
        assert counts["validity_scans"] == 1
        assert counts["parses"] <= 2 * summary_count + 10
    assert measurements[1][1]["parses"] <= 2 * measurements[0][1]["parses"] + 10
