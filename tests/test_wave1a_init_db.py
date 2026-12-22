"""Regression test for Wave 1A defect 5: init_db startup race on a fresh DB.

When several servers start simultaneously against a fresh (empty) SQLite DB,
they all check whether ``alembic_version`` exists and then call
``scalar_one()`` assuming the row is present; most died with
``NoResultFound: No row was found when one was required``. Schema/row
initialization must be race-safe so concurrent starts all succeed.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from pathlib import Path

import pytest

from allbrain.storage.database import create_engine_for_path, init_db
from tests.wave1a_support import PY, SRC

WRITERS = 4


def _start_server_on_shared_db(tmp_path: Path, tag: int, shared_db: Path):
    d = tmp_path / f"w{tag}"
    d.mkdir(parents=True, exist_ok=True)
    err_file = (d / "stderr.log").open("w", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=SRC, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen(
        [
            PY,
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(d),
            "--agent",
            f"race{tag}",
            "--db-path",
            str(shared_db),
            "--tool-profile",
            "core",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=err_file,
        env=env,
        text=True,
        bufsize=1,
    )
    err_file.close()
    q: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        try:
            for line in p.stdout:  # type: ignore[union-attr]
                q.put(line)
        except (ValueError, OSError):
            pass

    threading.Thread(target=reader, daemon=True).start()

    def recv(timeout: float = 25):
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    return p, recv, d / "stderr.log"


def _handshake(p, recv, tag: int, timeout: float = 25) -> bool:
    p.stdin.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": f"race{tag}", "version": "1"},
                },
            }
        )
        + "\n"
    )
    p.stdin.flush()
    if recv(timeout) is None:
        return False
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()
    return True


def test_concurrent_init_db_all_succeed(tmp_path: Path) -> None:
    shared_db = tmp_path / "shared.db"
    if shared_db.exists():
        shared_db.unlink()

    procs = []
    for i in range(WRITERS):
        procs.append(_start_server_on_shared_db(tmp_path, i, shared_db))

    # Launch all servers, then handshake each. Overlapping startup maximizes
    # the chance of hitting the init_db race on a fresh DB.
    results = []
    for i, (p, recv, stderr_path) in enumerate(procs):
        ok = _handshake(p, recv, i)
        results.append({"writer": i, "handshake_ok": ok, "exit_code": p.poll(), "stderr_path": stderr_path})

    for r in results:
        r["stderr_has_NoResultFound"] = "NoResultFound" in r["stderr_path"].read_text(
            encoding="utf-8", errors="replace"
        )
    for p, _recv, _stderr_path in procs:
        try:
            p.kill()
        except Exception:
            pass

    survivors = sum(1 for r in results if r["handshake_ok"])
    assert survivors == WRITERS, results
    assert all(not r["stderr_has_NoResultFound"] for r in results), results


def test_init_db_memory_sqlite_no_lock(tmp_path: Path) -> None:
    """An in-memory SQLite DB must initialize without raising or creating a lock file."""
    from sqlalchemy import create_engine

    from allbrain.storage.database import _serialize_db_init, init_db

    # :memory: and None are not real file targets: _serialize_db_init skips locking.
    for target in (None, ":memory:"):
        with _serialize_db_init(target):
            pass
    assert not Path(":memory:.init-lock").exists()

    eng = create_engine("sqlite:///:memory:")
    init_db(eng)  # must not raise, must not create a lock file
    assert not Path(":memory:.init-lock").exists()
    eng.dispose()


def test_init_db_non_sqlite_url_no_lock_file(tmp_path: Path) -> None:
    """A non-SQLite URL must not acquire/init a SQLite init lock file."""
    from allbrain.storage.database import _serialize_db_init

    # resolve_engine produces db_path=None for non-SQLite URLs; the lock is skipped.
    with _serialize_db_init(None):
        pass
    assert not Path(".init-lock").exists()


def test_init_db_file_uri_no_lock_file(tmp_path: Path) -> None:
    """``file:`` URI SQLite forms must not create bogus lock files.

    ``file:memdb1?mode=memory&cache=shared&uri=true`` (in-memory shared) and
    ``file:/path/to/db.db?mode=rwc&uri=true`` (read-write-create file) both
    carry ``uri=true`` and start with ``file:``; neither can race across
    processes, so locking is skipped and no ``.init-lock`` file is created.
    """
    from sqlalchemy import create_engine

    from allbrain.storage.database import _serialize_db_init, init_db

    # In-memory shared-memory URI (uri=true, file: prefix)
    eng = create_engine("sqlite:///file:memdb1?mode=memory&cache=shared&uri=true")
    init_db(eng)
    eng.dispose()

    # File-backed URI with uri=true, using a path under tmp_path
    db_path = tmp_path / "file_uri.db"
    eng = create_engine(f"sqlite:///file:{db_path}?mode=rwc&uri=true")
    init_db(eng)
    eng.dispose()

    # No .init-lock files must exist anywhere.
    assert not Path(str(db_path) + ".init-lock").exists()
    assert not Path("memdb1.init-lock").exists()
    assert not Path(".init-lock").exists()


def test_init_db_init_lock_file_is_retained_after_successful_init(tmp_path: Path) -> None:
    db_path = tmp_path / "retained.db"
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    lock_path = Path(str(db_path) + ".init-lock")
    assert lock_path.exists(), "init lock file must remain after unlock to preserve the inode"
    assert lock_path.stat().st_size == 0
    # Re-initializing against the same lock file must not crash on a stale lock.
    engine = create_engine_for_path(db_path)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    assert lock_path.exists()
