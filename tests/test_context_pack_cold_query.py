"""A context pack without a task or a query searches with the open task's goal, not with its id."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from allbrain.server.context import BrainContext
from allbrain.server.tools.context_pack import _memory_query, _payload_preview, get_context_pack_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import remember_impl
from allbrain.server.tools.tasks import create_task_impl
from tests._helpers import make_context

NOTE = "The cobalt importer drops rows when the header repeats"


def _pack(context: BrainContext, **kwargs: Any) -> dict[str, Any]:
    result = get_context_pack_impl(context, include_git=False, **kwargs)
    assert result.ok, result.error
    return result.data


def _found(pack: dict[str, Any]) -> list[str]:
    return [item["content"] for item in pack["memory"]["memories"]]


def _start(context: BrainContext, task_id: str, goal: str) -> None:
    assert save_event_impl(context, type="task_started", payload={"task_id": task_id, "goal": goal}).ok


@pytest.mark.parametrize("goal", ["Repair the cobalt importer", "Clean up | next: read the cobalt importer"])
def test_cold_pack_finds_notes_about_the_open_task(tmp_path: Path, goal: str) -> None:
    context = make_context(tmp_path)
    assert remember_impl(context, kind="gotcha", title="Importer", content=NOTE).ok
    _start(context, "shop:import", goal)

    pack = _pack(context)

    assert "continue task" not in pack["query"]
    assert "| next:" not in pack["query"]
    assert any(NOTE in text for text in _found(pack))


def test_cold_pack_uses_the_task_that_next_step_names(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert create_task_impl(context, task_id="t-1", goal="Repair cobalt importer", kind="implementation", priority=5).ok
    assert create_task_impl(context, task_id="t-10", goal="Paint the shed", kind="implementation", priority=1).ok

    pack = _pack(context)

    assert pack["project"]["next_step"] == "continue task t-1"
    assert pack["query"] == "Repair cobalt importer"


def test_explicit_query_and_task_still_win(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _start(context, "a", "First goal | next: write it")
    _start(context, "b", "Second goal")

    assert _pack(context, query=" my words ")["query"] == "my words"
    assert _pack(context, task_id="a")["query"] == "First goal write it"


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        ({"open_tasks": ["one", "two"], "open_task_ids": ["t", "t-long"], "next_step": "continue task t"}, "one"),
        ({"open_tasks": ["one", "two"], "open_task_ids": ["t"], "next_step": "continue task t"}, "two"),
        ({"open_tasks": ["one", " ", None], "next_step": "Resolve blockers first"}, "one"),
        ({"open_tasks": [], "open_task_ids": [], "next_step": "Investigate the failure"}, "Investigate the failure"),
        ({"goal": "whole project", "open_tasks": ["one"], "next_step": "continue task t"}, "whole project"),
        ({"open_tasks": None, "next_step": None}, "recent project work"),
        (None, "recent project work"),
    ],
)
def test_search_text_without_task_or_query(project: dict[str, Any] | None, expected: str) -> None:
    assert _memory_query(explicit=None, task=None, project=project) == expected


def test_preview_shows_short_facts_before_nested_values() -> None:
    payload = {"assignment": {"breakdown": "x" * 500}, "commit_sha": "abc123", "reason": "quota used up"}

    preview = _payload_preview(payload)

    assert preview is not None
    assert preview.startswith("commit_sha=abc123; reason=quota used up; assignment=")
    assert len(preview) <= 180
