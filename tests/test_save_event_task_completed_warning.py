"""save_event warns when task_completed targets a task that was never started.

The event is still stored (no rejection: losing the record is worse), but the
caller must be told via ``data["warnings"]``.
"""

from pathlib import Path

import pytest

from allbrain.server.context import BrainContext
from allbrain.server.tools.events import save_event_impl
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


@pytest.fixture
def ctx(tmp_path: Path):
    proj_path = tmp_path / "project"
    proj_path.mkdir()
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    repo = BrainRepository(engine)
    session = repo.create_session(proj_path, "default_agent")
    context = BrainContext(
        repository=repo,
        project_path=str(proj_path.resolve()),
        active_session=session,
        agent_name="default_agent",
    )
    try:
        yield context, repo, proj_path
    finally:
        engine.dispose()


def _save(context: BrainContext, type_: str, payload: dict) -> dict:
    res = save_event_impl(context, type=type_, payload=payload)
    assert res.ok is True, f"Error: {res.error}"
    return res.data


def test_task_completed_for_never_started_task_is_stored_with_warning(ctx) -> None:
    context, repo, proj_path = ctx
    data = _save(
        context, "task_completed", {"task_id": "epsilon:does-not-exist", "goal": "epsilon: ghost", "summary": "x"}
    )

    stored = repo.list_events(project_path=proj_path, types=["task_completed"])
    assert len(stored) == 1
    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "epsilon:does-not-exist" in warnings[0]
    assert "task_started" in warnings[0]


