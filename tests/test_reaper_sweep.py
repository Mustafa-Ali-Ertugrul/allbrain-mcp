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


def test_sweep_expired_state_reclaims_leases_locks_and_closes_stale_sessions(tmp_path):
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
        _insert(
            conn,
            "INSERT INTO workerleaserecord "
            "(id, queue_item_id, worker_id, state, acquired_at, renewed_at, expires_at, released_at) "
            "VALUES ('lease-expired', 'qi-expired', 'worker-1', 'active', :now, :now, :past, NULL)",
            {"now": now, "past": now - timedelta(days=5)},
        )
        _insert(
            conn,
            "INSERT INTO queueitemrecord "
            "(id, project_id, idempotency_key, workflow_id, task_id, node_id, agent_id, "
            "state, payload_json, attempts, lease_id, leased_by, lease_expires_at, created_at, updated_at) "
            "VALUES ('qi-expired', :pid, 'k-expired', 'wf-1', 't-1', 'n-1', 'codex', 'leased', '{}', 1, "
            "'lease-expired', 'worker-1', :past, :now, :now)",
            {"pid": pid, "past": now - timedelta(days=5), "now": now},
        )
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

    assert counts["leases_expired"] == 1, counts
    assert counts["items_requeued"] == 1, counts
    assert counts["locks_expired"] == 1, counts
    assert counts["sessions_closed"] == 1, counts

    with open_session(engine) as db:
        lease = db.execute(
            text("SELECT state, released_at FROM workerleaserecord WHERE id = 'lease-expired'")
        ).fetchone()
        assert lease is not None
        assert lease[0] == "expired"
        assert lease[1] is not None

        item = db.execute(
            text("SELECT state, lease_id, lease_expires_at FROM queueitemrecord WHERE id = 'qi-expired'")
        ).fetchone()
        assert item is not None
        assert item[0] == "queued"
        assert item[1] is None
        assert item[2] is None

        lock = db.execute(
            text("SELECT released_at FROM pathlockrecord WHERE id = 'lock-expired'")
        ).fetchone()
        assert lock is not None
        assert lock[0] is not None

        sess = db.execute(
            text("SELECT status FROM session WHERE id = :sid"), {"sid": session_id}
        ).fetchone()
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

    first = _sweep_expired_state(engine, now=now)
    second = _sweep_expired_state(engine, now=now)

    assert first["leases_expired"] == 1
    assert first["items_requeued"] == 1
    # Second sweep is a no-op: nothing left expired.
    assert second["leases_expired"] == 0
    assert second["items_requeued"] == 0


def test_sweep_expired_state_fences_lease_with_fresh_heartbeat(tmp_path):
    """An expired lease whose worker has a fresh heartbeat is not reclaimed.

    Fencing rule: a lease is reclaimed only when it is past its TTL by more
    than the grace buffer AND its worker shows no recent heartbeat
    (WorkerHeartbeatRecord.last_seen_at within WORKER_LIVENESS_SECONDS).
    """
    repo = _make_repo(tmp_path)
    engine = repo.engine
    project_root = tmp_path / "proj"
    project_root.mkdir()
    session = repo.create_session(project_root, "codex")
    session_id = session.id or 0
    project = repo.get_project_by_path(project_root)
    pid = project.id or 0
    now = utc_now()
    past = now - timedelta(days=5)

    with engine.begin() as conn:
        _insert(
            conn,
            "INSERT INTO workerleaserecord "
            "(id, queue_item_id, worker_id, state, acquired_at, renewed_at, expires_at, released_at) "
            "VALUES ('lease-fenced', 'qi-fenced', 'worker-live', 'active', :now, :now, :past, NULL)",
            {"now": now, "past": past},
        )
        _insert(
            conn,
            "INSERT INTO queueitemrecord "
            "(id, project_id, idempotency_key, workflow_id, task_id, node_id, agent_id, "
            "state, payload_json, attempts, lease_id, leased_by, lease_expires_at, created_at, updated_at) "
            "VALUES ('qi-fenced', :pid, 'k-fenced', 'wf-1', 't-1', 'n-1', 'codex', 'leased', '{}', 1, "
            "'lease-fenced', 'worker-live', :past, :now, :now)",
            {"pid": pid, "past": past, "now": now},
        )
        _insert(
            conn,
            "INSERT INTO workerheartbeatrecord "
            "(worker_id, status, started_at, last_seen_at, metadata_json) "
            "VALUES ('worker-live', 'active', :now, :fresh, '{}')",
            {"now": now, "fresh": now},
        )

    counts = _sweep_expired_state(engine, now=now)

    assert counts["leases_expired"] == 0, counts
    assert counts["items_requeued"] == 0, counts

    with open_session(engine) as db:
        state = db.execute(
            text("SELECT state FROM workerleaserecord WHERE id = 'lease-fenced'")
        ).scalar_one()
        assert state == "active"
        item_state = db.execute(
            text("SELECT state FROM queueitemrecord WHERE id = 'qi-fenced'")
        ).scalar_one()
        assert item_state == "leased"
        session_state = db.execute(
            text("SELECT status FROM session WHERE id = :sid"), {"sid": session_id}
        ).scalar_one()
        assert session_state == "active"


def test_sweep_expired_state_reclaims_lease_when_worker_heartbeat_is_stale(tmp_path):
    """A stale heartbeat does not fence: an old expired lease is reclaimed."""
    repo = _make_repo(tmp_path)
    engine = repo.engine
    project_root = tmp_path / "proj"
    project_root.mkdir()
    repo.create_session(project_root, "codex")
    project = repo.get_project_by_path(project_root)
    pid = project.id or 0
    now = utc_now()
    past = now - timedelta(days=5)
    stale = now - timedelta(days=2)

    with engine.begin() as conn:
        _insert(
            conn,
            "INSERT INTO workerleaserecord "
            "(id, queue_item_id, worker_id, state, acquired_at, renewed_at, expires_at, released_at) "
            "VALUES ('lease-stale', 'qi-stale', 'worker-dead', 'active', :now, :now, :past, NULL)",
            {"now": now, "past": past},
        )
        _insert(
            conn,
            "INSERT INTO queueitemrecord "
            "(id, project_id, idempotency_key, workflow_id, task_id, node_id, agent_id, "
            "state, payload_json, attempts, lease_id, leased_by, lease_expires_at, created_at, updated_at) "
            "VALUES ('qi-stale', :pid, 'k-stale', 'wf-1', 't-1', 'n-1', 'codex', 'leased', '{}', 1, "
            "'lease-stale', 'worker-dead', :past, :now, :now)",
            {"pid": pid, "past": past, "now": now},
        )
        _insert(
            conn,
            "INSERT INTO workerheartbeatrecord "
            "(worker_id, status, started_at, last_seen_at, metadata_json) "
            "VALUES ('worker-dead', 'active', :stale, :stale, '{}')",
            {"stale": stale},
        )

    counts = _sweep_expired_state(engine, now=now)

    assert counts["leases_expired"] == 1, counts
    assert counts["items_requeued"] == 1, counts

    with open_session(engine) as db:
        state = db.execute(
            text("SELECT state FROM workerleaserecord WHERE id = 'lease-stale'")
        ).scalar_one()
        assert state == "expired"
        item_state = db.execute(
            text("SELECT state FROM queueitemrecord WHERE id = 'qi-stale'")
        ).scalar_one()
        assert item_state == "queued"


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
    assert all(v == 0 for v in counts.values()), counts
    assert _row_count(engine, "workerleaserecord") == 1
    assert _row_count(engine, "pathlockrecord") == 1
