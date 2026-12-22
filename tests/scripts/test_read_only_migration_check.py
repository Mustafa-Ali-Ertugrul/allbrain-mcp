"""Focused tests for scripts/read_only_migration_check.py."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import text

from allbrain.events.integrity import attach_integrity_hash, extract_integrity_hash
from allbrain.storage.database import (
    _alembic_config,
    create_engine_for_path,
    init_db,
)
from scripts.read_only_migration_check import _alembic_info, main

HEAD = _alembic_info()[0]
OLD = "0010_event_aborted_status"
UNKNOWN = "9999_future"
RECEIPT = "agentmessagereceiptrecord"
PROJECT_PATH = "/tmp/forensic-read-only-check-project"
TIMESTAMP = "2026-01-01T00:00:00+00:00"


def _sidecar_names(db_path: Path) -> set[str]:
    names: set[str] = set()
    for suffix in ("-wal", "-shm", ".init-lock"):
        if db_path.suffix:
            names.add(db_path.with_suffix(db_path.suffix + suffix).name)
        else:
            names.add(Path(str(db_path) + suffix).name)
    names.update(p.name for p in db_path.parent.glob(f"{db_path.name}.bak-*"))
    return names


def _run_script(db_path: Path, extra_args: list[str] | None = None, capsys=None) -> dict:
    args = ["--db-path", str(db_path)]
    if extra_args:
        args.extend(extra_args)
    exit_code = main(args)
    captured = capsys.readouterr() if capsys is not None else None
    stdout = captured.out if captured is not None else ""
    report = json.loads(stdout) if stdout.strip() else {}
    report["_exit_code"] = exit_code
    return report


@pytest.fixture
def head_db_path(tmp_path: Path, capsys) -> Path:
    db_path = tmp_path / "head.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project "
                    "(id, canonical_project_path, name, key, created_at, updated_at, next_event_position) "
                    "VALUES (1, :path, 'forensic', :path, :ts, :ts, 4)"
                ),
                {"path": PROJECT_PATH, "ts": TIMESTAMP},
            )
            connection.execute(
                text(
                    "INSERT INTO session "
                    "(id, project_id, agent_name, started_at, last_heartbeat_at, status) "
                    "VALUES (1, 1, 'forensic-agent', :ts, :ts, 'active')"
                ),
                {"ts": TIMESTAMP},
            )
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()
    assert revision == HEAD
    return db_path


def _create_event_chain_db(tmp_path: Path, tamper: bool = False) -> Path:
    db_path = tmp_path / "chain.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project "
                    "(id, canonical_project_path, name, key, created_at, updated_at, next_event_position) "
                    "VALUES (1, :path, 'chain', :path, :ts, :ts, 4)"
                ),
                {"path": "/tmp/forensic-chain-project", "ts": TIMESTAMP},
            )
            connection.execute(
                text(
                    "INSERT INTO session "
                    "(id, project_id, agent_name, started_at, last_heartbeat_at, status) "
                    "VALUES (1, 1, 'chain-agent', :ts, :ts, 'active')"
                ),
                {"ts": TIMESTAMP},
            )
            payloads = []
            previous_hash = None
            for _position, body in enumerate(["one", "two", "three"], start=1):
                payload = attach_integrity_hash({"kind": "event", "body": body}, previous_hash)
                payloads.append(payload)
                previous_hash = extract_integrity_hash(payload)
            if tamper:
                tampered = dict(payloads[1])
                tampered["body"] = "tampered"
                payloads[1] = tampered
            for position, payload in enumerate(payloads, start=1):
                connection.execute(
                    text(
                        "INSERT INTO event "
                        "(id, project_id, session_id, agent_id, type, source, file_path, "
                        "payload_json, payload_version, task_hint, importance, impact_score, "
                        "caused_by, branch, created_at, stream_position, integrity_hash, "
                        "meta_json, status) "
                        "VALUES (:id, 1, 1, NULL, 'event', 'agent', NULL, :payload_json, 1, "
                        "NULL, NULL, NULL, NULL, NULL, :created_at, :position, :integrity_hash, "
                        "NULL, 'active')"
                    ),
                    {
                        "id": f"event-{position}",
                        "payload_json": json.dumps(payload, sort_keys=True),
                        "created_at": TIMESTAMP,
                        "position": position,
                        "integrity_hash": extract_integrity_hash(payload),
                    },
                )
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()
    assert revision == HEAD
    return db_path


def test_requires_db_path() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2


def test_rejects_database_url(tmp_path: Path) -> None:
    exit_code = main(["--db-path", "sqlite:///tmp/x.db"])
    assert exit_code != 0


def test_missing_db_path_is_unreadable(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.db"
    report = _run_script(missing, capsys=capsys)
    assert report["_exit_code"] != 0
    assert report.get("readable") is False
    assert "error" in report


def test_relative_db_path_is_rejected(tmp_path: Path, capsys) -> None:
    report = _run_script(Path("relative.db"), capsys=capsys)
    assert report["_exit_code"] != 0
    assert "absolute" in report.get("error", "").lower()


def test_creates_no_sidecars(head_db_path: Path, capsys) -> None:
    before = _sidecar_names(head_db_path)
    report = _run_script(head_db_path, capsys=capsys)
    after = _sidecar_names(head_db_path)
    assert report["_exit_code"] == 0, report
    assert after == before, (before, after)
    assert report["checks"]["no_new_sidecars"] is True


def test_head_db_all_checks_pass(head_db_path: Path, capsys) -> None:
    report = _run_script(head_db_path, capsys=capsys)
    assert report["_exit_code"] == 0, report
    variants = report["db_path_variants"]
    assert variants["input"] == str(head_db_path)
    assert variants["resolved"] == str(head_db_path.resolve())
    assert variants["read_only_uri"].endswith("?mode=ro&immutable=1")
    assert "mode=ro" in variants["read_only_uri"]
    assert "immutable=1" in variants["read_only_uri"]

    assert report["alembic"]["revision"] == [HEAD]
    assert report["alembic"]["head"] == HEAD
    assert report["alembic"]["status"] == "known"
    assert report["alembic"]["known"] is True

    assert report["integrity_check"]["ok"] is True
    assert report["integrity_check"]["rows"] == [["ok"]]
    assert report["foreign_key_check"]["ok"] is True
    assert report["foreign_key_check"]["rows"] == []

    assert report["table_counts"][RECEIPT] == 0
    assert report["receipt_table"]["present"] is True
    assert report["receipt_table"]["expected_present"] is True
    assert report["receipt_table"]["schema_ok"] is True
    assert report["receipt_table"]["row_count"] == 0
    assert {column[1] for column in report["receipt_table"]["columns"]} == {
        "id",
        "project_id",
        "message_id",
        "agent_id",
        "read_at",
        "acked_at",
        "created_at",
    }
    assert report["receipt_table"]["expected_indexes_ok"] is True
    assert report["receipt_table"]["unique_message_agent_ok"] is True
    assert report["receipt_table"]["expected_fks_ok"] is True

    assert report["hash_chain"]["ok"] is True
    assert report["checks"]["revision_known"] is True
    assert report["checks"]["integrity_ok"] is True
    assert report["checks"]["foreign_key_ok"] is True
    assert report["checks"]["receipt_schema_ok"] is True
    assert report["checks"]["hash_chain_ok"] is True


def test_old_revision_without_receipt_table_is_eligible(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "old.db"
    engine = create_engine_for_path(db_path)
    try:
        config = _alembic_config(engine)
        command.upgrade(config, OLD)
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()
    assert revision == OLD
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] == 0, report
    assert report["alembic"]["revision"] == [OLD]
    assert report["alembic"]["status"] == "known"
    assert report["receipt_table"]["present"] is False
    assert report["receipt_table"]["expected_present"] is False
    assert report["receipt_table"]["schema_ok"] is True
    assert report["integrity_check"]["ok"] is True
    assert report["hash_chain"]["ok"] is True


@pytest.mark.parametrize(
    "revision",
    ["0011_message_receipts", "0012_receipt_schema_validation", "0013_canonical_key"],
)
def test_intermediate_receipt_revisions_expect_receipt_table(tmp_path: Path, capsys, revision: str) -> None:
    """Receipt presence is expected for every known revision >= 0011, not only at head."""
    db_path = tmp_path / f"at-{revision}.db"
    engine = create_engine_for_path(db_path)
    try:
        config = _alembic_config(engine)
        command.upgrade(config, revision)
        with engine.connect() as connection:
            actual = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    finally:
        engine.dispose()
    assert actual == revision
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] == 0, report
    assert report["alembic"]["revision"] == [revision]
    assert report["alembic"]["status"] == "known"
    assert report["receipt_table"]["present"] is True
    assert report["receipt_table"]["expected_present"] is True
    assert report["receipt_table"]["schema_ok"] is True


def test_unknown_revision_is_nonzero(tmp_path: Path, capsys) -> None:
    db_path = _create_event_chain_db(tmp_path)
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute("UPDATE alembic_version SET version_num = ?", (UNKNOWN,))
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(FULL)")
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] != 0
    assert report["alembic"]["revision"] == [UNKNOWN]
    assert report["alembic"]["status"] == "unknown"
    assert report["alembic"]["known"] is False
    assert report["checks"]["revision_known"] is False


def test_unreadable_database_is_nonzero(tmp_path: Path, capsys) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not a sqlite database")
    report = _run_script(corrupt, capsys=capsys)
    assert report["_exit_code"] != 0
    assert report.get("readable") is False
    assert "error" in report


def test_tampered_hash_chain_reports_mismatch(tmp_path: Path, capsys) -> None:
    db_path = _create_event_chain_db(tmp_path, tamper=True)
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] != 0, report
    assert report["hash_chain"]["ok"] is False
    project = report["hash_chain"]["projects"][0]
    assert project["total_events"] == 3
    assert 1 in project["mismatch_indices"]
    assert 2 in project["mismatched_positions"]
    assert report["checks"]["hash_chain_ok"] is False


def test_foreign_key_check_detects_broken_receipt_reference(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "fk.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project "
                    "(id, canonical_project_path, name, key, created_at, updated_at, next_event_position) "
                    "VALUES (1, :path, 'fk', :path, :ts, :ts, 1)"
                ),
                {"path": "/tmp/forensic-fk-project", "ts": TIMESTAMP},
            )
    finally:
        engine.dispose()
    # Insert the deliberately broken receipt through a raw connection so the
    # corrupt row exists in the file for the read-only script to detect,
    # independent of any pooled-connection FK pragma state.
    with sqlite3.connect(str(db_path)) as connection:
        connection.execute(
            "INSERT INTO agentmessagereceiptrecord "
            "(id, project_id, message_id, agent_id, created_at) "
            "VALUES (?, 1, 'does-not-exist', 'agent-a', ?)",
            ("receipt-bad", TIMESTAMP),
        )
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(FULL)")
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] != 0, report
    assert report["foreign_key_check"]["ok"] is False
    assert report["foreign_key_check"]["rows"]
    assert report["receipt_table"]["schema_ok"] is True
    assert report["checks"]["foreign_key_ok"] is False


def test_receipt_table_row_count_and_shape(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "receipt-shape.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project "
                    "(id, canonical_project_path, name, key, created_at, updated_at, next_event_position) "
                    "VALUES (1, :path, 'shape', :path, :ts, :ts, 2)"
                ),
                {"path": "/tmp/forensic-shape-project", "ts": TIMESTAMP},
            )
            connection.execute(
                text(
                    "INSERT INTO agentmessagerecord "
                    "(id, project_id, from_agent, to_agent, channel, body, requires_ack, "
                    "read_at, acked_at, created_at) "
                    "VALUES ('msg-1', 1, 'sender', 'recipient', 'direct', 'body', 0, NULL, NULL, :ts)"
                ),
                {"ts": TIMESTAMP},
            )
            connection.execute(
                text(
                    "INSERT INTO agentmessagereceiptrecord "
                    "(id, project_id, message_id, agent_id, read_at, acked_at, created_at) "
                    "VALUES (:id, 1, 'msg-1', 'agent-a', NULL, NULL, :ts)"
                ),
                {"id": "receipt-1", "ts": TIMESTAMP},
            )
    finally:
        engine.dispose()
    report = _run_script(db_path, capsys=capsys)
    assert report["_exit_code"] == 0, report
    assert report["table_counts"][RECEIPT] == 1
    assert report["receipt_table"]["row_count"] == 1
    assert report["receipt_table"]["schema_ok"] is True
    assert report["foreign_key_check"]["ok"] is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
