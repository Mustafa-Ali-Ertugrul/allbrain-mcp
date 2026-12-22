"""Queue claim/preview must apply the same task-validity predicate as next_step.

The orchestrator already distinguishes canonical open tasks from tasks that can
actually be worked on (non-empty goal, goal different from the task id, not
soft-deleted).  The worker queue used to advertise every owned row regardless of
that predicate, so a claim worker could receive an unworkable task.  Blocked and
failed tasks keep their recovery semantics: a requeued retry row for a failed
task with a real goal must remain claimable.
"""

from __future__ import annotations

from pathlib import Path

from allbrain.events import EventType
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.orchestrator import orchestrate_project_impl
from allbrain.server.tools.tasks import (
    assign_task_impl,
    create_task_impl,
    delete_task_impl,
)
from tests._helpers import make_context


def _enqueue(context, task_id: str, *, goal: str, agent: str = "codex", priority: int = 3) -> dict:
    return QueueCoordinator(context).enqueue_task(
        task_id=task_id,
        goal=goal,
        agent_id=agent,
        workflow_id="wf",
        priority=priority,
    )


def _seed_task(context, task_id: str, *, goal: str, owner: str | None = None) -> None:
    assert create_task_impl(context, task_id=task_id, goal=goal, kind="implementation", priority=3).ok
    if owner is not None:
        assert assign_task_impl(context, task_id=task_id, agent_id=owner).ok


def _mark_failed(context, task_id: str) -> None:
    assert save_event_impl(
        context,
        type=EventType.TASK_FAILED.value,
        payload={"task_id": task_id, "error": "boom"},
        agent_id="any",
    ).ok


def test_claim_skips_invalid_open_tasks(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_task(context, "task_valid", goal="Ship the valid task", owner="codex")
        _seed_task(context, "task_empty", goal="   ", owner="codex")
        _seed_task(context, "objective", goal="objective", owner="codex")

        _enqueue(context, "task_valid", goal="Ship the valid task")
        _enqueue(context, "task_empty", goal="   ")
        _enqueue(context, "objective", goal="objective")

        coordinator = QueueCoordinator(context)
        claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")
        assert claimed is not None
        assert claimed["task_id"] == "task_valid"

        # Only the valid task is claimable; the invalid rows must not be handed
        # to a worker after the valid one is leased.
        assert coordinator.claim(agent_id="codex", server_instance_id="instance-a") is None
    finally:
        context.repository.close()


def test_claim_skips_soft_deleted_open_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_task(context, "task_valid", goal="Ship the valid task", owner="codex")
        _seed_task(context, "task_revived", goal="Was deleted", owner="codex")
        assert delete_task_impl(context, task_id="task_revived", reason="obsolete").ok
        assert save_event_impl(
            context,
            type=EventType.TASK_STARTED.value,
            payload={"task_id": "task_revived"},
            agent_id="any",
        ).ok

        _enqueue(context, "task_valid", goal="Ship the valid task")
        _enqueue(context, "task_revived", goal="Was deleted")

        claimed = QueueCoordinator(context).claim(agent_id="codex", server_instance_id="instance-a")
        assert claimed is not None
        assert claimed["task_id"] == "task_valid"
    finally:
        context.repository.close()


def test_preview_excludes_invalid_open_tasks(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_task(context, "task_valid", goal="Ship the valid task")
        _seed_task(context, "task_empty", goal="   ")
        _seed_task(context, "objective", goal="objective")

        _enqueue(context, "task_valid", goal="Ship the valid task")
        _enqueue(context, "task_empty", goal="   ")
        _enqueue(context, "objective", goal="objective")

        preview = QueueCoordinator(context).preview_claimable_tasks(agent_id="codex")
        assert [item["task_id"] for item in preview["items"]] == ["task_valid"]
        assert preview["count"] == 1
    finally:
        context.repository.close()


def test_preview_and_claim_apply_validity_without_task_events(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        # Queue rows can exist without a matching task projection row; their own
        # payload goal is then the only validity signal.
        _enqueue(context, "task-empty", goal="")
        _enqueue(context, "task-self", goal="task-self")
        _enqueue(context, "task-ok", goal="Do the real work")

        coordinator = QueueCoordinator(context)
        preview = coordinator.preview_claimable_tasks(agent_id="codex")
        assert [item["task_id"] for item in preview["items"]] == ["task-ok"]

        claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")
        assert claimed is not None
        assert claimed["task_id"] == "task-ok"
        assert coordinator.claim(agent_id="codex", server_instance_id="instance-a") is None
    finally:
        context.repository.close()


def test_failed_task_recovery_row_stays_claimable_when_goal_is_valid(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_task(context, "failed_valid", goal="Repair the failing job")
        _mark_failed(context, "failed_valid")
        _seed_task(context, "failed_invalid", goal="failed_invalid")
        _mark_failed(context, "failed_invalid")

        _enqueue(context, "failed_valid", goal="Repair the failing job")
        _enqueue(context, "failed_invalid", goal="failed_invalid")

        coordinator = QueueCoordinator(context)
        preview = coordinator.preview_claimable_tasks(agent_id="codex")
        assert [item["task_id"] for item in preview["items"]] == ["failed_valid"]

        claimed = coordinator.claim(agent_id="codex", server_instance_id="instance-a")
        assert claimed is not None
        assert claimed["task_id"] == "failed_valid"
    finally:
        context.repository.close()


def test_orchestrate_agent_queue_excludes_invalid_and_reports_queue_filtering(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_task(context, "task_valid", goal="Ship the valid task", owner="codex")
        _seed_task(context, "task_empty", goal="   ", owner="codex")
        _seed_task(context, "objective", goal="objective", owner="codex")

        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )
        assert orchestrated.ok is True, orchestrated.error
        data = orchestrated.data
        assignment_view = data["assignment_view"]
        assert assignment_view["agent_queue"] == {"codex": ["task_valid"]}
        assert assignment_view["agent_queue_task_count"] == 1
        assert assignment_view["agent_queue_invalid_task_count"] == 2
        assert data["task_view"]["agent_queue"] == {"codex": ["task_valid"]}

        # The historical open-task total must not be silently rewritten.
        assert data["global_view"]["open_task_count"] == 3
        assert data["global_view"]["invalid_open_task_count"] == 2

        slim = orchestrate_project_impl(context, detail="slim", include_git=False, use_snapshot=False, limit=200)
        assert slim.ok is True, slim.error
        assert slim.data["agent_queue"] == {"codex": ["task_valid"]}
        assert slim.data["agent_queue_task_count"] == 1
        assert slim.data["agent_queue_invalid_task_count"] == 2
        assert slim.data["open_task_count"] == 3
        assert slim.data["invalid_open_task_count"] == 2
    finally:
        context.repository.close()
