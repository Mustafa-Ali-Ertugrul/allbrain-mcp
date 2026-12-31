"""The text an agent passes to complete_task can be found again."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from allbrain.server.context import BrainContext
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import retrieve_memory_impl
from allbrain.server.tools.queue import claim_task_impl, complete_task_impl
from allbrain.server.tools.tasks import create_task_impl
from tests._helpers import make_context


def _complete(context: BrainContext, output: str) -> None:
    assert create_task_impl(context, task_id="t", goal="Repair the importer", agent_id="any", enqueue=True).ok
    claimed = claim_task_impl(context, task_id="t").data
    done = complete_task_impl(
        context, queue_item_id=claimed["queue_item_id"], lease_id=claimed["lease_id"], output=output
    )
    assert done.ok, done.error


def _workflows(context: BrainContext, query: str) -> list[dict[str, Any]]:
    result = retrieve_memory_impl(context, query=query)
    assert result.ok, result.error
    return result.data["similar_workflows"]


def test_output_words_find_the_finished_task(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _complete(context, "The zirconium header was duplicated " + "x" * 900)

    (found,) = _workflows(context, "zirconium header")

    assert "output=The zirconium header was duplicated" in found["content"]
    assert "x" * 401 not in found["content"]


def test_better_fields_come_before_output(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    payload = {"task_id": "t", "goal": "Repair it", "output": "zirconium log", "root_cause": "wrong header"}
    assert save_event_impl(context, type="task_started", payload={"task_id": "t", "goal": "Repair it"}).ok
    assert save_event_impl(context, type="task_completed", payload=payload).ok

    (found,) = _workflows(context, "zirconium")

    assert found["content"].index("root_cause=wrong header") < found["content"].index("output=zirconium log")
