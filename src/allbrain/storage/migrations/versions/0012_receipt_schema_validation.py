"""Validation-only step for the existing 0011 receipt table.

Revision ID: 0012_receipt_schema_validation
Revises: 0011_message_receipts

This revision changes no tables, columns, indexes, or rows.  Its upgrade
inspects ``agentmessagereceiptrecord`` against the approved 0011 contract
and raises ``ReceiptSchemaError`` on any drift, so a drifted database
stays at revision ``0011_message_receipts`` instead of advancing.
Downgrade is a no-op because validation leaves nothing behind to undo.

Frozen validator: the inspection logic below is a self-contained copy of
the approved 0011 receipt contract.  It intentionally does NOT import
``allbrain.storage.receipt_schema`` (or any other app helper), so the
behaviour of this already-applied migration can never drift when the app
helpers evolve.  A parity test keeps the frozen copy and the app helper
in agreement.  The contract is schema-only: it covers the agent receipt
table's own shape and nothing else (no batch/request hashing of any kind).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_receipt_schema_validation"
down_revision = "0011_message_receipts"
branch_labels = None
depends_on = None

_RECEIPT_TABLE = "agentmessagereceiptrecord"

# Exact column set from 0011: name -> (type category, nullable).
_EXPECTED_COLUMNS: dict[str, tuple[str, bool]] = {
    "id": ("string", False),
    "project_id": ("integer", False),
    "message_id": ("string", False),
    "agent_id": ("string", False),
    "read_at": ("datetime", True),
    "acked_at": ("datetime", True),
    "created_at": ("datetime", False),
}

_EXPECTED_PRIMARY_KEY: tuple[str, ...] = ("id",)

# Constrained column -> (referred table, referred column).
_EXPECTED_FOREIGN_KEYS: dict[str, tuple[str, str]] = {
    "project_id": ("project", "id"),
    "message_id": ("agentmessagerecord", "id"),
}

_EXPECTED_UNIQUE_COLUMNS: tuple[str, ...] = ("message_id", "agent_id")

_EXPECTED_INDEXES: dict[str, tuple[str, ...]] = {
    "ix_agentmessagereceiptrecord_project_id": ("project_id",),
    "ix_agentmessagereceiptrecord_message_id": ("message_id",),
    "ix_agentmessagereceiptrecord_agent_id": ("agent_id",),
    "ix_agentmessagereceiptrecord_created_at": ("created_at",),
}


class ReceiptSchemaError(RuntimeError):
    """Raised when the receipt table drifts from the approved 0011 shape."""

    def __init__(self, violations: list[str]) -> None:
        super().__init__("; ".join(violations))
        self.violations = violations


def _type_category(sql_type: object) -> str | None:
    """Classify a reflected column type into its contracted category."""
    if isinstance(sql_type, sa.Boolean):
        return "boolean"
    if isinstance(sql_type, sa.DateTime):
        return "datetime"
    if isinstance(sql_type, sa.Integer):
        return "integer"
    if isinstance(sql_type, sa.String):
        return "string"
    return None


def _validate_columns(inspector) -> list[str]:
    violations: list[str] = []
    actual = {column["name"]: column for column in inspector.get_columns(_RECEIPT_TABLE)}
    for name in _EXPECTED_COLUMNS:
        if name not in actual:
            violations.append(f"column {name!r} is missing from {_RECEIPT_TABLE}")
    for name in actual:
        if name not in _EXPECTED_COLUMNS:
            violations.append(f"unexpected column {name!r} on {_RECEIPT_TABLE}")
    for name, (category, nullable) in _EXPECTED_COLUMNS.items():
        column = actual.get(name)
        if column is None:
            continue
        actual_category = _type_category(column["type"])
        if actual_category != category:
            violations.append(f"column {name!r} type expected {category!r} but got {actual_category!r}")
        if bool(column["nullable"]) != nullable:
            violations.append(f"column {name!r} nullable expected {nullable!r} but got {bool(column['nullable'])!r}")
    return violations


def _validate_primary_key(inspector) -> list[str]:
    constrained = tuple(inspector.get_pk_constraint(_RECEIPT_TABLE).get("constrained_columns") or [])
    if constrained != _EXPECTED_PRIMARY_KEY:
        return [f"primary key expected {_EXPECTED_PRIMARY_KEY!r} but got {constrained!r}"]
    return []


def _validate_foreign_keys(inspector) -> list[str]:
    violations: list[str] = []
    actual: dict[str, tuple[str, str]] = {}
    for foreign_key in inspector.get_foreign_keys(_RECEIPT_TABLE):
        constrained = foreign_key["constrained_columns"]
        referred = foreign_key["referred_columns"]
        if len(constrained) != len(referred):
            violations.append(f"foreign key on {constrained!r} does not pair with {referred!r}")
            continue
        for column, referred_column in zip(constrained, referred, strict=True):
            actual[column] = (foreign_key["referred_table"], referred_column)
    for column, expected in _EXPECTED_FOREIGN_KEYS.items():
        if actual.get(column) != expected:
            violations.append(f"foreign key for {column!r} expected {expected!r} but got {actual.get(column)!r}")
    for column in actual:
        if column not in _EXPECTED_FOREIGN_KEYS:
            violations.append(f"unexpected foreign key on {column!r}")
    return violations


def _validate_unique(inspector) -> list[str]:
    violations: list[str] = []
    constraints = inspector.get_unique_constraints(_RECEIPT_TABLE)
    for constraint in constraints:
        columns = tuple(constraint["column_names"])
        if columns != _EXPECTED_UNIQUE_COLUMNS:
            violations.append(f"unexpected unique constraint on {columns!r} on {_RECEIPT_TABLE}")
    if any(tuple(constraint["column_names"]) == _EXPECTED_UNIQUE_COLUMNS for constraint in constraints):
        return violations
    indexes = inspector.get_indexes(_RECEIPT_TABLE)
    has_unique_index = any(
        bool(index["unique"]) and tuple(index["column_names"]) == _EXPECTED_UNIQUE_COLUMNS for index in indexes
    )
    if has_unique_index:
        return violations
    violations.append(f"missing unique constraint or index on {_EXPECTED_UNIQUE_COLUMNS!r}")
    return violations


def _validate_indexes(inspector) -> list[str]:
    violations: list[str] = []
    indexes = inspector.get_indexes(_RECEIPT_TABLE)
    by_name = {index["name"]: index for index in indexes}
    for name, expected_columns in _EXPECTED_INDEXES.items():
        index = by_name.get(name)
        if index is None:
            violations.append(f"index {name!r} is missing from {_RECEIPT_TABLE}")
            continue
        if tuple(index["column_names"]) != expected_columns:
            violations.append(
                f"index {name!r} columns expected {expected_columns!r} but got {tuple(index['column_names'])!r}"
            )
        if bool(index["unique"]):
            violations.append(f"index {name!r} must be non-unique")
    # Exact contract: no index beyond the four approved ordinary indexes.
    # The only tolerated extras are the backing indexes some dialects report
    # for the primary key and for the (message_id, agent_id) unique pair;
    # SQLite does not report constraint autoindexes here at all.
    for index in indexes:
        if index["name"] in _EXPECTED_INDEXES:
            continue
        columns = tuple(index["column_names"])
        if bool(index["unique"]) and columns in (_EXPECTED_UNIQUE_COLUMNS, _EXPECTED_PRIMARY_KEY):
            continue
        violations.append(f"unexpected index {index['name']!r} on {_RECEIPT_TABLE} ({columns!r})")
    return violations


def _validate_agent_message_receipt_schema(connection) -> list[str]:
    """Inspect the receipt table and return every drift violation (frozen copy)."""
    inspector = sa.inspect(connection)
    if _RECEIPT_TABLE not in inspector.get_table_names():
        return [f"table {_RECEIPT_TABLE!r} does not exist"]
    violations: list[str] = []
    violations.extend(_validate_columns(inspector))
    violations.extend(_validate_primary_key(inspector))
    violations.extend(_validate_foreign_keys(inspector))
    violations.extend(_validate_unique(inspector))
    violations.extend(_validate_indexes(inspector))
    return violations


def upgrade() -> None:
    """Raise ``ReceiptSchemaError`` when the receipt table has drifted."""
    violations = _validate_agent_message_receipt_schema(op.get_bind())
    if violations:
        raise ReceiptSchemaError(violations)


def downgrade() -> None:
    """No-op: the upgrade step validated without changing anything."""
    return
