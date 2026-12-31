"""The save_event examples in the README and the docs are accepted as written."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from allbrain.server.tools.conflicts import detect_conflicts_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import retrieve_memory_impl
from allbrain.server.tools.snapshots import resume_project_impl
from tests._helpers import make_context, make_context_from_repo

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
COMMUNITY = (ROOT / "docs" / "community-examples.md").read_text(encoding="utf-8")


def _calls(text: str) -> list[dict[str, object]]:
    calls = [ast.parse(line, mode="eval").body for line in re.findall(r"^#?\s*(save_event\(.*\))\s*$", text, re.M)]
    return [{kw.arg: ast.literal_eval(kw.value) for kw in call.keywords} for call in calls]  # type: ignore[attr-defined]


@pytest.mark.parametrize(("text", "count"), [(README, 2), (COMMUNITY, 3)])
def test_examples_are_accepted(tmp_path: Path, text: str, count: int) -> None:
    context = make_context(tmp_path)
    calls = _calls(text)
    assert len(calls) == count
    for call in calls:
        saved = save_event_impl(context, **call)
        assert saved.ok, saved.error


def test_first_readme_example_reaches_the_next_agent(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    other = make_context_from_repo(context.repository, Path(context.project_path), "claude")
    assert save_event_impl(context, **_calls(README)[0]).ok

    assert resume_project_impl(other, detail="slim").data["open_tasks"] == ["implement auth"]
    assert retrieve_memory_impl(other, query="implement auth").data["similar_workflows"]


def test_conflict_example_reports_a_conflict(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    other = make_context_from_repo(context.repository, Path(context.project_path), "claude")
    first, second = [call for call in _calls(COMMUNITY) if call["type"] == "file_modified"]
    assert save_event_impl(context, **first).ok
    assert save_event_impl(other, **second).ok

    result = detect_conflicts_impl(context)

    assert result.data["count"] == 1
    assert result.data["conflicts"][0]["file"] == "src/auth.py"
