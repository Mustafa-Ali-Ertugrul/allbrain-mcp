from __future__ import annotations

from pathlib import Path

from allbrain.config import canonicalize_project_path
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context, make_context_from_repo

QUERY = "windows encoding mojibake"


def _workflow_ids(result) -> list[str]:
    return [item["tags"]["task_id"] for item in result.data["similar_workflows"]]


def test_retrieve_memory_all_projects_finds_other_project_work(tmp_path: Path) -> None:
    ctx_a = make_context(tmp_path)
    other_root = tmp_path / "other"
    other_root.mkdir()
    ctx_b = make_context_from_repo(ctx_a.repository, other_root, agent="claude-code")
    saved = save_event_impl(
        ctx_b,
        type="task_completed",
        payload={"task_id": "other:encoding", "goal": "other: fix windows encoding mojibake"},
    )
    assert saved.ok

    scoped = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5)
    assert "other:encoding" not in _workflow_ids(scoped)

    everywhere = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)
    hit = next(item for item in everywhere.data["similar_workflows"] if item["tags"]["task_id"] == "other:encoding")
    assert hit["tags"]["project"] == canonicalize_project_path(other_root)


def test_all_projects_outcome_hints_include_project(tmp_path: Path) -> None:
    ctx_a = make_context(tmp_path)
    other_root = tmp_path / "other"
    other_root.mkdir()
    ctx_b = make_context_from_repo(ctx_a.repository, other_root, agent="claude-code")
    saved = save_event_impl(
        ctx_b,
        type="task_completed",
        payload={
            "task_id": "other:hint",
            "goal": "other: fix windows encoding mojibake",
            "summary": "fixed",
        },
    )
    assert saved.ok

    result = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)

    assert result.ok is True, result.error
    assert result.data is not None
    hints = result.data["outcome_hints"]
    hint = next(item for item in hints if item["id"] == "workflow:other:hint")
    assert hint["project"] == canonicalize_project_path(other_root)


def test_repeated_task_ids_do_not_merge_across_projects(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = make_context_from_repo(context.repository, other_root)
    for bound, solution in [(context, "alpha solution"), (other, "beta solution")]:
        assert save_event_impl(
            bound,
            type="task_completed",
            payload={"task_id": "shared", "goal": QUERY, "solution": solution},
        ).ok
    result = retrieve_memory_impl(context, query=QUERY, all_projects=True)
    assert result.ok
    matches = [item for item in result.data["similar_workflows"] if item["tags"].get("task_id") == "shared"]
    assert len(matches) == 2
    by_project = {item["tags"]["project"]: item for item in matches}
    local = by_project[context.project_path]
    foreign = by_project[canonicalize_project_path(other_root)]
    assert "alpha solution" in local["content"]
    assert "beta solution" not in local["content"]
    assert "beta solution" in foreign["content"]
    assert "alpha solution" not in foreign["content"]
    assert set(local["source_event_ids"]).isdisjoint(foreign["source_event_ids"])
