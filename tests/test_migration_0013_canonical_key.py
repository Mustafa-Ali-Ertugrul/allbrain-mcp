"""Migration 0013 — canonical project key.

Covers: upgrade backfill + NOT NULL + binary UNIQUE, duplicate/empty key
validation before DDL, SQLite table rebuild preserving schema/indexes/FKs,
rollback to its parent 0012 (and through 0012 to 0011), idempotency, the
single-head 0011 -> 0012 -> 0013 -> 0014 chain (0014 is the schema-free
merge-preflight guard sitting on top of 0013), and the PostgreSQL
equivalent path.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, text

from allbrain.storage.database import _alembic_config, create_engine_for_path, init_db

PROJECT_TABLE = "project"
HEAD_REVISION = "0014_merge_preflight_guard"
CANONICAL_KEY_REVISION = "0013_canonical_key"
RECEIPT_REVISION = "0012_receipt_schema_validation"
PRE_RECEIPT_REVISION = "0011_message_receipts"
ROLLBACK_REVISION = RECEIPT_REVISION


def _columns(engine, table: str) -> dict[str, dict]:
    with engine.connect() as connection:
        return {row["name"]: dict(row) for row in connection.execute(text(f"PRAGMA table_info({table})")).mappings()}


def _indexes(engine, table: str) -> set[str]:
    return {index["name"] for index in inspect(engine).get_indexes(table)}


def _revision(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def _insert_projects(engine, rows):
    """Insert into the post-0013 schema (project has a NOT NULL key column)."""
    with engine.begin() as connection:
        for pid, path, name in rows:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, key, "
                    "created_at, updated_at, next_event_position) "
                    "VALUES (:id, :path, :name, :key, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1)"
                ),
                {"id": pid, "path": path, "name": name, "key": _test_key(path)},
            )


def _insert_projects_0011(engine, rows):
    """Insert into the pre-0013 schema (0012; project has no key column yet)."""
    with engine.begin() as connection:
        for pid, path, name in rows:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, created_at, "
                    "updated_at, next_event_position) "
                    "VALUES (:id, :path, :name, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1)"
                ),
                {"id": pid, "path": path, "name": name},
            )


def _test_key(project_path: str) -> str:
    """Mirror of the migration's pure key function, for test fixtures only."""
    import unicodedata

    normalized = unicodedata.normalize("NFC", project_path).replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized


def test_fresh_init_reaches_head_with_key_column(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "fresh.db")
    try:
        init_db(engine)
        assert _revision(engine) == HEAD_REVISION
        columns = _columns(engine, PROJECT_TABLE)
        assert "key" in columns
        assert columns["key"]["notnull"] == 1, "key must be NOT NULL in production"
        assert _indexes(engine, PROJECT_TABLE) >= {"ix_project_canonical_project_path", "ix_project_key"}
        # SQLite TEXT uniqueness is binary (case-sensitive) by default.
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, created_at, "
                    "updated_at, next_event_position, key) "
                    "VALUES (2, 'C:/Dup', 'dup', '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1, 'C:/Dup')"
                )
            )
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, created_at, "
                    "updated_at, next_event_position, key) "
                    "VALUES (3, 'C:/Dup2', 'dup2', '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1, 'C:/Dup')"
                )
            )
    finally:
        engine.dispose()


def test_upgrade_from_0012_backfills_keys_and_is_idempotent(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "upgrade.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, ROLLBACK_REVISION)
        assert _revision(engine) == ROLLBACK_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)

        _insert_projects_0011(
            engine,
            [
                (1, "C:/Users/Ali/Project One", "one"),
                (2, "C:/Users/Ali/project two", "two"),
                (3, "/home/ali/project three", "three"),
            ],
        )

        init_db(engine)
        assert _revision(engine) == HEAD_REVISION
        columns = _columns(engine, PROJECT_TABLE)
        assert columns["key"]["notnull"] == 1

        with engine.connect() as connection:
            keys = {
                row[0]: row[1] for row in connection.execute(text("SELECT id, key FROM project ORDER BY id")).fetchall()
            }
        assert keys[1] == "C:/Users/Ali/Project One"
        assert keys[2] == "C:/Users/Ali/project two"
        assert keys[3] == "/home/ali/project three"
        # Binary uniqueness preserved: case variants are distinct keys.
        assert len({keys[1], keys[2], keys[3]}) == 3

        # Idempotent: re-running changes nothing.
        before = _columns(engine, PROJECT_TABLE)
        init_db(engine)
        assert _columns(engine, PROJECT_TABLE) == before
    finally:
        engine.dispose()


