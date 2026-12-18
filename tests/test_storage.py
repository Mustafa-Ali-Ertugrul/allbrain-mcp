from datetime import UTC, datetime, timezone
from pathlib import Path

import pytest

from allbrain.config import canonicalize_project_path
from allbrain.models.entities import Event
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session


def make_repository(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "allbrain.db")
    init_db(engine)
    return BrainRepository(engine)


def test_get_or_create_project_uses_canonical_path(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()

    with open_session(repo.engine) as db:
        first = repo.get_or_create_project(db, project_root)
        second = repo.get_or_create_project(db, project_root / ".." / "project")

    assert first.id == second.id
    assert first.canonical_project_path == second.canonical_project_path


def test_append_event_requires_existing_session(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()

    try:
        repo.append_event(
            project_path=project_root,
            session_id=404,
            type="file_modified",
            source="agent",
            payload={},
        )
    except ValueError as exc:
        assert "does not exist" in str(exc)
    else:
        raise AssertionError("Expected invalid session_id to fail")


def test_events_are_listed_in_stable_order(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")

    first = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="first",
        source="agent",
        payload={"n": 1},
    )
    second = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="second",
        source="agent",
        payload={"n": 2},
    )

    events = repo.list_events(project_path=project_root)

    assert [event.id for event in events] == [first.id, second.id]
    assert first.id < second.id


def test_event_type_counts_after_uses_project_and_cursor(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    first_session = repo.create_session(first_root, "codex")
    second_session = repo.create_session(second_root, "codex")

    cursor = repo.append_event(
        project_path=first_root,
        session_id=first_session.id or 0,
        type="file_modified",
        source="agent",
        payload={},
    )
    for event_type in ("failure", "failure", "task_completed"):
        repo.append_event(
            project_path=first_root,
            session_id=first_session.id or 0,
            type=event_type,
            source="agent",
            payload={},
        )
    repo.append_event(
        project_path=second_root,
        session_id=second_session.id or 0,
        type="failure",
        source="agent",
        payload={},
    )

    with open_session(repo.engine) as db:
        project = repo.get_or_create_project(db, first_root)

    assert repo.event_type_counts_after(project_id=project.id or 0, event_cursor=cursor.id) == {
        "failure": 2,
        "task_completed": 1,
    }


def test_cursor_queries_use_stream_position_not_event_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from allbrain.storage import event_repository as event_repository_module

    ids = iter(["z-cursor", "a-later"])
    monkeypatch.setattr(event_repository_module, "uuid7", lambda: next(ids))

    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")

    cursor = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="file_modified",
        source="agent",
        payload={"index": 1},
    )
    later = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="task_completed",
        source="agent",
        payload={"index": 2},
    )

    with open_session(repo.engine) as db:
        project = repo.get_or_create_project(db, project_root)

    assert repo.list_events_after(project_path=project_root, event_cursor=cursor.id) == [repo.get_event(later.id)]
    assert repo.count_events_after(project_path=project_root, event_cursor=cursor.id) == 1
    assert repo.event_type_counts_after(project_id=project.id or 0, event_cursor=cursor.id) == {"task_completed": 1}


