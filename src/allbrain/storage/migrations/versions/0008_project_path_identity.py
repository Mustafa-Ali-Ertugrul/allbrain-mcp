"""Project path identity: merge duplicate projects, case-insensitive uniqueness.

Revision ID: 0008_project_path_identity

Merges project rows that denote the same directory (Unicode NFC, realpath,
Windows case folding, UTF-8/windows-1252 mojibake repair) by repointing every
``project_id`` foreign key to the surviving row, merging ``next_event_position``
(max), remapping repointed events' ``stream_position`` past the survivor's
current max so the ``uq_event_project_stream_position`` unique constraint
cannot collide, and deleting the duplicates.  Then adds a case-insensitive
unique index on ``project.canonical_project_path`` so duplicates cannot be
re-inserted.

The row merge is destructive (project rows are deleted) and downgrade is
explicitly irreversible: it raises instead of silently pretending the deleted
rows can be restored.
"""

from __future__ import annotations

import logging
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

_LOGGER = logging.getLogger(__name__)


def _create_case_insensitive_unique_index(connection: sa.Connection) -> None:
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX_NAME} ON project (canonical_project_path COLLATE NOCASE)"
        )
    else:
        connection.exec_driver_sql(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {_INDEX_NAME} ON project (lower(canonical_project_path))"
        )


