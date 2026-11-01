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


def _score(item: dict[str, object]) -> float:
    score = item["score"]
    assert isinstance(score, (int, float))
    return float(score)


def _coverage(item: dict[str, object]) -> float:
    coverage = item["match_coverage"]
    assert isinstance(coverage, (int, float))
    return float(coverage)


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
    assert result.data is not None
    workflows = result.data["similar_workflows"]
    assert workflows
    top = workflows[0]
    assert top["id"] == "workflow:task_csv"
    assert "cp1254" in top["content"]
    assert "utf-8-sig" in top["content"]
    assert "pytest" in top["content"]


def test_duplicate_session_summaries_collapse_to_latest(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    session_id = context.active_session.id
    assert session_id is not None
    assert save_event_impl(
        context,
        type="session_summary",
        payload={
            "session_id": session_id,
            "goals": ["oldgoal"],
            "status": "stale",
            "agent": "codex",
        },
        agent_id="codex",
    ).ok
    latest = save_event_impl(
        context,
        type="session_summary",
        payload={
            "session_id": session_id,
            "goals": ["newgoal"],
            "status": "closed",
            "agent": "codex",
        },
        agent_id="codex",
    )
    assert latest.ok
    assert latest.data is not None
    latest_event_id = latest.data["id"]

    result = retrieve_memory_impl(context, query="codex", top_k=5)
    assert result.ok is True, result.error
    assert result.data is not None
    sessions = [item for item in result.data["similar_workflows"] if item["id"] == f"session:{session_id}"]
    assert len(sessions) == 1
    assert sessions[0]["source_event_ids"] == [latest_event_id]
    assert "status=closed" in sessions[0]["content"]
    assert "newgoal" in sessions[0]["content"]
    assert "oldgoal" not in sessions[0]["content"]


def test_session_summary_is_searchable(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    session_id = context.active_session.id
    assert session_id is not None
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
    assert result.data is not None
    ids = [item["id"] for item in result.data["similar_workflows"]]
    assert f"session:{session_id}" in ids


def test_unrelated_session_is_not_returned(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    session_id = context.active_session.id
    assert session_id is not None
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
    assert result.data is not None
    ids = [item["id"] for item in result.data["similar_workflows"]]
    assert "workflow:task_csv" in ids
    assert f"session:{session_id}" not in ids


def test_similar_workflows_prefer_workflow_over_session_on_equal_coverage() -> None:
    semantic = SemanticMemory()
    workflow = semantic.make_item(
        id="workflow:ranking",
        content="alpha beta",
        tags={"kind": "workflow"},
    )
    session = semantic.make_item(
        id="session:ranking",
        content="alpha beta",
        tags={"kind": "session"},
    )
    retriever = MemoryRetriever([session, workflow])

    ranked = retriever.retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["workflow:ranking", "session:ranking"]
    assert [_coverage(item) for item in ranked] == [1.0, 1.0]


def test_similar_workflows_rank_coverage_before_kind() -> None:
    semantic = SemanticMemory()
    workflow = semantic.make_item(
        id="workflow:partial",
        content="alpha",
        tags={"kind": "workflow"},
    )
    session = semantic.make_item(
        id="session:full",
        content="alpha beta gamma",
        tags={"kind": "session"},
    )
    retriever = MemoryRetriever([workflow, session])

    ranked = retriever.retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["session:full", "workflow:partial"]
    assert [_coverage(item) for item in ranked] == [1.0, 0.5]


def test_similar_workflows_order_is_coverage_not_score() -> None:
    semantic = SemanticMemory()
    workflow = semantic.make_item(
        id="workflow:long",
        content="alpha beta gamma delta epsilon",
        tags={"kind": "workflow"},
    )
    session = semantic.make_item(
        id="session:short",
        content="alpha beta",
        tags={"kind": "session"},
    )
    retriever = MemoryRetriever([workflow, session])

    ranked = retriever.retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["workflow:long", "session:short"]
    assert _score(ranked[0]) < _score(ranked[1])
    assert [_coverage(item) for item in ranked] == [1.0, 1.0]


def test_similar_workflows_prefer_goal_over_session_on_equal_coverage() -> None:
    semantic = SemanticMemory()
    goal = semantic.make_item(
        id="goal:ranking",
        content="alpha beta",
        tags={"kind": "goal"},
    )
    session = semantic.make_item(
        id="session:ranking",
        content="alpha beta",
        tags={"kind": "session"},
    )
    retriever = MemoryRetriever([session, goal])

    ranked = retriever.retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["goal:ranking", "session:ranking"]
    assert [_coverage(item) for item in ranked] == [1.0, 1.0]


def test_retrieve_failure_patterns_keeps_similarity_order() -> None:
    semantic = SemanticMemory()
    items = [
        semantic.make_item(id="failure:a", content="alpha beta", tags={"kind": "failure_pattern"}),
        semantic.make_item(id="failure:b", content="alpha beta beta beta", tags={"kind": "failure_pattern"}),
    ]
    retriever = MemoryRetriever(items)

    ranked = retriever.retrieve_failure_patterns("alpha beta", top_k=2)

    scores = [_score(item) for item in ranked]
    assert scores == sorted(scores, reverse=True)
    assert all("match_coverage" not in item for item in ranked)


def test_workflow_experience_keeps_similarity_order() -> None:
    semantic = SemanticMemory()
    items = [
        semantic.make_item(id="workflow:a", content="alpha beta", tags={"kind": "workflow"}),
        semantic.make_item(id="workflow:b", content="alpha beta beta beta", tags={"kind": "workflow"}),
    ]
    retriever = MemoryRetriever(items)

    ranked = retriever.retrieve_workflow_experience("alpha beta", top_k=2)

    scores = [_score(item) for item in ranked]
    assert scores == sorted(scores, reverse=True)
    assert all("match_coverage" not in item for item in ranked)


def test_session_file_metadata_does_not_outrank_matching_workflow(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "repo_binding", "goal": "each repo its own project"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "repo_binding", "summary": "project binding implemented"},
        agent_id="codex",
    ).ok
    assert context.active_session is not None
    session_id = context.active_session.id
    assert session_id is not None
    assert save_event_impl(
        context,
        type="session_summary",
        payload={
            "session_id": session_id,
            "goals": ["each repo its own project"],
            "files": ["src/allbrain/storage/project_repository.py"],
            "tools": ["list_events"],
            "status": "closed",
            "agent": "codex",
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(
        context,
        query="project_repository.py src allbrain storage each repo own project",
        top_k=5,
    )
    assert result.ok is True, result.error
    assert result.data is not None
    workflows = result.data["similar_workflows"]
    assert workflows[0]["id"] == "workflow:repo_binding"
    session_item = next(item for item in workflows if item["id"] == f"session:{session_id}")
    assert _coverage(workflows[0]) == _coverage(session_item)
    assert "project_repository.py" in session_item["content"]

    file_result = retrieve_memory_impl(context, query="project_repository.py", top_k=5)
    assert file_result.ok is True, file_result.error
    assert file_result.data is not None
    file_sessions = [item for item in file_result.data["similar_workflows"] if item["id"] == f"session:{session_id}"]
    assert len(file_sessions) == 1
    assert _coverage(file_sessions[0]) == 0.0


def test_memory_builder_keeps_latest_session_summary(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    session_id = context.active_session.id
    assert session_id is not None
    assert save_event_impl(
        context,
        type="session_summary",
        payload={"session_id": session_id, "goals": ["old builder goal"], "status": "stale", "agent": "codex"},
        agent_id="codex",
    ).ok
    latest = save_event_impl(
        context,
        type="session_summary",
        payload={"session_id": session_id, "goals": ["new builder goal"], "status": "closed", "agent": "codex"},
        agent_id="codex",
    )
    assert latest.ok
    assert latest.data is not None
    latest_event_id = latest.data["id"]

    events = context.repository.list_events(project_path=context.project_path, limit=5000)
    items = MemoryBuilder().build(events)
    session_items = [item for item in items if item.id == f"session:{session_id}"]

    assert len(session_items) == 1
    assert session_items[0].source_event_ids == [latest_event_id]
    assert session_items[0].match_content is not None
    assert "files=" not in session_items[0].match_content


def test_turkish_query_matches_turkish_content() -> None:
    semantic = SemanticMemory()
    item = semantic.make_item(
        id="workflow:turkce",
        content="Kimlik doğrulama hatası çözümü",
        tags={"kind": "workflow"},
    )
    retriever = MemoryRetriever([item])

    ranked = retriever.retrieve_similar_workflows("kimlik dogrulama cozumu", top_k=1)

    assert _score(ranked[0]) > 0.7
