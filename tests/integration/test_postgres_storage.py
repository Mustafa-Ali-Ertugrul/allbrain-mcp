from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from allbrain.domains.collaboration.agents.queue import QueueItem
from allbrain.domains.collaboration.agents.queues import SQLiteTaskQueue
from allbrain.domains.collaboration.workflow.models import TaskNode
from allbrain.storage import BrainRepository, create_engine_for_url, init_db
from allbrain.storage.database import open_session


@pytest.mark.asyncio
async def test_postgres_repository_and_queue_contract() -> None:
    database_url = os.environ.get("ALLBRAIN_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("ALLBRAIN_TEST_POSTGRES_URL is not configured")
    engine = create_engine_for_url(database_url)
    init_db(engine)
    repository = BrainRepository(engine)
    project = "/tmp/allbrain-postgres-contract"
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
        workflow_id="pg-workflow",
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
    database_url = os.environ.get("ALLBRAIN_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("ALLBRAIN_TEST_POSTGRES_URL is not configured")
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
    database_url = os.environ.get("ALLBRAIN_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("ALLBRAIN_TEST_POSTGRES_URL is not configured")
    engine = create_engine_for_url(database_url)
    repository = BrainRepository(engine)
    try:
        init_db(engine)
        project = "/tmp/allbrain-postgres-contract"
        session = repository.create_session(project, "postgres-agent")
        assert session.project_id is not None
        with open_session(engine) as db:
            found = repository.get_or_create_project(db, "/tmp/ALLBRAIN-POSTGRES-CONTRACT")
        assert found.id == session.project_id
    finally:
        repository.close()