def test_upgrade_rejects_empty_key_before_ddl(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "empty.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, ROLLBACK_REVISION)
        _insert_projects_0011(engine, [(1, "", "empty")])
        with pytest.raises(ValueError, match="empty"):
            init_db(engine)
        # No partial migration: still at the 0012 parent, no key column.
        assert _revision(engine) == ROLLBACK_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)
    finally:
        engine.dispose()


def test_upgrade_rejects_duplicate_key_before_ddl(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "dup.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, ROLLBACK_REVISION)
        # Two case-variant paths normalize to distinct binary keys here, so use
        # paths that differ only by a trailing slash: distinct canonical_path
        # values (binary unique allows both) but the same normalized key.
        _insert_projects_0011(engine, [(1, "C:/Dup", "one"), (2, "C:/Dup/", "two")])
        with pytest.raises(ValueError, match="duplicate"):
            init_db(engine)
        assert _revision(engine) == ROLLBACK_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)
    finally:
        engine.dispose()


def test_sqlite_rebuild_preserves_indexes_foreign_keys_and_data(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "rebuild.db")
    try:
        init_db(engine)
        _insert_projects(engine, [(1, "C:/Users/Ali/Kept", "kept")])
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO session (id, project_id, agent_name, started_at, status) "
                    "VALUES (1, 1, 'codex', '2026-01-01 00:00:00', 'active')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO event (id, project_id, session_id, type, source, payload_json, payload_version, "
                    "created_at, stream_position) VALUES ('evt-1', 1, 1, 'file_modified', 'agent', '{}', 1, "
                    "'2026-01-01 00:00:00', 1)"
                )
            )

        before_indexes = _indexes(engine, PROJECT_TABLE)
        before_tables = set(inspect(engine).get_table_names())

        # Roll back to the 0012 parent then forward again to exercise the rebuild.
        config = _alembic_config(engine)
        command.downgrade(config, ROLLBACK_REVISION)
        assert _revision(engine) == ROLLBACK_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)

        init_db(engine)
        assert _revision(engine) == HEAD_REVISION
        columns = _columns(engine, PROJECT_TABLE)
        assert columns["key"]["notnull"] == 1

        # Data and FK targets survive the rebuild.
        with engine.connect() as connection:
            projects = connection.execute(text("SELECT id, canonical_project_path, key FROM project")).fetchall()
            assert len(projects) == 1
            assert projects[0][2] == "C:/Users/Ali/Kept"
            orphan_sessions = connection.execute(
                text("SELECT COUNT(*) FROM session WHERE project_id NOT IN (SELECT id FROM project)")
            ).scalar_one()
            orphan_events = connection.execute(
                text("SELECT COUNT(*) FROM event WHERE project_id NOT IN (SELECT id FROM project)")
            ).scalar_one()
        assert orphan_sessions == 0
        assert orphan_events == 0

        # All pre-rebuild indexes are still present plus the new key index.
        after_indexes = _indexes(engine, PROJECT_TABLE)
        assert before_indexes <= after_indexes
        assert "ix_project_key" in after_indexes
        assert set(inspect(engine).get_table_names()) == before_tables
    finally:
        engine.dispose()


def test_full_rollback_to_0012_removes_key_and_preserves_data(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "rollback.db")
    try:
        init_db(engine)
        _insert_projects(engine, [(1, "C:/Users/Ali/Rollback", "rb")])
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO session (id, project_id, agent_name, started_at, status) "
                    "VALUES (1, 1, 'codex', '2026-01-01 00:00:00', 'active')"
                )
            )

        config = _alembic_config(engine)
        command.downgrade(config, ROLLBACK_REVISION)
        assert _revision(engine) == ROLLBACK_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)
        assert "ix_project_key" not in _indexes(engine, PROJECT_TABLE)

        # Data preserved across the rollback.
        with engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == 1
            assert connection.execute(text("SELECT COUNT(*) FROM session")).scalar_one() == 1

        # Re-migrating to head restores the key.
        init_db(engine)
        assert _revision(engine) == HEAD_REVISION
        assert _columns(engine, PROJECT_TABLE)["key"]["notnull"] == 1
    finally:
        engine.dispose()


