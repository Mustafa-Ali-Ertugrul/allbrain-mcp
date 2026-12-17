"""Canonical project key: a stable, portable project identity column.

Revision ID: 0013_canonical_key
Revises: 0012_receipt_schema_validation

Chain note: baseline ac9ab5b had head ``0011_message_receipts`` with no
``0012`` migration present.  This worktree integrates the validated
``0012_receipt_schema_validation`` lane so ``0013`` builds directly on it via
``down_revision = "0012_receipt_schema_validation"``, producing a single linear
head ``0011 -> 0012 -> 0013`` with no forked Alembic heads.
"""

from __future__ import annotations

import unicodedata

import sqlalchemy as sa
from alembic import op
from sqlalchemy import event as _sa_event

revision = "0013_canonical_key"
down_revision = "0012_receipt_schema_validation"
branch_labels = None
depends_on = None

_TABLE_NAME = "project"
_KEY_COLUMN = "key"
_KEY_INDEX_NAME = "ix_project_key"
_PATH_INDEX_NAME = "ix_project_canonical_project_path"
_PATH_NOCASE_INDEX_NAME = "ix_project_canonical_project_path_nocase"


def _compute_canonical_key(project_path: str | None) -> str:
    """Pure canonical key: Unicode NFC, forward-slash separators, no trailing separators.

    No host OS, environment or filesystem access: the key is derived solely
    from the path string, so it is stable across SQLite, PostgreSQL and
    platforms and identical whether produced by the migration or the app.
    """
    if project_path is None:
        return ""
    normalized = unicodedata.normalize("NFC", str(project_path)).replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized


def _table_column_defs(connection) -> list:
    """Introspect the project table's column definitions.

    Returns a list of ``(name, type, notnull, default, primary_key)`` tuples so
    the table rebuild preserves the exact existing schema (nullability,
    defaults, primary key) rather than assuming a particular vintage.
    """
    rows = connection.exec_driver_sql(f"PRAGMA table_info({_TABLE_NAME})").fetchall()
    return [(row[1], row[2], bool(row[3]), row[4], bool(row[5])) for row in rows]


def _column_sql_def(name, coltype, notnull, dflt, pk) -> str:
    parts = [name, coltype or ""]
    if pk:
        parts.append("PRIMARY KEY")
    if notnull:
        parts.append("NOT NULL")
    if dflt is not None:
        parts.append(f"DEFAULT {dflt}")
    return " ".join(part for part in parts if part)


def _read_project_rows(connection) -> list:
    return connection.execute(sa.text(f"SELECT * FROM {_TABLE_NAME} ORDER BY id")).fetchall()  # nosec B608


def _validate_keys(rows) -> None:
    """Reject empty or duplicate binary keys before any DDL runs.

    Raising here aborts the migration transaction, leaving the database at the
    previous revision with no partial schema change.
    """
    seen: dict[str, int] = {}
    for row in rows:
        key = _compute_canonical_key(row.canonical_project_path)
        if not key:
            raise ValueError(f"project {row.id} has an empty canonical key; refusing to migrate")
        if key in seen:
            raise ValueError(
                f"duplicate canonical key {key!r} for projects {seen[key]} and {row.id}; refusing to migrate"
            )
        seen[key] = row.id


def _key_for_row(row) -> str:
    return _compute_canonical_key(row.canonical_project_path)


