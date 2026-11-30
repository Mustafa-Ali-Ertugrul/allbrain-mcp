"""Queue project isolation, targeted recovery, and fail-closed legacy rows.

Covers the independent-review HIGH findings for the server queue:

- queue rows are project-scoped: two projects share one DB without seeing or
  claiming each other's items, and idempotency keys cannot collide across
  projects
- targeted claim rescues the expired lease of the exact target task (and only
  that task)
- targeted claim scans ALL eligible rows for the task_id (an arbitrary
  ``.first()`` on duplicate task rows must not strand an eligible row)
- explicit ``TASK_BLOCKED`` / ``TASK_DELETED`` events make rows unclaimable
  with eligibility checked against a snapshot taken inside the claim write
  transaction
- legacy NULL-project rows fail closed for claim / preview / recovery and for
  lease operations from a scoped context
- migration 0007 backfills ownership only from authoritative queue-enqueue
  event evidence and leaves unproven rows NULL
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from sqlmodel import col, select

from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord
from allbrain.server import BrainContext
from allbrain.server.app import create_mcp_server
from allbrain.server.queueing import QueueCoordinator
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage.database import _alembic_config, open_session, open_write_session


def _make_shared_db(tmp_path: Path) -> tuple[BrainRepository, Path, Path]:
    engine = create_engine_for_path(tmp_path / "shared.db")
    init_db(engine)
    repo = BrainRepository(engine)
    root_a = tmp_path / "project-a"
    root_b = tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    return repo, root_a, root_b


def _context(
    repo: BrainRepository,
    root: Path,
    *,
    agent: str = "codex",
    instance: str = "instance-a",
) -> BrainContext:
    session = repo.create_session(root, agent, server_instance_id=instance)
    return BrainContext(
        repository=repo,
        project_path=str(root.resolve()),
        active_session=session,
        agent_name=agent,
        server_instance_id=instance,
    )


def _enqueue(
    context: BrainContext,
    task_id: str,
    *,
    goal: str = "goal",
    agent: str = "codex",
    workflow: str = "wf",
    priority: int = 3,
):
    return QueueCoordinator(context).enqueue_task(
        task_id=task_id,
        goal=goal,
        agent_id=agent,
        workflow_id=workflow,
        priority=priority,
    )


def _project_id(context: BrainContext) -> int:
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    return project.id


def _rows(engine) -> list[QueueItemRecord]:
    statement = select(QueueItemRecord).order_by(col(QueueItemRecord.created_at), col(QueueItemRecord.id))
    with open_session(engine) as db:
        return list(db.exec(statement).all())


def _append_task_event(context: BrainContext, event_type: EventType, task_id: str, **extra) -> None:
    session_id = context.active_session_id
    assert session_id is not None
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session_id,
        type=event_type.value,
        source="queue",
        payload={"task_id": task_id, **extra},
    )


# --- project isolation --------------------------------------------------------


def test_two_projects_same_db_isolated_enqueue_and_claim(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a)
    ctx_b = _context(repo, root_b)

    item_a = _enqueue(ctx_a, "shared-task")
    item_b = _enqueue(ctx_b, "shared-task")
    assert item_a["queue_item_id"] != item_b["queue_item_id"]

    assert {row.project_id for row in _rows(repo.engine)} == {_project_id(ctx_a), _project_id(ctx_b)}

    claimed_b = QueueCoordinator(ctx_b).claim(agent_id="codex", server_instance_id="instance-a")
    assert claimed_b is not None
    assert claimed_b["queue_item_id"] == item_b["queue_item_id"]
    assert QueueCoordinator(ctx_b).claim(agent_id="codex", server_instance_id="instance-a") is None

    claimed_a = QueueCoordinator(ctx_a).claim(agent_id="codex", server_instance_id="instance-a")
    assert claimed_a is not None
    assert claimed_a["queue_item_id"] == item_a["queue_item_id"]


def test_idempotency_is_scoped_per_project(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a)
    ctx_b = _context(repo, root_b)

    first = _enqueue(ctx_a, "task-1")
    again = _enqueue(ctx_a, "task-1")
    assert again["queue_item_id"] == first["queue_item_id"]

    other = _enqueue(ctx_b, "task-1")
    assert other["queue_item_id"] != first["queue_item_id"]
    assert other["task_id"] == "task-1"


def test_targeted_claim_does_not_cross_projects(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a)
    ctx_b = _context(repo, root_b)
    _enqueue(ctx_a, "task-a")
    _enqueue(ctx_b, "task-b")

    assert QueueCoordinator(ctx_a).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-b") is None
    assert QueueCoordinator(ctx_b).claim(agent_id="codex", server_instance_id="instance-b", task_id="task-a") is None

    claimed = QueueCoordinator(ctx_a).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed is not None
    assert claimed["task_id"] == "task-a"


def test_preview_is_project_scoped(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a)
    ctx_b = _context(repo, root_b)
    item_a = _enqueue(ctx_a, "task-a")
    _enqueue(ctx_b, "task-a")

    preview = QueueCoordinator(ctx_a).preview_claimable_tasks(agent_id="codex")
    assert preview["count"] == 1
    assert preview["items"][0]["queue_item_id"] == item_a["queue_item_id"]


# --- targeted expired-lease rescue ---------------------------------------------


def test_targeted_claim_rescues_only_exact_expired_lease(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")
    _enqueue(ctx, "task-b")

    claimed_a = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    claimed_b = coordinator.claim(agent_id="codex", server_instance_id="instance-b", task_id="task-b")
    assert claimed_a is not None
    assert claimed_b is not None

    expired = datetime.now(UTC) - timedelta(seconds=600)
    with open_write_session(repo.engine) as db:
        for record in db.exec(select(QueueItemRecord)).all():
            record.lease_expires_at = expired
            db.add(record)

    rescued = coordinator.claim(agent_id="codex", server_instance_id="instance-c", task_id="task-b")
    assert rescued is not None
    assert rescued["task_id"] == "task-b"
    assert rescued["attempts"] == 2

    with open_session(repo.engine) as db:
        row_a = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).one()
        assert row_a.state == "leased"
        assert row_a.leased_by == "instance-a"


def test_targeted_claim_with_rescue_expired_false_does_not_steal_active_lease(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")

    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed is not None
    with open_write_session(repo.engine) as db:
        record = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).one()
        record.lease_expires_at = datetime.now(UTC) - timedelta(seconds=600)
        db.add(record)

    stolen = coordinator.claim(
        agent_id="codex",
        server_instance_id="instance-b",
        task_id="task-a",
        rescue_expired=False,
    )
    assert stolen is None

    rescued = coordinator.claim(agent_id="codex", server_instance_id="instance-b", task_id="task-a")
    assert rescued is not None


# --- duplicate task_id rows ------------------------------------------------------


def test_targeted_claim_scans_all_duplicate_rows_for_task(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)

    # Insert an exhausted duplicate FIRST so an unordered .first() selects it.
    with open_write_session(repo.engine) as db:
        db.add(
            QueueItemRecord(
                id="dup-exhausted",
                idempotency_key="task:p0:wf:dup-task:codex",
                workflow_id="wf",
                task_id="dup-task",
                node_id="dup-task",
                agent_id="codex",
                state="queued",
                payload_json=json.dumps({"node": {"task_id": "dup-task", "goal": "g", "priority": 5}}),
                attempts=3,
                project_id=_project_id(ctx),
                created_at=datetime(2020, 1, 1, tzinfo=UTC),
                updated_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )

    eligible = _enqueue(ctx, "dup-task")
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="dup-task")
    assert claimed is not None
    assert claimed["queue_item_id"] == eligible["queue_item_id"]


def test_targeted_claim_picks_priority_order_among_duplicates(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    low = _enqueue(ctx, "dup-task", priority=1, workflow="wf-low")
    high = _enqueue(ctx, "dup-task", priority=5, workflow="wf-high")

    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="dup-task")
    assert claimed is not None
    assert claimed["queue_item_id"] == high["queue_item_id"]
    assert claimed["queue_item_id"] != low["queue_item_id"]


# --- explicit blocked / deleted task events --------------------------------------


def test_explicit_task_blocked_event_blocks_claim_and_preview(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")
    _enqueue(ctx, "task-b")

    _append_task_event(ctx, EventType.TASK_BLOCKED, "task-a", reason="waiting on vendor")

    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None

    preview = coordinator.preview_claimable_tasks(agent_id="codex")
    assert [item["task_id"] for item in preview["items"]] == ["task-b"]

    untargeted = coordinator.claim(agent_id="codex", server_instance_id="instance-a")
    assert untargeted is not None
    assert untargeted["task_id"] == "task-b"


def test_task_blocked_then_started_is_claimable_again(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")

    _append_task_event(ctx, EventType.TASK_BLOCKED, "task-a", reason="blocked")
    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None

    _append_task_event(ctx, EventType.TASK_STARTED, "task-a", agent_id="codex")
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed is not None


def test_task_deleted_event_blocks_claim(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")
    _enqueue(ctx, "task-b")

    _append_task_event(ctx, EventType.TASK_DELETED, "task-a", reason="obsolete")

    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None
    untargeted = coordinator.claim(agent_id="codex", server_instance_id="instance-a")
    assert untargeted is not None
    assert untargeted["task_id"] == "task-b"


def test_dependency_edge_blocks_claim_until_completed(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)
    _enqueue(ctx, "task-a")
    _enqueue(ctx, "task-b")

    _append_task_event(ctx, EventType.TASK_DEPENDENCY_ADDED, "task-a", depends_on="task-b")
    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a") is None

    _append_task_event(ctx, EventType.TASK_COMPLETED, "task-b")
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed is not None


# --- legacy NULL-project rows fail closed ----------------------------------------


def _legacy_row(**overrides) -> QueueItemRecord:
    values = {
        "id": "legacy-row",
        "idempotency_key": "legacy:key",
        "workflow_id": "wf",
        "task_id": "legacy-task",
        "node_id": "legacy-task",
        "agent_id": "codex",
        "state": "queued",
        "payload_json": json.dumps({"node": {"task_id": "legacy-task", "goal": "g"}}),
        "attempts": 0,
        "project_id": None,
    }
    values.update(overrides)
    return QueueItemRecord(**values)


def test_legacy_null_project_rows_fail_closed(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)

    with open_write_session(repo.engine) as db:
        db.add(_legacy_row())
        db.add(
            _legacy_row(
                id="legacy-leased",
                idempotency_key="legacy:key-leased",
                task_id="legacy-leased",
                node_id="legacy-leased",
                state="leased",
                lease_id="lease-zombie",
                leased_by="instance-zombie",
                lease_expires_at=datetime.now(UTC) - timedelta(seconds=600),
                attempts=1,
            )
        )

    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a") is None
    assert coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="legacy-task") is None
    assert coordinator.preview_claimable_tasks(agent_id="codex")["items"] == []

    with open_session(repo.engine) as db:
        leased = db.get(QueueItemRecord, "legacy-leased")
        assert leased is not None
        assert leased.state == "leased"
        assert leased.lease_id == "lease-zombie"


def test_scoped_row_not_shadowed_by_legacy_null_duplicate(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    coordinator = QueueCoordinator(ctx)

    with open_write_session(repo.engine) as db:
        db.add(
            _legacy_row(
                id="legacy-dup",
                idempotency_key="legacy:dup",
                task_id="dup-task",
                node_id="dup-task",
                created_at=datetime(2020, 1, 1, tzinfo=UTC),
                updated_at=datetime(2020, 1, 1, tzinfo=UTC),
            )
        )

    scoped = _enqueue(ctx, "dup-task")
    claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a", task_id="dup-task")
    assert claimed is not None
    assert claimed["queue_item_id"] == scoped["queue_item_id"]


def test_enqueue_fails_closed_when_project_missing(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    orphan_root = tmp_path / "orphan"
    orphan_root.mkdir()
    session = repo.create_session(orphan_root, "codex")
    ctx = BrainContext(
        repository=repo,
        project_path=str((tmp_path / "never-created").resolve()),
        active_session=session,
    )
    with pytest.raises(ValueError, match="project does not exist"):
        QueueCoordinator(ctx).enqueue_task(task_id="t", goal="g", agent_id="codex", workflow_id="wf")


# --- lease operations and reassignment use the project scope ---------------------


def test_lease_operations_are_project_scoped(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a, instance="instance-a")
    ctx_b = _context(repo, root_b, instance="instance-b")
    _enqueue(ctx_a, "task-a")

    claimed = QueueCoordinator(ctx_a).claim(agent_id="codex", server_instance_id="instance-a", task_id="task-a")
    assert claimed is not None

    with pytest.raises(ValueError, match="queue item not found"):
        QueueCoordinator(ctx_b).renew(
            queue_item_id=claimed["queue_item_id"],
            lease_id=claimed["lease_id"],
            server_instance_id="instance-a",
        )
    with pytest.raises(ValueError, match="queue item not found"):
        QueueCoordinator(ctx_b).complete(
            queue_item_id=claimed["queue_item_id"],
            lease_id=claimed["lease_id"],
            server_instance_id="instance-a",
            output="done",
            artifacts=[],
        )

    renewed = QueueCoordinator(ctx_a).renew(
        queue_item_id=claimed["queue_item_id"],
        lease_id=claimed["lease_id"],
        server_instance_id="instance-a",
    )
    assert renewed["state"] == "leased"


def test_reassign_scopes_to_current_project(tmp_path: Path) -> None:
    repo, root_a, root_b = _make_shared_db(tmp_path)
    ctx_a = _context(repo, root_a)
    ctx_b = _context(repo, root_b)
    item_a = _enqueue(ctx_a, "task-a")

    moved = QueueCoordinator(ctx_b).reassign_task_queue_item("task-a", "claude")
    assert moved is not None
    assert moved["agent_id"] == "claude"

    with open_session(repo.engine) as db:
        rows = db.exec(select(QueueItemRecord).where(QueueItemRecord.task_id == "task-a")).all()
        assert len(rows) == 2
        row_a = next(row for row in rows if row.id == item_a["queue_item_id"])
        assert row_a.agent_id == "codex"
        assert row_a.project_id == _project_id(ctx_a)
        row_b = next(row for row in rows if row.id == moved["queue_item_id"])
        assert row_b.project_id == _project_id(ctx_b)


# --- migration 0007 ---------------------------------------------------------------


def _raw_legacy_row(conn, row_id: str, task_id: str) -> None:
    now = datetime.now(UTC).isoformat()
    conn.execute(
        sa.text(
            "INSERT INTO queueitemrecord "
            "(id, idempotency_key, workflow_id, task_id, node_id, agent_id, state, payload_json, attempts, "
            "created_at, updated_at) "
            "VALUES (:id, :key, 'wf', :task, :task, 'codex', 'queued', '{}', 0, :now, :now)"
        ),
        {"id": row_id, "key": f"legacy:{row_id}", "task": task_id, "now": now},
    )


def test_migration_0007_backfills_authoritative_event_ownership(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "legacy.db")
    command.upgrade(_alembic_config(engine), "0006_batch_receipts")
    repo = BrainRepository(engine)
    root = tmp_path / "project"
    root.mkdir()
    session = repo.create_session(root, "codex")
    project = repo.get_project_by_path(root)
    assert project is not None and project.id is not None

    with engine.connect() as conn:
        _raw_legacy_row(conn, "legacy-owned", "owned-task")
        _raw_legacy_row(conn, "legacy-orphan", "orphan-task")
        conn.commit()

    session_id = session.id
    assert session_id is not None
    repo.append_event(
        project_path=root,
        session_id=session_id,
        type=EventType.QUEUE_ITEM_ENQUEUED.value,
        source="queue",
        payload={"queue_item_id": "legacy-owned", "task_id": "owned-task"},
    )

    init_db(engine)

    with open_session(engine) as db:
        owned = db.get(QueueItemRecord, "legacy-owned")
        orphan = db.get(QueueItemRecord, "legacy-orphan")
        assert owned is not None
        assert owned.project_id == project.id
        assert orphan is not None
        assert orphan.project_id is None

    indexes = {index["name"] for index in sa.inspect(engine).get_indexes("queueitemrecord")}
    assert "ix_queueitemrecord_project_id" in indexes


def test_migration_0007_leaves_ambiguous_ownership_null(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "ambiguous.db")
    command.upgrade(_alembic_config(engine), "0006_batch_receipts")
    repo = BrainRepository(engine)
    root_a = tmp_path / "project-a"
    root_b = tmp_path / "project-b"
    root_a.mkdir()
    root_b.mkdir()
    session_a = repo.create_session(root_a, "codex")
    session_b = repo.create_session(root_b, "codex")

    with engine.connect() as conn:
        _raw_legacy_row(conn, "legacy-ambig", "ambig-task")
        conn.commit()

    assert session_a.id is not None and session_b.id is not None
    for project_root, session_id in ((root_a, session_a.id), (root_b, session_b.id)):
        repo.append_event(
            project_path=project_root,
            session_id=session_id,
            type=EventType.QUEUE_ITEM_ENQUEUED.value,
            source="queue",
            payload={"queue_item_id": "legacy-ambig", "task_id": "ambig-task"},
        )

    init_db(engine)

    with open_session(engine) as db:
        row = db.get(QueueItemRecord, "legacy-ambig")
        assert row is not None
        assert row.project_id is None


# --- MCP tool surface ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_preview_tool_is_annotated_read_only_and_documented(tmp_path: Path) -> None:
    repo, root_a, _root_b = _make_shared_db(tmp_path)
    ctx = _context(repo, root_a)
    _enqueue(ctx, "task-a")

    server = create_mcp_server(ctx, tool_profile="full")
    tools = {tool.name: tool for tool in await server.list_tools()}

    preview = tools["preview_claimable_tasks"]
    assert preview.annotations is not None
    assert preview.annotations.readOnlyHint is True
    assert "read-only" in (preview.description or "").lower()
    assert "session" in (preview.description or "").lower()

    claim = tools["claim_task"]
    assert not (claim.annotations is not None and claim.annotations.readOnlyHint)
    assert "task_id" in (claim.description or "")
