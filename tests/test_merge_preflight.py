"""Safe-merge remediation: fail-closed preflight before destructive merges.

All databases are synthetic SQLite files under ``tmp_path`` -- never a live
or developer database.  Historical migrations 0008/0009/0011 are untouched;
the guard exercised here is the new forward preflight
(``allbrain.storage.merge_preflight``), its ``init_db`` wiring, and the
forward migration ``0014_merge_preflight_guard`` (canonical chain
``0011 -> 0012_receipt_schema_validation -> 0013_canonical_key -> 0014``;
the 0012/0013 files in this worktree are no-op placeholders to be
replaced by the canonical implementations at final integration).
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text

from allbrain.events.integrity import attach_integrity_hash, extract_integrity_hash, verify_hash_chain
from allbrain.storage import create_engine_for_path, init_db
from allbrain.storage.database import _alembic_config
from allbrain.storage.merge_preflight import UnsafeMergeError, run_merge_preflight
from tests._helpers import service_url

_HEAD = "0014_merge_preflight_guard"


def _hashed_payloads(tag: str, count: int) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    prev_hash: str | None = None
    for step in range(1, count + 1):
        payload = attach_integrity_hash({"tag": tag, "step": step}, prev_hash)
        prev_hash = extract_integrity_hash(payload)
        payloads.append(payload)
    return payloads


def _database_at(tmp_path: Path, name: str, revision: str):
    engine = create_engine_for_path(tmp_path / name)
    config = _alembic_config(engine)
    command.upgrade(config, revision)
    return engine, config


def _add_project(connection: Any, project_id: int, path: str) -> None:
    connection.execute(
        text(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, "
            "next_event_position) VALUES (:id, :path, :name, '2026-01-01', '2026-01-01', 100)"
        ),
        {"id": project_id, "path": path, "name": f"project-{project_id}"},
    )


def _add_event(
    connection: Any,
    event_id: str,
    project_id: int,
    position: int,
    payload: dict[str, Any],
) -> None:
    session_id = project_id * 100000 + position
    connection.execute(
        text(
            "INSERT INTO session (id, project_id, agent_name, started_at, status) "
            "VALUES (:session_id, :project_id, 'tester', '2026-01-01', 'active')"
        ),
        {"session_id": session_id, "project_id": project_id},
    )
    connection.execute(
        text(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
            "payload_version, created_at, stream_position) VALUES (:event_id, :project_id, "
            ":session_id, 'event_emitted', 'agent', :payload, 1, '2026-01-01', :position)"
        ),
        {
            "event_id": event_id,
            "project_id": project_id,
            "session_id": session_id,
            "payload": json.dumps(payload),
            "position": position,
        },
    )


def _add_receipt(
    connection: Any,
    receipt_id: str,
    project_id: int,
    *,
    agent_id: str = "agent-a",
    batch_key: str = "k-1",
    request_hash: str = "hash-1",
    status: str = "claimed",
    event_ids: list[str] | None = None,
) -> None:
    connection.execute(
        text(
            "INSERT INTO batchreceiptrecord (id, project_id, agent_id, batch_key, request_hash, "
            "event_ids_json, status, created_at, updated_at) VALUES (:id, :project_id, :agent_id, "
            ":batch_key, :request_hash, :event_ids, :status, '2026-01-01', '2026-01-01')"
        ),
        {
            "id": receipt_id,
            "project_id": project_id,
            "agent_id": agent_id,
            "batch_key": batch_key,
            "request_hash": request_hash,
            "event_ids": json.dumps(event_ids) if event_ids is not None else None,
            "status": status,
        },
    )


def _snapshot(engine: Any) -> dict[str, Any]:
    with engine.connect() as connection:
        return {
            "revision": connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
            "projects": connection.execute(
                text("SELECT id, canonical_project_path FROM project ORDER BY id")
            ).fetchall(),
            "events": connection.execute(
                text("SELECT id, project_id, stream_position, payload_json FROM event ORDER BY id")
            ).fetchall(),
            "receipts": connection.execute(
                text(
                    "SELECT id, project_id, agent_id, batch_key, request_hash, event_ids_json, status "
                    "FROM batchreceiptrecord ORDER BY id"
                )
            ).fetchall(),
        }


@contextmanager
def _connect(engine: Any) -> Any:
    with engine.connect() as connection:
        yield connection


def _missing_pair(tmp_path: Path) -> tuple[str, str]:
    # Neither spelling exists on disk: grouping must come from the rows alone.
    path = str(tmp_path / "missing" / "Project")
    return path, path.upper()


def test_tampered_hash_chain_blocks_init_db_before_any_mutation(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "tampered.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    good = _hashed_payloads("good", 2)
    bad = _hashed_payloads("bad", 2)
    tampered = dict(bad[1])
    tampered["step"] = 999  # body changed, stored integrity hash kept
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "good-1", 1, 1, good[0])
        _add_event(connection, "good-2", 1, 2, good[1])
        _add_event(connection, "bad-1", 2, 1, bad[0])
        _add_event(connection, "bad-2", 2, 2, tampered)
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="hash-chain mismatches"):
        init_db(engine)

    after = _snapshot(engine)
    assert after == before
    assert after["revision"] == "0007_queue_project_scope"
    assert len(after["projects"]) == 2
    engine.dispose()


def test_two_hashed_sides_in_merge_group_fail_before_mutation(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "two-chains.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "left-1", 1, 1, _hashed_payloads("left", 1)[0])
        _add_event(connection, "right-1", 2, 1, _hashed_payloads("right", 1)[0])
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="no automatic reanchor"):
        init_db(engine)

    after = _snapshot(engine)
    assert after == before
    assert after["revision"] == "0007_queue_project_scope"
    engine.dispose()


def test_completed_vs_claimed_receipt_conflict_fails_closed(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "receipt-conflict.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "done-1", 1, 1, {})
        _add_event(connection, "pending-1", 2, 1, {})
        _add_receipt(connection, "r-completed", 1, status="completed", event_ids=["done-1"])
        _add_receipt(connection, "r-claimed", 2, request_hash="hash-2", status="claimed")
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="completed-vs-claimed"):
        init_db(engine)

    assert _snapshot(engine) == before
    engine.dispose()


def test_conflicting_completed_receipts_fail_closed(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "completed-conflict.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "one-1", 1, 1, {})
        _add_event(connection, "two-1", 2, 1, {})
        _add_receipt(connection, "r-one", 1, request_hash="hash-1", status="completed", event_ids=["one-1"])
        _add_receipt(connection, "r-two", 2, request_hash="hash-2", status="completed", event_ids=["two-1"])
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="conflicting completed receipts"):
        init_db(engine)

    assert _snapshot(engine) == before
    engine.dispose()


def test_event_claimed_by_two_completed_receipts_aborts_0014(tmp_path: Path) -> None:
    engine, config = _database_at(tmp_path, "event-claims.db", "0011_message_receipts")
    first = str(tmp_path / "missing" / "First")
    second = str(tmp_path / "missing" / "Second")
    with engine.begin() as connection:
        _add_project(connection, 1, first)
        _add_project(connection, 2, second)
        _add_event(connection, "shared-1", 1, 1, {})
        _add_receipt(connection, "r-first", 1, batch_key="k-1", status="completed", event_ids=["shared-1"])
        _add_receipt(connection, "r-second", 2, batch_key="k-2", status="completed", event_ids=["shared-1"])
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="multiple completed receipts"):
        command.upgrade(config, "head")

    after = _snapshot(engine)
    # Data unchanged; only the version advanced through 0012/0013.
    assert {k: after[k] for k in ("projects", "events", "receipts")} == {
        k: before[k] for k in ("projects", "events", "receipts")
    }
    # The 0014 guard aborted; 0012/0013 (no-ops in this worktree) already
    # applied, so the version sits at the guard's down_revision.
    assert after["revision"] == "0013_canonical_key"
    engine.dispose()


def test_live_0011_broken_chain_is_never_reanchored(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "live-0011.db", "0011_message_receipts")
    payloads = _hashed_payloads("live", 3)
    tampered = dict(payloads[1])
    tampered["step"] = 999
    with engine.begin() as connection:
        _add_project(connection, 1, str(tmp_path / "missing" / "Live"))
        _add_event(connection, "live-1", 1, 1, payloads[0])
        _add_event(connection, "live-2", 1, 2, tampered)
        _add_event(connection, "live-3", 1, 3, payloads[2])
    before = _snapshot(engine)

    with pytest.raises(UnsafeMergeError, match="hash-chain mismatches"):
        init_db(engine)

    after = _snapshot(engine)
    # No reanchor: stored payloads (including hashes) are byte-identical.
    assert after["events"] == before["events"]
    # Pre-backup preflight refused: the DB stays at 0011 and no backup is taken.
    assert after["revision"] == "0011_message_receipts"
    assert list(tmp_path.glob("live-0011.db.bak-*")) == []
    engine.dispose()


def test_clean_legacy_merge_with_matching_claimed_receipts_reaches_head(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "clean-legacy-merge.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "legacy-1", 1, 1, {})
        _add_event(connection, "legacy-2", 2, 1, {})
        _add_receipt(connection, "r-old", 1, status="claimed")
        _add_receipt(connection, "r-new", 2, status="claimed")
    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
        assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == 1
        assert connection.execute(text("SELECT COUNT(*) FROM event WHERE project_id = 1")).scalar_one() == 2
        assert connection.execute(text("SELECT COUNT(*) FROM batchreceiptrecord")).scalar_one() == 1
    engine.dispose()


def test_single_hashed_chain_reaches_head_and_guard_downgrades_as_noop(tmp_path: Path) -> None:
    engine, config = _database_at(tmp_path, "clean-chain.db", "0007_queue_project_scope")
    with engine.begin() as connection:
        _add_project(connection, 1, str(tmp_path / "missing" / "Solo"))
        for position, payload in enumerate(_hashed_payloads("solo", 3), start=1):
            _add_event(connection, f"solo-{position}", 1, position, payload)
    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
        stored = connection.execute(text("SELECT payload_json FROM event ORDER BY stream_position")).scalars().all()
    assert verify_hash_chain([json.loads(row) for row in stored]) == []

    command.downgrade(config, "0011_message_receipts")
    with engine.connect() as connection:
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0011_message_receipts"
        )
        assert connection.execute(text("SELECT COUNT(*) FROM event")).scalar_one() == 3
    command.upgrade(config, "head")
    engine.dispose()


def test_merge_group_with_only_one_hashed_side_reaches_head(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "one-hashed-side.db", "0007_queue_project_scope")
    path, upper = _missing_pair(tmp_path)
    with engine.begin() as connection:
        _add_project(connection, 1, path)
        _add_project(connection, 2, upper)
        _add_event(connection, "hashed-1", 1, 1, _hashed_payloads("only", 1)[0])
        _add_event(connection, "legacy-1", 2, 1, {})
    init_db(engine)

    with engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
        assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == 1
        assert connection.execute(text("SELECT COUNT(*) FROM event")).scalar_one() == 2
    engine.dispose()


def test_preflight_performs_no_host_filesystem_probing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _config = _database_at(tmp_path, "no-fs-probe.db", "0007_queue_project_scope")
    correct = str(tmp_path / "Masaüstü")
    garbled = correct.encode("utf-8").decode("cp437")
    assert "├╝" in garbled
    assert not Path(correct).exists()
    with engine.begin() as connection:
        _add_project(connection, 1, correct)
        _add_project(connection, 2, garbled)
        _add_event(connection, "clean-1", 1, 1, _hashed_payloads("clean", 1)[0])
        _add_event(connection, "garbled-1", 2, 1, _hashed_payloads("garbled", 1)[0])

    def _forbidden(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("preflight probed the host filesystem")

    monkeypatch.setattr(os.path, "exists", _forbidden)
    monkeypatch.setattr(os.path, "isdir", _forbidden)
    with engine.connect() as connection:
        with pytest.raises(UnsafeMergeError, match="no automatic reanchor"):
            run_merge_preflight(connection)
    engine.dispose()


def test_malformed_event_payload_fails_closed(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "malformed.db", "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(tmp_path / "missing" / "Malformed"))
            _add_event(connection, "bad-json-1", 1, 1, {"step": 1})
            connection.execute(text("UPDATE event SET payload_json = 'not-json{' WHERE id = 'bad-json-1'"))
        with pytest.raises(UnsafeMergeError, match="not a valid JSON object"):
            with _connect(engine) as connection:
                run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_missing_event_payload_fails_closed(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "missing-payload.db", "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(tmp_path / "missing" / "MissingPayload"))
            _add_event(connection, "null-payload-1", 1, 1, {"step": 1})
            # payload_json is NOT NULL in the schema; a JSON null literal is
            # the storable form of a missing payload object.
            connection.execute(text("UPDATE event SET payload_json = 'null' WHERE id = 'null-payload-1'"))
        with pytest.raises(UnsafeMergeError, match="not a valid JSON object"):
            with _connect(engine) as connection:
                run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_missing_payload_column_fails_closed_on_unknown_schema(tmp_path: Path) -> None:
    """Unknown schema must fail closed, never silently skip every event."""
    engine, _config = _database_at(tmp_path, "no-payload-col.db", "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(tmp_path / "missing" / "NoPayloadCol"))
            _add_event(connection, "evt-1", 1, 1, {})
            connection.execute(text("ALTER TABLE event DROP COLUMN payload_json"))
        with pytest.raises(UnsafeMergeError, match="missing required column"):
            with _connect(engine) as connection:
                run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_missing_receipt_column_fails_closed_on_unknown_schema(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "no-receipt-col.db", "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(tmp_path / "missing" / "NoReceiptCol"))
            _add_event(connection, "evt-1", 1, 1, {})
            _add_receipt(connection, "r-1", 1, status="claimed")
            connection.execute(text("ALTER TABLE batchreceiptrecord DROP COLUMN event_ids_json"))
        with pytest.raises(UnsafeMergeError, match="missing required column"):
            with _connect(engine) as connection:
                run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_unknown_receipt_status_fails_closed(tmp_path: Path) -> None:
    engine, _config = _database_at(tmp_path, "bogus-status.db", "0011_message_receipts")
    try:
        with engine.begin() as connection:
            _add_project(connection, 1, str(tmp_path / "missing" / "BogusStatus"))
            _add_event(connection, "evt-1", 1, 1, {})
            _add_receipt(connection, "r-bogus", 1, status="bogus")
        with pytest.raises(UnsafeMergeError, match="unknown status"):
            with _connect(engine) as connection:
                run_merge_preflight(connection)
    finally:
        engine.dispose()


def test_alembic_chain_has_single_0014_head(tmp_path: Path) -> None:
    engine, config = _database_at(tmp_path, "chain.db", "0011_message_receipts")
    try:
        script = ScriptDirectory.from_config(config)
        assert script.get_heads() == [_HEAD]
        chain: list[str] = []
        revision = script.get_revision(_HEAD)
        while revision is not None:
            chain.append(revision.revision)
            down = revision.down_revision
            revision = script.get_revision(down) if isinstance(down, str) else None
        assert chain[:4] == [
            "0014_merge_preflight_guard",
            "0013_canonical_key",
            "0012_receipt_schema_validation",
            "0011_message_receipts",
        ]
    finally:
        engine.dispose()


def _postgres_test_databases() -> tuple[str, str]:
    """Create two throwaway PostgreSQL databases and return their URLs."""
    from sqlalchemy.engine import make_url

    parsed = make_url(service_url("ALLBRAIN_TEST_POSTGRES_URL"))
    admin_url = parsed.set(database="postgres")
    names = ("allbrain_preflight_pg_unsafe", "allbrain_preflight_pg_clean")
    urls: list[str] = []
    try:
        from allbrain.storage import create_engine_for_url

        admin = create_engine_for_url(admin_url.render_as_string(hide_password=False))
        try:
            with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                for name in names:
                    connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
                    connection.execute(text(f'CREATE DATABASE "{name}"'))
                    urls.append(parsed.set(database=name).render_as_string(hide_password=False))
        finally:
            admin.dispose()
    except Exception:
        pytest.skip("PostgreSQL test databases unavailable (driver or server missing)")
    return urls[0], urls[1]


def test_postgres_preflight_gates_init_db_before_merge_crossing() -> None:
    """PostgreSQL versioned DBs get the same fail-closed preflight as SQLite.

    Regression: ``init_db`` used to read ``alembic_version`` only for SQLite,
    so a PostgreSQL database at a pre-0008 revision bypassed the merge
    preflight (and the unknown-revision guard) entirely.
    """
    from allbrain.storage import create_engine_for_url
    from allbrain.storage.database import UnknownDatabaseRevisionError

    unsafe_url, clean_url = _postgres_test_databases()

    unsafe = create_engine_for_url(unsafe_url)
    try:
        config = _alembic_config(unsafe)
        command.upgrade(config, "0007_queue_project_scope")
        with unsafe.begin() as connection:
            _add_project(connection, 1, "/tmp/allbrain-pg-preflight/project")
            _add_project(connection, 2, "/tmp/ALLBRAIN-PG-PREFLIGHT/PROJECT")
            _add_event(connection, "pg-left-1", 1, 1, _hashed_payloads("left", 1)[0])
            _add_event(connection, "pg-right-1", 2, 1, _hashed_payloads("right", 1)[0])
            _add_receipt(connection, "pg-r-completed", 1, status="completed", event_ids=["pg-left-1"])
            _add_receipt(connection, "pg-r-claimed", 2, request_hash="hash-2", status="claimed")
        with unsafe.connect() as connection:
            before_revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert before_revision == "0007_queue_project_scope"

        with pytest.raises(UnsafeMergeError):
            init_db(unsafe)

        with unsafe.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
                "0007_queue_project_scope"
            )
            assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == 2
    finally:
        unsafe.dispose()

    clean = create_engine_for_url(clean_url)
    try:
        config = _alembic_config(clean)
        command.upgrade(config, "0007_queue_project_scope")
        with clean.begin() as connection:
            _add_project(connection, 1, "/tmp/allbrain-pg-preflight/clean")
            for position, payload in enumerate(_hashed_payloads("solo", 2), start=1):
                _add_event(connection, f"pg-solo-{position}", 1, position, payload)
        init_db(clean)
        with clean.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == _HEAD
            assert connection.execute(text("SELECT COUNT(*) FROM event")).scalar_one() == 2

        with clean.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num = '9999_future'"))
        with pytest.raises(UnknownDatabaseRevisionError, match="9999_future"):
            init_db(clean)
    finally:
        clean.dispose()


@pytest.mark.parametrize(
    "url",
    ["redis://localhost:6379/0", "amqp://a:b@127.0.0.1/", "postgresql+psycopg://a:b@[::1]:5432/db"],
)
def test_a_local_test_server_is_accepted(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("ALLBRAIN_TEST_REDIS_URL", url)
    assert service_url("ALLBRAIN_TEST_REDIS_URL") == url


@pytest.mark.parametrize(
    "url",
    [
        "redis://a:hunter2@db.invalid:6379/0",
        "redis:///0",
        "postgresql://a:hunter2@localhost/db?host=db.invalid",
        "postgresql://localhost#a:hunter2@db.invalid/db",
    ],
)
def test_a_remote_test_server_is_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("ALLBRAIN_TEST_REDIS_URL", url)
    with pytest.raises(pytest.fail.Exception) as refused:
        service_url("ALLBRAIN_TEST_REDIS_URL")
    assert "hunter2" not in str(refused.value)