def _deduplicate_collapsed_batch_receipts(
    connection: sa.Connection,
    *,
    survivor_id: int,
    duplicate_id: int,
) -> int:
    """Delete all but the newest receipt per (agent_id, batch_key) across the
    two projects being merged, keeping the merge inside the same transaction
    as the project repoint so the unique key cannot collide."""
    result = connection.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT id,
                       ROW_NUMBER() OVER (
                         PARTITION BY agent_id, batch_key
                         ORDER BY created_at DESC, id DESC
                       ) AS rn
                FROM batchreceiptrecord
                WHERE project_id IN (:survivor_id, :duplicate_id)
            )
            DELETE FROM batchreceiptrecord
            WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
            """
        ),
        {"survivor_id": survivor_id, "duplicate_id": duplicate_id},
    )
    _LOGGER.info(
        "batchreceipt dedupe suppressed=%d survivor=%d duplicate=%d",
        result.rowcount,
        survivor_id,
        duplicate_id,
    )
    return int(result.rowcount or 0)


# Classic UTF-8-decoded-as-windows-1252 mojibake markers (e.g. ü -> Ã¼).
_MOJIBAKE_MARKERS = ("Ã", "Â", "ï¿½")


def _has_mojibake_markers(path: str | None) -> bool:
    if path is None:
        return False
    return any(marker in path for marker in _MOJIBAKE_MARKERS)


def _decode_mojibake_path(path: str) -> str | None:
    """Best-effort repair of UTF-8-as-windows-1252 mojibake.

    Candidate repair: ``path.encode("windows-1252").decode("utf-8")`` with a
    ``latin-1`` fallback.  Returns None when it cannot be decoded or decodes
    to itself.
    """
    if not _has_mojibake_markers(path):
        return None
    try:
        repaired = path.encode("windows-1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        try:
            repaired = path.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return None
    return repaired if repaired != path else None


def _raw_key(path: str | None) -> str | None:
    """Pre-repair grouping key: Unicode NFC, forward-slash separators, lowercased.

    Lowercasing (rather than ``os.path.normcase``) folds case on every
    platform, matching the COLLATE NOCASE lookup/index.
    """
    if path is None:
        return None
    return unicodedata.normalize("NFC", path).replace("\\", "/").lower()


def _group_key(path: str | None, raw_key: str | None, all_raw_keys: set[str]) -> str | None:
    """Final grouping key: the raw key, or the mojibake-repaired key when every
    guard rule passes:

      * the raw path contains classic mojibake markers (Ã, Â, ï¿½);
      * the raw path does NOT resolve to an existing directory;
      * the repaired path resolves to an existing directory, or equals another
        project row's raw normalized key.

    A path that resolves to a live directory is never silently rewritten.
    """
    if raw_key is None:
        return None
    key = raw_key
    if _has_mojibake_markers(path) and not os.path.exists(path):
        repaired = _decode_mojibake_path(path)
        if repaired is not None:
            repaired_key = _raw_key(repaired)
            if os.path.exists(repaired) or repaired_key in all_raw_keys:
                key = repaired_key
    return key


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
    raw_keys: dict[int, str] = {}
    for pid, ppath, _next_pos in rows:
        raw_keys[pid] = _raw_key(ppath)
    all_raw_keys = set(raw_keys.values())

    groups: dict[str, list[dict]] = {}
    for pid, ppath, next_pos in rows:
        key = _group_key(ppath, raw_keys[pid], all_raw_keys)
        repaired = key != raw_keys[pid]
        groups.setdefault(key, []).append({"id": pid, "path": ppath, "next_pos": next_pos or 1, "repaired": repaired})

    for members in groups.values():
        if len(members) < 2:
            continue
        # Prefer a row that was not mojibake-repaired as the survivor so the
        # surviving canonical path stays the clean (e.g. correct UTF-8) form;
        # never rewrite a path that resolves to a live directory.
        clean_members = [m for m in members if not m["repaired"]]
        survivor = clean_members[0] if clean_members else members[0]
        survivor_id = survivor["id"]
        merged_next_pos = max(m["next_pos"] for m in members)

        survivor_max = connection.execute(
            sa.text("SELECT COALESCE(MAX(stream_position), 0) FROM event WHERE project_id = :id"),
            {"id": survivor_id},
        ).scalar_one()

        for member in members:
            pid = member["id"]
            if pid == survivor_id:
                continue
            # Repoint every FK table, remapping event stream_position past the
            # survivor's current max to avoid uq_event_project_stream_position
            # collisions, then delete the duplicate project row.
            events = connection.execute(
                sa.text("SELECT id FROM event WHERE project_id = :pid ORDER BY stream_position ASC, id ASC"),
                {"pid": pid},
            ).fetchall()
            position = survivor_max
            for (event_id,) in events:
                position += 1
                connection.execute(
                    sa.text("UPDATE event SET project_id = :survivor, stream_position = :pos WHERE id = :eid"),
                    {"survivor": survivor_id, "pos": position, "eid": event_id},
                )
            survivor_max = position
            for table in _PROJECT_FK_TABLES:
                if table not in existing_tables:
                    continue
                if table == "event":
                    continue
                if table == "batchreceiptrecord":
                    continue
                connection.execute(
                    sa.text(f"UPDATE {table} SET project_id = :survivor WHERE project_id = :pid"),  # nosec B608
                    {"survivor": survivor_id, "pid": pid},
                )
            _deduplicate_collapsed_batch_receipts(connection, survivor_id=survivor_id, duplicate_id=pid)
            connection.execute(
                sa.text("UPDATE batchreceiptrecord SET project_id = :survivor WHERE project_id = :pid"),
                {"survivor": survivor_id, "pid": pid},
            )
            connection.execute(sa.text("DELETE FROM project WHERE id = :pid"), {"pid": pid})

        max_stream = connection.execute(
            sa.text("SELECT COALESCE(MAX(stream_position), 0) FROM event WHERE project_id = :id"),
            {"id": survivor_id},
        ).scalar_one()
        next_event_position = max(merged_next_pos, int(max_stream) + 1)
        connection.execute(
            sa.text("UPDATE project SET next_event_position = :n WHERE id = :id"),
            {"n": next_event_position, "id": survivor_id},
        )

    # 2. Case-insensitive unique index so duplicates cannot be re-inserted.
    existing_indexes = {index["name"] for index in inspector.get_indexes("project")}
    if _INDEX_NAME not in existing_indexes:
        _create_case_insensitive_unique_index(connection)


def downgrade() -> None:
    raise NotImplementedError(
        "0008_project_path_identity is destructive: duplicate project rows are deleted "
        "and cannot be restored.  Downgrade is intentionally not supported."
    )
