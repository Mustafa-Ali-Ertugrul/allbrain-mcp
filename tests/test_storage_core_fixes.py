from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import inspect
from sqlmodel import Session

from allbrain.core.state_engine import StateEngine
from allbrain.core.state_machine import ProjectState, StateMachine
from allbrain.events.integrity import compute_integrity_hash, extract_integrity_hash
from allbrain.models.entities import Event
from allbrain.models.schemas import EventRead, UserInputError
from allbrain.security.quarantine import mark_quarantined
from allbrain.server.tools.snapshots import create_snapshot_impl, resume_project_impl
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage import database as database_module
from allbrain.storage import event_repository as event_repository_module
from tests._helpers import make_context


def _event_read(event_id: str, event_type: str, payload: dict, *, file_path: str | None = None) -> EventRead:
    return EventRead(
        id=event_id,
        project_id=1,
        session_id=1,
        type=event_type,
        source="test",
        file_path=file_path,
        payload=payload,
        task_hint=None,
        importance=None,
        created_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# Plan 3A: SQLite Write Lock Ordering & Pre-Alembic Upgrade Path
# ---------------------------------------------------------------------------


def test_open_write_session_lock_ordering_commit_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine_for_path(tmp_path / "lock_order.db")
    init_db(engine)
    trace: list[str] = []

    class TrackingRLock:
        def __enter__(self) -> None:
            trace.append("lock_enter")

        def __exit__(self, exc_type, exc, tb) -> None:
            trace.append("lock_exit")

    def on_sql(_conn, _cursor, statement, *_args) -> None:
        upper = statement.strip().upper()
        if upper.startswith(("BEGIN IMMEDIATE", "COMMIT", "ROLLBACK")):
            trace.append(upper)

    monkeypatch.setattr(database_module, "_SQLITE_WRITE_LOCK", TrackingRLock())
    sqlalchemy_event.listen(engine, "before_cursor_execute", on_sql)
    try:
        with database_module.open_write_session(engine) as db:
            db.connection().exec_driver_sql("SELECT 1")

        assert trace[0] == "lock_enter"
        assert "BEGIN IMMEDIATE" in trace
        assert trace.index("lock_enter") < trace.index("BEGIN IMMEDIATE")
        assert trace[-1] == "lock_exit"

        trace.clear()
        with pytest.raises(RuntimeError, match="boom"), database_module.open_write_session(engine):
            raise RuntimeError("boom")

        assert trace[0] == "lock_enter"
        assert "BEGIN IMMEDIATE" in trace
        assert trace.index("lock_enter") < trace.index("BEGIN IMMEDIATE")
        assert trace[-1] == "lock_exit"
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", on_sql)
        engine.dispose()


def test_open_write_session_takes_the_postgres_lock_instead_of_the_sqlite_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace: list[str] = []

    class TrackingLock:
        def __init__(self, name: str) -> None:
            self.name = name

        def __enter__(self) -> None:
            trace.append(f"{self.name} enter")

        def __exit__(self, exc_type, exc, tb) -> None:
            trace.append(f"{self.name} exit")

    class FakeConnection:
        def exec_driver_sql(self, statement: str) -> None:
            trace.append(statement)

    monkeypatch.setattr(database_module, "_SQLITE_WRITE_LOCK", TrackingLock("sqlite"))
    monkeypatch.setattr(database_module, "_POSTGRES_WRITE_LOCK", TrackingLock("postgres"))
    engine = create_engine_for_path(tmp_path / "postgres.db")
    monkeypatch.setattr(engine.dialect, "name", "postgresql")
    monkeypatch.setattr(database_module.Session, "connection", lambda _self: FakeConnection())
    try:
        with database_module.open_write_session(engine):
            trace.append("body")
    finally:
        engine.dispose()

    assert trace == [
        "postgres enter",
        "SET LOCAL lock_timeout = '30s'",
        f"SELECT pg_advisory_xact_lock({database_module._POSTGRES_WRITE_LOCK_KEY})",
        "body",
        "postgres exit",
    ]


def test_postgres_wait_timeout_is_a_plain_call_sending_each_statement_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[str] = []

    class FakeConnection:
        def exec_driver_sql(self, statement: str) -> None:
            statements.append(statement)

    class FakeSession:
        def connection(self) -> FakeConnection:
            return FakeConnection()

    monkeypatch.setattr(database_module, "_remaining_wait", lambda _engine: 2.5)

    result = database_module._set_postgres_wait_timeout(FakeSession(), object())  # type: ignore[arg-type]

    assert result is None
    assert statements == ["SET LOCAL lock_timeout = '2500ms'", "SET LOCAL statement_timeout = '2500ms'"]


def test_sqlite_write_lock_is_reentrant() -> None:
    with database_module._SQLITE_WRITE_LOCK, database_module._SQLITE_WRITE_LOCK:
        pass


def test_pre_alembic_upgrade_executes_0003_and_0004(tmp_path: Path) -> None:
    db_path = tmp_path / "pre_alembic_0002.db"
    engine = create_engine_for_path(db_path)
    # A genuinely valid genesis hash: the 0014 guard (correctly) refuses to
    # seal a database whose stored hash chain does not recompute.
    sample_hash = compute_integrity_hash(None, {"note": "legacy"})
    sample_payload = json.dumps({"note": "legacy", "_meta": {"integrity_hash": sample_hash}})
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                """
                CREATE TABLE project (
                    id INTEGER PRIMARY KEY,
                    canonical_project_path TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    next_event_position INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE session (
                    id INTEGER PRIMARY KEY,
                    project_id INTEGER NOT NULL,
                    agent_name TEXT NOT NULL,
                    server_instance_id TEXT,
                    client_name TEXT,
                    client_version TEXT,
                    started_at DATETIME NOT NULL,
                    last_heartbeat_at DATETIME,
                    ended_at DATETIME,
                    status TEXT NOT NULL,
                    close_reason TEXT
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE event (
                    id TEXT PRIMARY KEY,
                    project_id INTEGER NOT NULL,
                    session_id INTEGER NOT NULL,
                    agent_id TEXT,
                    type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    file_path TEXT,
                    payload_json TEXT NOT NULL,
                    payload_version INTEGER NOT NULL DEFAULT 1,
                    task_hint TEXT,
                    importance INTEGER,
                    impact_score REAL,
                    caused_by TEXT,
                    branch TEXT,
                    created_at DATETIME NOT NULL,
                    stream_position INTEGER NOT NULL
                )
                """
            )
            conn.exec_driver_sql(
                "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
                "VALUES (1, '/legacy', 'legacy', '2026-01-01 00:00:00', '2026-01-01 00:00:00', 2)"
            )
            conn.exec_driver_sql(
                "INSERT INTO session (id, project_id, agent_name, started_at, status) "
                "VALUES (1, 1, 'agent', '2026-01-01 00:00:00', 'active')"
            )
            conn.exec_driver_sql(
                "INSERT INTO event (id, project_id, session_id, type, source, payload_json, payload_version, "
                "created_at, stream_position) VALUES ('evt-legacy', 1, 1, 'tool_call', 'test', ?, 1, "
                "'2026-01-01 00:00:00', 1)",
                (sample_payload,),
            )

        init_db(engine)

        inspector = inspect(engine)
        event_columns = {column["name"] for column in inspector.get_columns("event")}
        event_indexes = {index["name"] for index in inspector.get_indexes("event")}

        assert {"integrity_hash", "meta_json"} <= event_columns
        assert "ix_event_project_type_created" in event_indexes
        assert "ix_event_session_type_created" in event_indexes
        assert "ix_event_integrity_hash" in event_indexes

        with engine.connect() as conn:
            revision = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        cfg = database_module._alembic_config(engine)
        assert revision == ScriptDirectory.from_config(cfg).get_current_head()

        with Session(engine) as db:
            row = db.get(Event, "evt-legacy")
        assert row is not None
        assert row.integrity_hash == sample_hash
        assert row.meta_json is not None
        assert json.loads(row.meta_json) == {"integrity_hash": sample_hash}
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Plan 3B: Migration 0004 Columns, caused_by IDOR, Canonical Filter, Graph SQL
# ---------------------------------------------------------------------------