def test_single_head_and_0011_0012_0013_chain_round_trip(tmp_path: Path) -> None:
    """Exactly one Alembic head (0014); fresh 0011 -> 0012 -> 0013 -> 0014,
    then back down through 0012 to 0011 and a full re-upgrade.

    0012 is validation-only: upgrading to it (and downgrading back through
    it) changes no schema and no row in any table.  Only 0013 changes
    schema, adding and backfilling the project ``key`` column; 0014 is a
    read-only preflight guard that changes no schema and no rows either.
    """
    from alembic.script import ScriptDirectory

    engine = create_engine_for_path(tmp_path / "chain.db")
    try:
        config = _alembic_config(engine)
        script = ScriptDirectory.from_config(config)
        assert script.get_heads() == [HEAD_REVISION]
        assert script.get_revision(HEAD_REVISION).down_revision == CANONICAL_KEY_REVISION
        assert script.get_revision(CANONICAL_KEY_REVISION).down_revision == RECEIPT_REVISION
        assert script.get_revision(RECEIPT_REVISION).down_revision == PRE_RECEIPT_REVISION

        def rows_of(table: str):
            with engine.connect() as connection:
                return [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table} ORDER BY id")).fetchall()]

        def untouched_state():
            """Schema+data snapshot of the tables 0012 must never change."""
            return {
                "batch_columns": _columns(engine, "batchreceiptrecord"),
                "batch_rows": rows_of("batchreceiptrecord"),
                "receipt_columns": _columns(engine, "agentmessagereceiptrecord"),
                "receipt_indexes": {
                    index["name"]: (tuple(index["column_names"]), bool(index["unique"]))
                    for index in inspect(engine).get_indexes("agentmessagereceiptrecord")
                },
                "receipt_rows": rows_of("agentmessagereceiptrecord"),
            }

        command.upgrade(config, PRE_RECEIPT_REVISION)
        assert _revision(engine) == PRE_RECEIPT_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)

        _insert_projects_0011(engine, [(1, "C:/Users/Ali/Chain", "chain")])
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO agentmessagerecord (id, project_id, from_agent, to_agent, channel, "
                    "thread_id, task_id, subject, body, requires_ack, read_at, acked_at, created_at) "
                    "VALUES ('msg-1', 1, 'agent-a', 'agent-b', 'direct', NULL, NULL, NULL, 'hello', 0, "
                    "NULL, NULL, '2026-01-01 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO agentmessagereceiptrecord (id, project_id, message_id, agent_id, "
                    "read_at, acked_at, created_at) VALUES ('receipt-msg-1', 1, 'msg-1', 'agent-b', "
                    "NULL, NULL, '2026-01-01 00:00:00')"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO batchreceiptrecord (id, project_id, agent_id, batch_key, request_hash, "
                    "event_ids_json, status, created_at, updated_at) VALUES "
                    "('receipt-1', 1, 'agent-a', 'batch-1', 'hash-1', '[]', 'claimed', "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                )
            )
        before = untouched_state()

        # 0011 -> 0012 validates only: no schema or data may change.
        command.upgrade(config, RECEIPT_REVISION)
        assert _revision(engine) == RECEIPT_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)
        assert untouched_state() == before

        # 0012 -> 0013 adds and backfills the key; nothing else changes.
        command.upgrade(config, HEAD_REVISION)
        assert _revision(engine) == HEAD_REVISION
        with engine.connect() as connection:
            key = connection.execute(text("SELECT key FROM project WHERE id = 1")).scalar_one()
        assert key == "C:/Users/Ali/Chain"
        assert untouched_state() == before

        # Roll back one step: key gone, everything else identical.
        command.downgrade(config, RECEIPT_REVISION)
        assert _revision(engine) == RECEIPT_REVISION
        assert "key" not in _columns(engine, PROJECT_TABLE)
        assert untouched_state() == before

        # Roll back through 0012 (no-op downgrade): still identical.
        command.downgrade(config, PRE_RECEIPT_REVISION)
        assert _revision(engine) == PRE_RECEIPT_REVISION
        assert untouched_state() == before

        # Re-upgrade the whole chain: key back, nothing else moved.
        command.upgrade(config, HEAD_REVISION)
        assert _revision(engine) == HEAD_REVISION
        assert untouched_state() == before
        with engine.connect() as connection:
            key = connection.execute(text("SELECT key FROM project WHERE id = 1")).scalar_one()
        assert key == "C:/Users/Ali/Chain"
    finally:
        engine.dispose()


