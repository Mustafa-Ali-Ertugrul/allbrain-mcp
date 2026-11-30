"""Project scoping for queue item records.

Revision ID: 0007_queue_project_scope

Adds a nullable ``project_id`` column (FK -> project.id) to
``queueitemrecord`` so queue rows are isolated per project:

- New writes always record the enqueueing project.
- Claim / preview / expired-lease recovery only consider rows whose
  ``project_id`` matches the current project.  Legacy rows with NULL
  ``project_id`` are unproven and fail closed.

Backfill: ownership is backfilled ONLY from authoritative
``queue_item_enqueued`` event evidence (the event is written in the same
transaction as the queue row insert, carrying the same ``queue_item_id``).
Rows with no enqueue event, or with enqueue events disagreeing across
projects, are left NULL.  Ownership is never inferred from task_id,
workflow_id, or agent_id.
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0007_queue_project_scope"
down_revision = "0006_batch_receipts"
branch_labels = None
depends_on = None

_ENQUEUE_EVENT_TYPE = "queue_item_enqueued"


def _backfill_project_ids(connection) -> int:
    rows = connection.execute(
        sa.text(
            "SELECT project_id, payload_json FROM event "
            "WHERE type = :event_type ORDER BY stream_position ASC"
        ),
        {"event_type": _ENQUEUE_EVENT_TYPE},
    ).fetchall()
    ownership: dict[str, set[int]] = {}
    for project_id, payload_json in rows:
        try:
            payload = json.loads(payload_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or project_id is None:
            continue
        queue_item_id = payload.get("queue_item_id")
        if isinstance(queue_item_id, str) and queue_item_id:
            ownership.setdefault(queue_item_id, set()).add(int(project_id))
    updated = 0
    for queue_item_id, project_ids in ownership.items():
        if len(project_ids) != 1:
            continue
        result = connection.execute(
            sa.text(
                "UPDATE queueitemrecord SET project_id = :project_id "
                "WHERE id = :queue_item_id AND project_id IS NULL"
            ),
            {"project_id": project_ids.pop(), "queue_item_id": queue_item_id},
        )
        updated += int(result.rowcount or 0)
    return updated


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())
    # Pre-Alembic databases stamped past 0001 may predate the queue tables
    # entirely; there is nothing to scope in that case.
    if "queueitemrecord" not in existing_tables:
        return
    existing_columns = {column["name"] for column in inspector.get_columns("queueitemrecord")}
    if "project_id" not in existing_columns:
        if connection.dialect.name == "sqlite":
            # Native SQLite accepts ADD COLUMN with a REFERENCES clause for a
            # NULL-default column; Alembic's SQLite dialect refuses to render
            # constraint ALTERs, so emit the statement directly.
            connection.exec_driver_sql(
                "ALTER TABLE queueitemrecord ADD COLUMN project_id INTEGER REFERENCES project (id)"
            )
        else:
            op.add_column(
                "queueitemrecord",
                sa.Column("project_id", sa.Integer(), sa.ForeignKey("project.id"), nullable=True),
            )

    _backfill_project_ids(connection)

    existing_indexes = {index["name"] for index in inspector.get_indexes("queueitemrecord")}
    if "ix_queueitemrecord_project_id" not in existing_indexes:
        op.create_index("ix_queueitemrecord_project_id", "queueitemrecord", ["project_id"], unique=False)


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if "queueitemrecord" not in set(inspector.get_table_names()):
        return
    existing_indexes = {index["name"] for index in inspector.get_indexes("queueitemrecord")}
    if "ix_queueitemrecord_project_id" in existing_indexes:
        op.drop_index("ix_queueitemrecord_project_id", table_name="queueitemrecord")
    existing_columns = {column["name"] for column in inspector.get_columns("queueitemrecord")}
    if "project_id" in existing_columns:
        op.drop_column("queueitemrecord", "project_id")