def test_append_event_populates_integrity_hash_and_meta_json(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "meta.db")
    init_db(engine)
    repo = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    try:
        session = repo.create_session(project, "tester")
        e1 = repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="file_modified",
            source="test",
            payload={"step": 1},
        )
        e2 = repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="goal_set",
            source="test",
            payload=mark_quarantined({"goal": "suspicious"}),
        )

        p1 = json.loads(e1.payload_json)
        p2 = json.loads(e2.payload_json)
        assert e1.integrity_hash == extract_integrity_hash(p1)
        assert e2.integrity_hash == extract_integrity_hash(p2)
        assert e1.integrity_hash is not None and len(e1.integrity_hash) == 64
        assert e2.integrity_hash is not None and e2.integrity_hash != e1.integrity_hash
        assert e1.meta_json is not None and json.loads(e1.meta_json) == p1["_meta"]
        assert e2.meta_json is not None and json.loads(e2.meta_json) == p2["_meta"]
        assert json.loads(e2.meta_json)["quarantined"] is True

        assert repo.verify_integrity(project)["ok"] is True
        read_e2 = repo.get_event(e2.id)
        assert read_e2 is not None
        assert read_e2.quarantined is True
        assert "_meta" not in read_e2.payload
    finally:
        engine.dispose()


