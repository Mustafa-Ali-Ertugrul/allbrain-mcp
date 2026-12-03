"""Consistency regressions for orchestrate_project and get_task_graph.

The orchestration payload used to expose three different notions of "open":

* ``task_view.open_task_ids`` - the canonical reduced task IDs (includes
  synthetic tasks created by dependency/handoff events).
* ``global_view.open_tasks`` - legacy task labels tracked by the state machine.
* ``assignment_view.agent_queue`` - open tasks that also have an owner.

It also recommended ``decision_view.next_step`` for tasks that could never be
worked on (goal missing, goal equal to the task id, soft-deleted task revived by
a late ``task_started``), and emitted task-graph edges whose endpoints were not
graph nodes.
"""

from __future__ import annotations

from pathlib import Path

from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.orchestrator import orchestrate_project_impl
from allbrain.server.tools.tasks import (
    add_task_dependency_impl,
    assign_task_impl,
    create_task_impl,
    delete_task_impl,
    get_task_graph_impl,
)
from tests._helpers import make_context


def _seed_inconsistent_project(context) -> None:
    assert create_task_impl(
        context, task_id="task_valid", goal="Ship the valid task", kind="implementation", priority=3
    ).ok
    assert assign_task_impl(context, task_id="task_valid", agent_id="codex").ok
    assert create_task_impl(
        context, task_id="task_valid2", goal="Ship the second valid task", kind="implementation", priority=2
    ).ok
    assert assign_task_impl(context, task_id="task_valid2", agent_id="codex").ok

    # Invalid: goal equals its own task id.
    assert create_task_impl(context, task_id="objective", goal="objective", kind="reasoning", priority=5).ok

    # Synthetic open tasks with no goal, plus dangling dependency edges.
    assert add_task_dependency_impl(context, task_id="task_456", depends_on="task_999").ok
    assert add_task_dependency_impl(context, task_id="task_valid2", depends_on="task_ghost").ok

    # Synthetic open task with no goal, plus a dangling agent-to-agent edge.
    assert save_event_impl(
        context,
        type="handoff_created",
        payload={
            "task_id": "8",
            "from_agent": "claude-code",
            "to_agent": "codex",
            "reason": "quota",
        },
        agent_id="claude-code",
    ).ok

    # Soft-deleted task revived by a late task_started without an owner.
    # "any" is the reducer's sentinel for a started task with no concrete owner.
    assert create_task_impl(
        context, task_id="task_deleted_started", goal="Was deleted", kind="implementation", priority=5
    ).ok
    assert delete_task_impl(context, task_id="task_deleted_started", reason="obsolete").ok
    assert save_event_impl(
        context,
        type="task_started",
        payload={"task_id": "task_deleted_started"},
        agent_id="any",
    ).ok


