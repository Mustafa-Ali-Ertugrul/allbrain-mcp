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

import pytest
from alembic import command
from sqlalchemy import text

from allbrain.storage.database import (
    UnknownDatabaseRevisionError,
    _alembic_config,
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
        assert head == "0011_message_receipts"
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
        assert revision == "0011_message_receipts"
    finally:
        engine.dispose()
