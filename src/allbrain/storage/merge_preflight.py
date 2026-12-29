"""Fail-closed preflight for the destructive project-merge migrations.

Migrations ``0008_project_path_identity`` and
``0009_project_path_codec_identity`` merge duplicate ``project`` rows into a
survivor, repoint every ``project_id`` foreign key, remap
``event.stream_position`` and silently collapse colliding batch receipts to
the newest row.  Running either migration against a database whose event
hash chains or batch receipts would be corrupted by that collapse destroys
evidence instead of refusing to proceed.

This module is the forward-only remediation.  It does not edit the
historical migrations; instead :func:`run_merge_preflight` is invoked

* by ``init_db`` before Alembic is allowed to cross ``0008``/``0009`` (so the
  checks run *before* any merge mutation), and
* by migration ``0014_merge_preflight_guard`` as a final guard for databases
  already at ``>= 0008`` (live head path: ``0011`` -> ``0012`` -> ``0013``).

The preflight is strictly read-only: it never updates a payload, never
reanchors an integrity hash (a broken chain at ``>= 0008``/``0013`` stays
broken and blocks the upgrade), and it never probes the host filesystem.
Merge groups are derived from database rows alone (normalised path keys
plus legacy-codec repair candidates that match another row's key), so a
grouping that only the historical migrations could predict from on-disk
directory evidence may be missed here -- the ``0014`` guard still fails
closed for the resulting broken chain instead of silently reanchoring it.
"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import sqlalchemy as sa

from allbrain.events.integrity import extract_integrity_hash, verify_hash_chain

_CLAIMED = "claimed"
_COMPLETED = "completed"
_LEGACY_CODECS = ("cp437", "cp850", "latin-1", "cp1252")


class UnsafeMergeError(RuntimeError):
    """Raised when a merge would corrupt hash chains or batch receipts."""

    def __init__(self, problems: list[str]) -> None:
        self.problems: tuple[str, ...] = tuple(problems)
        detail = "; ".join(self.problems)
        super().__init__(f"unsafe merge preflight failed ({len(self.problems)} problem(s)): {detail}")


def run_merge_preflight(connection: sa.Connection) -> None:
    """Raise :class:`UnsafeMergeError` if a project merge is unsafe.

    Read-only: performs SELECTs only and mutates nothing.
    """
    with _sqlite_snapshot(connection):
        problems = merge_preflight_problems(connection)
    if problems:
        raise UnsafeMergeError(problems)


@contextmanager
def _sqlite_snapshot(connection: sa.Connection) -> Iterator[None]:
    """Read everything in the block from one SQLite snapshot.

    The sqlite3 driver opens no transaction for SELECT, so a batch that a live
    writer commits between two loads would look like a receipt claiming missing
    events. The transaction ends here: kept open, it would make the migration's
    first write fail once another process has committed.
    """
    if connection.dialect.name != "sqlite":
        yield
        return
    driver = cast(sqlite3.Connection, connection.connection.driver_connection)
    if driver.in_transaction:
        yield
        return
    connection.exec_driver_sql("BEGIN")
    try:
        yield
    finally:
        if driver.in_transaction:  # SQLite ends it itself on some errors; do not hide the original one
            connection.exec_driver_sql("ROLLBACK")


_PROJECT_REQUIRED_COLUMNS = frozenset({"id", "canonical_project_path"})
_EVENT_REQUIRED_COLUMNS = frozenset({"id", "payload_json"})
_RECEIPT_REQUIRED_COLUMNS = frozenset(
    {"id", "project_id", "agent_id", "batch_key", "request_hash", "event_ids_json", "status"}
)


def _schema_problem(connection: sa.Connection, table: str, required: frozenset[str]) -> str | None:
    """Return a fail-closed problem if *table* lacks any required column."""
    missing = sorted(required - _column_names(connection, table))
    if missing:
        return f"table {table!r} is missing required column(s) {missing}; refusing merge preflight on unknown schema"
    return None


def merge_preflight_problems(connection: sa.Connection) -> list[str]:
    """Return every preflight problem found (empty list means safe)."""
    tables = _table_names(connection)
    problems: list[str] = []
    projects: dict[int, str | None] = {}
    if "project" in tables:
        problem = _schema_problem(connection, "project", _PROJECT_REQUIRED_COLUMNS)
        if problem is None:
            projects = _load_projects(connection)
        else:
            problems.append(problem)
    events_by_project: dict[int | None, list[dict[str, Any]]] = {}
    if "event" in tables:
        problem = _schema_problem(connection, "event", _EVENT_REQUIRED_COLUMNS)
        if problem is None:
            events_by_project = _load_events(connection)
        else:
            problems.append(problem)
    problems.extend(_hash_chain_problems(events_by_project))
    # Once 0008 and 0009 have run, similar paths are separate projects that nothing will merge.
    # The checks still run then, so unreadable stored values keep blocking the upgrade.
    merges_pending = _merges_pending(connection, tables)
    seam_problems = _merge_seam_problems(projects, events_by_project)
    problems.extend(seam_problems if merges_pending else [])
    if "batchreceiptrecord" in tables:
        problem = _schema_problem(connection, "batchreceiptrecord", _RECEIPT_REQUIRED_COLUMNS)
        if problem is None:
            receipts = _load_receipts(connection)
            event_project = _event_project_map(events_by_project)
            problems.extend(_receipt_event_problems(receipts, event_project))
            collision_problems = _receipt_collision_problems(projects, receipts)
            problems.extend(collision_problems if merges_pending else [])
        else:
            problems.append(problem)
    return problems


def _merges_pending(connection: sa.Connection, tables: set[str]) -> bool:
    """Return False once the merging migrations 0008 and 0009 are both behind us."""
    if "alembic_version" not in tables:
        return True
    revisions = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
    return not revisions or any(str(revision) < "0009" for revision in revisions)


def _table_names(connection: sa.Connection) -> set[str]:
    return set(sa.inspect(connection).get_table_names())


def _column_names(connection: sa.Connection, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(connection).get_columns(table)}


def _load_projects(connection: sa.Connection) -> dict[int, str | None]:
    rows = connection.execute(sa.text("SELECT id, canonical_project_path FROM project ORDER BY id ASC")).fetchall()
    return {int(row[0]): row[1] for row in rows}


def _load_events(connection: sa.Connection) -> dict[int | None, list[dict[str, Any]]]:
    columns = _column_names(connection, "event")
    if "payload_json" not in columns or "id" not in columns:
        return {}
    order = "stream_position ASC, id ASC" if "stream_position" in columns else "id ASC"
    position_expr = "stream_position" if "stream_position" in columns else "NULL"
    project_expr = "project_id" if "project_id" in columns else "NULL"
    query = (
        f"SELECT id, {project_expr} AS project_id, {position_expr} AS stream_position, "  # nosec B608
        f"payload_json FROM event ORDER BY {order}"
    )
    rows = connection.execute(sa.text(query)).fetchall()  # nosec B608
    events_by_project: dict[int | None, list[dict[str, Any]]] = {}
    for event_id, project_id, position, payload_json in rows:
        payload, parse_ok = _parse_payload(payload_json)
        events_by_project.setdefault(project_id, []).append(
            {"id": event_id, "position": position, "payload": payload, "parse_ok": parse_ok}
        )
    return events_by_project


def _parse_payload(payload_json: Any) -> tuple[Any, bool]:
    try:
        payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
    except (json.JSONDecodeError, TypeError):
        return None, False
    return payload, isinstance(payload, dict)


def _event_project_map(events_by_project: dict[int | None, list[dict[str, Any]]]) -> dict[str, int | None]:
    return {str(event["id"]): project_id for project_id, events in events_by_project.items() for event in events}


def _hash_chain_problems(events_by_project: dict[int | None, list[dict[str, Any]]]) -> list[str]:
    problems: list[str] = []
    for project_id in sorted(events_by_project, key=lambda pid: (pid is None, pid)):
        problems.extend(_project_chain_problems(project_id, events_by_project[project_id]))
    return problems


def _project_chain_problems(project_id: int | None, events: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    payloads: list[Any] = []
    for event in events:
        if not event["parse_ok"]:
            problems.append(f"project {project_id} event {event['id']}: payload_json is not a valid JSON object")
            payloads.append(None)
        else:
            payloads.append(event["payload"])
    bad_positions = [events[idx]["position"] for idx in verify_hash_chain(payloads) if payloads[idx] is not None]
    if bad_positions:
        problems.append(f"project {project_id}: integrity hash-chain mismatches at stream positions {bad_positions}")
    return problems


def _merge_seam_problems(
    projects: dict[int, str | None],
    events_by_project: dict[int | None, list[dict[str, Any]]],
) -> list[str]:
    hashed_projects = {
        project_id
        for project_id, events in events_by_project.items()
        if any(event["parse_ok"] and extract_integrity_hash(event["payload"]) for event in events)
    }
    problems: list[str] = []
    for key, members in sorted(_merge_groups(projects).items(), key=lambda item: str(item[0])):
        hashed_members = [pid for pid in members if pid in hashed_projects]
        if len(hashed_members) > 1:
            problems.append(
                f"projects {members} would merge (path key {key!r}) and each carries integrity "
                f"hashes (hashed projects {hashed_members}): merging would break the hash chain "
                f"at the seam and no automatic reanchor is performed"
            )
    return problems


def _merge_groups(projects: dict[int, str | None]) -> dict[str | None, list[int]]:
    raw_keys = {pid: _normalized_key(path) for pid, path in projects.items()}
    key_to_pids: dict[str | None, set[int]] = {}
    for pid, key in raw_keys.items():
        key_to_pids.setdefault(key, set()).add(pid)
    groups: dict[str | None, list[int]] = {}
    for pid, path in projects.items():
        effective = _effective_key(pid, path, raw_keys[pid], key_to_pids)
        groups.setdefault(effective, []).append(pid)
    return {key: sorted(members) for key, members in groups.items() if len(members) > 1}


def _effective_key(
    project_id: int,
    path: str | None,
    raw_key: str | None,
    key_to_pids: dict[str | None, set[int]],
) -> str | None:
    if path is None or raw_key is None:
        return raw_key
    qualifying = {
        candidate
        for candidate in _candidate_keys(path)
        if candidate != raw_key and key_to_pids.get(candidate, set()) - {project_id}
    }
    return next(iter(qualifying)) if len(qualifying) == 1 else raw_key


def _normalized_key(path: str | None) -> str | None:
    if path is None:
        return None
    return unicodedata.normalize("NFC", path).replace("\\", "/").casefold()


def _candidate_keys(path: str) -> set[str]:
    """Legacy-codec repair candidate keys (pure strings, no filesystem)."""
    keys: set[str] = set()
    forms = {path, unicodedata.normalize("NFC", path), unicodedata.normalize("NFD", path)}
    for form in forms:
        for codec in _LEGACY_CODECS:
            keys.update(_codec_candidate_keys(form, codec))
    return keys


def _codec_candidate_keys(form: str, codec: str) -> set[str]:
    """Forward repairs only: legacy bytes mis-decoded as UTF-8, repaired back.

    Reverse candidates (UTF-8 bytes decoded through a legacy codec) are
    deliberately excluded: they would let a clean row's effective key swap
    toward the garbled row's key, splitting a pair that the forward repair
    correctly reunites under the clean key.
    """
    keys: set[str] = set()
    try:
        candidate = form.encode(codec).decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return keys
    for variant in (
        candidate,
        unicodedata.normalize("NFC", candidate),
        unicodedata.normalize("NFD", candidate),
    ):
        key = _normalized_key(variant)
        if key is not None:
            keys.add(key)
    return keys


def _completed_conflict(receipts: list[dict[str, Any]]) -> bool:
    if len({receipt["request_hash"] for receipt in receipts}) > 1:
        return True
    event_id_sets = {tuple(sorted(_parse_event_ids(receipt["event_ids_json"])[0])) for receipt in receipts}
    return len(event_id_sets) > 1


def _load_receipts(connection: sa.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        sa.text(
            "SELECT id, project_id, agent_id, batch_key, request_hash, event_ids_json, status "
            "FROM batchreceiptrecord ORDER BY id ASC"
        )
    ).fetchall()
    return [
        {
            "id": row[0],
            "project_id": row[1],
            "agent_id": row[2],
            "batch_key": row[3],
            "request_hash": row[4],
            "event_ids_json": row[5],
            "status": row[6],
        }
        for row in rows
    ]


def _parse_event_ids(raw: Any) -> tuple[list[str], bool]:
    if raw is None:
        return [], True
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return [], False
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        return [], False
    return parsed, True


def _receipt_event_problems(
    receipts: list[dict[str, Any]],
    event_project: dict[str, int | None],
) -> list[str]:
    problems: list[str] = []
    claims: dict[str, list[str]] = {}
    for receipt in receipts:
        problems.extend(_single_receipt_problems(receipt, event_project, claims))
    for event_id, receipt_ids in sorted(claims.items()):
        if len(set(receipt_ids)) > 1:
            problems.append(f"event {event_id!r} is claimed by multiple completed receipts {sorted(set(receipt_ids))}")
    return problems


def _single_receipt_problems(
    receipt: dict[str, Any],
    event_project: dict[str, int | None],
    claims: dict[str, list[str]],
) -> list[str]:
    problems: list[str] = []
    status = receipt["status"]
    if status not in (_CLAIMED, _COMPLETED):
        problems.append(f"receipt {receipt['id']}: unknown status {status!r}")
        return problems
    event_ids, parse_ok = _parse_event_ids(receipt["event_ids_json"])
    if not parse_ok:
        problems.append(f"receipt {receipt['id']}: event_ids_json is not a JSON list of event ID strings")
        return problems
    if status == _CLAIMED:
        if event_ids:
            problems.append(f"receipt {receipt['id']}: claimed receipt already records event IDs {event_ids}")
        return problems
    if not event_ids:
        problems.append(f"receipt {receipt['id']}: completed receipt records no event IDs")
    if len(event_ids) != len(set(event_ids)):
        problems.append(f"receipt {receipt['id']}: completed receipt records duplicate event IDs {event_ids}")
    problems.extend(_completed_claim_problems(receipt, event_ids, event_project, claims))
    return problems


def _completed_claim_problems(
    receipt: dict[str, Any],
    event_ids: list[str],
    event_project: dict[str, int | None],
    claims: dict[str, list[str]],
) -> list[str]:
    problems: list[str] = []
    for event_id in event_ids:
        claims.setdefault(event_id, []).append(str(receipt["id"]))
        if event_id not in event_project:
            problems.append(f"receipt {receipt['id']}: completed receipt claims missing event {event_id!r}")
        elif event_project[event_id] != receipt["project_id"]:
            problems.append(
                f"receipt {receipt['id']}: completed receipt claims event {event_id!r} owned by "
                f"project {event_project[event_id]}, not project {receipt['project_id']}"
            )
    return problems


def _receipt_collision_problems(
    projects: dict[int, str | None],
    receipts: list[dict[str, Any]],
) -> list[str]:
    problems: list[str] = []
    for key, members in sorted(_merge_groups(projects).items(), key=lambda item: str(item[0])):
        by_key: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
        for receipt in receipts:
            if receipt["project_id"] in members:
                by_key.setdefault((receipt["agent_id"], receipt["batch_key"]), []).append(receipt)
        for (agent_id, batch_key), group in sorted(by_key.items()):
            if len(group) > 1:
                problems.extend(_collision_problems(key, agent_id, batch_key, group))
    return problems


def _collision_problems(
    key: str | None,
    agent_id: Any,
    batch_key: Any,
    receipts: list[dict[str, Any]],
) -> list[str]:
    receipt_ids = sorted(str(receipt["id"]) for receipt in receipts)
    statuses = {receipt["status"] for receipt in receipts}
    if statuses == {_COMPLETED, _CLAIMED}:
        return [
            f"receipts {receipt_ids} for agent {agent_id!r} batch_key {batch_key!r} collide if projects "
            f"merge (path key {key!r}): completed-vs-claimed conflict"
        ]
    if statuses == {_COMPLETED} and _completed_conflict(receipts):
        return [
            f"receipts {receipt_ids} for agent {agent_id!r} batch_key {batch_key!r} collide if projects "
            f"merge (path key {key!r}): conflicting completed receipts"
        ]
    if statuses == {_CLAIMED} and len({receipt["request_hash"] for receipt in receipts}) > 1:
        return [
            f"receipts {receipt_ids} for agent {agent_id!r} batch_key {batch_key!r} collide if projects "
            f"merge (path key {key!r}): conflicting claimed receipts with different request hashes"
        ]
    return []
