"""release_paths names every request it did not fulfil and says why."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from allbrain.server.context import BrainContext
from allbrain.server.tools.collaboration import claim_paths_impl, release_paths_impl
from tests._helpers import make_context, make_context_from_repo


@pytest.fixture
def agents(tmp_path: Path) -> tuple[BrainContext, BrainContext]:
    first = make_context(tmp_path, agent="codex")
    return first, make_context_from_repo(first.repository, Path(first.project_path), "claude")


def _claim(context: BrainContext, *paths: str) -> list[str]:
    result = claim_paths_impl(context, paths=list(paths))
    assert result.ok, result.error
    return [lock["id"] for lock in result.data["acquired"]]


def _release(context: BrainContext, **kwargs: Any) -> dict[str, Any]:
    result = release_paths_impl(context, **kwargs)
    assert result.ok, result.error
    return result.data


def test_foreign_and_missing_paths_are_named_in_the_requested_order(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    _claim(codex, "src/a.py")
    _claim(claude, "src/b.py")

    data = _release(claude, paths=["none.py", "src/b.py", "src/a.py", "none.py"])

    assert data["released_count"] == 1
    assert data["skipped"] == [
        {"path": "none.py", "reason": "not_found_or_expired"},
        {"path": "src/a.py", "reason": "held_by_other_agent", "held_by": "codex"},
    ]


def test_foreign_and_unknown_lock_ids(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    (foreign,) = _claim(codex, "src/a.py")

    data = _release(claude, lock_ids=[foreign, "nope"])

    assert data["released"] == []
    assert data["skipped"] == [
        {"lock_id": foreign, "reason": "held_by_other_agent", "held_by": "codex"},
        {"lock_id": "nope", "reason": "not_found_or_expired"},
    ]


def test_own_lock_that_matches_only_one_of_both_filters(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, _claude = agents
    first, _second = _claim(codex, "src/a.py", "src/b.py")

    data = _release(codex, paths=["src/b.py"], lock_ids=[first])

    assert data["released_count"] == 0
    assert data["skipped"] == [
        {"path": "src/b.py", "reason": "does_not_match_both"},
        {"lock_id": first, "reason": "does_not_match_both"},
    ]


def test_releasing_everything_of_one_s_own_skips_nothing(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    _claim(codex, "src/a.py")
    _claim(claude, "src/b.py")

    data = _release(codex)

    assert [lock["path_pattern"] for lock in data["released"]] == ["src/a.py"]
    assert data["skipped"] == []


def test_unknown_project_reports_each_request(tmp_path: Path) -> None:
    context = make_context(tmp_path)

    data = context.repository.collab.release_paths(tmp_path / "elsewhere", owner_agent="codex", paths=["./x.py"])

    assert data == {
        "released": [],
        "released_count": 0,
        "skipped": [{"path": "x.py", "reason": "not_found_or_expired"}],
    }
