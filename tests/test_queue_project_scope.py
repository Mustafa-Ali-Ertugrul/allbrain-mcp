"""Queue project-scope contract tests (Alembic 0007).

Verifies queue rows are isolated per project: new writes record the enqueueing
project, claim/preview only consider rows whose project_id matches the current
project, and legacy NULL-project rows fail closed.
"""

from __future__ import annotations

from sqlmodel import Session as DbSession
from uuid6 import uuid7

from allbrain.models.entities import QueueItemRecord
from allbrain.server.queueing import QueueCoordinator
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage._json import dumps as _dumps_json
from tests._helpers import make_context_from_repo


def _enqueue(coordinator: QueueCoordinator, task_id: str, agent_id: str) -> str:
    record = coordinator.enqueue_task(
        task_id=task_id,
        goal=f"goal for {task_id}",
        agent_id=agent_id,
        workflow_id="wf",
    )
    return record["queue_item_id"]


def test_queue_claim_isolated_per_project(tmp_path) -> None:
    engine = create_engine_for_path(tmp_path / "shared.db")
    init_db(engine)
    repo = BrainRepository(engine)

    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    project_a.mkdir()
    project_b.mkdir()

    ctx_a = make_context_from_repo(repo, project_a, agent="agent-a")
    ctx_b = make_context_from_repo(repo, project_b, agent="agent-b")

    coord_a = QueueCoordinator(ctx_a)
    coord_b = QueueCoordinator(ctx_b)

    id_a = _enqueue(coord_a, "task-a", "agent-a")
    id_b = _enqueue(coord_b, "task-b", "agent-b")

    claimed_a = coord_a.claim(agent_id="agent-a", server_instance_id="worker-1")
    assert claimed_a is not None
    assert claimed_a["queue_item_id"] == id_a

    claimed_b = coord_b.claim(agent_id="agent-b", server_instance_id="worker-2")
    assert claimed_b is not None
    assert claimed_b["queue_item_id"] == id_b

    # Cross-project claim denied: agent-b's item is not claimable from project A.
    cross = coord_a.claim(agent_id="agent-b", server_instance_id="worker-1")
    assert cross is None


def test_queue_preview_scoped_to_current_project(tmp_path) -> None:
    engine = create_engine_for_path(tmp_path / "shared.db")
    init_db(engine)
    repo = BrainRepository(engine)

    project_a = tmp_path / "project_a"
    project_b = tmp_path / "project_b"
    project_a.mkdir()
    project_b.mkdir()

    ctx_a = make_context_from_repo(repo, project_a, agent="agent-a")
    ctx_b = make_context_from_repo(repo, project_b, agent="agent-b")

    coord_a = QueueCoordinator(ctx_a)
    coord_b = QueueCoordinator(ctx_b)

    id_a = _enqueue(coord_a, "task-a", "agent-a")
    _enqueue(coord_b, "task-b", "agent-b")

    preview_a = coord_a.preview_claimable_tasks(agent_id="agent-a")
    assert [item["queue_item_id"] for item in preview_a["items"]] == [id_a]

    preview_b = coord_b.preview_claimable_tasks(agent_id="agent-b")
    assert len(preview_b["items"]) == 1
    assert preview_b["items"][0]["queue_item_id"] != id_a


def test_queue_legacy_null_project_row_fail_closed(tmp_path) -> None:
    engine = create_engine_for_path(tmp_path / "db.sqlite")
    init_db(engine)
    repo = BrainRepository(engine)
    ctx = make_context_from_repo(repo, tmp_path / "project", agent="agent-a")

    # A legacy row with no proven project scope must never be claimable or
    # previewable, even when it matches the agent and no scoped row exists.
    with DbSession(engine) as db:
        legacy = QueueItemRecord(
            id=str(uuid7()),
            project_id=None,
            idempotency_key="legacy-key",
            workflow_id="legacy-wf",
            task_id="legacy-task",
            node_id="legacy-node",
            agent_id="agent-a",
            state="queued",
            payload_json=_dumps_json({"node": {"task_id": "legacy-task"}}),
            attempts=0,
        )
        db.add(legacy)
        db.commit()

    coord = QueueCoordinator(ctx)
    assert coord.claim(agent_id="agent-a", server_instance_id="worker-1") is None
    preview = coord.preview_claimable_tasks(agent_id="agent-a")
    assert preview["items"] == []
