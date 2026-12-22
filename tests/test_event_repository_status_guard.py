"""Regression tests for the ``event.status`` schema-introspection guard.

The ``status`` column exists only after Alembic 0010.  On legacy (pre-0010)
and table-less databases every event reads as active:
``_status_column_available`` must return ``False`` instead of propagating
introspection errors, and repository reads must not raise.
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from sqlalchemy import inspect

from allbrain.storage import BrainRepository, create_engine_for_path, event_repository, init_db, open_session
from allbrain.storage import database as database_module


def _upgrade(engine, revision: str) -> None:
    command.upgrade(database_module._alembic_config(engine), revision)


def test_status_column_available_is_false_on_tableless_database(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "tableless.db")
    try:
        with open_session(engine) as db:
            assert inspect(db.connection()).get_table_names() == []
            assert event_repository._status_column_available(db) is False
    finally:
        engine.dispose()


def test_list_events_on_head_schema_without_projects_returns_empty(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "head_empty.db")
    try:
        init_db(engine)
        repo = BrainRepository(engine)
        project_root = tmp_path / "project"
        project_root.mkdir()
        assert repo.list_events(project_path=project_root) == []
        assert repo.list_visible_events(project_path=project_root) == []
    finally:
        engine.dispose()


def test_legacy_pre_0010_schema_guard_then_head_active_aborted_behavior(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "legacy.db")
    try:
        _upgrade(engine, "0009_project_path_codec_identity")
        project_root = tmp_path / "project"
        project_root.mkdir()
        repo = BrainRepository(engine)
        session = repo.create_session(project_root, "codex")
        first = repo.append_event_read(
            project_path=project_root,
            session_id=session.id or 0,
            type="file_modified",
            source="test",
            payload={"n": 1},
        )
        second = repo.append_event_read(
            project_path=project_root,
            session_id=session.id or 0,
            type="file_modified",
            source="test",
            payload={"n": 2},
        )

        # Legacy schema has no status column: introspection reports False and
        # the legacy append path (raw SQL without the status column) works.
        with open_session(engine) as db:
            assert event_repository._status_column_available(db) is False

        # Migrate to head: the status column appears and active/aborted filtering applies.
        _upgrade(engine, "head")
        with open_session(engine) as db:
            assert event_repository._status_column_available(db) is True
        repo.events.abort_events(project_path=project_root, event_ids=[first.id])
        assert [event.id for event in repo.list_events(project_path=project_root)] == [second.id]
        assert repo.get_event(first.id) is None
        assert [event.id for event in repo.list_visible_events(project_path=project_root)] == [second.id]
    finally:
        engine.dispose()
