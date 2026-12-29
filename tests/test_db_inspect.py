"""Read-only SQLite database inspection tests (WP1b).

Every fixture uses a throwaway database under ``tmp_path``; never opens a live
or repository database.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, NoSuchTableError

import allbrain.storage.database as database_module
import allbrain.storage.db_inspect as db_inspect_module
import allbrain.storage.merge_preflight as merge_preflight_module
from allbrain.storage import create_engine_for_path, init_db
from allbrain.storage.database import LIVE_MIGRATION_ENV_VAR, UnknownDatabaseRevisionError
from allbrain.storage.db_inspect import DatabaseReport, inspect_database
from allbrain.storage.merge_preflight import UnsafeMergeError
from tests.test_init_db_preflight import (
    _HEAD,
    _RECEIPT_MIGRATION,
    _add_event,
    _add_project,
    _backups,
    _build_broken_0013,
    _create_pre_0011_receipt_table,
    _database_at,
    _hashed_payloads,
)

_EXPECTED_DICT_KEYS = {
    "db_path",
    "exists",
    "readable",
    "revision",
    "head",
    "state",
    "protected",
    "protected_reason",
    "problems",
    "hint",
}

_CANARY_SECRET = "SECRET_EVENT_PAYLOAD_CANARY_9f3c"


def _dir_snapshot(directory: Path) -> dict[str, int]:
    return {entry.name: entry.stat().st_size for entry in sorted(directory.iterdir()) if entry.is_file()}


def _build_head_wal_db(db_path: Path) -> None:
    engine, config = _database_at(db_path.parent, db_path.name, "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(db_path.parent / "missing" / "Head"))
            for position, payload in enumerate(_hashed_payloads("head", 2), start=1):
                _add_event(connection, f"head-{position}", 1, position, payload)
        command.upgrade(config, "head")
    finally:
        engine.dispose()


def _build_healthy_0013(db_path: Path) -> None:
    engine, config = _database_at(db_path.parent, db_path.name, "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(db_path.parent / "missing" / "Healthy0013"))
            for position, payload in enumerate(_hashed_payloads("healthy0013", 2), start=1):
                _add_event(connection, f"h0013-{position}", 1, position, payload)
        command.upgrade(config, "0013_canonical_key")
    finally:
        engine.dispose()


def _build_tampered_head(db_path: Path) -> None:
    _build_head_wal_db(db_path)
    with closing(sqlite3.connect(str(db_path))) as connection:
        row = connection.execute("SELECT payload_json FROM event WHERE id = 'head-2'").fetchone()
        assert row is not None
        tampered = json.loads(row[0])
        tampered["step"] = 999
        tampered["secret"] = _CANARY_SECRET
        connection.execute("UPDATE event SET payload_json = ? WHERE id = 'head-2'", (json.dumps(tampered),))
        connection.commit()


def _build_newer_than_code(db_path: Path) -> None:
    _build_head_wal_db(db_path)
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("UPDATE alembic_version SET version_num = '9999_future'")
        connection.commit()


def _build_legacy_unversioned(db_path: Path, *, tampered: bool = False) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0002_stream_position")
    try:
        payloads = _hashed_payloads("legacy", 2)
        if tampered:
            payloads[1] = dict(payloads[1])
            payloads[1]["step"] = 999
            payloads[1]["secret"] = _CANARY_SECRET
        with engine.begin() as connection:
            _add_project(connection, 1, str(db_path.parent / "missing" / "Legacy"))
            _add_event(connection, "legacy-1", 1, 1, payloads[0])
            _add_event(connection, "legacy-2", 1, 2, payloads[1])
            connection.execute(text("DROP TABLE alembic_version"))
    finally:
        engine.dispose()


def _build_empty_file(db_path: Path) -> None:
    db_path.write_bytes(b"")


def _build_multi_row_version(db_path: Path) -> None:
    _build_head_wal_db(db_path)
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("INSERT INTO alembic_version (version_num) VALUES ('0013_canonical_key')")
        connection.commit()


def _build_empty_version_with_tables(db_path: Path) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0012_receipt_schema_validation")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(db_path.parent / "missing" / "EmptyVer"))
            connection.execute(text("DELETE FROM alembic_version"))
    finally:
        engine.dispose()


def _build_drifted_0011(db_path: Path) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0011_message_receipts")
    try:
        with engine.begin() as connection:
            connection.execute(text("DROP INDEX ix_agentmessagereceiptrecord_agent_id"))
    finally:
        engine.dispose()


def _build_duplicate_keys_0012(db_path: Path) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0012_receipt_schema_validation")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, "C:/foo")
            _add_project(connection, 2, "C:/foo/")
    finally:
        engine.dispose()


def _build_drifted_0010(db_path: Path) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0010_event_aborted_status")
    try:
        with engine.begin() as connection:
            _create_pre_0011_receipt_table(connection, indexes=(), bogus_column=True)
    finally:
        engine.dispose()


def _build_duplicate_keys_0008(db_path: Path) -> None:
    engine, _config = _database_at(db_path.parent, db_path.name, "0008_project_path_identity")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, "C:/foo")
            _add_project(connection, 2, "C:/foo/")
    finally:
        engine.dispose()


def _build_empty_alembic_version_only(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        connection.commit()


def _build_garbage_bytes(db_path: Path) -> None:
    db_path.write_bytes(b"definitely not a sqlite database header \x00\xff\xfe" * 8)


def _assert_broken_chain_hint(report: DatabaseReport) -> None:
    lower = report.hint.lower()
    assert "allbrain doctor --db-path" in report.hint
    assert "--json" in report.hint
    assert "docs/upgrade.md" in report.hint
    assert "automatic repair" not in lower
    assert "auto-repair" not in lower
    assert "reanchor" not in lower
    assert "repair-history" not in lower


def _assert_no_payload_leak(report: DatabaseReport, canary: str = _CANARY_SECRET) -> None:
    assert canary not in report.hint
    assert all(canary not in problem for problem in report.problems)
    assert canary not in json.dumps(report.to_dict())


# ---------------------------------------------------------------------------
# 1. Missing path, directory, garbage bytes
# ---------------------------------------------------------------------------


def test_missing_path_is_unreadable_and_creates_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.db"
    before = _dir_snapshot(tmp_path)

    report = inspect_database(missing)

    assert report.state == "unreadable"
    assert report.exists is False
    assert report.readable is False
    assert report.revision is None
    assert report.head == _HEAD
    assert report.problems
    assert not missing.exists()
    assert _dir_snapshot(tmp_path) == before


def test_directory_path_is_unreadable_and_creates_nothing(tmp_path: Path) -> None:
    subdir = tmp_path / "db_dir"
    subdir.mkdir()
    before_parent = _dir_snapshot(tmp_path)
    before_subdir = _dir_snapshot(subdir)

    report = inspect_database(subdir)

    assert report.state == "unreadable"
    assert report.exists is True
    assert report.readable is False
    assert report.revision is None
    assert report.head == _HEAD
    assert report.problems
    assert _dir_snapshot(tmp_path) == before_parent
    assert _dir_snapshot(subdir) == before_subdir


def test_garbage_bytes_is_unreadable_and_unchanged(tmp_path: Path) -> None:
    db_path = tmp_path / "garbage.db"
    _build_garbage_bytes(db_path)
    before_bytes = db_path.read_bytes()
    before_dir = _dir_snapshot(tmp_path)

    report = inspect_database(db_path)

    assert report.state == "unreadable"
    assert report.exists is True
    assert report.readable is False
    assert report.revision is None
    assert report.head == _HEAD
    assert report.problems
    assert db_path.read_bytes() == before_bytes
    assert _dir_snapshot(tmp_path) == before_dir


# ---------------------------------------------------------------------------
# 2. Head DB in WAL mode, cleanly closed
# ---------------------------------------------------------------------------


def test_clean_wal_head_db_is_ok_with_no_sidecars_or_byte_changes(tmp_path: Path) -> None:
    db_path = tmp_path / "head-wal.db"
    _build_head_wal_db(db_path)
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()

    before_dir = _dir_snapshot(tmp_path)
    before_bytes = db_path.read_bytes()

    report = inspect_database(db_path)

    assert report.state == "ok"
    assert report.exists is True
    assert report.readable is True
    assert report.revision == _HEAD
    assert report.head == _HEAD
    assert report.problems == ()
    assert report.protected is False
    assert report.protected_reason is None
    assert _dir_snapshot(tmp_path) == before_dir
    assert db_path.read_bytes() == before_bytes
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()


# ---------------------------------------------------------------------------
# 3. Live writer with uncheckpointed WAL holding newest revision / events
# ---------------------------------------------------------------------------


def test_live_writer_uncheckpointed_wal_revision_is_observed(tmp_path: Path) -> None:
    db_path = tmp_path / "live-wal-rev.db"
    _build_healthy_0013(db_path)

    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE alembic_version SET version_num = ?", (_HEAD,))
        writer.commit()

        wal_path = Path(f"{db_path}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0
        # Confirm the main file alone still holds the stale 0013 revision.
        with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True) as stale:
            assert stale.execute("SELECT version_num FROM alembic_version").fetchone() == ("0013_canonical_key",)

        report = inspect_database(db_path)

        assert report.state == "ok"
        assert report.readable is True
        assert report.revision == _HEAD
    finally:
        writer.close()


def test_symlink_to_live_wal_database_reads_the_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "live.db"
    db_path.parent.mkdir()
    _build_healthy_0013(db_path)
    link = tmp_path / "link.db"
    try:
        link.symlink_to(db_path)
    except OSError:
        pytest.skip("creating symlinks is not permitted here")

    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE alembic_version SET version_num = ?", (_HEAD,))
        writer.commit()

        assert "immutable" not in database_module._sqlite_readonly_uri(str(link))
        assert inspect_database(link).revision == _HEAD
    finally:
        writer.close()


def test_live_writer_uncheckpointed_wal_tampered_event_is_observed(tmp_path: Path) -> None:
    db_path = tmp_path / "live-wal-event.db"
    _build_head_wal_db(db_path)

    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        row = writer.execute("SELECT payload_json FROM event WHERE id = 'head-2'").fetchone()
        assert row is not None
        tampered = json.loads(row[0])
        tampered["step"] = 999
        writer.execute("UPDATE event SET payload_json = ? WHERE id = 'head-2'", (json.dumps(tampered),))
        writer.commit()

        wal_path = Path(f"{db_path}-wal")
        assert wal_path.exists() and wal_path.stat().st_size > 0

        report = inspect_database(db_path, verify_chain=True)

        assert report.state == "broken_chain"
        assert report.readable is True
        assert report.revision == _HEAD
        assert report.problems
        _assert_broken_chain_hint(report)
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# 4. mode=ro open failure with non-empty WAL: unreadable, no immutable=1 retry
# ---------------------------------------------------------------------------


def test_mode_ro_failure_with_nonempty_wal_never_retries_immutable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "wal-open-fail.db"
    _build_head_wal_db(db_path)
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE project SET name = 'wal-updated' WHERE id = 1")
        writer.commit()
        assert Path(f"{db_path}-wal").stat().st_size > 0

        seen_uris: list[str] = []

        def _failing_connect(database: str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
            seen_uris.append(database)
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(db_inspect_module.sqlite3, "connect", _failing_connect)

        report = inspect_database(db_path)

        assert report.state == "unreadable"
        assert report.exists is True
        assert report.readable is False
        assert report.revision is None
        assert report.problems
        assert len(seen_uris) == 1
        assert "mode=ro" in seen_uris[0]
        assert "immutable=1" not in seen_uris[0]
    finally:
        writer.close()


# ---------------------------------------------------------------------------
# 5. Healthy 0013 (pending) and tampered 0013 (broken_chain)
# ---------------------------------------------------------------------------


def test_healthy_0013_is_pending_without_modifying_db(tmp_path: Path) -> None:
    db_path = tmp_path / "healthy-0013.db"
    _build_healthy_0013(db_path)
    before_bytes = db_path.read_bytes()
    before_dir = _dir_snapshot(tmp_path)

    report = inspect_database(db_path)

    assert report.state == "pending"
    assert report.exists is True
    assert report.readable is True
    assert report.revision == "0013_canonical_key"
    assert report.head == _HEAD
    assert report.problems == ()
    assert _backups(db_path) == []
    assert db_path.read_bytes() == before_bytes
    assert _dir_snapshot(tmp_path) == before_dir


def test_tampered_0013_is_broken_chain_without_modifying_db(tmp_path: Path) -> None:
    db_path = tmp_path / "broken-0013.db"
    _build_broken_0013(db_path)
    # Inject a payload canary to verify hints/problems never leak payload contents.
    with closing(sqlite3.connect(str(db_path))) as connection:
        row = connection.execute("SELECT payload_json FROM event WHERE id = 'broken-2'").fetchone()
        assert row is not None
        payload = json.loads(row[0])
        payload["secret"] = _CANARY_SECRET
        connection.execute("UPDATE event SET payload_json = ? WHERE id = 'broken-2'", (json.dumps(payload),))
        connection.commit()

    before_bytes = db_path.read_bytes()
    before_dir = _dir_snapshot(tmp_path)

    report = inspect_database(db_path)

    assert report.state == "broken_chain"
    assert report.exists is True
    assert report.readable is True
    assert report.revision == "0013_canonical_key"
    assert report.head == _HEAD
    assert any("hash-chain" in problem for problem in report.problems)
    _assert_broken_chain_hint(report)
    _assert_no_payload_leak(report)
    assert _backups(db_path) == []
    assert db_path.read_bytes() == before_bytes
    assert _dir_snapshot(tmp_path) == before_dir


# ---------------------------------------------------------------------------
# 6. Tampered DB at head: ok by default, broken_chain with verify_chain=True
# ---------------------------------------------------------------------------


def test_tampered_head_db_respects_verify_chain_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "tampered-head.db"
    _build_tampered_head(db_path)
    before_bytes = db_path.read_bytes()
    before_dir = _dir_snapshot(tmp_path)

    fast_report = inspect_database(db_path)
    assert fast_report.state == "ok"
    assert fast_report.revision == _HEAD
    assert fast_report.problems == ()

    verified_report = inspect_database(db_path, verify_chain=True)
    assert verified_report.state == "broken_chain"
    assert verified_report.revision == _HEAD
    assert any("hash-chain" in problem for problem in verified_report.problems)
    _assert_broken_chain_hint(verified_report)
    _assert_no_payload_leak(verified_report)

    assert db_path.read_bytes() == before_bytes
    assert _dir_snapshot(tmp_path) == before_dir


# ---------------------------------------------------------------------------
# 7. newer_than_code, legacy unversioned (healthy & tampered), empty file
# ---------------------------------------------------------------------------


def test_newer_than_code_reports_upgrade_hint(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    _build_newer_than_code(db_path)
    before_bytes = db_path.read_bytes()

    report = inspect_database(db_path)

    assert report.state == "newer_than_code"
    assert report.exists is True
    assert report.readable is True
    assert report.revision == "9999_future"
    assert report.head == _HEAD
    assert report.problems
    lower = report.hint.lower()
    assert "upgrade" in lower and "allbrain" in lower
    assert "downgrade" in lower
    assert db_path.read_bytes() == before_bytes


def test_legacy_unversioned_healthy_is_unversioned(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-healthy.db"
    _build_legacy_unversioned(db_path, tampered=False)
    before_bytes = db_path.read_bytes()

    report = inspect_database(db_path)

    assert report.state == "unversioned"
    assert report.exists is True
    assert report.readable is True
    assert report.revision is None
    assert report.head == _HEAD
    assert report.problems == ()
    assert db_path.read_bytes() == before_bytes


def test_legacy_unversioned_tampered_is_broken_chain(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-tampered.db"
    _build_legacy_unversioned(db_path, tampered=True)
    before_bytes = db_path.read_bytes()

    report = inspect_database(db_path)

    assert report.state == "broken_chain"
    assert report.exists is True
    assert report.readable is True
    assert report.revision is None
    assert report.head == _HEAD
    assert any("hash-chain" in problem for problem in report.problems)
    _assert_broken_chain_hint(report)
    _assert_no_payload_leak(report)
    assert db_path.read_bytes() == before_bytes


def test_empty_file_is_unversioned_and_stays_empty(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    _build_empty_file(db_path)
    before_dir = _dir_snapshot(tmp_path)

    report = inspect_database(db_path)

    assert report.state == "unversioned"
    assert report.exists is True
    assert report.readable is True
    assert report.revision is None
    assert report.head == _HEAD
    assert report.problems == ()
    assert db_path.read_bytes() == b""
    assert _dir_snapshot(tmp_path) == before_dir


# ---------------------------------------------------------------------------
# 8. blocked: multi-row & empty alembic_version, 0011 receipt drift, 0012 keys
# ---------------------------------------------------------------------------


def test_multi_row_alembic_version_is_blocked(tmp_path: Path) -> None:
    db_path = tmp_path / "multi-ver.db"
    _build_multi_row_version(db_path)

    report = inspect_database(db_path)

    assert report.state == "blocked"
    assert report.readable is True
    assert report.revision is None
    assert any("multiple" in problem.lower() for problem in report.problems)


def test_empty_alembic_version_with_tables_is_blocked(tmp_path: Path) -> None:
    db_path = tmp_path / "empty-ver.db"
    _build_empty_version_with_tables(db_path)

    report = inspect_database(db_path)

    assert report.state == "blocked"
    assert report.readable is True
    assert report.revision is None
    assert any("alembic_version" in problem for problem in report.problems)


def test_drifted_0011_receipt_schema_is_blocked(tmp_path: Path) -> None:
    db_path = tmp_path / "drifted-0011.db"
    _build_drifted_0011(db_path)

    report = inspect_database(db_path)

    assert report.state == "blocked"
    assert report.readable is True
    assert report.revision == "0011_message_receipts"
    assert any("ix_agentmessagereceiptrecord_agent_id" in problem for problem in report.problems)


def test_duplicate_keys_0012_is_blocked(tmp_path: Path) -> None:
    db_path = tmp_path / "dup-0012.db"
    _build_duplicate_keys_0012(db_path)

    report = inspect_database(db_path)

    assert report.state == "blocked"
    assert report.readable is True
    assert report.revision == "0012_receipt_schema_validation"
    assert any("duplicate canonical key" in problem for problem in report.problems)


# ---------------------------------------------------------------------------
# 9. Agreement test: inspect_database vs real init_db on a copy
# ---------------------------------------------------------------------------


_AGREEMENT_CASES = [
    ("head_ok", _build_head_wal_db, "ok"),
    ("healthy_0013", _build_healthy_0013, "pending"),
    ("legacy_healthy", lambda p: _build_legacy_unversioned(p, tampered=False), "unversioned"),
    ("empty_file", _build_empty_file, "unversioned"),
    ("empty_alembic_version_only", _build_empty_alembic_version_only, "unversioned"),
    ("tampered_0013", _build_broken_0013, "broken_chain"),
    ("legacy_tampered", lambda p: _build_legacy_unversioned(p, tampered=True), "broken_chain"),
    ("newer_than_code", _build_newer_than_code, "newer_than_code"),
    ("multi_row_version", _build_multi_row_version, "blocked"),
    ("empty_version_with_tables", _build_empty_version_with_tables, "blocked"),
    ("drifted_0010", _build_drifted_0010, "blocked"),
    ("drifted_0011", _build_drifted_0011, "blocked"),
    ("duplicate_keys_0008", _build_duplicate_keys_0008, "blocked"),
    ("duplicate_keys_0012", _build_duplicate_keys_0012, "blocked"),
    ("garbage_bytes", _build_garbage_bytes, "unreadable"),
]


@pytest.mark.parametrize(("name", "builder", "expected_state"), _AGREEMENT_CASES)
def test_inspect_database_agrees_with_real_init_db(
    tmp_path: Path,
    name: str,
    builder: Any,
    expected_state: str,
) -> None:
    original = tmp_path / f"{name}.db"
    builder(original)

    report = inspect_database(original)
    assert report.state == expected_state

    copy_dir = tmp_path / f"copy-{name}"
    copy_dir.mkdir()
    copy_path = copy_dir / original.name
    shutil.copy2(original, copy_path)

    will_succeed = report.state in {"ok", "pending", "unversioned"}
    engine = create_engine_for_path(copy_path)
    try:
        if will_succeed:
            init_db(engine)
            with engine.connect() as connection:
                assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
        else:
            refusal_errors = (
                UnsafeMergeError,
                UnknownDatabaseRevisionError,
                _RECEIPT_MIGRATION.ReceiptSchemaError,
                ValueError,
                RuntimeError,
                DBAPIError,
                sqlite3.Error,
            )
            with pytest.raises(refusal_errors):
                init_db(engine)
            assert _backups(copy_path) == []
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 10. Protected path, frozen dataclass, JSON serialisation, programming errors
# ---------------------------------------------------------------------------


def test_protected_path_sets_fields_and_migration_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pending_db = tmp_path / "protected-pending.db"
    _build_healthy_0013(pending_db)
    unversioned_db = tmp_path / "protected-unversioned.db"
    _build_legacy_unversioned(unversioned_db, tampered=False)
    head_db = tmp_path / "protected-head.db"
    _build_head_wal_db(head_db)
    broken_db = tmp_path / "protected-broken.db"
    _build_broken_0013(broken_db)

    protected_set = frozenset(
        database_module._normalize_db_path(p) for p in (pending_db, unversioned_db, head_db, broken_db)
    )
    monkeypatch.setattr(database_module, "_KNOWN_LIVE_NORMALIZED", protected_set)

    pending_report = inspect_database(str(pending_db))
    assert pending_report.state == "pending"
    assert pending_report.protected is True
    assert pending_report.protected_reason is not None
    assert LIVE_MIGRATION_ENV_VAR in pending_report.hint

    unversioned_report = inspect_database(unversioned_db)
    assert unversioned_report.state == "unversioned"
    assert unversioned_report.protected is True
    assert unversioned_report.protected_reason is not None
    assert LIVE_MIGRATION_ENV_VAR in unversioned_report.hint

    head_report = inspect_database(head_db)
    assert head_report.state == "ok"
    assert head_report.protected is True
    assert head_report.protected_reason is not None
    assert LIVE_MIGRATION_ENV_VAR not in head_report.hint

    broken_report = inspect_database(broken_db)
    assert broken_report.state == "broken_chain"
    assert broken_report.protected is True
    assert broken_report.protected_reason is not None
    assert LIVE_MIGRATION_ENV_VAR not in broken_report.hint
    _assert_broken_chain_hint(broken_report)


def test_tilde_path_expands_using_fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    db_path = fake_home / "tilde.db"
    _build_head_wal_db(db_path)

    report = inspect_database("~/tilde.db")
    assert report.state == "ok"
    assert report.db_path == str(db_path)


def test_report_is_frozen_and_to_dict_is_json_serialisable(tmp_path: Path) -> None:
    db_path = tmp_path / "json-check.db"
    _build_broken_0013(db_path)

    report = inspect_database(db_path)
    assert isinstance(report, DatabaseReport)
    assert isinstance(report.problems, tuple)

    with pytest.raises(dataclasses.FrozenInstanceError):
        report.state = "ok"  # type: ignore[misc]

    as_dict = report.to_dict()
    assert set(as_dict.keys()) == _EXPECTED_DICT_KEYS
    assert isinstance(as_dict["problems"], list)
    encoded = json.dumps(as_dict)
    assert json.loads(encoded) == as_dict


def test_programming_error_is_not_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "prog-error.db"
    _build_healthy_0013(db_path)

    def _boom(*_args: Any) -> None:
        raise TypeError("simulated programming error")

    # Only the preflight call itself may turn a TypeError into a report.
    monkeypatch.setattr(db_inspect_module, "_pending_revisions", _boom)

    with pytest.raises(TypeError, match="simulated programming error"):
        inspect_database(db_path)


# ---------------------------------------------------------------------------
# 11. No leaked handle on Windows (file can be renamed and deleted)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "builder"),
    [
        ("head", _build_head_wal_db),
        ("pending", _build_healthy_0013),
        ("broken", _build_broken_0013),
        ("blocked", _build_drifted_0011),
        ("garbage", _build_garbage_bytes),
    ],
)
def test_no_leaked_file_handle_after_inspect(tmp_path: Path, name: str, builder: Any) -> None:
    db_path = tmp_path / f"handle-{name}.db"
    builder(db_path)

    inspect_database(db_path, verify_chain=True)

    renamed = tmp_path / f"handle-{name}-renamed.db"
    db_path.rename(renamed)
    renamed.unlink()
    assert not db_path.exists()
    assert not renamed.exists()


# ---------------------------------------------------------------------------
# 12. One read snapshot beside a live writer
# ---------------------------------------------------------------------------


def _commit_keyed_batch(connection: sqlite3.Connection, event_id: str, position: int) -> None:
    """Commit one event together with the completed receipt that claims it."""
    connection.execute(
        "INSERT INTO event (id, project_id, session_id, type, source, payload_json, payload_version, "
        "created_at, stream_position) SELECT ?, project_id, session_id, type, source, '{}', 1, created_at, ? "
        "FROM event WHERE stream_position = 1",
        (event_id, position),
    )
    connection.execute(
        "INSERT INTO batchreceiptrecord (id, project_id, agent_id, batch_key, request_hash, event_ids_json, "
        "status, created_at, updated_at) VALUES (?, 1, 'a', ?, 'h', ?, 'completed', '2026-01-01', '2026-01-01')",
        (f"r-{event_id}", event_id, json.dumps([event_id])),
    )
    connection.commit()


@pytest.mark.parametrize(("builder", "expected_state"), [(_build_head_wal_db, "ok"), (_build_healthy_0013, "pending")])
def test_batch_committed_between_event_and_receipt_loads_is_not_a_broken_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builder: Any, expected_state: str
) -> None:
    db_path = tmp_path / "live-batch.db"
    builder(db_path)
    original_load = merge_preflight_module._load_events
    with closing(sqlite3.connect(str(db_path))) as writer:
        _commit_keyed_batch(writer, "before", 50)  # leaves an active WAL

        def _load_then_commit(connection: Any) -> Any:
            events = original_load(connection)
            _commit_keyed_batch(writer, "between", 51)
            return events

        monkeypatch.setattr(merge_preflight_module, "_load_events", _load_then_commit)
        report = inspect_database(db_path, verify_chain=True)
        assert writer.execute("SELECT COUNT(*) FROM event WHERE id = 'between'").fetchone() == (1,)

    assert report.problems == ()
    assert report.state == expected_state


def test_init_db_accepts_a_batch_committed_during_its_preflight_and_keeps_writers_out_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init_db's own preflight reads one snapshot; the upgrade after it holds the write lock from start to end."""
    db_path = tmp_path / "live-upgrade.db"
    _build_healthy_0013(db_path)
    original_load = merge_preflight_module._load_events
    outcomes: list[str] = []
    with closing(sqlite3.connect(str(db_path), timeout=0)) as writer:

        def _load_then_commit(connection: Any) -> Any:
            events = original_load(connection)
            try:
                _commit_keyed_batch(writer, f"between-{len(outcomes)}", 51 + len(outcomes))
                outcomes.append("committed")
            except sqlite3.OperationalError as exc:
                writer.rollback()
                outcomes.append(str(exc))
            return events

        monkeypatch.setattr(merge_preflight_module, "_load_events", _load_then_commit)
        engine = create_engine_for_path(db_path)
        try:
            init_db(engine)
        finally:
            engine.dispose()

    monkeypatch.undo()
    assert outcomes == ["committed", "database is locked"]
    assert inspect_database(db_path, verify_chain=True).problems == ()
    assert inspect_database(db_path).revision == _HEAD