def test_task_completed_after_task_started_has_no_warning(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:started-task", "goal": "p: started"})
    data = _save(context, "task_completed", {"task_id": "p:started-task", "goal": "p: started", "summary": "done"})
    assert "warnings" not in data


def test_task_completed_after_task_updated_has_no_warning(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_updated", {"task_id": "p:updated-task", "goal": "p: updated | next: x"})
    data = _save(context, "task_completed", {"task_id": "p:updated-task", "goal": "p: updated", "summary": "done"})
    assert "warnings" not in data


def test_task_created_counts_as_known_task_no_warning(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_created", {"task_id": "p:created-task", "goal": "p: created"})
    data = _save(context, "task_completed", {"task_id": "p:created-task", "goal": "p: created", "summary": "done"})
    assert "warnings" not in data


def test_other_event_types_unaffected_by_unknown_task_id(ctx) -> None:
    context, _repo, _proj = ctx
    data = _save(context, "task_started", {"task_id": "p:never-seen", "goal": "p: never seen"})
    assert "warnings" not in data


def test_task_completed_without_task_id_unchanged(ctx) -> None:
    context, repo, proj_path = ctx
    data = _save(context, "task_completed", {"goal": "no id", "summary": "x"})
    assert "warnings" not in data
    assert len(repo.list_events(project_path=proj_path, types=["task_completed"])) == 1


def test_task_updated_unknown_id_names_open_task(ctx) -> None:
    context, repo, proj_path = ctx
    _save(context, "task_started", {"task_id": "alpha:calc-add-bug", "goal": "alpha: calc add bug"})
    data = _save(context, "task_updated", {"task_id": "alpha:fix-calc-add", "goal": "alpha: fix calc add | next: x"})

    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "alpha:fix-calc-add" in warnings[0]
    assert "Open tasks in this project: alpha:calc-add-bug." in warnings[0]
    assert "reuse its task_id" in warnings[0]
    assert len(repo.list_events(project_path=proj_path, types=["task_updated"])) == 1


def test_task_updated_after_task_started_has_no_warning(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:started-task", "goal": "p: started"})
    data = _save(context, "task_updated", {"task_id": "p:started-task", "goal": "p: started | next: y"})
    assert "warnings" not in data


def test_task_updated_after_task_completed_warns_stays_completed(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:done-task", "goal": "p: done"})
    _save(context, "task_completed", {"task_id": "p:done-task", "goal": "p: done", "summary": "ok"})
    data = _save(context, "task_updated", {"task_id": "p:done-task", "goal": "p: done | next: z"})

    warnings = data.get("warnings")
    assert warnings == [
        "task_id 'p:done-task' was already completed; this task_updated was stored but the task stays completed "
        "(resume_project will not list it as open). If this is new work, start a new task_id with task_started instead."
    ]


def test_reopen_warning_names_open_tasks(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "q:still-open", "goal": "q: still open"})
    _save(context, "task_started", {"task_id": "q:finished", "goal": "q: finished"})
    _save(context, "task_completed", {"task_id": "q:finished", "goal": "q: finished", "summary": "ok"})
    data = _save(context, "task_updated", {"task_id": "q:finished", "goal": "q: finished | next: x"})

    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "this task_updated was stored but the task stays completed" in warnings[0]
    assert "Open tasks in this project: q:still-open. " in warnings[0]
    assert "reuse its task_id instead" in warnings[0]


def test_second_task_updated_on_completed_task_also_warns(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:reopen-task", "goal": "p: reopen"})
    _save(context, "task_completed", {"task_id": "p:reopen-task", "goal": "p: reopen", "summary": "ok"})
    _save(context, "task_updated", {"task_id": "p:reopen-task", "goal": "p: reopen | next: a"})
    data = _save(context, "task_updated", {"task_id": "p:reopen-task", "goal": "p: reopen | next: b"})
    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "stays completed" in warnings[0]


def test_task_completed_after_task_updated_on_completed_task_is_duplicate(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:stays-done", "goal": "p: stays done"})
    _save(context, "task_completed", {"task_id": "p:stays-done", "goal": "p: stays done", "summary": "ok"})
    _save(context, "task_updated", {"task_id": "p:stays-done", "goal": "p: stays done | next: a"})
    data = _save(context, "task_completed", {"task_id": "p:stays-done", "goal": "p: stays done", "summary": "x"})
    assert data.get("warnings") == ["task_id 'p:stays-done' was already completed; this task_completed is a duplicate."]


def test_task_completed_twice_warns_duplicate(ctx) -> None:
    context, repo, proj_path = ctx
    _save(context, "task_started", {"task_id": "p:twice-task", "goal": "p: twice"})
    _save(context, "task_completed", {"task_id": "p:twice-task", "goal": "p: twice", "summary": "ok"})
    data = _save(context, "task_completed", {"task_id": "p:twice-task", "goal": "p: twice", "summary": "again"})

    assert data.get("warnings") == ["task_id 'p:twice-task' was already completed; this task_completed is a duplicate."]
    assert len(repo.list_events(project_path=proj_path, types=["task_completed"])) == 2


def test_task_completed_after_reopen_has_no_warning(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:cycle-task", "goal": "p: cycle"})
    _save(context, "task_completed", {"task_id": "p:cycle-task", "goal": "p: cycle", "summary": "ok"})
    _save(context, "task_started", {"task_id": "p:cycle-task", "goal": "p: cycle"})
    data = _save(context, "task_completed", {"task_id": "p:cycle-task", "goal": "p: cycle", "summary": "again"})
    assert "warnings" not in data


def test_started_updated_completed_has_no_warnings(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "p:normal-task", "goal": "p: normal"})
    update = _save(context, "task_updated", {"task_id": "p:normal-task", "goal": "p: normal | next: x"})
    done = _save(context, "task_completed", {"task_id": "p:normal-task", "goal": "p: normal", "summary": "ok"})
    assert "warnings" not in update
    assert "warnings" not in done


def test_task_updated_unknown_id_without_open_tasks_has_short_warning(ctx) -> None:
    context, repo, proj_path = ctx
    data = _save(context, "task_updated", {"task_id": "beta:orphan-update", "goal": "beta: orphan"})

    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "beta:orphan-update" in warnings[0]
    assert "Open tasks" not in warnings[0]
    assert "call save_event with task_started first" in warnings[0]
    assert len(repo.list_events(project_path=proj_path, types=["task_updated"])) == 1


def test_task_completed_orphan_with_open_tasks_names_them(ctx) -> None:
    context, _repo, _proj = ctx
    _save(context, "task_started", {"task_id": "gamma:open-one", "goal": "gamma: open one"})
    _save(context, "task_started", {"task_id": "gamma:open-two", "goal": "gamma: open two"})
    data = _save(context, "task_completed", {"task_id": "gamma:ghost", "goal": "gamma: ghost", "summary": "x"})

    warnings = data.get("warnings")
    assert isinstance(warnings, list) and len(warnings) == 1
    assert "gamma:ghost" in warnings[0]
    assert "task_started first" not in warnings[0]
    assert "Open tasks in this project: gamma:open-one, gamma:open-two." in warnings[0]
