"""init_db must not back up or upgrade a database whose Alembic revision is
unknown to the running code's migration script directory -- for example, a
database created or upgraded by a newer version of AllBrain.

Such a database must surface a clear, typed error instead of taking a full
backup on every start attempt and then failing with Alembic's
"Can't locate revision" error -- every retry would add another backup.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import text

import allbrain.storage.database as database_module
from allbrain.storage.database import (
    UnknownDatabaseRevisionError,
    _alembic_config,
    _backup_legacy_sqlite,
    create_engine_for_path,
    init_db,
)


def _bak_files(db_path: Path) -> list[Path]:
    """Backup files and sidecars that backup_sqlite would create for *db_path*."""
    return sorted(db_path.parent.glob(f"{db_path.name}.bak-*"))


def _base_backups(files: list[Path]) -> list[Path]:
    return [p for p in files if "-shm" not in p.name and "-wal" not in p.name]


def test_init_db_unknown_revision_raises_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.connect() as connection:
            head = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert head == "0014_merge_preflight_guard"
        engine.dispose()

        # Simulate a database produced by a newer code version.
        with sqlite3.connect(str(db_path)) as connection:
            connection.execute("UPDATE alembic_version SET version_num = '9999_future'")
            connection.commit()

        engine = create_engine_for_path(db_path)
        before = _bak_files(db_path)
        with pytest.raises(UnknownDatabaseRevisionError) as excinfo:
            init_db(engine)
        after = _bak_files(db_path)

        assert after == before, "no backup may be taken for an unknown revision"
        message = str(excinfo.value)
        assert "9999_future" in message
        assert head in message
        assert "upgrade" in message.lower() and "downgrade" in message.lower()
    finally:
        engine.dispose()


def test_init_db_unknown_revision_is_runtime_error(tmp_path: Path) -> None:
    db_path = tmp_path / "future2.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        engine.dispose()
        with sqlite3.connect(str(db_path)) as connection:
            connection.execute("UPDATE alembic_version SET version_num = '9999_future'")
            connection.commit()
        engine = create_engine_for_path(db_path)
        with pytest.raises(UnknownDatabaseRevisionError) as excinfo:
            init_db(engine)
        assert isinstance(excinfo.value, RuntimeError)
    finally:
        engine.dispose()


def test_init_db_known_older_revision_backs_up_once_and_reaches_head(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    engine = create_engine_for_path(db_path)
    try:
        config = _alembic_config(engine)
        command.upgrade(config, "0010_event_aborted_status")
        before = _bak_files(db_path)

        init_db(engine)

        after = _bak_files(db_path)
        new_backups = set(after) - set(before)
        assert len(_base_backups(new_backups)) == 1, f"expected exactly one backup, got {new_backups}"
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert revision == "0014_merge_preflight_guard"
    finally:
        engine.dispose()


class _FakeResult:
    def __init__(self, value: str) -> None:
        self._value = value

    def scalar_one_or_none(self) -> str:
        return self._value


class _FakeConnection:
    def __init__(self, revision: str) -> None:
        self._revision = revision

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False

    def exec_driver_sql(self, statement: str, parameters: object = None) -> _FakeResult:
        assert "alembic_version" in statement
        assert parameters is None
        return _FakeResult(self._revision)


class _FakeURL:
    def __init__(self, database: str) -> None:
        self.database = database

    def render_as_string(self, hide_password: bool = False) -> str:
        return f"postgresql://user:***@db.invalid/{self.database}"


class _FakePostgresEngine:
    """Minimal engine stand-in whose ``url.database`` is a catalog name."""

    dialect = SimpleNamespace(name="postgresql")

    def __init__(self, revision: str, database: str) -> None:
        self._revision = revision
        self.url = _FakeURL(database)

    def connect(self) -> _FakeConnection:
        return _FakeConnection(self._revision)


class _FakeInspector:
    def get_table_names(self) -> set[str]:
        return {"alembic_version"}


def test_init_db_postgresql_behind_head_skips_sqlite_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Behind-head PostgreSQL must still preflight/upgrade, never ``backup_sqlite``.

    Regression: ``init_db`` reads the revision for every dialect, but the
    behind-head branch used to call ``_backup_legacy_sqlite`` unconditionally,
    treating the PostgreSQL catalog name as a local SQLite path.
    """
    collision = tmp_path / "allbrain_pg_catalog"
    collision.write_bytes(b"catalog name, not a sqlite path")
    engine = _FakePostgresEngine(revision="0007_queue_project_scope", database=str(collision))

    backup_calls: list[Path] = []

    def fail_backup(path: Path) -> Path:
        backup_calls.append(path)
        raise AssertionError(f"backup_sqlite must not run for PostgreSQL, got {path}")

    legacy_calls: list[object] = []
    preflight_calls: list[object] = []
    upgrades: list[str] = []

    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", fail_backup)
    monkeypatch.setattr(database_module, "_backup_legacy_sqlite", lambda eng: legacy_calls.append(eng))
    monkeypatch.setattr(database_module, "_run_merge_preflight", lambda eng: preflight_calls.append(eng))
    monkeypatch.setattr(database_module, "inspect", lambda _eng: _FakeInspector())
    monkeypatch.setattr(database_module.command, "upgrade", lambda _config, target: upgrades.append(target))

    init_db(engine)  # type: ignore[arg-type]

    assert legacy_calls == []
    assert backup_calls == []
    # Merge preflight and the Alembic upgrade stay in place for PostgreSQL;
    # only the SQLite-file backup is skipped (operators use pg_dump).
    assert preflight_calls == [engine]
    assert upgrades == ["head"]
    assert collision.read_bytes() == b"catalog name, not a sqlite path"
    assert _bak_files(collision) == []


def test_backup_legacy_sqlite_skips_non_sqlite_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The helper itself is a no-op for non-SQLite engines, even on a name collision."""
    collision = tmp_path / "allbrain_pg_catalog"
    collision.write_bytes(b"catalog name, not a sqlite path")
    engine = _FakePostgresEngine(revision="0007_queue_project_scope", database=str(collision))

    backup_calls: list[Path] = []

    def fail_backup(path: Path) -> Path:
        backup_calls.append(path)
        raise AssertionError(f"backup_sqlite must not run for PostgreSQL, got {path}")

    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", fail_backup)

    _backup_legacy_sqlite(engine)  # type: ignore[arg-type]

    assert backup_calls == []
    assert collision.read_bytes() == b"catalog name, not a sqlite path"
    assert _bak_files(collision) == []