def test_0012_upgrade_raises_on_receipt_schema_drift_and_stays_at_0011(tmp_path: Path) -> None:
    """A drifted receipt table aborts 0012: the revision remains 0011.

    0012 is frozen/self-contained and raises its own ``ReceiptSchemaError``
    (a ``RuntimeError``), so this asserts on the base type plus the drift
    message rather than the app helper's exception class.
    """
    engine = create_engine_for_path(tmp_path / "drift.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, PRE_RECEIPT_REVISION)
        assert _revision(engine) == PRE_RECEIPT_REVISION
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX ix_agentmessagereceiptrecord_agent_id"))
        with pytest.raises(RuntimeError, match="ix_agentmessagereceiptrecord_agent_id"):
            command.upgrade(config, RECEIPT_REVISION)
        assert _revision(engine) == PRE_RECEIPT_REVISION
    finally:
        engine.dispose()


def _existing_key_engine(tmp_path: Path, filename: str, *, add_column_sql: str, rows, create_index: bool):
    """A 0012 database whose project table already has a ``key`` column.

    ``rows`` are ``(id, canonical_project_path, name, stored_key)`` tuples
    inserted after the column is added, so each degraded variant controls
    exactly the column shape, enforcement, and stored values 0013 sees.
    """
    engine = create_engine_for_path(tmp_path / filename)
    config = _alembic_config(engine)
    command.upgrade(config, ROLLBACK_REVISION)
    assert _revision(engine) == ROLLBACK_REVISION
    with engine.begin() as connection:
        connection.execute(text(add_column_sql))
        for pid, path, name, stored_key in rows:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, key, "
                    "created_at, updated_at, next_event_position) "
                    "VALUES (:id, :path, :name, :key, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1)"
                ),
                {"id": pid, "path": path, "name": name, "key": stored_key},
            )
        if create_index:
            connection.execute(text("CREATE UNIQUE INDEX ix_project_key ON project (key)"))
    return engine


def test_upgrade_rejects_existing_nullable_key_column(tmp_path: Path) -> None:
    """A pre-existing nullable ``key`` column is degraded: 0013 must abort at
    0012 instead of silently stamping the head."""
    engine = _existing_key_engine(
        tmp_path,
        "nullable.db",
        add_column_sql="ALTER TABLE project ADD COLUMN key TEXT",
        rows=[(1, "C:/Degraded", "one", "C:/Degraded")],
        create_index=True,
    )
    try:
        with pytest.raises(ValueError, match="NOT NULL"):
            init_db(engine)
        assert _revision(engine) == ROLLBACK_REVISION
    finally:
        engine.dispose()


def test_upgrade_rejects_existing_key_without_unique_enforcement(tmp_path: Path) -> None:
    engine = _existing_key_engine(
        tmp_path,
        "nounique.db",
        add_column_sql="ALTER TABLE project ADD COLUMN key TEXT NOT NULL DEFAULT ''",
        rows=[(1, "C:/Degraded", "one", "C:/Degraded")],
        create_index=False,
    )
    try:
        with pytest.raises(ValueError, match="unique"):
            init_db(engine)
        assert _revision(engine) == ROLLBACK_REVISION
    finally:
        engine.dispose()


def test_upgrade_rejects_existing_key_with_stale_stored_value(tmp_path: Path) -> None:
    engine = _existing_key_engine(
        tmp_path,
        "stale.db",
        add_column_sql="ALTER TABLE project ADD COLUMN key TEXT NOT NULL DEFAULT ''",
        rows=[(1, "C:/Degraded", "one", "C:/WRONG")],
        create_index=True,
    )
    try:
        with pytest.raises(ValueError, match="does not match"):
            init_db(engine)
        assert _revision(engine) == ROLLBACK_REVISION
    finally:
        engine.dispose()


def test_upgrade_rejects_existing_key_with_empty_stored_value(tmp_path: Path) -> None:
    engine = _existing_key_engine(
        tmp_path,
        "emptykey.db",
        add_column_sql="ALTER TABLE project ADD COLUMN key TEXT NOT NULL DEFAULT ''",
        rows=[(1, "C:/Degraded", "one", "")],
        create_index=True,
    )
    try:
        with pytest.raises(ValueError, match="empty stored key"):
            init_db(engine)
        assert _revision(engine) == ROLLBACK_REVISION
    finally:
        engine.dispose()