def _validate_existing_key_schema(connection, rows) -> None:
    """Validate a pre-existing ``key`` column before accepting it as migrated.

    The key column may already be present (for example when the schema was
    produced by SQLModel metadata rather than Alembic).  Accepting it silently
    would stamp a degraded head, so every part of the post-0013 contract is
    checked here and any drift raises ``ValueError`` (aborting the migration
    at the parent revision):

    * shape: ``key`` exists, is a string column, and is NOT NULL;
    * uniqueness enforcement: a binary unique index **or** unique constraint
      on exactly ``(key,)`` (SQLite reports constraint autoindexes only as
      constraints, explicit indexes as indexes; either enforces binary
      uniqueness);
    * stored values: every row's key is non-empty, equals the canonical key
      recomputed from its ``canonical_project_path``, and is unique.
    """
    inspector = sa.inspect(connection)
    columns = {column["name"]: column for column in inspector.get_columns(_TABLE_NAME)}
    key_column = columns.get(_KEY_COLUMN)
    if key_column is None:
        raise ValueError(f"project.{_KEY_COLUMN} column is missing; refusing to migrate")
    if bool(key_column["nullable"]):
        raise ValueError(f"project.{_KEY_COLUMN} must be NOT NULL; refusing to migrate a degraded schema")
    if not isinstance(key_column["type"], sa.String):
        raise ValueError(
            f"project.{_KEY_COLUMN} must be a string column but is {key_column['type']!r}; refusing to migrate"
        )
    has_unique_index = any(
        bool(index["unique"]) and tuple(index["column_names"]) == (_KEY_COLUMN,)
        for index in inspector.get_indexes(_TABLE_NAME)
    )
    has_unique_constraint = any(
        tuple(constraint["column_names"]) == (_KEY_COLUMN,)
        for constraint in inspector.get_unique_constraints(_TABLE_NAME)
    )
    if not (has_unique_index or has_unique_constraint):
        raise ValueError(
            f"project.{_KEY_COLUMN} has no binary unique index/constraint; refusing to migrate a degraded schema"
        )
    seen: dict[str, int] = {}
    for row in rows:
        stored = row.key
        if stored is None or stored == "":
            raise ValueError(f"project {row.id} has an empty stored key; refusing to migrate")
        expected = _compute_canonical_key(row.canonical_project_path)
        if stored != expected:
            raise ValueError(
                f"project {row.id} stored key {stored!r} does not match canonical key {expected!r} "
                "derived from its canonical_project_path; refusing to migrate"
            )
        if stored in seen:
            raise ValueError(
                f"duplicate stored canonical key {stored!r} for projects {seen[stored]} and {row.id}; "
                "refusing to migrate"
            )
        seen[stored] = row.id


def _schedule_fk_restore(connection, prior_fk) -> None:
    """Restore the prior ``foreign_keys`` pragma when the connection is pooled.

    ``PRAGMA foreign_keys`` is a no-op inside an open transaction, so the
    in-``finally`` restore cannot take effect after the rebuild's INSERTs have
    begun one. A one-shot pool-reset listener runs after the migration
    transaction has ended and the connection returns to the pool -- the first
    moment the pragma can actually change -- preserving the caller's prior
    connection state instead of leaking the rebuild's FK=OFF into the pool.
    """
    engine = getattr(connection, "engine", None)
    if engine is None:
        return
    value = "ON" if prior_fk else "OFF"
    state = {"done": False}

    def _restore(dbapi_connection, _connection_record, _reset_state) -> None:
        if state["done"]:
            return
        state["done"] = True
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(f"PRAGMA foreign_keys={value}")
        finally:
            cursor.close()

    _sa_event.listen(engine, "reset", _restore)


def _upgrade_sqlite(connection, rows) -> None:
    """SQLite cannot ALTER a column to NOT NULL, so rebuild the table.

    Preserves all columns, data, indexes and foreign-key targets by name.
    """
    # Restore the caller's prior FK setting afterwards: forcing ON here would
    # leak into SQLAlchemy's connection pool and silently change enforcement
    # for unrelated later work on the reused connection.
    prior_fk = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
    _schedule_fk_restore(connection, prior_fk)
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        column_defs = _table_column_defs(connection)
        new_cols = ", ".join(_column_sql_def(*definition) for definition in column_defs)
        new_cols += f", {_KEY_COLUMN} TEXT NOT NULL"
        connection.exec_driver_sql(f"CREATE TABLE {_TABLE_NAME}_new ({new_cols})")

        col_names = [definition[0] for definition in column_defs]
        insert_cols = ", ".join(col_names) + f", {_KEY_COLUMN}"
        placeholders = ", ".join(":" + name for name in col_names) + ", :key"
        insert_sql = f"INSERT INTO {_TABLE_NAME}_new ({insert_cols}) VALUES ({placeholders})"  # nosec B608
        for row in rows:
            params = {name: getattr(row, name) for name in col_names}
            params["key"] = _key_for_row(row)
            connection.execute(sa.text(insert_sql), params)

        connection.exec_driver_sql(f"DROP TABLE {_TABLE_NAME}")
        connection.exec_driver_sql(f"ALTER TABLE {_TABLE_NAME}_new RENAME TO {_TABLE_NAME}")
        connection.exec_driver_sql(f"CREATE UNIQUE INDEX {_PATH_INDEX_NAME} ON {_TABLE_NAME} (canonical_project_path)")
        connection.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_PATH_NOCASE_INDEX_NAME} "
            f"ON {_TABLE_NAME} (canonical_project_path COLLATE NOCASE)"
        )
        connection.exec_driver_sql(f"CREATE UNIQUE INDEX {_KEY_INDEX_NAME} ON {_TABLE_NAME} ({_KEY_COLUMN})")
    finally:
        connection.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if prior_fk else 'OFF'}")


