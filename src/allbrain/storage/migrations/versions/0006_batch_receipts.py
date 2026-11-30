"""Batch receipts for idempotent save_events batches.

Revision ID: 0006_batch_receipts
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_batch_receipts"
down_revision = "0005_agent_ux_primitives"
branch_labels = None
depends_on = None


def _ensure_indexes(connection: sa.Connection, table_name: str, indexes: list[tuple[str, list[str], bool]]) -> None:
    inspector = sa.inspect(connection)
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    for name, columns, unique in indexes:
        if name not in existing:
            op.create_index(name, table_name, columns, unique=unique)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    # Idempotent guard: a re-run of this migration must not fail when the
    # table already exists (e.g. after a partially applied upgrade).
    if "batchreceiptrecord" in existing_tables:
        _ensure_indexes(
            connection,
            "batchreceiptrecord",
            [
                ("ix_batchreceiptrecord_project_id", ["project_id"], False),
                ("ix_batchreceiptrecord_agent_id", ["agent_id"], False),
                ("ix_batchreceiptrecord_batch_key", ["batch_key"], False),
                ("ix_batchreceiptrecord_status", ["status"], False),
                ("uq_batchreceipt_project_agent_key", ["project_id", "agent_id", "batch_key"], True),
            ],
        )
        return

    op.create_table(
        "batchreceiptrecord",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
        sa.Column("agent_id", sa.String(), nullable=False),
        sa.Column("batch_key", sa.String(), nullable=False),
        sa.Column("request_hash", sa.String(), nullable=False),
        sa.Column("event_ids_json", sa.String()),
        sa.Column("status", sa.String(), nullable=False, server_default="claimed"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    _ensure_indexes(
        connection,
        "batchreceiptrecord",
        [
            ("ix_batchreceiptrecord_project_id", ["project_id"], False),
            ("ix_batchreceiptrecord_agent_id", ["agent_id"], False),
            ("ix_batchreceiptrecord_batch_key", ["batch_key"], False),
            ("ix_batchreceiptrecord_status", ["status"], False),
            ("uq_batchreceipt_project_agent_key", ["project_id", "agent_id", "batch_key"], True),
        ],
    )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if "batchreceiptrecord" in existing_tables:
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("batchreceiptrecord")}
        if "uq_batchreceipt_project_agent_key" in existing_indexes:
            op.drop_index("uq_batchreceipt_project_agent_key", table_name="batchreceiptrecord")
        op.drop_table("batchreceiptrecord")
