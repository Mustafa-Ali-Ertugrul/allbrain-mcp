"""Add per-agent read and acknowledgement receipts for broadcast messages.

Revision ID: 0011_message_receipts
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_message_receipts"
down_revision = "0010_event_aborted_status"
branch_labels = None
depends_on = None

_TABLE_NAME = "agentmessagereceiptrecord"
_INDEXES = (
    ("ix_agentmessagereceiptrecord_project_id", ["project_id"]),
    ("ix_agentmessagereceiptrecord_message_id", ["message_id"]),
    ("ix_agentmessagereceiptrecord_agent_id", ["agent_id"]),
    ("ix_agentmessagereceiptrecord_created_at", ["created_at"]),
)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if _TABLE_NAME not in set(inspector.get_table_names()):
        op.create_table(
            _TABLE_NAME,
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("message_id", sa.String(), sa.ForeignKey("agentmessagerecord.id"), nullable=False),
            sa.Column("agent_id", sa.String(), nullable=False),
            sa.Column("read_at", sa.DateTime(), nullable=True),
            sa.Column("acked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("message_id", "agent_id", name="uq_agentmessagereceipt_message_agent"),
        )

    existing_indexes = {index["name"] for index in sa.inspect(connection).get_indexes(_TABLE_NAME)}
    for name, columns in _INDEXES:
        if name not in existing_indexes:
            op.create_index(name, _TABLE_NAME, columns, unique=False)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if _TABLE_NAME in set(inspector.get_table_names()):
        op.drop_table(_TABLE_NAME)