def test_merge_preflight_keeps_the_original_error_when_sqlite_ended_the_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "io-error.db"
    _build_healthy_0013(db_path)

    def _fail(connection: Any) -> Any:
        connection.exec_driver_sql("ROLLBACK")
        raise RuntimeError("original error")

    monkeypatch.setattr(merge_preflight_module, "_load_events", _fail)
    engine = create_engine_for_path(db_path)
    try:
        with engine.connect() as connection, pytest.raises(RuntimeError, match="original error"):
            merge_preflight_module.run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_empty_file_with_leftover_wal_keeps_the_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    db_path.touch()
    wal = Path(f"{db_path}-wal")
    wal.write_bytes(b"w" * 4152)

    report = inspect_database(db_path)

    assert report.state == "unreadable"
    assert str(wal) in report.hint
    assert wal.read_bytes() == b"w" * 4152


def test_table_list_and_revision_come_from_the_same_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "live-revision.db"
    _build_healthy_0013(db_path)
    original_read = db_inspect_module._read_current_revision
    with closing(sqlite3.connect(str(db_path))) as writer:
        _commit_keyed_batch(writer, "before", 50)

        def _upgrade_then_read(*args: Any) -> Any:
            writer.execute("UPDATE alembic_version SET version_num = ?", (_HEAD,))
            writer.commit()
            return original_read(*args)

        monkeypatch.setattr(db_inspect_module, "_read_current_revision", _upgrade_then_read)
        assert inspect_database(db_path).revision == "0013_canonical_key"


