"""Extended project path identity: marker-agnostic codec repair + safe merge.

Revision ID: 0009_project_path_codec_identity

0008 only repairs classic UTF-8-decoded-as-windows-1252 mojibake signaled by
``Ã`` / ``Â`` / ``ï¿½`` markers.  Live corruption such as box-drawing / cp437
garble (for example ``Masa├╝st├╝`` for ``Masaüstü``) has none of those markers,
so 0008 leaves the duplicate pair split across two ``project`` rows.

This migration extends repair detection so it is marker-agnostic and
evidence-driven:

1. Only paths that do not resolve to an existing directory are repair
   candidates.  A path that resolves to an existing directory is never
   rewritten and is never the deleted side of a merge.
2. For each non-existent path, generate candidate repairs by round-tripping
   through plausible legacy codecs (cp437, cp850, latin-1, cp1252) in both
   directions, plus NFC/NFD normalization of the path and of every candidate.
3. Accept a candidate only when it resolves to an existing directory, or when
   its normalized key equals another project row's normalized key
   (case-insensitive).  Disk existence alone is accepted for legacy-codec
   decodes (legacy bytes -> UTF-8); reverse candidates (UTF-8 -> legacy bytes)
   are accepted only through row-key evidence, so a clean path is never
   rewritten to a garbled spelling merely because that garbled spelling exists
   on disk.
4. If more than one distinct qualifying candidate exists, leave the row
   untouched: no guessing.

Survivor rule: prefer the row whose raw path resolves to an existing
directory; otherwise prefer the row with the lowest id.  The surviving path
remains unchanged when it resolves on disk; otherwise it is updated to an
accepted repair when one exists.

The merge repoints every ``project_id`` foreign-key table
(event, session, snapshotrecord, queueitemrecord, memoryrecord, pathlockrecord,
agentmessagerecord, approvalcheckpointrecord, batchreceiptrecord), remaps
repointed ``event.stream_position`` past the survivor's current max so
``uq_event_project_stream_position`` cannot collide, merges
``next_event_position`` to max(...), deletes duplicate project rows, and
re-creates the case-insensitive unique index so duplicates cannot be
re-inserted.  Running twice loses nothing.  Downgrade is explicitly
irreversible.
"""

from __future__ import annotations

import logging
import os
import unicodedata

import sqlalchemy as sa
from alembic import op

revision = "0009_project_path_codec_identity"
down_revision = "0008_project_path_identity"
branch_labels = None
depends_on = None

_INDEX_NAME = "ix_project_canonical_project_path_nocase"

_EVENT_CONSTRAINT_NAME = "uq_event_project_stream_position"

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

_LEGACY_CODECS = ("cp437", "cp850", "latin-1", "cp1252")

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


def _is_dir(path: str | None) -> bool:
    if not path:
        return False
    try:
        if os.path.isdir(path):
            return True
        # Windows may store a directory under a different Unicode
        # normalisation (NFC vs NFD) than the path string; check both
        # forms before declaring the path "not a directory".
        for variant in (unicodedata.normalize("NFC", path), unicodedata.normalize("NFD", path)):
            if variant != path and os.path.isdir(variant):
                return True
        return False
    except (OSError, ValueError):
        return False


def _normalize_key(path: str | None) -> str | None:
    """Case-insensitive grouping key: NFC, forward slashes, case-folded."""
    if path is None:
        return None
    return unicodedata.normalize("NFC", path).replace("\\", "/").casefold()


def _candidate_paths(path: str) -> list[tuple[str, str]]:
    """Deterministic, marker-agnostic codec + normalization repair candidates.

    Each candidate is paired with its generation direction: ``forward`` means
    legacy bytes decoded as UTF-8 (the classic mojibake/cp437 repair
    direction); ``reverse`` means UTF-8 bytes decoded through a legacy codec.
    """
    forms = {
        path,
        unicodedata.normalize("NFC", path),
        unicodedata.normalize("NFD", path),
    }
    candidates: list[tuple[str, str]] = []
    for form in forms:
        for codec in _LEGACY_CODECS:
            try:
                repaired = form.encode(codec).decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            for variant in (repaired, unicodedata.normalize("NFC", repaired), unicodedata.normalize("NFD", repaired)):
                candidates.append((variant, "forward"))
            try:
                reversed_candidate = form.encode("utf-8").decode(codec)
            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            for variant in (
                reversed_candidate,
                unicodedata.normalize("NFC", reversed_candidate),
                unicodedata.normalize("NFD", reversed_candidate),
            ):
                candidates.append((variant, "reverse"))
    return list(dict.fromkeys(candidates))


