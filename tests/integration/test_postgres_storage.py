from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlmodel import col

from allbrain.domains.collaboration.agents.queue import QueueItem
from allbrain.domains.collaboration.agents.queues import SQLiteTaskQueue
from allbrain.domains.collaboration.workflow.models import TaskNode
from allbrain.models.entities import Session, utc_now
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.knowledge_graph import capture_knowledge_graph, upsert_relation_impl
from allbrain.storage import BrainRepository, create_engine_for_url, init_db
from allbrain.storage.database import open_session
from tests._helpers import make_context_from_repo, service_url


@pytest.mark.asyncio
async def test_postgres_repository_and_queue_contract() -> None:
    database_url = service_url("ALLBRAIN_TEST_POSTGRES_URL")
    engine = create_engine_for_url(database_url)
    init_db(engine)
    repository = BrainRepository(engine)
    project = f"/tmp/allbrain-postgres-{uuid4().hex}"
    session = repository.create_session(project, "postgres-agent")

    event = repository.append_event(
        project_path=project,
        session_id=session.id or 0,
        type="file_modified",
        source="integration",
        payload={"path": "README.md"},
    )
    replayed = repository.list_events(project_path=project, limit=10)
    assert [item.id for item in replayed] == [event.id]

    queue = SQLiteTaskQueue(engine, worker_id="postgres-worker")
    item = QueueItem(
        node=TaskNode(node_id="pg-node", task_id="pg-task", goal="Exercise queue"),
        agent_id="postgres-agent",
        workflow_id=f"pg-workflow-{uuid4().hex}",
    )
    await queue.enqueue(item)
    leased = await queue.dequeue(timeout=0)
    assert leased is not None
    await queue.ack(leased)
    assert queue.empty()

    closed = repository.close_session(session.id or 0, reason="contract_complete")
    assert closed is not None and closed.status == "closed"
    repository.close()


def test_postgres_project_index_is_case_insensitive_without_nocase() -> None:
    database_url = service_url("ALLBRAIN_TEST_POSTGRES_URL")
    engine = create_engine_for_url(database_url)
    try:
        init_db(engine)
        with engine.connect() as conn:
            indexdef = conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname = :name"),
                {"name": "ix_project_canonical_project_path_nocase"},
            ).scalar_one()
        assert indexdef is not None
        assert "COLLATE NOCASE" not in indexdef
        assert "lower(" in indexdef
        assert "canonical_project_path" in indexdef
    finally:
        engine.dispose()


def test_postgres_get_or_create_project_is_case_insensitive() -> None:
    database_url = service_url("ALLBRAIN_TEST_POSTGRES_URL")
    engine = create_engine_for_url(database_url)
    repository = BrainRepository(engine)
    try:
        init_db(engine)
        project = f"/tmp/allbrain-postgres-{uuid4().hex}"
        session = repository.create_session(project, "postgres-agent")
        assert session.project_id is not None
        with open_session(engine) as db:
            found = repository.get_or_create_project(db, project.replace("allbrain", "ALLBRAIN"))
        assert found.id == session.project_id
    finally:
        repository.close()


def test_postgres_windows_file_filter_ignores_case(monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = service_url("ALLBRAIN_TEST_POSTGRES_URL")
    engine = create_engine_for_url(database_url)
    repository = BrainRepository(engine)
    project = f"/tmp/allbrain-postgres-{uuid4().hex}"
    try:
        init_db(engine)
        session = repository.create_session(project, "postgres-agent")
        ascii_event = repository.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="file_modified",
            source="integration",
            payload={"path": "Src/File.py"},
            file_path="Src/File.py",
        )
        unicode_event = repository.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="file_modified",
            source="integration",
            payload={"path": "Masaüstü/Ä.py"},
            file_path="Masaüstü/Ä.py",
        )
        monkeypatch.setattr("allbrain.storage.event_repository.os", SimpleNamespace(name="nt"))
        assert [event.id for event in repository.list_events(project_path=project, file_path="src/file.py")] == [
            ascii_event.id
        ]
        for spelling in ("Masaüstü/Ä.py", "MASAüstü/Ä.py"):
            assert [event.id for event in repository.list_events(project_path=project, file_path=spelling)] == [
                unicode_event.id
            ]
    finally:
        engine.dispose()


def test_postgres_server_time_zone_does_not_shift_locks_and_leases(tmp_path: Path) -> None:
    admin = create_engine_for_url(service_url("ALLBRAIN_TEST_POSTGRES_URL")).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    database = f"allbrain_tz_{uuid4().hex}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {database}")
        conn.exec_driver_sql(f"ALTER DATABASE {database} SET timezone TO 'America/New_York'")
    engine = create_engine_for_url(admin.url.set(database=database).render_as_string(hide_password=False))
    root = tmp_path / f"project-{uuid4().hex}"
    root.mkdir()
    try:
        init_db(engine)
        repository = BrainRepository(engine)
        locks = [
            bool(
                repository.collab.claim_paths(
                    root, paths=["src/x.py"], owner_agent=agent, task_id="t", ttl_seconds=300
                )["acquired"]
            )
            for agent in ("agent_a", "agent_b")
        ]
        assert locks == [True, False]
        queue = QueueCoordinator(make_context_from_repo(repository, root, agent="agent_a"))
        queue.enqueue_task(task_id="t", goal="Write the report", agent_id="any", workflow_id="w")
        claim = queue.claim(agent_id="agent_a", server_instance_id="srv_a", task_id="t", lease_ttl_seconds=300)
        assert claim is not None
        queue.renew(
            queue_item_id=claim["queue_item_id"],
            lease_id=claim["lease_id"],
            server_instance_id="srv_a",
            lease_ttl_seconds=300,
        )
        done = queue.complete(
            queue_item_id=claim["queue_item_id"],
            lease_id=claim["lease_id"],
            server_instance_id="srv_a",
            output="written",
            artifacts=[],
        )
        assert [lock["path_pattern"] for lock in done["released_locks"]] == ["src/x.py"]
        assert repository.collab.list_active_locks(root) == []
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {database} WITH (FORCE)")
        admin.dispose()