def _upgrade_postgres(connection, rows) -> None:
    """PostgreSQL equivalent: add column, backfill, drop default, unique index."""
    connection.exec_driver_sql(f"ALTER TABLE {_TABLE_NAME} ADD COLUMN {_KEY_COLUMN} TEXT NOT NULL DEFAULT ''")
    for row in rows:
        connection.execute(
            sa.text(f"UPDATE {_TABLE_NAME} SET {_KEY_COLUMN} = :key WHERE id = :pid"),  # nosec B608
            {"key": _key_for_row(row), "pid": row.id},
        )
    connection.exec_driver_sql(f"ALTER TABLE {_TABLE_NAME} ALTER COLUMN {_KEY_COLUMN} DROP DEFAULT")
    connection.exec_driver_sql(f"CREATE UNIQUE INDEX {_KEY_INDEX_NAME} ON {_TABLE_NAME} ({_KEY_COLUMN})")


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    existing_columns = {column["name"] for column in inspector.get_columns(_TABLE_NAME)}
    rows = _read_project_rows(connection)
    _validate_keys(rows)

    # The key column may already be present (for example when the schema was
    # produced by SQLModel metadata rather than Alembic).  In that case the
    # migration is a no-op only after the existing schema and stored keys
    # pass full validation; a degraded pre-existing schema aborts here at the
    # parent revision instead of silently stamping the 0013 head.
    if _KEY_COLUMN in existing_columns:
        _validate_existing_key_schema(connection, rows)
        return

    dialect = connection.dialect.name
    if dialect == "sqlite":
        _upgrade_sqlite(connection, rows)
    else:
        _upgrade_postgres(connection, rows)


def _downgrade_sqlite(connection) -> None:
    prior_fk = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
    _schedule_fk_restore(connection, prior_fk)
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        column_defs = _table_column_defs(connection)
        keep = [definition for definition in column_defs if definition[0] != _KEY_COLUMN]
        new_cols = ", ".join(_column_sql_def(*definition) for definition in keep)
        connection.exec_driver_sql(f"CREATE TABLE {_TABLE_NAME}_old ({new_cols})")

        col_names = [definition[0] for definition in keep]
        select_cols = ", ".join(col_names)
        connection.execute(
            sa.text(f"INSERT INTO {_TABLE_NAME}_old ({select_cols}) SELECT {select_cols} FROM {_TABLE_NAME}")  # nosec B608
        )
        connection.exec_driver_sql(f"DROP TABLE {_TABLE_NAME}")
        connection.exec_driver_sql(f"ALTER TABLE {_TABLE_NAME}_old RENAME TO {_TABLE_NAME}")
        connection.exec_driver_sql(f"CREATE UNIQUE INDEX {_PATH_INDEX_NAME} ON {_TABLE_NAME} (canonical_project_path)")
        connection.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_PATH_NOCASE_INDEX_NAME} "
            f"ON {_TABLE_NAME} (canonical_project_path COLLATE NOCASE)"
        )
    finally:
        connection.exec_driver_sql(f"PRAGMA foreign_keys={'ON' if prior_fk else 'OFF'}")


def _downgrade_postgres(connection) -> None:
    connection.exec_driver_sql(f"DROP INDEX IF EXISTS {_KEY_INDEX_NAME}")
    connection.exec_driver_sql(f"ALTER TABLE {_TABLE_NAME} DROP COLUMN {_KEY_COLUMN}")


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        return

    dialect = connection.dialect.name
    if dialect == "sqlite":
        _downgrade_sqlite(connection)
    else:
        _downgrade_postgres(connection)
