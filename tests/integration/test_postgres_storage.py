from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from allbrain.domains.collaboration.agents.queue import QueueItem
from allbrain.domains.collaboration.agents.queues import SQLiteTaskQueue
from allbrain.domains.collaboration.workflow.models import TaskNode
from allbrain.server.queueing import QueueCoordinator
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
        integrity = contexts[0].repository.verify_integrity(root)
        assert integrity["ok"], integrity
    finally:
        for engine in engines:
            engine.dispose()
        with admin.connect() as conn:
            conn.exec_driver_sql(f"DROP DATABASE {database} WITH (FORCE)")
        admin.dispose()
