"""Pre-backup migration preflight: refuse failing upgrades before any backup.

A SQLite database whose pending migration would fail must be refused before
``_backup_legacy_sqlite`` runs, so repeated start attempts leave zero backups
and never partially migrate or reanchor stored events.  Healthy upgrades
crossing ``0014`` still create exactly one backup.
"""

from __future__ import annotations

import importlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import text

from allbrain.events.integrity import attach_integrity_hash, extract_integrity_hash
from allbrain.storage import create_engine_for_path, init_db
from allbrain.storage.database import _alembic_config, _sqlite_at_head
from allbrain.storage.merge_preflight import UnsafeMergeError

_HEAD = "0014_merge_preflight_guard"
_RECEIPT_MIGRATION = importlib.import_module("allbrain.storage.migrations.versions.0012_receipt_schema_validation")


def _hashed_payloads(tag: str, count: int) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    prev_hash: str | None = None
    for step in range(1, count + 1):
        payload = attach_integrity_hash({"tag": tag, "step": step}, prev_hash)
        prev_hash = extract_integrity_hash(payload)
        payloads.append(payload)
    return payloads


def _database_at(tmp_path: Path, name: str, revision: str):
    engine = create_engine_for_path(tmp_path / name)
    config = _alembic_config(engine)
    command.upgrade(config, revision)
    return engine, config


def _add_project(connection: Any, project_id: int, path: str) -> None:
    connection.execute(
        text(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, "
            "next_event_position) VALUES (:id, :path, :name, '2026-01-01', '2026-01-01', 100)"
        ),
        {"id": project_id, "path": path, "name": f"project-{project_id}"},
    )


def _add_event(
    connection: Any,
    event_id: str,
    project_id: int,
    position: int,
    payload: dict[str, Any],
) -> None:
    session_id = project_id * 100000 + position
    connection.execute(
        text(
            "INSERT INTO session (id, project_id, agent_name, started_at, status) "
            "VALUES (:session_id, :project_id, 'tester', '2026-01-01', 'active')"
        ),
        {"session_id": session_id, "project_id": project_id},
    )
    connection.execute(
        text(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
            "payload_version, created_at, stream_position) VALUES (:event_id, :project_id, "
            ":session_id, 'event_emitted', 'agent', :payload, 1, '2026-01-01', :position)"
        ),
        {
            "event_id": event_id,
            "project_id": project_id,
            "session_id": session_id,
            "payload": json.dumps(payload),
            "position": position,
        },
    )


def _snapshot(engine: Any) -> dict[str, Any]:
    with engine.connect() as connection:
        return {
            "revision": connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
            "projects": connection.execute(
                text("SELECT id, canonical_project_path FROM project ORDER BY id")
            ).fetchall(),
            "events": connection.execute(
                text("SELECT id, project_id, stream_position, payload_json FROM event ORDER BY id")
            ).fetchall(),
        }


def _backups(db_path: Path) -> list[Path]:
    return sorted(db_path.parent.glob(f"{db_path.name}.bak-*"))


def _build_broken_0013(db_path: Path) -> None:
    engine, config = _database_at(db_path.parent, db_path.name, "0011_message_receipts")
    payloads = _hashed_payloads("broken", 3)
    tampered = dict(payloads[1])
    tampered["step"] = 999
    with engine.begin() as connection:
        _add_project(connection, 1, str(db_path.parent / "missing" / "Broken"))
        _add_event(connection, "broken-1", 1, 1, payloads[0])
        _add_event(connection, "broken-2", 1, 2, tampered)
        _add_event(connection, "broken-3", 1, 3, payloads[2])
    command.upgrade(config, "0013_canonical_key")
    engine.dispose()


def test_broken_0013_three_starts_leave_zero_backups_and_unchanged_events(tmp_path: Path) -> None:
    db_path = tmp_path / "broken-0013.db"
    _build_broken_0013(db_path)

    probe = create_engine_for_path(db_path)
    before = _snapshot(probe)
    probe.dispose()
    assert before["revision"] == "0013_canonical_key"

    for _attempt in range(3):
        engine = create_engine_for_path(db_path)
        try:
            with pytest.raises(UnsafeMergeError, match="hash-chain mismatches"):
                init_db(engine)
        finally:
            engine.dispose()

    probe = create_engine_for_path(db_path)
    after = _snapshot(probe)
    probe.dispose()
    assert after == before
    assert _backups(db_path) == []


def test_healthy_0013_to_0014_creates_exactly_one_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "healthy-0013.db"
    engine, config = _database_at(tmp_path, db_path.name, "0011_message_receipts")
    with engine.begin() as connection:
        _add_project(connection, 1, str(tmp_path / "missing" / "Healthy"))
        for position, payload in enumerate(_hashed_payloads("healthy", 2), start=1):
            _add_event(connection, f"healthy-{position}", 1, position, payload)
    command.upgrade(config, "0013_canonical_key")
    engine.dispose()
    assert _backups(db_path) == []

    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
    finally:
        engine.dispose()

    assert len(_backups(db_path)) == 1