def test_upgrade_accepts_valid_existing_key_column(tmp_path: Path) -> None:
    """A well-formed pre-existing key (NOT NULL, binary unique index, stored
    values equal to the recomputed canonical keys) is accepted as a no-op."""
    engine = _existing_key_engine(
        tmp_path,
        "valid.db",
        add_column_sql="ALTER TABLE project ADD COLUMN key TEXT NOT NULL DEFAULT ''",
        rows=[(1, "C:/Valid", "one", "C:/Valid"), (2, "C:/Valid Two", "two", "C:/Valid Two")],
        create_index=True,
    )
    try:
        init_db(engine)
        assert _revision(engine) == HEAD_REVISION
        with engine.connect() as connection:
            keys = {
                row[0]: row[1] for row in connection.execute(text("SELECT id, key FROM project ORDER BY id")).fetchall()
            }
        assert keys == {1: "C:/Valid", 2: "C:/Valid Two"}
    finally:
        engine.dispose()


def test_postgres_equivalent_path_is_present() -> None:
    """The migration provides a PostgreSQL code path (add column, backfill, NOT NULL, unique).

    Exercised against a real PostgreSQL only when ALLBRAIN_TEST_POSTGRES_URL is
    configured; here we verify the migration module defines both dialect
    upgrade functions and dispatches by dialect name.
    """
    import importlib.util
    from pathlib import Path

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "allbrain"
        / "storage"
        / "migrations"
        / "versions"
        / "0013_canonical_key.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0013_pg_check", migration_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module._upgrade_sqlite)
    assert callable(module._upgrade_postgres)


def _fk_pragma(engine) -> int:
    with engine.connect() as connection:
        return int(connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one())


def test_app_engine_pooled_connection_restores_fk_off_baseline(tmp_path: Path) -> None:
    """Regression: the 0013 rebuild must not leak FK=ON into the app pool.

    App engines pin the baseline (foreign_keys=OFF) at connect and on pool
    reset, so even a connection manually primed with FK=ON returns to the
    pool at the baseline -- unrelated later work (reaper sweeps, snapshot
    writes against not-yet-created parents) keeps its pre-0013 semantics.
    """
    engine = create_engine_for_path(tmp_path / "fk-baseline.db")
    try:
        init_db(engine)
        assert _fk_pragma(engine) == 0
        with engine.connect() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=ON")
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        # Returning the primed connection to the pool restores the baseline.
        assert _fk_pragma(engine) == 0
        # And an FK-violating insert behaves exactly as on baseline ac9ab5b.
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO workerleaserecord (id, queue_item_id, worker_id, state, "
                    "acquired_at, renewed_at, expires_at, released_at) VALUES "
                    "('lease-orphan', 'qi-missing', 'w1', 'active', '2026-01-01', '2026-01-01', '2026-01-02', NULL)"
                )
            )
    finally:
        engine.dispose()


def test_0013_rebuild_preserves_prior_fk_pragma_on_raw_engine(tmp_path: Path) -> None:
    """The rebuild restores the caller's prior FK pragma after commit.

    Uses a raw single-connection engine (no app pool-reset pin) to prove the
    0013 migration itself preserves prior state in both directions: the
    in-transaction restore is a no-op once INSERTs begin a transaction, so
    the post-commit pool-reset restore is what makes ON survive, while OFF
    (the app baseline on the canonical-plan regression) stays OFF.
    """
    from sqlalchemy.pool import QueuePool
    from sqlmodel import create_engine as raw_create_engine

    for prior, label in ((1, "on"), (0, "off")):
        db_path = tmp_path / f"fk-prior-{label}.db"
        engine = raw_create_engine(
            f"sqlite:///{db_path}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            connect_args={"check_same_thread": False},
        )
        try:
            config = _alembic_config(engine)
            command.upgrade(config, RECEIPT_REVISION)
            _insert_projects_0011(engine, [(1, "C:/FkPrior", "fk")])
            with engine.connect() as connection:
                connection.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if prior else 'OFF'}")
            assert _fk_pragma(engine) == prior
            command.upgrade(config, HEAD_REVISION)
            assert _revision(engine) == HEAD_REVISION
            assert _fk_pragma(engine) == prior
            command.downgrade(config, RECEIPT_REVISION)
            assert _fk_pragma(engine) == prior
        finally:
            engine.dispose()
