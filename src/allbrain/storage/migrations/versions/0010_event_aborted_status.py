"""Add an active/aborted status column to event rows.

Revision ID: 0010_event_aborted_status

Rollback marks events aborted instead of unlinking rows so subsequent
``prev_hash`` links remain valid. Existing rows are active by default.
The migration is idempotent. Downgrade is intentionally destructive: it
removes the marker and makes previously aborted rows visible again, so
roll forward before downgrading if those rows must stay hidden.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_event_aborted_status"
down_revision = "0009_project_path_codec_identity"
branch_labels = None
depends_on = None

_INDEX_NAME = "ix_event_status"


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if "status" not in {column["name"] for column in inspector.get_columns("event")}:
        op.add_column(
            "event",
            sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
        )
    if _INDEX_NAME not in {index["name"] for index in inspector.get_indexes("event")}:
        op.create_index(_INDEX_NAME, "event", ["status"], unique=False)


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if _INDEX_NAME in {index["name"] for index in inspector.get_indexes("event")}:
        op.drop_index(_INDEX_NAME, table_name="event")
    if "status" in {column["name"] for column in inspector.get_columns("event")}:
        op.drop_column("event", "status")