def test_orchestrate_project_reports_one_canonical_open_task_set(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        _seed_inconsistent_project(context)
        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        data = orchestrated.data
        task_view = data["task_view"]
        canonical_ids = task_view["open_task_ids"]
        assert len(canonical_ids) == 6
        assert len(set(canonical_ids)) == len(canonical_ids)

        # global_view must agree with the canonical reducer, not the legacy labels.
        assert data["global_view"]["open_task_count"] == len(canonical_ids)
        assert data["global_view"]["open_tasks"] == canonical_ids
        # open_task_count and invalid_open_task_count must be readable together.
        assert data["global_view"]["invalid_open_task_count"] == 4
        assert len(canonical_ids) - data["global_view"]["invalid_open_task_count"] == 2

        # The owned queue is explicitly a narrower scope, not a competing total.
        assignment_view = data["assignment_view"]
        assert assignment_view["agent_queue"] == {"codex": ["task_valid", "task_valid2"]}
        assert assignment_view["agent_queue_task_count"] == 2
        assert assignment_view["agent_queue_scope"] == "open_tasks_with_owner"
        queued_ids = [task_id for ids in assignment_view["agent_queue"].values() for task_id in ids]
        assert set(queued_ids) <= set(canonical_ids)

        # next_step must only recommend a task that can actually be continued.
        decision = data["decision_view"]
        assert decision["task_id"] == "task_valid"
        assert decision["required_action"] == "continue"
        assert decision["next_step"] == "continue task task_valid"
        assert data["global_view"]["next_step"] == decision["next_step"]

        graph = data["task_graph"]
        dangling = graph["dangling_edges"]
        assert graph["dangling_edge_count"] == 2
        assert {
            "from": "task_999",
            "to": "task_456",
            "edge_type": "depends_on",
        } in dangling
        assert {
            "from": "task_ghost",
            "to": "task_valid2",
            "edge_type": "depends_on",
        } in dangling
        # A handoff edge links agents, not tasks, so its endpoints cannot be
        # validated against task nodes and it must not be marked dangling.
        assert graph["edges"] == []
        assert graph["handoff_edges"] == [
            {
                "from": "claude-code",
                "to": "codex",
                "task_id": "8",
                "edge_type": "handoff",
            }
        ]

        slim = orchestrate_project_impl(context, detail="slim", include_git=False, use_snapshot=False, limit=200)
        assert slim.ok is True, slim.error
        assert slim.data["open_task_count"] == len(canonical_ids)
        assert slim.data["invalid_open_task_count"] == 4
        assert slim.data["agent_queue_task_count"] == 2
        assert slim.data["agent_queue_scope"] == "open_tasks_with_owner"
        assert slim.data["next_step"] == "continue task task_valid"

        # get_task_graph must not publish dangling edges as first-class edges.
        graph_only = get_task_graph_impl(context, limit=200)
        assert graph_only.ok is True, graph_only.error
        assert graph_only.data["task_graph"]["edges"] == []
        assert graph_only.data["task_graph"]["dangling_edge_count"] == 2
        assert len(graph_only.data["task_graph"]["handoff_edges"]) == 1
    finally:
        context.repository.close()


def test_orchestrate_project_explains_all_invalid_open_tasks(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        assert create_task_impl(context, task_id="only_invalid", goal="only_invalid", priority=4).ok
        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        decision = orchestrated.data["decision_view"]
        assert decision["required_action"] == "none"
        assert decision["next_step"] == "no valid open task to continue"
        assert "task_id" not in decision
        assert orchestrated.data["global_view"]["next_step"] == "no valid open task to continue"
        assert "only_invalid" not in str(decision)
    finally:
        context.repository.close()


def test_failed_task_recovery_recommendation_survives_alignment(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        assert create_task_impl(
            context, task_id="task_failed", goal="Fix the failing task", kind="implementation", priority=5
        ).ok
        assert assign_task_impl(context, task_id="task_failed", agent_id="codex").ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "task_failed", "error": "boom"},
            agent_id="codex",
        ).ok

        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        # A failed task is not in open_task_ids, but its recovery handoff is
        # still actionable and must not be replaced by a continue/none hint.
        assert "task_failed" not in orchestrated.data["task_view"]["open_task_ids"]
        decision = orchestrated.data["decision_view"]
        assert decision["required_action"] == "handoff_task"
        assert decision["task_id"] == "task_failed"
        assert decision["recommended_agent"] == "claude"
        assert decision["score"] > 0
        assert decision["breakdown"]
        assert decision["breakdown"]["capability"] > 0
        assert orchestrated.data["global_view"]["next_step"] == decision["next_step"]
    finally:
        context.repository.close()


def test_failed_task_with_empty_goal_is_not_recommended(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        assert create_task_impl(
            context, task_id="failed_invalid", goal="failed_invalid", kind="implementation", priority=5
        ).ok
        assert assign_task_impl(context, task_id="failed_invalid", agent_id="codex").ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "failed_invalid", "error": "boom"},
            agent_id="codex",
        ).ok

        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        decision = orchestrated.data["decision_view"]
        assert decision["required_action"] != "handoff_task"
        assert decision.get("task_id") != "failed_invalid"
    finally:
        context.repository.close()


def test_failed_invalid_task_does_not_hide_valid_failed_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        # Higher priority but invalid (goal repeats the task_id).
        assert create_task_impl(
            context, task_id="failed_invalid", goal="failed_invalid", kind="implementation", priority=5
        ).ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "failed_invalid", "error": "boom"},
            agent_id="any",
        ).ok
        # Lower priority but recoverable and unowned.
        assert create_task_impl(
            context, task_id="failed_valid", goal="Repair the failing job", kind="implementation", priority=1
        ).ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "failed_valid", "error": "boom"},
            agent_id="any",
        ).ok

        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        decision = orchestrated.data["decision_view"]
        # The invalid higher-priority task must not mask the valid lower-priority one.
        assert decision["task_id"] == "failed_valid"
        assert decision["required_action"] == "assign_task"
        assert "failed_valid" in decision["next_step"]
        assert "failed_invalid" not in str(decision)
        assert orchestrated.data["global_view"]["next_step"] == decision["next_step"]
    finally:
        context.repository.close()


def test_failed_invalid_task_does_not_hide_owned_valid_failed_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10_000)
    try:
        assert create_task_impl(
            context, task_id="failed_invalid", goal="failed_invalid", kind="implementation", priority=5
        ).ok
        assert assign_task_impl(context, task_id="failed_invalid", agent_id="codex").ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "failed_invalid", "error": "boom"},
            agent_id="codex",
        ).ok
        assert create_task_impl(
            context, task_id="failed_valid", goal="Repair the failing job", kind="implementation", priority=1
        ).ok
        assert assign_task_impl(context, task_id="failed_valid", agent_id="codex").ok
        assert save_event_impl(
            context,
            type="task_failed",
            payload={"task_id": "failed_valid", "error": "boom"},
            agent_id="codex",
        ).ok

        orchestrated = orchestrate_project_impl(
            context, detail="full", include_git=False, use_snapshot=False, limit=200
        )

        assert orchestrated.ok is True, orchestrated.error
        decision = orchestrated.data["decision_view"]
        # The rebuilt recommendation must be a fresh handoff for the chosen task.
        assert decision["task_id"] == "failed_valid"
        assert decision["required_action"] == "handoff_task"
        assert decision["recommended_agent"] != "codex"
        assert decision["score"] > 0
        assert decision["breakdown"]
        assert "failed_invalid" not in str(decision)
    finally:
        context.repository.close()