def test_broken_0011_receipt_schema_fails_before_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "broken-0011.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0011_message_receipts")
    with engine.begin() as connection:
        connection.execute(text("DROP INDEX ix_agentmessagereceiptrecord_agent_id"))
    engine.dispose()

    for _attempt in range(2):
        engine = create_engine_for_path(db_path)
        try:
            with pytest.raises(_RECEIPT_MIGRATION.ReceiptSchemaError, match="ix_agentmessagereceiptrecord_agent_id"):
                init_db(engine)
        finally:
            engine.dispose()

    probe = create_engine_for_path(db_path)
    assert _snapshot(probe)["revision"] == "0011_message_receipts"
    probe.dispose()
    assert _backups(db_path) == []


def test_broken_0012_duplicate_canonical_key_fails_before_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "broken-0012.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0012_receipt_schema_validation")
    with engine.begin() as connection:
        _add_project(connection, 1, "C:/foo")
        _add_project(connection, 2, "C:/foo/")
    engine.dispose()

    for _attempt in range(2):
        engine = create_engine_for_path(db_path)
        try:
            with pytest.raises(ValueError, match="duplicate canonical key"):
                init_db(engine)
        finally:
            engine.dispose()

    probe = create_engine_for_path(db_path)
    assert _snapshot(probe)["revision"] == "0012_receipt_schema_validation"
    probe.dispose()
    assert _backups(db_path) == []


def test_sqlite_at_head_leaves_no_sidecars_on_clean_wal_db(tmp_path: Path) -> None:
    db_path = tmp_path / "head.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()

    assert _sqlite_at_head(str(db_path)) is True
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()


def test_sqlite_at_head_ignores_uncommitted_revision_behind_a_hot_journal(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    engine, _config = _database_at(tmp_path, source.name, "0013_canonical_key")
    engine.dispose()
    crashed = tmp_path / "crashed.db"
    writer = sqlite3.connect(source, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("CREATE TABLE pad (x)")
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE alembic_version SET version_num = ?", (_HEAD,))
        writer.executemany("INSERT INTO pad VALUES (?)", [("x" * 3000,)] * 200)
        shutil.copy(source, crashed)
        shutil.copy(f"{source}-journal", f"{crashed}-journal")
        writer.execute("ROLLBACK")
    finally:
        writer.close()

    assert _sqlite_at_head(str(crashed)) is False


def test_empty_alembic_version_with_tables_refuses_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "empty-version.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0012_receipt_schema_validation")
    with engine.begin() as connection:
        _add_project(connection, 1, str(tmp_path / "missing" / "Keep"))
        connection.execute(text("DELETE FROM alembic_version"))
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        with pytest.raises(RuntimeError, match="alembic_version"):
            init_db(engine)
    finally:
        engine.dispose()

    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM alembic_version").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM project").fetchone() == (1,)
    assert _backups(db_path) == []


def test_multiple_alembic_version_rows_refused_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "multi-version.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0013_canonical_key')"))
    finally:
        engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        with pytest.raises(RuntimeError, match="multiple"):
            init_db(engine)
    finally:
        engine.dispose()

    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM alembic_version").fetchone() == (2,)
    assert _backups(db_path) == []


_RECEIPT_TABLE_SQL = """
CREATE TABLE agentmessagereceiptrecord (
  id VARCHAR NOT NULL,
  project_id INTEGER NOT NULL,
  message_id VARCHAR NOT NULL,
  agent_id VARCHAR NOT NULL,
  read_at DATETIME,
  acked_at DATETIME,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  CONSTRAINT uq_agentmessagereceipt_message_agent UNIQUE (message_id, agent_id),
  FOREIGN KEY(project_id) REFERENCES project (id),
  FOREIGN KEY(message_id) REFERENCES agentmessagerecord (id)
)
"""

_RECEIPT_INDEXES = {
    "ix_agentmessagereceiptrecord_project_id": "project_id",
    "ix_agentmessagereceiptrecord_message_id": "message_id",
    "ix_agentmessagereceiptrecord_agent_id": "agent_id",
    "ix_agentmessagereceiptrecord_created_at": "created_at",
}


def _create_pre_0011_receipt_table(connection: Any, *, indexes: tuple[str, ...], bogus_column: bool = False) -> None:
    sql = _RECEIPT_TABLE_SQL
    if bogus_column:
        sql = sql.replace("created_at DATETIME NOT NULL,", "created_at DATETIME NOT NULL, bogus TEXT,")
    connection.execute(text(sql))
    for name in indexes:
        connection.execute(text(f"CREATE INDEX {name} ON agentmessagereceiptrecord ({_RECEIPT_INDEXES[name]})"))