def test_list_events_after_rejects_invalid_cross_project_and_positionless_cursors(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    first_session = repo.create_session(first_root, "codex")
    second_session = repo.create_session(second_root, "codex")

    repo.append_event(
        project_path=first_root,
        session_id=first_session.id or 0,
        type="file_modified",
        source="agent",
        payload={},
    )
    other = repo.append_event(
        project_path=second_root,
        session_id=second_session.id or 0,
        type="file_modified",
        source="agent",
        payload={},
    )

    with pytest.raises(ValueError, match="does not exist"):
        repo.list_events_after(project_path=first_root, event_cursor="missing")
    with pytest.raises(ValueError, match="does not belong to project"):
        repo.list_events_after(project_path=first_root, event_cursor=other.id)


def test_list_events_after_rejects_positionless_cursor_on_legacy_schema(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "legacy.db")
    project_root = tmp_path / "legacy"
    canonical_path = canonicalize_project_path(project_root)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE project (
                id INTEGER PRIMARY KEY,
                canonical_project_path TEXT UNIQUE,
                name TEXT,
                created_at TIMESTAMP,
                updated_at TIMESTAMP,
                next_event_position INTEGER DEFAULT 1
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE session (
                id INTEGER PRIMARY KEY,
                project_id INTEGER,
                agent_name TEXT,
                started_at TIMESTAMP,
                ended_at TIMESTAMP,
                status TEXT
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE event (
                id TEXT PRIMARY KEY,
                project_id INTEGER NOT NULL,
                session_id INTEGER NOT NULL,
                agent_id TEXT,
                type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'agent',
                file_path TEXT,
                payload_json TEXT NOT NULL,
                payload_version INTEGER DEFAULT 1,
                task_hint TEXT,
                importance INTEGER,
                impact_score REAL,
                caused_by TEXT,
                branch TEXT,
                created_at TIMESTAMP,
                stream_position INTEGER,
                integrity_hash TEXT,
                meta_json TEXT
            )
            """
        )
        conn.exec_driver_sql(
            "INSERT INTO project (id, canonical_project_path, name, next_event_position) VALUES (1, ?, 'legacy', 1)",
            (canonical_path,),
        )
        conn.exec_driver_sql("INSERT INTO session (id, project_id, agent_name) VALUES (1, 1, 'legacy')")
        conn.exec_driver_sql(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, created_at, stream_position) "
            "VALUES ('cursor', 1, 1, 'file_modified', 'legacy', '{}', '2024-01-01 00:00:00', NULL)"
        )

    repo = BrainRepository(engine)

    with pytest.raises(ValueError, match="has no stream_position"):
        repo.list_events_after(project_path=project_root, event_cursor="cursor")


def test_list_events_after_can_stop_at_through_cursor(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")
    events = [
        repo.append_event(
            project_path=project_root,
            session_id=session.id or 0,
            type="file_modified",
            source="agent",
            payload={"index": index},
        )
        for index in range(5)
    ]

    page = repo.list_events_after(
        project_path=project_root,
        event_cursor=events[1].id,
        through_cursor=events[3].id,
    )

    assert [event.id for event in page] == [events[2].id, events[3].id]


def test_list_events_returns_latest_limit_in_chronological_order(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")

    for index in range(5):
        repo.append_event(
            project_path=project_root,
            session_id=session.id or 0,
            type="file_modified",
            source="agent",
            payload={"index": index},
            file_path=f"file_{index}.py",
        )

    events = repo.list_events(project_path=project_root, limit=3)

    assert [event.payload["index"] for event in events] == [2, 3, 4]


def test_list_events_limit_returns_newest_n_in_asc_order(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")

    ids: list[str] = []
    for index in range(10):
        evt = repo.append_event(
            project_path=project_root,
            session_id=session.id or 0,
            type="test",
            source="agent",
            payload={"index": index},
        )
        ids.append(evt.id)

    # Limit=5 → newest 5 events, in ASC order (indices 5-9)
    events = repo.list_events(project_path=project_root, limit=5)
    assert len(events) == 5
    assert [e.payload["index"] for e in events] == [5, 6, 7, 8, 9]
    assert [e.id for e in events] == sorted(e.id for e in events)


def test_quality_gate_stream_position_ordering_ignores_created_at(tmp_path: Path) -> None:
    repo = make_repository(tmp_path)
    project_root = tmp_path / "project"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")

    first = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="file_modified",
        source="agent",
        payload={"index": 1},
        file_path="first.py",
    )
    second = repo.append_event(
        project_path=project_root,
        session_id=session.id or 0,
        type="file_modified",
        source="agent",
        payload={"index": 2},
        file_path="second.py",
    )

    same_timestamp = datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
    with open_session(repo.engine) as db:
        first_row = db.get(Event, first.id)
        second_row = db.get(Event, second.id)
        assert first_row is not None
        assert second_row is not None
        first_row.created_at = same_timestamp
        second_row.created_at = same_timestamp
        db.add(first_row)
        db.add(second_row)
        db.commit()

    events = repo.list_events(project_path=project_root)

    assert first.id < second.id
    assert [event.id for event in events] == [first.id, second.id]


def test_payload_version_column_backfilled_on_old_schema(tmp_path: Path) -> None:
    from allbrain.config import canonicalize_project_path
    from allbrain.domains.memory.foundations.versioning import current_payload_version
    from allbrain.storage import (
        BrainRepository,
        create_engine_for_path,
        ensure_event_payload_version_column,
        ensure_stream_position_columns,
        init_db,
        open_session,
    )

    engine = create_engine_for_path(tmp_path / "legacy.db")
    canonical_path = canonicalize_project_path(tmp_path / "legacy")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE event (
                id TEXT PRIMARY KEY,
                project_id INTEGER NOT NULL,
                session_id INTEGER NOT NULL,
                agent_id TEXT,
                type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'agent',
                file_path TEXT,
                payload_json TEXT NOT NULL,
                task_hint TEXT,
                importance INTEGER,
                impact_score REAL,
                caused_by TEXT,
                branch TEXT,
                created_at TIMESTAMP,
                integrity_hash TEXT,
                meta_json TEXT
            )
            """
        )
        conn.exec_driver_sql(
            "CREATE TABLE project (id INTEGER PRIMARY KEY, canonical_project_path TEXT UNIQUE, name TEXT, "
            "created_at TIMESTAMP, updated_at TIMESTAMP)"
        )
        conn.exec_driver_sql(
            "INSERT INTO project (id, canonical_project_path, name) VALUES (1, ?, 'legacy')",
            (canonical_path,),
        )
        conn.exec_driver_sql(
            "CREATE TABLE session (id INTEGER PRIMARY KEY, project_id INTEGER, agent_name TEXT, "
            "started_at TIMESTAMP, ended_at TIMESTAMP, status TEXT)"
        )
        conn.exec_driver_sql("INSERT INTO session (id, project_id, agent_name) VALUES (1, 1, 'legacy')")
        conn.exec_driver_sql(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, created_at) "
            "VALUES ('legacy-evt-1', 1, 1, 'legacy_event', 'legacy', '{\"old\": true}', '2024-01-01 00:00:00')"
        )

    ensure_event_payload_version_column(engine)
    ensure_event_payload_version_column(engine)
    ensure_stream_position_columns(engine)
    init_db(engine)

    with open_session(engine) as db:
        row = db.get(Event, "legacy-evt-1")
    assert row is not None
    assert row.payload_version == 1

    repo = BrainRepository(engine)
    events = repo.list_events(project_path=tmp_path / "legacy", session_id=1)
    assert len(events) == 1
    assert events[0].id == "legacy-evt-1"
    assert events[0].payload == {"old": True}
    assert events[0].payload_version == current_payload_version()


def test_unversioned_sqlite_is_backed_up_and_stamped(tmp_path: Path) -> None:
    from sqlalchemy import inspect
    from sqlmodel import SQLModel

    from allbrain.storage import create_engine_for_path, ensure_stream_position_columns, init_db

    path = tmp_path / "pre_alembic.db"
    engine = create_engine_for_path(path)
    SQLModel.metadata.create_all(engine)
    ensure_stream_position_columns(engine)

    init_db(engine)

    assert "alembic_version" in inspect(engine).get_table_names()
    assert list(tmp_path.glob("pre_alembic.db.bak-*"))
