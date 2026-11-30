"""Heartbeat writes must survive a concurrent bulk writer.

The authoritative multiprocess run recorded ``Session heartbeat failed`` /
``sqlite3.OperationalError: database is locked`` in two server processes even
though every event was read back exactly.  Root cause: ``touch_session`` read
the row first (acquiring a SQLite read transaction) and then mutated it.  A
read-to-write upgrade fails with ``SQLITE_BUSY`` immediately, without invoking
the 30 s busy handler, whenever another connection already holds the writer
lock.  These tests pin the fixed behaviour deterministically: the heartbeat
waits for the writer instead of failing.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from allbrain.models.entities import utc_now
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _repository(tmp_path: Path) -> tuple[BrainRepository, int]:
    engine = create_engine_for_path(tmp_path / "allbrain.db")
    init_db(engine)
    repository = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    session = repository.create_session(project, "codex")
    return repository, session.id or 0


def _hold_writer_lock(db_path: Path, *, held: threading.Event, release: threading.Event) -> threading.Thread:
    """Hold SQLite's writer lock from a separate connection (as a bulk append does)."""

    def run() -> None:
        with closing(sqlite3.connect(db_path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE project SET name = name")
            held.set()
            release.wait(timeout=10)
            connection.commit()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_touch_session_waits_for_concurrent_writer(tmp_path: Path) -> None:
    repository, session_id = _repository(tmp_path)
    held = threading.Event()
    release = threading.Event()
    writer = _hold_writer_lock(tmp_path / "allbrain.db", held=held, release=release)
    assert held.wait(timeout=5), "writer never acquired SQLite's writer lock"

    stamp = utc_now() + timedelta(seconds=42)
    errors: list[BaseException] = []
    outcome: dict[str, object] = {}

    def heartbeat() -> None:
        try:
            outcome["session"] = repository.touch_session(session_id, at=stamp)
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            errors.append(exc)

    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()
    try:
        beat.join(timeout=0.3)
        assert beat.is_alive(), (
            "heartbeat gave up while another connection held the writer lock; "
            "it must wait on the busy handler instead of surfacing "
            "'database is locked'"
        )
        release.set()
        beat.join(timeout=30)
    finally:
        release.set()
        writer.join(timeout=30)
        beat.join(timeout=30)
        repository.close()

    assert errors == [], f"heartbeat failed under writer contention: {errors!r}"
    touched = outcome.get("session")
    assert touched is not None
    assert getattr(touched, "status", None) == "active"
    beat_value = getattr(touched, "last_heartbeat_at", None)
    assert beat_value is not None
    # Persisted datetimes are naive; the caller-facing value stays tz-aware.
    assert beat_value == stamp
    assert beat_value.tzinfo is not None
    with closing(sqlite3.connect(tmp_path / "allbrain.db")) as connection:
        stored = connection.execute("SELECT last_heartbeat_at FROM session WHERE id = ?", (session_id,)).fetchone()[0]
    assert str(beat_value.replace(tzinfo=None)) == str(stored)


def test_touch_session_emits_update_before_any_read(tmp_path: Path) -> None:
    """Pin the statement order, not just the outcome.

    A DEFERRED transaction that reads first can only fail on real contention,
    so a future edit that reintroduces a read-before-write would keep the
    behavioural test green on an idle database.  The first statement must be
    the UPDATE so SQLite takes the write lock with the busy handler active.
    """
    from sqlalchemy import event

    repository, session_id = _repository(tmp_path)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement.strip().split()[0].upper())

    event.listen(repository.engine, "before_cursor_execute", record)
    try:
        repository.touch_session(session_id)
    finally:
        event.remove(repository.engine, "before_cursor_execute", record)
        repository.close()

    assert statements, "touch_session emitted no SQL"
    assert statements[0] == "BEGIN", f"first statement was {statements[0]}, expected BEGIN"
    datamod = [statement for statement in statements if statement not in {"BEGIN", "COMMIT", "ROLLBACK"}]
    assert datamod and datamod[0] == "UPDATE", f"first data statement was {datamod[:1]}, expected UPDATE"
    assert "SELECT" in datamod, "touch_session no longer returns the stored row"
    assert datamod.index("UPDATE") < datamod.index("SELECT"), "read-before-write order returned"


def test_touch_session_still_ignores_terminal_sessions_under_contention(tmp_path: Path) -> None:
    repository, session_id = _repository(tmp_path)
    closed = repository.close_session(session_id, status="closed", reason="test")
    assert closed is not None and closed.ended_at is not None

    held = threading.Event()
    release = threading.Event()
    writer = _hold_writer_lock(tmp_path / "allbrain.db", held=held, release=release)
    assert held.wait(timeout=5), "writer never acquired SQLite's writer lock"

    outcome: dict[str, object] = {}

    def heartbeat() -> None:
        outcome["session"] = repository.touch_session(session_id, at=utc_now() + timedelta(hours=1))

    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()
    try:
        beat.join(timeout=0.3)
        release.set()
        beat.join(timeout=30)
    finally:
        release.set()
        writer.join(timeout=30)
        beat.join(timeout=30)

    touched = outcome.get("session")
    assert touched is not None
    assert getattr(touched, "status", None) == "closed"
    assert getattr(touched, "last_heartbeat_at", None) == closed.ended_at
    repository.close()
