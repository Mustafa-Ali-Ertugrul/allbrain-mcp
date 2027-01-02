from __future__ import annotations

from datetime import timedelta

from sqlalchemy import text

from allbrain.models.entities import utc_now
from allbrain.server.lifecycle import _sweep_expired_state
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session


def _make_repo(tmp_path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "db.sqlite3")
    init_db(engine)
    return BrainRepository(engine)


def _row_count(engine, table: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one())


def _insert(conn, sql: str, params: dict) -> None:
    conn.execute(text(sql), params)


def _seed_expired_lease_and_item(conn, *, pid: int, now) -> None:
    past = now - timedelta(days=5)
    _insert(
        conn,
        "INSERT INTO workerleaserecord "
        "(id, queue_item_id, worker_id, state, acquired_at, renewed_at, expires_at, released_at) "
        "VALUES ('lease-expired', 'qi-expired', 'worker-1', 'active', :now, :now, :past, NULL)",
        {"now": now, "past": past},
    )
    _insert(
        conn,
        "INSERT INTO queueitemrecord "
        "(id, project_id, idempotency_key, workflow_id, task_id, node_id, agent_id, "
        "state, payload_json, attempts, lease_id, leased_by, lease_expires_at, created_at, updated_at) "
        "VALUES ('qi-expired', :pid, 'k-expired', 'wf-1', 't-1', 'n-1', 'codex', 'leased', '{}', 1, "
        "'lease-expired', 'worker-1', :past, :now, :now)",
        {"pid": pid, "past": past, "now": now},
    )


def test_sweep_expired_state_releases_locks_and_closes_stale_sessions(tmp_path):
    repo = _make_repo(tmp_path)
    engine = repo.engine
    project_root = tmp_path / "proj"
    project_root.mkdir()

    session = repo.create_session(project_root, "codex")
    session_id = session.id or 0
    project = repo.get_project_by_path(project_root)
    pid = project.id or 0
    now = utc_now()

    # Seed all rows on an auto-committing connection so no ORM session is held
    # open while the sweep acquires the SQLite write lock.
    with engine.begin() as conn:
        _seed_expired_lease_and_item(conn, pid=pid, now=now)
        _insert(
            conn,
            "INSERT INTO pathlockrecord "
            "(id, project_id, path_pattern, owner_agent, task_id, reason, acquired_at, expires_at, released_at) "
            "VALUES ('lock-expired', :pid, 'src/app.py', 'codex', 't-1', 'editing', :now, :past, NULL)",
            {"pid": pid, "now": now, "past": now - timedelta(hours=1)},
        )
        _insert(
            conn,
            "UPDATE session SET status = 'stale', ended_at = :past, last_heartbeat_at = :past WHERE id = :sid",
            {"past": now - timedelta(days=30), "sid": session_id},
        )

    counts = _sweep_expired_state(engine, now=now)

    assert counts == {"locks_expired": 1, "sessions_closed": 1}, counts
    assert "leases_expired" not in counts
    assert "items_requeued" not in counts

    with open_session(engine) as db:
        lease = db.execute(
            text("SELECT state, released_at FROM workerleaserecord WHERE id = 'lease-expired'")
        ).fetchone()
        assert lease is not None
        assert lease[0] == "active"
        assert lease[1] is None

        item = db.execute(
            text("SELECT state, lease_id, lease_expires_at FROM queueitemrecord WHERE id = 'qi-expired'")
        ).fetchone()
        assert item is not None
        assert item[0] == "leased"
        assert item[1] == "lease-expired"
        assert item[2] is not None

        lock = db.execute(text("SELECT released_at FROM pathlockrecord WHERE id = 'lock-expired'")).fetchone()
        assert lock is not None
        assert lock[0] is not None

        sess = db.execute(text("SELECT status FROM session WHERE id = :sid"), {"sid": session_id}).fetchone()
        assert sess is not None
        assert sess[0] == "closed"


def test_sweep_expired_state_is_idempotent(tmp_path):
    repo = _make_repo(tmp_path)
    engine = repo.engine
    project_root = tmp_path / "proj"
    project_root.mkdir()

    now = utc_now()
    past = now - timedelta(days=5)
    repo.create_session(project_root, "codex")
    project = repo.get_project_by_path(project_root)
    pid = project.id or 0

    with engine.begin() as conn:
        _seed_expired_lease_and_item(conn, pid=pid, now=now)
        _insert(
            conn,
            "INSERT INTO pathlockrecord "
            "(id, project_id, path_pattern, owner_agent, task_id, reason, acquired_at, expires_at, released_at) "
            "VALUES ('lock-expired', :pid, 'src/app.py', 'codex', 't-1', 'editing', :now, :past, NULL)",
            {"pid": pid, "now": now, "past": past},
        )

    first = _sweep_expired_state(engine, now=now)
    second = _sweep_expired_state(engine, now=now)

    assert first == {"locks_expired": 1, "sessions_closed": 0}, first
    # Second sweep is a no-op: nothing left expired.
    assert second == {"locks_expired": 0, "sessions_closed": 0}, second

    with open_session(engine) as db:
        state = db.execute(text("SELECT state FROM workerleaserecord WHERE id = 'lease-expired'")).scalar_one()
        assert state == "active"
        item_state = db.execute(text("SELECT state FROM queueitemrecord WHERE id = 'qi-expired'")).scalar_one()
        assert item_state == "leased"


def test_sweep_expired_state_leaves_active_rows_untouched(tmp_path):
    repo = _make_repo(tmp_path)
    engine = repo.engine
    project_root = tmp_path / "proj"
    project_root.mkdir()

    session = repo.create_session(project_root, "codex")
    session_id = session.id or 0
    project = repo.get_project_by_path(project_root)
    pid = project.id or 0
    now = utc_now()
    future = now + timedelta(hours=1)

    with engine.begin() as conn:
        _insert(
            conn,
            "INSERT INTO workerleaserecord "
            "(id, queue_item_id, worker_id, state, acquired_at, renewed_at, expires_at, released_at) "
            "VALUES ('lease-active', 'qi-active', 'worker-1', 'active', :now, :now, :future, NULL)",
            {"now": now, "future": future},
        )
        _insert(
            conn,
            "INSERT INTO queueitemrecord "
            "(id, project_id, idempotency_key, workflow_id, task_id, node_id, agent_id, "
            "state, payload_json, attempts, lease_id, leased_by, lease_expires_at, created_at, updated_at) "
            "VALUES ('qi-active', :pid, 'k-active', 'wf-1', 't-1', 'n-1', 'codex', 'leased', '{}', 1, "
            "'lease-active', 'worker-1', :future, :now, :now)",
            {"pid": pid, "future": future, "now": now},
        )
        _insert(
            conn,
            "INSERT INTO pathlockrecord "
            "(id, project_id, path_pattern, owner_agent, task_id, reason, acquired_at, expires_at, released_at) "
            "VALUES ('lock-active', :pid, 'src/app.py', 'codex', 't-1', 'editing', :now, :future, NULL)",
            {"pid": pid, "now": now, "future": future},
        )
        _insert(
            conn,
            "UPDATE session SET status = 'active', last_heartbeat_at = :now WHERE id = :sid",
            {"now": now, "sid": session_id},
        )

    counts = _sweep_expired_state(engine, now=now)
    assert counts == {"locks_expired": 0, "sessions_closed": 0}, counts
    assert _row_count(engine, "workerleaserecord") == 1
    assert _row_count(engine, "pathlockrecord") == 1
