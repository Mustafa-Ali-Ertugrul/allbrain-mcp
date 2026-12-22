"""Single approved structural contract for the 0011 receipt table.

Migration ``0011_message_receipts`` created ``agentmessagereceiptrecord``
(per-agent read and acknowledgement receipts for broadcast messages).  This
module is the one inspector contract for that existing table: it describes
the exact columns, types, nullability, primary key, foreign keys, unique
pair, and ordinary indexes approved in 0011, and reports every drift from
that shape.  Inspection is read-only; callers decide what to do with the
violations (migration ``0012`` carries a frozen copy of this validator and
raises its own ``ReceiptSchemaError`` on drift; the two copies must agree).
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.engine.reflection import Inspector

RECEIPT_TABLE = "agentmessagereceiptrecord"

# Exact column set from 0011: name -> (type category, nullable).
EXPECTED_COLUMNS: dict[str, tuple[str, bool]] = {
    "id": ("string", False),
    "project_id": ("integer", False),
    "message_id": ("string", False),
    "agent_id": ("string", False),
    "read_at": ("datetime", True),
    "acked_at": ("datetime", True),
    "created_at": ("datetime", False),
}

EXPECTED_PRIMARY_KEY: tuple[str, ...] = ("id",)

# Constrained column -> (referred table, referred column).
EXPECTED_FOREIGN_KEYS: dict[str, tuple[str, str]] = {
    "project_id": ("project", "id"),
    "message_id": ("agentmessagerecord", "id"),
}

EXPECTED_UNIQUE_COLUMNS: tuple[str, ...] = ("message_id", "agent_id")

EXPECTED_INDEXES: dict[str, tuple[str, ...]] = {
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


def _validate_columns(inspector: Inspector) -> list[str]:
    violations: list[str] = []
    actual = {column["name"]: column for column in inspector.get_columns(RECEIPT_TABLE)}
    for name in EXPECTED_COLUMNS:
        if name not in actual:
            violations.append(f"column {name!r} is missing from {RECEIPT_TABLE}")
    for name in actual:
        if name not in EXPECTED_COLUMNS:
            violations.append(f"unexpected column {name!r} on {RECEIPT_TABLE}")
    for name, (category, nullable) in EXPECTED_COLUMNS.items():
        column = actual.get(name)
        if column is None:
            continue
        actual_category = _type_category(column["type"])
        if actual_category != category:
            violations.append(f"column {name!r} type expected {category!r} but got {actual_category!r}")
        if bool(column["nullable"]) != nullable:
            violations.append(f"column {name!r} nullable expected {nullable!r} but got {bool(column['nullable'])!r}")
    return violations


def _validate_primary_key(inspector: Inspector) -> list[str]:
    constrained = tuple(inspector.get_pk_constraint(RECEIPT_TABLE).get("constrained_columns") or [])
    if constrained != EXPECTED_PRIMARY_KEY:
        return [f"primary key expected {EXPECTED_PRIMARY_KEY!r} but got {constrained!r}"]
    return []


def _validate_foreign_keys(inspector: Inspector) -> list[str]:
    violations: list[str] = []
    actual: dict[str, tuple[str, str]] = {}
    for foreign_key in inspector.get_foreign_keys(RECEIPT_TABLE):
        constrained = foreign_key["constrained_columns"]
        referred = foreign_key["referred_columns"]
        if len(constrained) != len(referred):
            violations.append(f"foreign key on {constrained!r} does not pair with {referred!r}")
            continue
        for column, referred_column in zip(constrained, referred, strict=True):
            actual[column] = (foreign_key["referred_table"], referred_column)
    for column, expected in EXPECTED_FOREIGN_KEYS.items():
        if actual.get(column) != expected:
            violations.append(f"foreign key for {column!r} expected {expected!r} but got {actual.get(column)!r}")
    for column in actual:
        if column not in EXPECTED_FOREIGN_KEYS:
            violations.append(f"unexpected foreign key on {column!r}")
    return violations


def _validate_unique(inspector: Inspector) -> list[str]:
    violations: list[str] = []
    constraints = inspector.get_unique_constraints(RECEIPT_TABLE)
    for constraint in constraints:
        columns = tuple(constraint["column_names"])
        if columns != EXPECTED_UNIQUE_COLUMNS:
            violations.append(f"unexpected unique constraint on {columns!r} on {RECEIPT_TABLE}")
    if any(tuple(constraint["column_names"]) == EXPECTED_UNIQUE_COLUMNS for constraint in constraints):
        return violations
    indexes = inspector.get_indexes(RECEIPT_TABLE)
    has_unique_index = any(
        bool(index["unique"]) and tuple(index["column_names"]) == EXPECTED_UNIQUE_COLUMNS for index in indexes
    )
    if has_unique_index:
        return violations
    violations.append(f"missing unique constraint or index on {EXPECTED_UNIQUE_COLUMNS!r}")
    return violations


def _validate_indexes(inspector: Inspector) -> list[str]:
    violations: list[str] = []
    indexes = inspector.get_indexes(RECEIPT_TABLE)
    by_name = {index["name"]: index for index in indexes}
    for name, expected_columns in EXPECTED_INDEXES.items():
        index = by_name.get(name)
        if index is None:
            violations.append(f"index {name!r} is missing from {RECEIPT_TABLE}")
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
        if index["name"] in EXPECTED_INDEXES:
            continue
        columns = tuple(index["column_names"])
        if bool(index["unique"]) and columns in (EXPECTED_UNIQUE_COLUMNS, EXPECTED_PRIMARY_KEY):
            continue
        violations.append(f"unexpected index {index['name']!r} on {RECEIPT_TABLE} ({columns!r})")
    return violations


def validate_agent_message_receipt_schema(connection: Connection) -> list[str]:
    """Inspect the receipt table and return every drift violation.

    An empty list means the table matches the approved 0011 contract
    exactly: same columns, types, and nullability; same ``id`` primary
    key; foreign keys to ``project.id`` and ``agentmessagerecord.id``;
    the ``(message_id, agent_id)`` unique pair; and the four ordinary
    indexes.  Read-only: this performs inspection only.
    """
    inspector = sa.inspect(connection)
    if RECEIPT_TABLE not in inspector.get_table_names():
        return [f"table {RECEIPT_TABLE!r} does not exist"]
    violations: list[str] = []
    violations.extend(_validate_columns(inspector))
    violations.extend(_validate_primary_key(inspector))
    violations.extend(_validate_foreign_keys(inspector))
    violations.extend(_validate_unique(inspector))
    violations.extend(_validate_indexes(inspector))
    return violations
