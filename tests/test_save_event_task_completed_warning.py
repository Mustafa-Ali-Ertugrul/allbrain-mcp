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