def test_postgres_writers_in_two_processes_take_turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One task, one path lock and one hash chain, although PostgreSQL lets writers run side by side."""

    class NoLock:
        def __enter__(self) -> None: ...

        def __exit__(self, *_args: object) -> None: ...

    # Threads stand in for processes here, so only the database may order them.
    monkeypatch.setattr("allbrain.storage.database._POSTGRES_WRITE_LOCK", NoLock())
    # The queue contract test above expects no foreign rows, so this one gets its own database.
    admin = create_engine_for_url(service_url("ALLBRAIN_TEST_POSTGRES_URL")).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    database = f"allbrain_writers_{uuid4().hex}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {database}")
    database_url = admin.url.set(database=database).render_as_string(hide_password=False)
    engines = [create_engine_for_url(database_url) for _ in range(2)]
    root = tmp_path / f"project-{uuid4().hex}"
    root.mkdir()

    def both(action: Callable[[int], Any]) -> list[Any]:
        barrier = threading.Barrier(2)

        def run(index: int) -> Any:
            barrier.wait(timeout=10)
            return action(index)

        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(run, range(2)))

    try:
        init_db(engines[0])
        contexts = [
            make_context_from_repo(BrainRepository(engine), root, agent=f"agent-{index}")
            for index, engine in enumerate(engines)
        ]
        queues = [QueueCoordinator(context) for context in contexts]
        for number in range(5):
            task_id = f"task-{number}"
            for index in range(2):  # two rows for one task; each agent can only pick its own
                queues[0].enqueue_task(
                    task_id=task_id, goal="Write the report", agent_id="any", workflow_id=f"{task_id}-{index}"
                )
            claims = both(
                lambda index, task_id=task_id: queues[index].claim(
                    agent_id=f"agent-{index}",
                    server_instance_id=f"server-{index}",
                    task_id=task_id,
                    workflow_id=f"{task_id}-{index}",
                )
            )
            assert sum(claim is not None for claim in claims) == 1
            locks = both(
                lambda index, path=f"src/{number}.py": contexts[index].repository.collab.claim_paths(
                    root, paths=[path], owner_agent=f"agent-{index}"
                )
            )
            assert sum(bool(lock["acquired"]) for lock in locks) == 1
            edges = both(
                lambda index, subject=f"app-{number}": upsert_relation_impl(
                    contexts[index], subject=subject, predicate="uses", object=f"db-{index}", cardinality="one"
                )
            )
            assert all(edge.ok for edge in edges), edges
            graph = capture_knowledge_graph(contexts[0], limit=500, full_history=True, entity=f"app-{number}")
            assert len([edge for edge in graph["relations"] if edge["valid_to"] is None]) == 1, graph["relations"]
        integrity = contexts[0].repository.verify_integrity(root)
        assert integrity["ok"], integrity
    finally:
        for engine in engines:
            engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {database} WITH (FORCE)")
        admin.dispose()


def test_postgres_heartbeat_during_stale_cleanup_keeps_the_session(tmp_path: Path) -> None:
    admin = create_engine_for_url(service_url("ALLBRAIN_TEST_POSTGRES_URL")).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    database = f"allbrain_stale_{uuid4().hex}"
    with admin.connect() as conn:
        conn.exec_driver_sql(f"CREATE DATABASE {database}")
    engine = create_engine_for_url(admin.url.set(database=database).render_as_string(hide_password=False))
    root = tmp_path / f"project-{uuid4().hex}"
    root.mkdir()

    def lock_waits() -> int:
        # A new statement on the autocommit engine: pg_stat_activity does not change within a transaction.
        with admin.connect() as conn:
            return conn.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE datname = :name AND wait_event_type = 'Lock'"),
                {"name": database},
            ).scalar_one()

    try:
        init_db(engine)
        repository = BrainRepository(engine)
        session_id = repository.create_session(root, "postgres-agent").id or 0
        repository.touch_session(session_id, at=utc_now() - timedelta(hours=2))
        with ThreadPoolExecutor(1) as pool:
            with engine.begin() as heartbeat:  # commits, or rolls back when an assertion fails, before the pool waits
                heartbeat.execute(
                    update(Session).where(col(Session.id) == session_id).values(last_heartbeat_at=utc_now())
                )
                cleanup = pool.submit(
                    repository.reconcile_stale_sessions,
                    project_path=root,
                    stale_before=utc_now() - timedelta(minutes=30),
                )
                deadline = time.monotonic() + 10
                while not lock_waits():
                    assert time.monotonic() < deadline, "the cleanup never waited for the heartbeat"
                    time.sleep(0.05)
            assert cleanup.result(timeout=10) == []
        with open_session(engine) as db:
            stored = db.get(Session, session_id)
        assert stored is not None and stored.status == "active"
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {database} WITH (FORCE)")
        admin.dispose()
