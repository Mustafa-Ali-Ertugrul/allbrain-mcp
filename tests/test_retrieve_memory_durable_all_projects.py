"""Durable-memory coverage for the cross-project retrieval path."""

from __future__ import annotations

from pathlib import Path

from allbrain.config import PathTraversalError, canonicalize_project_path
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context, make_context_from_repo

QUERY = "windows encoding mojibake"


def _two_projects(tmp_path: Path):
    first = make_context(tmp_path)
    second_root = tmp_path / "other"
    second_root.mkdir()
    second = make_context_from_repo(first.repository, second_root, agent="claude-code")
    return first, second, second_root


def _memory_ids(result) -> set[str]:
    return {item["id"] for item in result.data["memories"]}


def test_durable_memory_from_other_project_needs_all_projects(tmp_path: Path) -> None:
    ctx_a, ctx_b, other_root = _two_projects(tmp_path)
    created = ctx_b.repository.memories.create_memory(
        ctx_b.project_path,
        kind="gotcha",
        title="Windows encoding mojibake fix",
        content="Set PYTHONUTF8=1 to stop windows encoding mojibake in console output.",
    )

    scoped = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5)
    assert scoped.ok, scoped.error
    assert created["id"] not in _memory_ids(scoped)

    everywhere = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)
    assert everywhere.ok, everywhere.error
    hit = next(item for item in everywhere.data["memories"] if item["id"] == created["id"])
    assert hit["project"] == canonicalize_project_path(other_root)


def test_all_projects_survives_path_traversal_error_for_one_project(tmp_path: Path, monkeypatch) -> None:
    ctx_a, ctx_b, _ = _two_projects(tmp_path)
    created = ctx_b.repository.memories.create_memory(
        ctx_b.project_path,
        kind="gotcha",
        title="Windows encoding mojibake fix",
        content="Set PYTHONUTF8=1 to stop windows encoding mojibake in console output.",
    )
    blocked_root = tmp_path / "blocked"
    blocked_root.mkdir()
    make_context_from_repo(ctx_a.repository, blocked_root)
    blocked_path = canonicalize_project_path(blocked_root)
    assert blocked_path in ctx_a.repository.list_project_paths()

    memories = ctx_a.repository.memories
    real_search = memories.search_memories

    def guarded_search(project_path, query, **kwargs):
        if canonicalize_project_path(project_path) == blocked_path:
            raise PathTraversalError("simulated traversal")
        return real_search(project_path, query, **kwargs)

    monkeypatch.setattr(memories, "search_memories", guarded_search)
    result = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)

    assert result.ok, result.error
    assert created["id"] in _memory_ids(result)


def test_duplicate_memory_id_keeps_higher_score_once(tmp_path: Path, monkeypatch) -> None:
    ctx_a, _, other_root = _two_projects(tmp_path)
    local_path = canonicalize_project_path(ctx_a.project_path)
    other_path = canonicalize_project_path(other_root)

    def duplicate_search(project_path, query, **kwargs):
        score = 0.25 if project_path == local_path else 0.75
        return [{"id": "shared-durable-id", "scope": "project", "score": score, "title": "shared"}]

    monkeypatch.setattr(ctx_a.repository.memories, "search_memories", duplicate_search)
    result = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)

    assert result.ok, result.error
    matches = [item for item in result.data["memories"] if item["id"] == "shared-durable-id"]
    assert len(matches) == 1
    assert matches[0]["score"] == 0.75
    assert matches[0]["project"] == other_path


def test_superseded_and_forgotten_durable_memories_are_hidden(tmp_path: Path) -> None:
    ctx_a, ctx_b, _ = _two_projects(tmp_path)
    superseded = ctx_b.repository.memories.create_memory(
        ctx_b.project_path,
        kind="gotcha",
        title="Old windows encoding mojibake note",
        content="Obsolete windows encoding mojibake workaround.",
    )
    fresh = ctx_b.repository.memories.supersede_memory(
        ctx_b.project_path,
        old_memory_id=superseded["id"],
        title="Current windows encoding mojibake note",
        content="Current windows encoding mojibake workaround.",
    )
    forgotten = ctx_b.repository.memories.create_memory(
        ctx_b.project_path,
        kind="gotcha",
        title="Forgotten windows encoding mojibake note",
        content="Windows encoding mojibake note that must vanish.",
    )
    assert ctx_b.repository.memories.forget_memory(ctx_b.project_path, forgotten["id"])["status"] == "forgotten"

    result = retrieve_memory_impl(ctx_a, query=QUERY, top_k=10, all_projects=True)

    assert result.ok, result.error
    ids = _memory_ids(result)
    assert fresh["id"] in ids
    assert superseded["id"] not in ids
    assert forgotten["id"] not in ids


def test_all_projects_search_diagnostics_flag(tmp_path: Path) -> None:
    ctx_a, ctx_b, _ = _two_projects(tmp_path)
    ctx_b.repository.memories.create_memory(
        ctx_b.project_path,
        kind="gotcha",
        title="Windows encoding mojibake fix",
        content="Set PYTHONUTF8=1 to stop windows encoding mojibake in console output.",
    )

    scoped = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5)
    assert scoped.ok, scoped.error
    assert "all_projects" not in scoped.data["search"]

    everywhere = retrieve_memory_impl(ctx_a, query=QUERY, top_k=5, all_projects=True)
    assert everywhere.ok, everywhere.error
    search = everywhere.data["search"]
    assert search["all_projects"] is True
    assert search["requested_scope"] == "project"
    assert "stored_active" not in search