def _add_project_legacy(connection: Any, project_id: int, path: str) -> None:
    connection.execute(
        text(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at) "
            "VALUES (:id, :path, :name, '2026-01-01', '2026-01-01')"
        ),
        {"id": project_id, "path": path, "name": f"project-{project_id}"},
    )


def test_pre_0011_drifted_receipt_table_refused_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "drifted-0010.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0010_event_aborted_status")
    with engine.begin() as connection:
        _create_pre_0011_receipt_table(connection, indexes=(), bogus_column=True)
    engine.dispose()

    for _attempt in range(2):
        engine = create_engine_for_path(db_path)
        try:
            with pytest.raises(_RECEIPT_MIGRATION.ReceiptSchemaError, match="unexpected column 'bogus'") as exc_info:
                init_db(engine)
            assert all("is missing from" not in violation for violation in exc_info.value.violations)
        finally:
            engine.dispose()

    probe = create_engine_for_path(db_path)
    assert _snapshot(probe)["revision"] == "0010_event_aborted_status"
    probe.dispose()
    assert _backups(db_path) == []


def test_pre_0011_receipt_table_missing_one_index_still_upgrades(tmp_path: Path) -> None:
    db_path = tmp_path / "indexed-0010.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0010_event_aborted_status")
    present = tuple(name for name in _RECEIPT_INDEXES if name != "ix_agentmessagereceiptrecord_agent_id")
    with engine.begin() as connection:
        _create_pre_0011_receipt_table(connection, indexes=present)
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
            indexes = {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'agentmessagereceiptrecord'"
                    )
                ).fetchall()
            }
        assert "ix_agentmessagereceiptrecord_agent_id" in indexes
    finally:
        engine.dispose()
    assert len(_backups(db_path)) == 1


def test_pre_0011_without_receipt_table_still_upgrades(tmp_path: Path) -> None:
    db_path = tmp_path / "no-receipt-0010.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0010_event_aborted_status")
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
            tables = {
                row[0]
                for row in connection.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'")).fetchall()
            }
        assert "agentmessagereceiptrecord" in tables
    finally:
        engine.dispose()
    assert len(_backups(db_path)) == 1


def test_pre_0009_duplicate_trailing_slash_key_refused_without_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "broken-0008.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0008_project_path_identity")
    with engine.begin() as connection:
        _add_project(connection, 1, "C:/foo")
        _add_project(connection, 2, "C:/foo/")
    engine.dispose()

    for _attempt in range(2):
        engine = create_engine_for_path(db_path)
        try:
            with pytest.raises(ValueError, match="duplicate canonical key"):
                init_db(engine)
        finally:
            engine.dispose()

    probe = create_engine_for_path(db_path)
    assert _snapshot(probe)["revision"] == "0008_project_path_identity"
    probe.dispose()
    assert _backups(db_path) == []


def test_pre_0009_case_and_separator_variant_matches_baseline(tmp_path: Path) -> None:
    db_path = tmp_path / "merged-0007.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0007_queue_project_scope")
    with engine.begin() as connection:
        _add_project(connection, 1, "C:/foo")
        _add_project(connection, 2, "C:\\foo")
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        snapshot = _snapshot(engine)
    finally:
        engine.dispose()
    assert snapshot["revision"] == _HEAD
    assert snapshot["projects"] == [(1, "C:/foo")]
    assert len(_backups(db_path)) == 1


def test_pre_0009_three_row_mixed_variants_matches_baseline(tmp_path: Path) -> None:
    db_path = tmp_path / "mixed-0007.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0007_queue_project_scope")
    with engine.begin() as connection:
        _add_project(connection, 1, "c:/foo")
        _add_project(connection, 2, "C:/foo")
        _add_project(connection, 3, "C:/foo/")
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        snapshot = _snapshot(engine)
    finally:
        engine.dispose()
    assert snapshot["revision"] == _HEAD
    assert snapshot["projects"] == [(1, "c:/foo"), (3, "C:/foo/")]
    assert len(_backups(db_path)) == 1


def test_0001_duplicate_trailing_slash_key_skips_preflight_check(tmp_path: Path) -> None:
    db_path = tmp_path / "dup-0001.db"
    engine, _config = _database_at(tmp_path, db_path.name, "0001_initial")
    with engine.begin() as connection:
        _add_project_legacy(connection, 1, "C:/foo")
        _add_project_legacy(connection, 2, "C:/foo/")
    engine.dispose()

    engine = create_engine_for_path(db_path)
    try:
        with pytest.raises(ValueError, match="duplicate canonical key"):
            init_db(engine)
    finally:
        engine.dispose()

    probe = create_engine_for_path(db_path)
    assert _snapshot(probe) == {
        "revision": "0012_receipt_schema_validation",
        "projects": [(1, "C:/foo"), (2, "C:/foo/")],
        "events": [],
    }
    probe.dispose()
    assert len(_backups(db_path)) == 1