def test_cross_project_caused_by_rejected(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "idor.db")
    init_db(engine)
    repo = BrainRepository(engine)
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    try:
        session_a = repo.create_session(proj_a, "agent-a")
        session_b = repo.create_session(proj_b, "agent-b")
        parent = repo.append_event(
            project_path=proj_a,
            session_id=session_a.id or 0,
            type="task_started",
            source="test",
            payload={"task": "parent"},
        )

        with pytest.raises(UserInputError, match="does not exist"):
            repo.append_event(
                project_path=proj_b,
                session_id=session_b.id or 0,
                type="task_completed",
                source="test",
                payload={"task": "cross"},
                caused_by=parent.id,
            )

        child = repo.append_event(
            project_path=proj_a,
            session_id=session_a.id or 0,
            type="task_completed",
            source="test",
            payload={"task": "parent"},
            caused_by=parent.id,
        )
        assert child.caused_by == parent.id
    finally:
        engine.dispose()


def test_list_and_summarize_canonicalize_type_filter(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "canonical.db")
    init_db(engine)
    repo = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    try:
        session = repo.create_session(project, "tester")
        sid = session.id or 0
        e_task = repo.append_event(
            project_path=project, session_id=sid, type="task_started", source="test", payload={"task": "a"}
        )
        e_tool = repo.append_event(
            project_path=project, session_id=sid, type="tool_call", source="test", payload={"tool_name": "x"}
        )
        e_weights = repo.append_event(
            project_path=project, session_id=sid, type="weights_adapted", source="test", payload={"w": 1}
        )
        e_custom = repo.append_event(
            project_path=project, session_id=sid, type="custom_event_type", source="test", payload={}
        )

        assert [e.id for e in repo.list_events(project_path=project, type="TASK_STARTED")] == [e_task.id]
        page, has_more = repo.list_events_paginated(project_path=project, type="TOOL_CALLED", limit=10)
        assert [e.id for e in page] == [e_tool.id]
        assert has_more is False
        summary = repo.summarize_events(project_path=project, type="WEIGHTS_ADAPATED")
        assert summary["total"] == 1
        assert summary["by_type"] == {"weights_adapted": 1}
        assert [e.id for e in repo.list_events(project_path=project, type="custom_event_type")] == [e_custom.id]
        assert e_weights.type == "weights_adapted"
    finally:
        engine.dispose()