# ---------------------------------------------------------------------------
# 13. Rollback journals
# ---------------------------------------------------------------------------


def _build_hot_journal(db_path: Path, uncommitted_sql: str) -> None:
    """Leave *db_path* as a crashed rollback-journal writer would: uncommitted pages plus a hot journal."""
    source = db_path.with_name(f"source-{db_path.name}")
    _build_healthy_0013(source)
    with closing(sqlite3.connect(str(source), isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("CREATE TABLE pad (x)")
        writer.execute("PRAGMA cache_size=1")
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(uncommitted_sql)
        writer.executemany("INSERT INTO pad VALUES (?)", [("x" * 3000,)] * 200)
        shutil.copy(source, db_path)
        shutil.copy(f"{source}-journal", f"{db_path}-journal")
        writer.execute("ROLLBACK")


@pytest.mark.parametrize(
    "uncommitted_sql",
    [
        f"UPDATE alembic_version SET version_num = '{_HEAD}'",
        "UPDATE event SET payload_json = replace(payload_json, '\"step\": 2', '\"step\": 77')",
        "DELETE FROM event",
    ],
)
def test_hot_rollback_journal_is_unreadable_and_untouched(tmp_path: Path, uncommitted_sql: str) -> None:
    db_path = tmp_path / "crash" / "hot.db"
    db_path.parent.mkdir()
    _build_hot_journal(db_path, uncommitted_sql)
    journal = Path(f"{db_path}-journal")
    before = (db_path.read_bytes(), journal.read_bytes())

    report = inspect_database(db_path, verify_chain=True)

    assert report.state == "unreadable"
    assert report.revision is None
    assert (db_path.read_bytes(), journal.read_bytes()) == before


def test_persisted_journal_with_zeroed_header_is_not_a_refusal(tmp_path: Path) -> None:
    db_path = tmp_path / "persist.db"
    _build_head_wal_db(db_path)
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("PRAGMA journal_mode=PERSIST")
        connection.execute("UPDATE project SET name = 'persisted'")
        connection.commit()
    journal = Path(f"{db_path}-journal")
    assert journal.stat().st_size > 0
    assert journal.read_bytes()[:8] == b"\x00" * 8
    before = _dir_snapshot(tmp_path)

    assert inspect_database(db_path, verify_chain=True).state == "ok"
    assert _dir_snapshot(tmp_path) == before


# ---------------------------------------------------------------------------
# 14. Database changed while it was read with immutable=1
# ---------------------------------------------------------------------------


def _tamper_and_close(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as writer:
        writer.execute("UPDATE event SET payload_json = replace(payload_json, 'head', 'tampered!')")
        writer.commit()


def test_write_during_immutable_read_is_noticed_and_reread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "race.db"
    _build_head_wal_db(db_path)
    original = db_inspect_module._run_merge_preflight
    calls: list[int] = []

    def _preflight_then_write(connection: Any) -> None:
        calls.append(1)
        original(connection)
        if len(calls) == 1:
            _tamper_and_close(db_path)

    monkeypatch.setattr(db_inspect_module, "_run_merge_preflight", _preflight_then_write)

    assert inspect_database(db_path, verify_chain=True).state == "broken_chain"
    assert len(calls) == 2


def test_constantly_changing_database_gives_up_with_a_try_again_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "busy.db"
    _build_head_wal_db(db_path)
    calls: list[int] = []

    def _write(_connection: Any) -> None:
        calls.append(1)
        with closing(sqlite3.connect(str(db_path))) as writer:
            writer.execute("UPDATE project SET name = name || ?", ("x" * 5000,))
            writer.commit()

    monkeypatch.setattr(db_inspect_module, "_run_merge_preflight", _write)

    report = inspect_database(db_path, verify_chain=True)

    assert report.state == "unreadable"
    assert "changing, try again" in report.hint
    assert 1 < len(calls) <= 5


# ---------------------------------------------------------------------------
# 15. Bad stored data: a report without row data, never an exception
# ---------------------------------------------------------------------------


def _set_payload(db_path: Path, sql_value: str, *args: Any) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute(f"UPDATE event SET payload_json = {sql_value} WHERE stream_position = 1", args)
        connection.commit()


def _set_undecodable_payload(db_path: Path) -> None:
    _set_payload(db_path, "CAST(? AS TEXT)", b'{"secret": "' + _CANARY_SECRET.encode() + b'\xff"}')


def _set_deep_payload(db_path: Path) -> None:
    _set_payload(db_path, "?", '{"x":' + "[" * 200_000 + "]" * 200_000 + "}")


def _set_huge_integer_payload(db_path: Path) -> None:
    _set_payload(db_path, "?", '{"x":' + "9" * 5000 + "}")


def _set_surrogate_hash(db_path: Path) -> None:
    payload = f'{{"_meta": {{"integrity_hash": "\\ud800{_CANARY_SECRET}"}}}}'
    _set_payload(db_path, "?", payload)


def _set_text_project_id(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("UPDATE event SET project_id = ? WHERE stream_position = 1", (_CANARY_SECRET,))
        connection.commit()


def _set_blob_project_path(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("UPDATE project SET canonical_project_path = ?", (_CANARY_SECRET.encode(),))
        connection.commit()


def _set_null_agent_in_colliding_receipts(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("DROP INDEX IF EXISTS ix_project_canonical_project_path_nocase")
        connection.execute(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position, key) "
            "SELECT 2, upper(canonical_project_path), name, created_at, updated_at, 1, 'second' FROM project"
        )
        connection.execute("DROP TABLE batchreceiptrecord")
        connection.execute(
            "CREATE TABLE batchreceiptrecord "
            "(id, project_id, agent_id, batch_key, request_hash, event_ids_json, status)"
        )
        connection.executemany(
            "INSERT INTO batchreceiptrecord VALUES (?, ?, ?, 'k', 'h', NULL, 'claimed')",
            [("r1", 1, None), ("r2", 2, _CANARY_SECRET)],
        )
        connection.commit()


def _build_foreign_project_ids(db_path: Path, project_id: Any) -> None:
    db_path.unlink()
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("CREATE TABLE project (id, canonical_project_path)")
        connection.execute("INSERT INTO project VALUES (?, 'x')", (project_id,))
        connection.commit()


def _build_blank_revision(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("UPDATE alembic_version SET version_num = ''")
        connection.commit()


def _build_undecodable_revision(db_path: Path) -> None:
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute("UPDATE alembic_version SET version_num = CAST(x'ff31' AS TEXT)")
        connection.commit()


_BAD_DATA_CASES = [
    ("undecodable_payload", _set_undecodable_payload, "UnicodeDecodeError"),
    ("deep_payload", _set_deep_payload, "RecursionError"),
    ("huge_integer_payload", _set_huge_integer_payload, "ValueError"),
    ("surrogate_hash", _set_surrogate_hash, "UnicodeEncodeError"),
    ("text_project_id", _set_text_project_id, "TypeError"),
    ("blob_project_path", _set_blob_project_path, "TypeError"),
    ("null_agent_id", _set_null_agent_in_colliding_receipts, "TypeError"),
    ("foreign_text_id", lambda p: _build_foreign_project_ids(p, _CANARY_SECRET), "ValueError"),
    ("foreign_null_id", lambda p: _build_foreign_project_ids(p, None), "TypeError"),
    ("foreign_infinite_id", lambda p: _build_foreign_project_ids(p, float("inf")), "OverflowError"),
    ("blank_revision", _build_blank_revision, "alembic_version"),
    ("undecodable_revision", _build_undecodable_revision, "UnicodeDecodeError"),
]


@pytest.mark.parametrize(("name", "damage", "expected_problem"), _BAD_DATA_CASES)
def test_bad_stored_data_is_blocked_like_init_db_without_leaking_it(
    tmp_path: Path, name: str, damage: Any, expected_problem: str
) -> None:
    db_path = tmp_path / f"{name}.db"
    _build_healthy_0013(db_path)
    damage(db_path)

    report = inspect_database(db_path)

    assert report.state == "blocked"
    assert report.readable is True
    assert len(report.problems) == 1
    assert expected_problem in report.problems[0]
    assert "permission" not in report.hint
    _assert_no_payload_leak(report)

    engine = create_engine_for_path(db_path)
    try:
        with pytest.raises((DBAPIError, TypeError, ValueError, ArithmeticError, RuntimeError, AssertionError)):
            init_db(engine)
    finally:
        engine.dispose()
    assert _backups(db_path) == []


def test_undecodable_payload_at_head_is_blocked_only_when_verifying(tmp_path: Path) -> None:
    db_path = tmp_path / "undecodable-head.db"
    _build_head_wal_db(db_path)
    _set_undecodable_payload(db_path)

    assert inspect_database(db_path).state == "ok"
    report = inspect_database(db_path, verify_chain=True)
    assert report.state == "blocked"
    assert "--verify-integrity" in report.hint
    _assert_no_payload_leak(report)


def test_unreadable_reports_only_the_sqlite_error_name(tmp_path: Path) -> None:
    db_path = tmp_path / "garbage.db"
    _build_garbage_bytes(db_path)

    problems = inspect_database(db_path).problems

    assert len(problems) == 1
    assert "SQLITE_NOTADB" in problems[0]


def test_unknown_home_directory_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "fake-home"))
    report = inspect_database("~nouser-allbrain-test/x.db")

    assert report.state == "unreadable"
    assert report.exists is False


@pytest.mark.parametrize("table", ["notes", "event", "project"])
def test_legacy_file_without_allbrain_tables_is_blocked(tmp_path: Path, table: str) -> None:
    db_path = tmp_path / "foreign.db"
    columns = {"notes": "body", "event": "payload_json", "project": "canonical_project_path"}
    with closing(sqlite3.connect(str(db_path))) as connection:
        connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, {columns[table]} TEXT)")

    report = inspect_database(db_path)

    assert report.state == "blocked"
    for missing in {"event", "project"} - {table}:
        assert repr(missing) in report.problems[0]
    assert "doctor" not in report.hint

    engine = create_engine_for_path(db_path)
    try:
        with pytest.raises((NoSuchTableError, DBAPIError)):
            init_db(engine)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 16. Windows path forms and hint commands
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path forms")
@pytest.mark.parametrize("form", ["extended", "unc"])
def test_extended_and_unc_paths_are_readable(tmp_path: Path, form: str) -> None:
    db_path = tmp_path / "sp ace#1.db"
    _build_head_wal_db(db_path)
    local = str(db_path.resolve())
    spelled = Path(f"\\\\?\\{local}" if form == "extended" else f"\\\\localhost\\{local[0]}${local[2:]}")
    try:
        if not spelled.exists():
            pytest.skip("administrative share is not reachable here")
    except OSError:
        pytest.skip("administrative share is not reachable here")

    assert inspect_database(spelled, verify_chain=True).state == "ok"
    assert database_module._sqlite_at_head(str(spelled)) is True


def test_doctor_hint_quotes_the_path_and_verifies_integrity_only_at_head(tmp_path: Path) -> None:
    pending = tmp_path / "sp ace 0013.db"
    _build_broken_0013(pending)
    at_head = tmp_path / "sp ace head.db"
    _build_tampered_head(at_head)

    pending_hint = inspect_database(pending).hint
    head_hint = inspect_database(at_head, verify_chain=True).hint

    assert f'allbrain doctor --db-path "{pending}"' in pending_hint
    assert "--verify-integrity" not in pending_hint
    assert f'allbrain doctor --db-path "{at_head}"' in head_hint
    assert "--verify-integrity" in head_hint
