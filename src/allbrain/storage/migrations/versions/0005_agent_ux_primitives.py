"""Add agent UX primitives: memories, path locks, inbox messages, approvals, and file_path index.

Revision ID: 0005_agent_ux_primitives
"""

from __future__ import annotations

from contextlib import suppress

import sqlalchemy as sa
from alembic import op
from sqlalchemy.exc import SQLAlchemyError

revision = "0005_agent_ux_primitives"
down_revision = "0004_integrity_meta_columns"
branch_labels = None
depends_on = None


def _ensure_indexes(connection: sa.Connection, table_name: str, indexes: list[tuple[str, list[str]]]) -> None:
    inspector = sa.inspect(connection)
    existing = {idx["name"] for idx in inspector.get_indexes(table_name)}
    for name, columns in indexes:
        if name not in existing:
            op.create_index(name, table_name, columns, unique=False)


def _create_memory_table(connection: sa.Connection, existing_tables: set[str]) -> None:
    if "memoryrecord" not in existing_tables:
        op.create_table(
            "memoryrecord",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=True),
            sa.Column("scope", sa.String(), nullable=False, server_default="project"),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("title", sa.String(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("rationale", sa.Text(), nullable=True),
            sa.Column("files_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("tags_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("importance", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("status", sa.String(), nullable=False, server_default="active"),
            sa.Column("superseded_by", sa.String(), nullable=True),
            sa.Column("source_event_id", sa.String(), nullable=True),
            sa.Column("agent_id", sa.String(), nullable=True),
            sa.Column("embedding_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
        )
    _ensure_indexes(
        connection,
        "memoryrecord",
        [
            ("ix_memoryrecord_project_id", ["project_id"]),
            ("ix_memoryrecord_scope", ["scope"]),
            ("ix_memoryrecord_kind", ["kind"]),
            ("ix_memoryrecord_pinned", ["pinned"]),
            ("ix_memoryrecord_status", ["status"]),
            ("ix_memoryrecord_agent_id", ["agent_id"]),
            ("ix_memoryrecord_created_at", ["created_at"]),
            ("ix_memoryrecord_expires_at", ["expires_at"]),
        ],
    )


def _create_path_lock_table(connection: sa.Connection, existing_tables: set[str]) -> None:
    if "pathlockrecord" not in existing_tables:
        op.create_table(
            "pathlockrecord",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("path_pattern", sa.String(), nullable=False),
            sa.Column("owner_agent", sa.String(), nullable=False),
            sa.Column("task_id", sa.String(), nullable=True),
            sa.Column("reason", sa.Text(), nullable=True),
            sa.Column("acquired_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("released_at", sa.DateTime(), nullable=True),
        )
    _ensure_indexes(
        connection,
        "pathlockrecord",
        [
            ("ix_pathlockrecord_project_id", ["project_id"]),
            ("ix_pathlockrecord_path_pattern", ["path_pattern"]),
            ("ix_pathlockrecord_owner_agent", ["owner_agent"]),
            ("ix_pathlockrecord_expires_at", ["expires_at"]),
            ("ix_pathlockrecord_released_at", ["released_at"]),
        ],
    )


def _create_agent_message_table(connection: sa.Connection, existing_tables: set[str]) -> None:
    if "agentmessagerecord" not in existing_tables:
        op.create_table(
            "agentmessagerecord",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("from_agent", sa.String(), nullable=False),
            sa.Column("to_agent", sa.String(), nullable=False),
            sa.Column("channel", sa.String(), nullable=False, server_default="direct"),
            sa.Column("thread_id", sa.String(), nullable=True),
            sa.Column("task_id", sa.String(), nullable=True),
            sa.Column("subject", sa.String(), nullable=True),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("requires_ack", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("read_at", sa.DateTime(), nullable=True),
            sa.Column("acked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    _ensure_indexes(
        connection,
        "agentmessagerecord",
        [
            ("ix_agentmessagerecord_project_id", ["project_id"]),
            ("ix_agentmessagerecord_from_agent", ["from_agent"]),
            ("ix_agentmessagerecord_to_agent", ["to_agent"]),
            ("ix_agentmessagerecord_channel", ["channel"]),
            ("ix_agentmessagerecord_thread_id", ["thread_id"]),
            ("ix_agentmessagerecord_created_at", ["created_at"]),
        ],
    )


def _create_approval_table(connection: sa.Connection, existing_tables: set[str]) -> None:
    if "approvalcheckpointrecord" not in existing_tables:
        op.create_table(
            "approvalcheckpointrecord",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=False),
            sa.Column("task_id", sa.String(), nullable=True),
            sa.Column("requested_by", sa.String(), nullable=False),
            sa.Column("action", sa.String(), nullable=False),
            sa.Column("summary", sa.Text(), nullable=False),
            sa.Column("details_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("status", sa.String(), nullable=False, server_default="pending"),
            sa.Column("decided_by", sa.String(), nullable=True),
            sa.Column("decided_at", sa.DateTime(), nullable=True),
            sa.Column("comment", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    _ensure_indexes(
        connection,
        "approvalcheckpointrecord",
        [
            ("ix_approvalcheckpointrecord_project_id", ["project_id"]),
            ("ix_approvalcheckpointrecord_status", ["status"]),
            ("ix_approvalcheckpointrecord_created_at", ["created_at"]),
        ],
    )


def _ensure_memory_fts(connection: sa.Connection, existing_tables: set[str]) -> None:
    if connection.dialect.name != "sqlite" or "memory_fts" in existing_tables:
        return
    with suppress(SQLAlchemyError):
        # Graceful fallback when SQLite is built without FTS5.
        connection.execute(
            sa.text(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts "
                "USING fts5(memory_id UNINDEXED, title, content, rationale, files, tags)"
            )
        )


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if "event" in existing_tables:
        _ensure_indexes(connection, "event", [("ix_event_project_file_path", ["project_id", "file_path"])])

    _create_memory_table(connection, existing_tables)
    _create_path_lock_table(connection, existing_tables)
    _create_agent_message_table(connection, existing_tables)
    _create_approval_table(connection, existing_tables)
    _ensure_memory_fts(connection, existing_tables)


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    if connection.dialect.name == "sqlite" and "memory_fts" in existing_tables:
        connection.execute(sa.text("DROP TABLE IF EXISTS memory_fts"))

    for table_name in (
        "approvalcheckpointrecord",
        "agentmessagerecord",
        "pathlockrecord",
        "memoryrecord",
    ):
        if table_name in existing_tables:
            op.drop_table(table_name)

    if "event" in existing_tables:
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("event")}
        if "ix_event_project_file_path" in existing_indexes:
            op.drop_index("ix_event_project_file_path", table_name="event")
