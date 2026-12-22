"""Read-only forensic preflight check for an AllBrain SQLite database."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from alembic.config import Config  # noqa: E402
from alembic.script import ScriptDirectory  # noqa: E402

from allbrain.events.integrity import verify_hash_chain  # noqa: E402

RECEIPT_TABLE = "agentmessagereceiptrecord"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "src" / "allbrain" / "storage" / "migrations"

_EXPECTED_RECEIPT_COLUMNS = {
    "id",
    "project_id",
    "message_id",
    "agent_id",
    "read_at",
    "acked_at",
    "created_at",
}
_EXPECTED_RECEIPT_INDEXES = {
    "ix_agentmessagereceiptrecord_project_id": {"project_id"},
    "ix_agentmessagereceiptrecord_message_id": {"message_id"},
    "ix_agentmessagereceiptrecord_agent_id": {"agent_id"},
    "ix_agentmessagereceiptrecord_created_at": {"created_at"},
}


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _validate_db_path(raw: str) -> Path:
    text = raw.strip()
    if text.lower().startswith(("sqlite://", "postgresql://", "file:")):
        raise ValueError("database URLs are not supported; use a local SQLite file path")
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError("--db-path must be an absolute SQLite file path")
    if not path.is_file():
        raise FileNotFoundError(f"database file not found: {path}")
    return path.resolve()


def _sidecar_names(db_path: Path) -> set[str]:
    names: set[str] = set()
    for suffix in ("-wal", "-shm", ".init-lock"):
        if db_path.suffix:
            names.add(db_path.with_suffix(db_path.suffix + suffix).name)
        else:
            names.add(Path(str(db_path) + suffix).name)
    names.update(path.name for path in db_path.parent.glob(f"{db_path.name}.bak-*"))
    return names


def _connect_read_only(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.as_uri()}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("SELECT 1 FROM sqlite_master LIMIT 1")
    return connection


def _alembic_info() -> tuple[str | None, set[str], str | None]:
    try:
        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS_DIR))
        script_dir = ScriptDirectory.from_config(config)
        head = script_dir.get_current_head()
        if isinstance(head, (list, tuple)):
            head = head[0] if head else None
        known = {revision.revision for revision in script_dir.walk_revisions()}
        return head, known, None
    except Exception as exc:  # noqa: BLE001
        return None, set(), str(exc)


_RECEIPT_TABLE_FIRST_REVISION = "0011_message_receipts"
"""First revision whose schema contains the agent message receipt table."""


def _receipt_bearing_revisions(head: str | None) -> set[str]:
    """Return every known revision at or after 0011 (receipt table present).

    Walks the ``down_revision`` chain from *head* (0014 -> 0013 -> 0012 ->
    0011) so the expected-presence rule tracks the real migration chain
    instead of hard-coding only the exact head.
    """
    if not head:
        return set()
    try:
        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS_DIR))
        script_dir = ScriptDirectory.from_config(config)
        revisions: set[str] = set()
        current: str | None = head
        while current is not None:
            revisions.add(current)
            if current == _RECEIPT_TABLE_FIRST_REVISION:
                break
            revision = script_dir.get_revision(current)
            down = revision.down_revision if revision is not None else None
            current = down if isinstance(down, str) else None
        return revisions
    except Exception:  # noqa: BLE001
        return {head}


def _query_revision(connection: sqlite3.Connection) -> tuple[list[str], str | None]:
    try:
        rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    except sqlite3.Error as exc:
        return [], str(exc)
    return [row[0] for row in rows], None


def _integrity_check(connection: sqlite3.Connection) -> tuple[list[tuple], str | None]:
    try:
        rows = [tuple(row) for row in connection.execute("PRAGMA integrity_check")]
    except sqlite3.Error as exc:
        return [], str(exc)
    return rows, None


def _foreign_key_check(connection: sqlite3.Connection) -> tuple[list[tuple], str | None]:
    try:
        rows = [tuple(row) for row in connection.execute("PRAGMA foreign_key_check")]
    except sqlite3.Error as exc:
        return [], str(exc)
    return rows, None


def _table_counts(connection: sqlite3.Connection) -> dict[str, int]:
    names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    counts: dict[str, int] = {}
    for name in names:
        row = connection.execute(f"SELECT COUNT(*) FROM {_quote_identifier(name)}").fetchone()
        counts[name] = int(row[0]) if row else 0
    return counts


def _receipt_schema(connection: sqlite3.Connection, expected_present: bool) -> dict[str, Any]:
    present = bool(
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (RECEIPT_TABLE,),
        ).fetchone()
    )
    columns: list[tuple] = []
    indexes: list[dict[str, Any]] = []
    foreign_keys: list[tuple] = []
    row_count = 0
    if present:
        columns = [tuple(row) for row in connection.execute(f"PRAGMA table_info({_quote_identifier(RECEIPT_TABLE)})")]
        for index_row in connection.execute(f"PRAGMA index_list({_quote_identifier(RECEIPT_TABLE)})"):
            index_name = index_row[1]
            index_columns = [
                row[2] for row in connection.execute(f"PRAGMA index_info({_quote_identifier(index_name)})")
            ]
            indexes.append(
                {
                    "name": index_name,
                    "unique": bool(index_row[2]),
                    "origin": index_row[3],
                    "columns": index_columns,
                }
            )
        foreign_keys = [
            tuple(row) for row in connection.execute(f"PRAGMA foreign_key_list({_quote_identifier(RECEIPT_TABLE)})")
        ]
        row = connection.execute(f"SELECT COUNT(*) FROM {_quote_identifier(RECEIPT_TABLE)}").fetchone()
        row_count = int(row[0]) if row else 0

    column_names = {column[1] for column in columns}
    columns_match = column_names == _EXPECTED_RECEIPT_COLUMNS
    primary_key_ok = any(column[1] == "id" and column[5] == 1 for column in columns)
    notnull = {column[1]: bool(column[3]) for column in columns}
    notnull_ok = (
        notnull.get("project_id") is True
        and notnull.get("message_id") is True
        and notnull.get("created_at") is True
        and notnull.get("read_at") is False
        and notnull.get("acked_at") is False
    )
    index_map = {index["name"]: index for index in indexes}
    expected_indexes_ok = all(
        name in index_map and set(index_map[name]["columns"]) == columns
        for name, columns in _EXPECTED_RECEIPT_INDEXES.items()
    )
    unique_message_agent_ok = any(
        index["origin"] == "u" and set(index["columns"]) == {"message_id", "agent_id"} for index in indexes
    )
    fk_pairs = {(foreign_key[2], foreign_key[3]) for foreign_key in foreign_keys}
    expected_fks_ok = ("project", "project_id") in fk_pairs and (
        "agentmessagerecord",
        "message_id",
    ) in fk_pairs

    if present:
        schema_ok = all(
            (
                expected_present,
                columns_match,
                primary_key_ok,
                notnull_ok,
                expected_indexes_ok,
                unique_message_agent_ok,
                expected_fks_ok,
            )
        )
    else:
        schema_ok = not expected_present

    return {
        "present": present,
        "expected_present": expected_present,
        "schema_ok": schema_ok,
        "row_count": row_count,
        "columns": columns,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
        "columns_match": columns_match,
        "primary_key_ok": primary_key_ok,
        "notnull_ok": notnull_ok,
        "expected_indexes_ok": expected_indexes_ok,
        "unique_message_agent_ok": unique_message_agent_ok,
        "expected_fks_ok": expected_fks_ok,
    }


def _hash_chain_projects(connection: sqlite3.Connection) -> dict[str, Any]:
    projects: list[dict[str, Any]] = []
    project_rows = connection.execute("SELECT id, canonical_project_path FROM project ORDER BY id").fetchall()
    for project_id, canonical_path in project_rows:
        rows = connection.execute(
            "SELECT stream_position, payload_json FROM event WHERE project_id = ? ORDER BY stream_position, id",
            (project_id,),
        ).fetchall()
        payloads: list[Any] = []
        positions: list[int] = []
        for position, payload_json in rows:
            positions.append(int(position or 0))
            try:
                payloads.append(json.loads(payload_json))
            except Exception:  # noqa: BLE001
                payloads.append(None)
        mismatch_indices = verify_hash_chain(payloads)
        mismatched_positions = sorted({positions[index] for index in mismatch_indices if 0 <= index < len(positions)})
        projects.append(
            {
                "project_id": project_id,
                "canonical_project_path": canonical_path,
                "total_events": len(rows),
                "mismatch_indices": mismatch_indices,
                "mismatched_positions": mismatched_positions,
                "ok": not mismatched_positions,
            }
        )
    return {"projects": projects, "ok": all(project["ok"] for project in projects)}


def _report_template(raw: str) -> dict[str, Any]:
    return {
        "db_path": raw,
        "db_path_variants": {"input": raw},
        "readable": False,
        "exit_code": 1,
        "error": None,
        "alembic": {
            "revision": [],
            "head": None,
            "known_revisions": [],
            "status": "unknown",
            "known": False,
            "error": None,
        },
        "integrity_check": {"rows": [], "ok": False, "error": None},
        "foreign_key_check": {"rows": [], "ok": False, "error": None},
        "table_counts": {},
        "receipt_table": {
            "present": False,
            "expected_present": False,
            "schema_ok": False,
            "row_count": 0,
            "columns": [],
            "indexes": [],
            "foreign_keys": [],
            "columns_match": False,
            "primary_key_ok": False,
            "notnull_ok": False,
            "expected_indexes_ok": False,
            "unique_message_agent_ok": False,
            "expected_fks_ok": False,
        },
        "hash_chain": {"projects": [], "ok": False},
        "checks": {
            "readable": False,
            "revision_known": False,
            "integrity_ok": False,
            "foreign_key_ok": False,
            "receipt_schema_ok": False,
            "hash_chain_ok": False,
            "no_new_sidecars": False,
        },
    }


def _run(raw_db_path: str) -> dict[str, Any]:
    report = _report_template(raw_db_path)
    try:
        db_path = _validate_db_path(raw_db_path)
    except (ValueError, OSError, RuntimeError) as exc:
        report["error"] = str(exc)
        return report

    report["db_path"] = str(db_path)
    report["db_path_variants"] = {
        "input": raw_db_path,
        "resolved": str(db_path),
        "normcase": str(Path(os.path.normcase(str(db_path)))),
        "uri": db_path.as_uri(),
        "read_only_uri": f"{db_path.as_uri()}?mode=ro&immutable=1",
    }
    sidecars_before = _sidecar_names(db_path)
    head, known_revisions, alembic_error = _alembic_info()
    report["alembic"]["head"] = head
    report["alembic"]["known_revisions"] = sorted(known_revisions)
    report["alembic"]["error"] = alembic_error

    try:
        with closing(_connect_read_only(db_path)) as connection:
            report["readable"] = True
            revisions, revision_error = _query_revision(connection)
            report["alembic"]["revision"] = revisions
            report["alembic"]["error"] = revision_error or alembic_error
            revision_known = (
                len(revisions) == 1 and bool(head) and revisions[0] in known_revisions and revisions[0] != "unversioned"
            )
            report["alembic"]["known"] = revision_known
            report["alembic"]["status"] = "known" if revision_known else ("unversioned" if not revisions else "unknown")

            integrity_rows, integrity_error = _integrity_check(connection)
            report["integrity_check"] = {
                "rows": integrity_rows,
                "ok": integrity_rows == [("ok",)],
                "error": integrity_error,
            }

            fk_rows, fk_error = _foreign_key_check(connection)
            report["foreign_key_check"] = {
                "rows": fk_rows,
                "ok": not fk_rows and fk_error is None,
                "error": fk_error,
            }

            report["table_counts"] = _table_counts(connection)
            receipt_revisions = _receipt_bearing_revisions(head)
            report["receipt_table"] = _receipt_schema(
                connection,
                expected_present=(len(revisions) == 1 and revisions[0] in receipt_revisions),
            )
            report["hash_chain"] = _hash_chain_projects(connection)
    except sqlite3.Error as exc:
        report["readable"] = False
        report["error"] = str(exc)
    except OSError as exc:
        report["readable"] = False
        report["error"] = str(exc)

    sidecars_after = _sidecar_names(db_path)
    report["sidecars_before"] = sorted(sidecars_before)
    report["sidecars_after"] = sorted(sidecars_after)
    report["checks"] = {
        "readable": report["readable"],
        "revision_known": report["alembic"]["known"],
        "integrity_ok": report["integrity_check"]["ok"],
        "foreign_key_ok": report["foreign_key_check"]["ok"],
        "receipt_schema_ok": report["receipt_table"]["schema_ok"],
        "hash_chain_ok": report["hash_chain"]["ok"],
        "no_new_sidecars": sidecars_after == sidecars_before,
    }
    if not report["readable"]:
        report["exit_code"] = 1
    elif report["alembic"]["status"] != "known":
        report["exit_code"] = 2
    elif all(
        report["checks"][key]
        for key in (
            "revision_known",
            "integrity_ok",
            "foreign_key_ok",
            "receipt_schema_ok",
            "hash_chain_ok",
            "no_new_sidecars",
        )
    ):
        report["exit_code"] = 0
    else:
        report["exit_code"] = 1
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-path", required=True, help="absolute path to a local SQLite database")
    args = parser.parse_args(argv)
    report = _run(args.db_path)
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