def test_list_graph_events_filters_in_sql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine_for_path(tmp_path / "graph_sql.db")
    init_db(engine)
    repo = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    try:
        session = repo.create_session(project, "tester")
        sid = session.id or 0
        for index in range(20):
            repo.append_event(
                project_path=project,
                session_id=sid,
                type="file_modified",
                source="test",
                payload={"index": index},
            )
        rel = repo.append_event(
            project_path=project,
            session_id=sid,
            type="knowledge_relation_asserted",
            source="test",
            payload={
                "subject": "allbrain",
                "predicate": "uses",
                "object": "sqlite",
                "valid_from": "2026-01-01T00:00:00Z",
            },
        )

        statements: list[str] = []
        read_count = 0
        original_event_to_read = event_repository_module.event_to_read

        def counting_event_to_read(row: Event) -> EventRead:
            nonlocal read_count
            read_count += 1
            return original_event_to_read(row)

        def capture_sql(_conn, _cursor, statement, *_args) -> None:
            statements.append(statement)

        monkeypatch.setattr(event_repository_module, "event_to_read", counting_event_to_read)
        sqlalchemy_event.listen(engine, "before_cursor_execute", capture_sql)
        try:
            events, scanned = repo.events.list_graph_events(project_path=project, batch_size=50)
        finally:
            sqlalchemy_event.remove(engine, "before_cursor_execute", capture_sql)

        assert [e.id for e in events] == [rel.id]
        assert scanned == 21
        assert read_count == 1
        event_selects = [stmt for stmt in statements if "FROM event" in stmt and "LIMIT" in stmt]
        assert event_selects
        assert all("event.type IN" in stmt for stmt in event_selects)
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Plan 3C: Fast Snapshot Resume with session_summary & Clean Snapshot Create
# ---------------------------------------------------------------------------


def test_fast_snapshot_resume_works_with_closed_session_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import allbrain.server.tools.snapshots as snapshots_module

    context = make_context(tmp_path)
    sid = context.active_session_id or 0
    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="goal_set",
        source="test",
        payload={"goal": "Fast resume goal"},
    )
    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="session_summary",
        source="test",
        payload={"session_id": sid, "goals": ["Fast resume goal"], "status": "closed"},
    )
    snap = create_snapshot_impl(context, force=True)
    assert snap.ok, snap.error

    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="task_started",
        source="test",
        payload={"task": "Delta task after summary"},
    )

    def fail_full_scan(*_args, **_kwargs):
        raise AssertionError("fast SQLite snapshot path unexpectedly fell back to full history scan")

    monkeypatch.setattr(snapshots_module, "load_events_through_cursor", fail_full_scan)

    resumed = resume_project_impl(context, include_git=False, use_snapshot=True)
    assert resumed.ok, resumed.error
    assert resumed.data["snapshot_used"] is True
    assert resumed.data["goal"] == "Fast resume goal"
    assert "Delta task after summary" in resumed.data["open_tasks"]


def test_create_snapshot_filters_unpromoted_quarantine_and_tainted_summary(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    sid = context.active_session_id or 0
    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="goal_set",
        source="test",
        payload={"goal": "Clean goal"},
    )
    poison = context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="goal_set",
        source="test",
        payload=mark_quarantined({"goal": "Injected poison goal"}),
    )
    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="session_summary",
        source="test",
        payload={"session_id": sid, "goals": ["Injected poison goal"], "status": "closed"},
    )

    snap = create_snapshot_impl(context, force=True)
    assert snap.ok, snap.error
    serialized = json.dumps(snap.data)
    assert "Injected poison goal" not in serialized
    assert snap.data["state"]["goal"] == "Clean goal"

    context.repository.append_event(
        project_path=context.project_path,
        session_id=sid,
        type="quarantine_lifted",
        source="operator",
        payload={},
        caused_by=poison.id,
    )
    promoted_snap = create_snapshot_impl(context, force=True)
    assert promoted_snap.ok, promoted_snap.error
    assert promoted_snap.data["state"]["goal"] == "Injected poison goal"


# ---------------------------------------------------------------------------
# Plan 3D: StateMachine No Resurrection, O(1) Tool Usage, Single-Pass Engine
# ---------------------------------------------------------------------------


