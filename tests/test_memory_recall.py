"""Tests that recorded outcomes and session summaries are recallable."""

from __future__ import annotations

from pathlib import Path

from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever, SemanticMemory
from allbrain.domains.memory.memory.semantic_memory import MemoryItem
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context


def _build(context) -> list[MemoryItem]:
    events = context.repository.list_events(project_path=context.project_path, limit=5000)
    return MemoryBuilder().build(events)


def test_workflow_memory_keeps_root_cause_solution_and_verification(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_csv", "goal": "Fix CSV parser encoding on Windows"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={
            "task_id": "task_csv",
            "root_cause": "cp1254 decoding raised UnicodeDecodeError",
            "solution": "decode utf-8-sig with cp1254 fallback",
            "verification": "pytest tests/test_csv.py passed",
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="csv cp1254 encoding", top_k=3)
    assert result.ok is True, result.error
    workflows = result.data["similar_workflows"]
    assert workflows
    top = workflows[0]
    assert top["id"] == "workflow:task_csv"
    assert "cp1254" in top["content"]
    assert "utf-8-sig" in top["content"]
    assert "pytest" in top["content"]


def test_session_summary_is_searchable(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session_id = context.active_session.id
    assert save_event_impl(
        context,
        type="session_summary",
        payload={
            "session_id": session_id,
            "goals": ["Fix login redirect loop"],
            "status": "closed",
            "agent": "codex",
            "files": ["auth.py"],
            "tools": ["save_event"],
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="login redirect loop", top_k=3)
    assert result.ok is True, result.error
    ids = [item["id"] for item in result.data["similar_workflows"]]
    assert f"session:{session_id}" in ids


def test_unrelated_session_is_not_returned(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    session_id = context.active_session.id
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_csv", "goal": "Fix CSV parser encoding"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="session_summary",
        payload={"session_id": session_id, "goals": ["Fix login redirect loop"], "status": "closed", "agent": "codex"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="csv encoding", top_k=5)
    assert result.ok is True, result.error
    ids = [item["id"] for item in result.data["similar_workflows"]]
    assert "workflow:task_csv" in ids
    assert f"session:{session_id}" not in ids


def test_turkish_query_matches_turkish_content() -> None:
    semantic = SemanticMemory()
    item = semantic.make_item(
        id="workflow:turkce",
        content="Kimlik doğrulama hatası çözümü",
        tags={"kind": "workflow"},
    )
    retriever = MemoryRetriever([item])

    ranked = retriever.retrieve_similar_workflows("kimlik dogrulama cozumu", top_k=1)

    assert ranked[0]["score"] > 0.7
