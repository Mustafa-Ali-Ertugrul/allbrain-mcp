"""The task tools decide under the write lock, so a call that commits just before it counts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from allbrain.events import EventType
from allbrain.server.tools import tasks as tasks_module
from allbrain.server.tools.tasks import (
    add_task_dependency_impl,
    assign_task_impl,
    create_task_impl,
    delete_task_impl,
    get_task_graph_impl,
)
from tests._helpers import make_context


def _race_first_write(monkeypatch: pytest.MonkeyPatch, compete: Callable[[], Any]) -> list[Any]:
    """Run *compete* right before the first atomic_write opens; returns a list that receives its result."""
    real_atomic_write = tasks_module.atomic_write
    results: list[Any] = []
    state = {"armed": True}

    def racing_atomic_write(context: Any) -> Any:
        if state["armed"]:
            state["armed"] = False
            results.append(compete())
        return real_atomic_write(context)

    monkeypatch.setattr(tasks_module, "atomic_write", racing_atomic_write)
    return results


def test_racing_dependency_cannot_store_a_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path)
    for task_id in ("task-a", "task-b"):
        created = create_task_impl(context, goal=f"goal {task_id}", task_id=task_id)
        assert created.ok, created.error
    competitors = _race_first_write(
        monkeypatch,
        lambda: add_task_dependency_impl(context, task_id="task-b", depends_on="task-a"),
    )

    outer = add_task_dependency_impl(context, task_id="task-a", depends_on="task-b")

    assert len(competitors) == 1
    assert competitors[0].ok, competitors[0].error
    assert outer.ok is False
    assert "dependency cycle" in (outer.error or "")
    dependencies = get_task_graph_impl(context, limit=5000).data["task_view"]["dependencies"]
    assert [(edge["task_id"], edge["depends_on"]) for edge in dependencies] == [("task-b", "task-a")]


def test_assign_racing_delete_fails_and_writes_no_assignment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path)
    created = create_task_impl(context, goal="goal task-t", task_id="task-t")
    assert created.ok, created.error
    competitors = _race_first_write(
        monkeypatch,
        lambda: delete_task_impl(context, task_id="task-t", reason="racing delete"),
    )

    outer = assign_task_impl(context, task_id="task-t", agent_id=None, limit=5000)

    assert len(competitors) == 1
    assert competitors[0].ok, competitors[0].error
    assert outer.ok is False
    assert "was deleted" in (outer.error or "")
    events = context.repository.list_events(project_path=context.project_path, limit=5000)
    assert not any(event.type == EventType.TASK_ASSIGNED.value for event in events)


def test_dependency_rejects_deleted_prerequisite(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for task_id in ("task-a", "task-b"):
        created = create_task_impl(context, goal=f"goal {task_id}", task_id=task_id)
        assert created.ok, created.error
    deleted = delete_task_impl(context, task_id="task-a", reason="test delete")
    assert deleted.ok, deleted.error

    result = add_task_dependency_impl(context, task_id="task-b", depends_on="task-a")

    assert result.ok is False
    assert "was deleted" in (result.error or "")


def test_dependency_rejects_deleted_dependent(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for task_id in ("task-a", "task-b"):
        created = create_task_impl(context, goal=f"goal {task_id}", task_id=task_id)
        assert created.ok, created.error
    deleted = delete_task_impl(context, task_id="task-b", reason="test delete")
    assert deleted.ok, deleted.error

    result = add_task_dependency_impl(context, task_id="task-b", depends_on="task-a")

    assert result.ok is False
    assert "was deleted" in (result.error or "")


def test_dependency_allows_completed_prerequisite(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for task_id in ("task-a", "task-b"):
        created = create_task_impl(context, goal=f"goal {task_id}", task_id=task_id)
        assert created.ok, created.error
    context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session_id,
        type=EventType.TASK_COMPLETED.value,
        source="test",
        payload={"task_id": "task-a"},
    )

    result = add_task_dependency_impl(context, task_id="task-b", depends_on="task-a")

    assert result.ok, result.error
