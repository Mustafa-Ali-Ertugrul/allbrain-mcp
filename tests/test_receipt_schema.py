"""Receipt-schema validator exactness + frozen 0012 parity.

The approved 0011 contract for ``agentmessagereceiptrecord`` is exact: the
four ordinary indexes and the ``(message_id, agent_id)`` unique pair, and
nothing beyond them.  Extra indexes (any name/columns) and extra unique
constraints must be reported as drift by both the app helper
(``allbrain.storage.receipt_schema``) and the frozen copy inlined in
migration 0012, and the two copies must agree violation-for-violation.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import text

from allbrain.storage.database import _alembic_config, create_engine_for_path, init_db
from allbrain.storage.receipt_schema import validate_agent_message_receipt_schema

RECEIPT_REVISION = "0012_receipt_schema_validation"
PRE_RECEIPT_REVISION = "0011_message_receipts"
RECEIPT_TABLE = "agentmessagereceiptrecord"

MIGRATION_0012_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "allbrain"
    / "storage"
    / "migrations"
    / "versions"
    / "0012_receipt_schema_validation.py"
)


def _load_frozen_0012():
    spec = importlib.util.spec_from_file_location("migration_0012_frozen_check", MIGRATION_0012_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _head_engine(tmp_path: Path):
    engine = create_engine_for_path(tmp_path / "receipt.db")
    init_db(engine)
    return engine


def _app_violations(engine) -> list[str]:
    with engine.connect() as connection:
        return validate_agent_message_receipt_schema(connection)


def _frozen_violations(engine) -> list[str]:
    frozen = _load_frozen_0012()
    with engine.connect() as connection:
        return frozen._validate_agent_message_receipt_schema(connection)


def test_clean_schema_validates_exact(tmp_path: Path) -> None:
    engine = _head_engine(tmp_path)
    try:
        assert _app_violations(engine) == []
        assert _frozen_violations(engine) == []
    finally:
        engine.dispose()


def test_extra_index_rejected_and_validators_agree(tmp_path: Path) -> None:
    engine = _head_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE INDEX ix_receipt_extra_check ON {RECEIPT_TABLE} (read_at)"))
        violations = _app_violations(engine)
        assert any("unexpected index 'ix_receipt_extra_check'" in v for v in violations), violations
        assert _frozen_violations(engine) == violations
    finally:
        engine.dispose()


def test_extra_unique_index_rejected(tmp_path: Path) -> None:
    engine = _head_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.execute(
                text(f"CREATE UNIQUE INDEX uq_receipt_extra_check ON {RECEIPT_TABLE} (project_id, created_at)")
            )
        violations = _app_violations(engine)
        assert any("unexpected index 'uq_receipt_extra_check'" in v for v in violations), violations
        assert _frozen_violations(engine) == violations
    finally:
        engine.dispose()


def test_extra_unique_constraint_rejected(tmp_path: Path) -> None:
    """Recreate the receipt table with every approved element plus one extra
    unique constraint: only the extra constraint may be reported."""
    engine = _head_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"DROP TABLE {RECEIPT_TABLE}"))
            connection.execute(
                text(
                    f"CREATE TABLE {RECEIPT_TABLE} ("
                    "id VARCHAR NOT NULL PRIMARY KEY, "
                    "project_id INTEGER NOT NULL REFERENCES project(id), "
                    "message_id VARCHAR NOT NULL REFERENCES agentmessagerecord(id), "
                    "agent_id VARCHAR NOT NULL, "
                    "read_at DATETIME, "
                    "acked_at DATETIME, "
                    "created_at DATETIME NOT NULL, "
                    "CONSTRAINT uq_agentmessagereceipt_message_agent UNIQUE(message_id, agent_id), "
                    "CONSTRAINT uq_receipt_extra_constraint UNIQUE(project_id, created_at)"
                    ")"
                )
            )
            for name, column in (
                ("ix_agentmessagereceiptrecord_project_id", "project_id"),
                ("ix_agentmessagereceiptrecord_message_id", "message_id"),
                ("ix_agentmessagereceiptrecord_agent_id", "agent_id"),
                ("ix_agentmessagereceiptrecord_created_at", "created_at"),
            ):
                connection.execute(text(f"CREATE INDEX {name} ON {RECEIPT_TABLE} ({column})"))
        violations = _app_violations(engine)
        assert violations == [
            "unexpected unique constraint on ('project_id', 'created_at') on agentmessagereceiptrecord"
        ], violations
        assert _frozen_violations(engine) == violations
    finally:
        engine.dispose()


def test_unexpected_index_columns_rejected(tmp_path: Path) -> None:
    """An extra index whose columns duplicate an approved index is still
    unexpected: exactness is by name and shape, not by effect."""
    engine = _head_engine(tmp_path)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE INDEX ix_receipt_dup_project ON {RECEIPT_TABLE} (project_id)"))
        violations = _app_violations(engine)
        assert any("unexpected index 'ix_receipt_dup_project'" in v for v in violations), violations
    finally:
        engine.dispose()


def test_0012_upgrade_rejects_extra_index_and_stays_at_0011(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "drift_extra.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, PRE_RECEIPT_REVISION)
        with engine.begin() as connection:
            connection.execute(text(f"CREATE INDEX ix_receipt_extra_check ON {RECEIPT_TABLE} (read_at)"))
        with pytest.raises(RuntimeError, match="unexpected index 'ix_receipt_extra_check'"):
            command.upgrade(config, RECEIPT_REVISION)
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert revision == PRE_RECEIPT_REVISION
    finally:
        engine.dispose()


def test_frozen_0012_imports_no_app_helpers() -> None:
    """Migration 0012 must be self-contained: no ``allbrain`` imports at all,
    so later app changes can never alter an already-applied migration."""
    tree = ast.parse(MIGRATION_0012_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not any(name == "allbrain" or name.startswith("allbrain.") for name in imported), imported