def _select_repair(path: str, raw_key: str, key_to_rows: dict[str, set[int]], own_id: int) -> str | None:
    """Pick the sole unambiguous repair candidate, or None to leave the row alone."""
    qualifying: dict[str, str] = {}
    for candidate, direction in _candidate_paths(path):
        candidate_key = _normalize_key(candidate)
        if candidate_key == raw_key:
            continue
        other_rows = key_to_rows.get(candidate_key, set()) - {own_id}
        if not other_rows and not _is_dir(candidate):
            continue
        if direction == "reverse" and _is_dir(candidate):
            # Disk evidence alone is not accepted for a reverse (clean ->
            # legacy) candidate; that would rewrite a clean path toward a
            # garbled spelling merely because that spelling exists on disk.
            continue
        existing = qualifying.get(candidate_key)
        if existing is None or (not _is_dir(existing) and _is_dir(candidate)):
            qualifying[candidate_key] = candidate

    if len(qualifying) != 1:
        return None
    return next(iter(qualifying.values()))


def _collect_project_groups(connection) -> dict[str, list[dict]]:
    rows = connection.execute(
        sa.text("SELECT id, canonical_project_path, next_event_position FROM project ORDER BY id ASC")
    ).fetchall()

    raw_keys: dict[int, str] = {}
    key_to_rows: dict[str, set[int]] = {}
    for pid, ppath, _next_position in rows:
        key = _normalize_key(ppath)
        raw_keys[pid] = key
        key_to_rows.setdefault(key, set()).add(pid)

    key_for_id: dict[int, str | None] = {}
    repairs: dict[int, str | None] = {}
    for pid, ppath, _next_position in rows:
        key = raw_keys[pid]
        repair = None
        if not _is_dir(ppath):
            repair = _select_repair(ppath, key, key_to_rows, pid)
        key_for_id[pid] = _normalize_key(repair) if repair else key
        repairs[pid] = repair

    groups: dict[str, list[dict]] = {}
    for pid, ppath, next_position in rows:
        groups.setdefault(key_for_id[pid], []).append(
            {"id": pid, "path": ppath, "next_pos": next_position or 1, "repair": repairs[pid]}
        )
    return groups


def _apply_project_group(connection, members: list[dict], existing_tables: set[str]) -> None:
    if len(members) < 2:
        member = members[0]
        if member["repair"] is not None and member["repair"] != member["path"]:
            connection.execute(
                sa.text("UPDATE project SET canonical_project_path = :path WHERE id = :id"),
                {"path": member["repair"], "id": member["id"]},
            )
        return

    members.sort(key=lambda member: member["id"])
    live_members = [member for member in members if _is_dir(member["path"])]
    survivor = live_members[0] if live_members else members[0]
    survivor_id = survivor["id"]

    if _is_dir(survivor["path"]):
        survivor_path = survivor["path"]
    elif survivor["repair"] is not None:
        survivor_path = survivor["repair"]
    else:
        repaired_members = [member for member in members if member["repair"] is not None]
        survivor_path = repaired_members[0]["repair"] if repaired_members else survivor["path"]

    merged_next_position = max(member["next_pos"] for member in members)

    survivor_max = connection.execute(
        sa.text("SELECT COALESCE(MAX(stream_position), 0) FROM event WHERE project_id = :id"),
        {"id": survivor_id},
    ).scalar_one()

    for member in members:
        pid = member["id"]
        if pid == survivor_id:
            continue
        events = connection.execute(
            sa.text("SELECT id FROM event WHERE project_id = :pid ORDER BY stream_position ASC, id ASC"),
            {"pid": pid},
        ).fetchall()
        position = int(survivor_max)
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
    next_event_position = max(merged_next_position, int(max_stream) + 1)
    if survivor_path != survivor["path"]:
        connection.execute(
            sa.text(
                "UPDATE project SET canonical_project_path = :path, next_event_position = :next_position WHERE id = :id"
            ),
            {"path": survivor_path, "next_position": next_event_position, "id": survivor_id},
        )
    else:
        connection.execute(
            sa.text("UPDATE project SET next_event_position = :next_position WHERE id = :id"),
            {"next_position": next_event_position, "id": survivor_id},
        )


def _upgrade_merge(connection, existing_tables: set[str]) -> None:
    groups = _collect_project_groups(connection)
    for members in groups.values():
        _apply_project_group(connection, members, existing_tables)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())
    if "project" not in existing_tables:
        return

    _upgrade_merge(connection, existing_tables)

    existing_indexes = {index["name"] for index in inspector.get_indexes("project")}
    if _INDEX_NAME not in existing_indexes:
        _create_case_insensitive_unique_index(connection)

    if "event" in existing_tables:
        event_indexes = {index["name"] for index in inspector.get_indexes("event")}
        if _EVENT_CONSTRAINT_NAME not in event_indexes:
            connection.exec_driver_sql(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {_EVENT_CONSTRAINT_NAME} ON event (project_id, stream_position)"
            )


def downgrade() -> None:
    raise NotImplementedError(
        "0009_project_path_codec_identity is destructive: duplicate project rows are deleted "
        "and paths can be rewritten.  Downgrade is intentionally irreversible and not supported."
    )
