"""D6: orchestrate_project slim must report truncation like resume_project slim.

When more open tasks exist than fit in the capped ``open_tasks`` list,
``open_task_count`` carries the real total and ``open_tasks_truncated`` is
set. detail:"full" behaviour is unchanged.
"""

from __future__ import annotations

from pathlib import Path

from allbrain.server import BrainContext
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.orchestrator import orchestrate_project_impl
from tests._helpers import make_context


def _seed_tasks(context: BrainContext, count: int) -> None:
    for index in range(count):
        result = save_event_impl(
            context,
            type="task_started",
            payload={"task_id": f"task_{index:03d}", "task": f"Task {index}"},
        )
        assert result.ok


def test_d6_orchestrate_slim_reports_truncation_and_real_total(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_tasks(context, 60)

    result = orchestrate_project_impl(context, detail="slim", include_git=False, use_snapshot=False)
    assert result.ok
    data = result.data
    assert data["open_task_count"] == 60
    assert data["open_tasks_truncated"] is True
    assert len(data["open_tasks"]) == 25


def test_d6_orchestrate_slim_no_truncation_under_cap(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_tasks(context, 5)

    result = orchestrate_project_impl(context, detail="slim", include_git=False, use_snapshot=False)
    assert result.ok
    data = result.data
    assert data["open_task_count"] == 5
    assert data["open_tasks_truncated"] is False
    assert len(data["open_tasks"]) == 5
