"""Project path identity: merge duplicate projects, case-insensitive uniqueness.

Revision ID: 0008_project_path_identity

Merges project rows that denote the same directory (Unicode NFC, realpath,
Windows case folding) by repointing every ``project_id`` foreign key to the
surviving row, merging ``next_event_position`` (max), and deleting the
duplicates.  Then adds a case-insensitive unique index on
``project.canonical_project_path`` so duplicates cannot be re-inserted.

The row merge is destructive (project rows are deleted) and is not reversed by
downgrade, which only drops the index.
"""

from __future__ import annotations

import os
import unicodedata

import sqlalchemy as sa
from alembic import op

revision = "0008_project_path_identity"
down_revision = "0007_queue_project_scope"
branch_labels = None
depends_on = None

_INDEX_NAME = "ix_project_canonical_project_path_nocase"

_PROJECT_FK_TABLES = (
    "event",
    "session",
    "snapshotrecord",
    "queueitemrecord",
    "memoryrecord",
    "pathlockrecord",
    "agentmessagerecord",
    "approvalcheckpointrecord",
    "batchreceiptrecord",
)


def _normalize_key(path: str | None) -> str | None:
    if path is None:
        return None
    canonical = os.path.normcase(unicodedata.normalize("NFC", path))
    return canonical.replace("\\", "/")


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())
    if "project" not in existing_tables:
        return

    # 1. Merge duplicate project rows that denote the same directory.
    rows = connection.execute(
        sa.text("SELECT id, canonical_project_path, next_event_position FROM project ORDER BY id ASC")
    ).fetchall()
    groups: dict[str, list[tuple[int, str, int]]] = {}
    for pid, ppath, next_pos in rows:
        groups.setdefault(_normalize_key(ppath), []).append((pid, ppath, next_pos or 1))

    for members in groups.values():
        if len(members) < 2:
            continue
        survivor_id = members[0][0]
        merged_next_pos = max(m[2] for m in members)
        for pid, _ppath, _next_pos in members[1:]:
            for table in _PROJECT_FK_TABLES:
                if table not in existing_tables:
                    continue
                connection.execute(
                    sa.text(f"UPDATE {table} SET project_id = :survivor WHERE project_id = :pid"),
                    {"survivor": survivor_id, "pid": pid},
                )
            connection.execute(
                sa.text("DELETE FROM project WHERE id = :pid"), {"pid": pid}
            )
        if merged_next_pos > members[0][2]:
            connection.execute(
                sa.text("UPDATE project SET next_event_position = :n WHERE id = :id"),
                {"n": merged_next_pos, "id": survivor_id},
            )

    # 2. Case-insensitive unique index so duplicates cannot be re-inserted.
    existing_indexes = {index["name"] for index in inspector.get_indexes("project")}
    if _INDEX_NAME not in existing_indexes:
        connection.exec_driver_sql(
            f'CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX_NAME} ON project (canonical_project_path COLLATE NOCASE)'
        )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())
    if "project" in existing_tables:
        existing_indexes = {index["name"] for index in inspector.get_indexes("project")}
        if _INDEX_NAME in existing_indexes:
            op.drop_index(_INDEX_NAME, table_name="project")
    # The row merge is destructive (project rows deleted) and is not reversed.