def test_state_machine_task_updated_does_not_resurrect_completed_or_deleted() -> None:
    events = [
        _event_read("1", "task_started", {"task_id": "t1", "task": "Build"}),
        _event_read("2", "task_completed", {"task_id": "t1", "task": "Build"}),
        _event_read("3", "task_updated", {"task_id": "t1", "goal": "Build v2"}),
        _event_read("4", "task_updated", {"task_id": "t2", "goal": "Draft"}),
        _event_read("5", "task_deleted", {"task_id": "t2", "reason": "obsolete"}),
        _event_read("6", "task_updated", {"task_id": "t2", "goal": "Draft v2"}),
        _event_read("7", "task_updated", {"task_id": "t3", "goal": "Done status", "status": "completed"}),
        _event_read("8", "task_updated", {"task_id": "t4", "goal": "Deleted status", "status": "deleted"}),
        _event_read("9", "task_updated", {"task_id": "t5", "goal": "Active then closed"}),
        _event_read("10", "task_updated", {"task_id": "t5", "goal": "Active then closed", "status": "completed"}),
        _event_read("11", "task_updated", {"task_id": "t6", "goal": "Label closed"}),
        _event_read("12", "task_completed", {"task": "Label closed"}),
        _event_read("13", "task_updated", {"task_id": "t6", "goal": "Label closed renamed"}),
        _event_read("14", "task_updated", {"task_id": "t7", "goal": "Still open"}),
    ]

    state = StateEngine().build_state({"events": events, "git": {}})
    assert state["open_tasks"] == ["Still open"]
    assert list(state["open_task_refs"].keys()) == ["id:t7"]


def test_state_machine_tool_usage_o1_index_and_dedup() -> None:
    initial = ProjectState.from_dict(
        {
            "tool_usage": [
                {"event_id": "pre-1", "tool_name": "existing", "tool_args": {}, "timestamp": "t0", "session_id": 1}
            ]
        }
    )
    machine = StateMachine(initial)
    assert machine._tool_usage_index == {"pre-1": 0}

    machine.apply(_event_read("pre-1", "tool_call", {"tool_name": "existing"}))
    assert len(machine.state.tool_usage) == 1

    for idx in range(500):
        evt = _event_read(f"tool-{idx}", "tool_call", {"tool_name": f"t-{idx}", "tool_args": {"i": idx}})
        machine.apply(evt)
        machine.apply(evt)

    assert len(machine.state.tool_usage) == 501
    assert len(machine._tool_usage_index) == 501
    assert machine._tool_usage_index["tool-499"] == 500


def test_state_engine_apply_events_single_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    apply_calls = 0
    original_apply = StateMachine.apply

    def counted_apply(self: StateMachine, event: EventRead) -> None:
        nonlocal apply_calls
        apply_calls += 1
        original_apply(self, event)

    monkeypatch.setattr(StateMachine, "apply", counted_apply)

    base = {
        "goal": "Base",
        "working_files": ["a.py"],
        "open_tasks": ["Old"],
        "completed_tasks": ["Done"],
        "blocked": [],
        "failures": [],
        "tool_usage": [],
        "last_event_id": "0",
        "last_working_file": "a.py",
        "event_count": 3,
        "git": {},
    }
    delta = [
        _event_read("1", "task_started", {"task": "New"}),
        _event_read("2", "file_modified", {}, file_path="b.py"),
        _event_read("3", "failure", {"error": "err"}),
        _event_read("4", "tool_call", {"tool_name": "save_event"}),
        _event_read("5", "task_completed", {"task": "New"}),
    ]

    result = StateEngine().apply_events(base, delta, git={"branch": "main"})
    assert apply_calls == len(delta)
    assert result["event_count"] == 8
    assert result["open_tasks"] == ["Old"]
    assert result["completed_tasks"] == ["Done", "New"]
    assert result["working_files"] == ["a.py", "b.py"]
    assert result["failures"] == [{"error": "err"}]
    assert len(result["tool_usage"]) == 1
