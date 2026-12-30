"""Tests that recorded outcomes and session summaries are recallable."""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever, SemanticMemory
from allbrain.domains.memory.memory.semantic_memory import MemoryItem
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import (
    _normalize_event_workflow,
    remember_impl,
    retrieve_memory_impl,
)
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


def _workflow_item(context, task_id: str) -> MemoryItem:
    return next(item for item in _build(context) if item.id == f"workflow:{task_id}")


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


def test_workflow_memory_indexes_open_issues(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_open", "goal": "Fix parser edge cases"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={
            "task_id": "task_open",
            "summary": "partial parser fix",
            "open_issues": ["Windows fallback untested", "Docs missing"],
        },
        agent_id="codex",
    ).ok

    item = _workflow_item(context, "task_open")

    assert "open_issues=Windows fallback untested | Docs missing" in item.content


def test_workflow_memory_indexes_latest_task_updated_done(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_progress", "goal": "Fix parser"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_updated",
        payload={"task_id": "task_progress", "done": "parser fixed"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_updated",
        payload={"task_id": "task_progress", "done": "tests added"},
        agent_id="codex",
    ).ok

    item = _workflow_item(context, "task_progress")

    assert "done=tests added" in item.content
    assert "parser fixed" not in item.content


@pytest.mark.parametrize("event_type", ["task_started", "task_requeued", "agent_execution_started"])
def test_workflow_memory_drops_stale_done_after_new_attempt(tmp_path: Path, event_type: str) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_retry", "goal": "Fix parser"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_updated",
        payload={"task_id": "task_retry", "done": "first attempt"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type=event_type,
        payload={"task_id": "task_retry"},
        agent_id="codex",
    ).ok

    item = _workflow_item(context, "task_retry")

    assert "first attempt" not in item.content


def test_done_does_not_leak_across_sessions(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    first_session_id = context.active_session.id
    second_session = context.repository.create_session(Path(context.project_path), "opencode")
    second_session_id = second_session.id
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_reuse", "goal": "Fix parser"},
        session_id=first_session_id,
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_updated",
        payload={"task_id": "task_reuse", "done": "first session progress"},
        session_id=first_session_id,
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_reuse", "summary": "first session done"},
        session_id=first_session_id,
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_reuse", "summary": "second session done"},
        session_id=second_session_id,
        agent_id="opencode",
    ).ok

    item = _workflow_item(context, "task_reuse")

    assert "first session progress" not in item.content
    assert "second session done" in item.content


@pytest.mark.parametrize(
    "boundary", ["task_created", "task_assigned", "task_started", "task_requeued", "agent_execution_started"]
)
def test_done_resets_across_interleaved_sessions(tmp_path: Path, boundary: str) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    first_session_id = context.active_session.id
    second_session = context.repository.create_session(context.project_path, "opencode")
    for event_type, payload, session_id in [
        ("task_created", {"task_id": "task_interleaved", "goal": "Fix parser"}, first_session_id),
        ("task_updated", {"task_id": "task_interleaved", "done": "obsolete first attempt"}, first_session_id),
        (boundary, {"task_id": "task_interleaved"}, second_session.id),
        ("task_completed", {"task_id": "task_interleaved", "summary": "second attempt finished"}, first_session_id),
    ]:
        assert save_event_impl(context, type=event_type, payload=payload, session_id=session_id).ok

    item = _workflow_item(context, "task_interleaved")

    assert "obsolete first attempt" not in item.content
    assert item.tags["has_done"] == "false"
    assert "summary=second attempt finished" in item.content


def test_workflow_memory_indexes_string_open_issues(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_open_string", "goal": "Fix parser"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_open_string", "open_issues": "single issue"},
        agent_id="codex",
    ).ok

    item = _workflow_item(context, "task_open_string")

    assert "open_issues=single issue" in item.content


def test_workflow_memory_skips_non_string_open_issues(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_open_mixed", "goal": "Fix parser"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_open_mixed", "open_issues": [None, "real issue", 3, {"k": "v"}]},
        agent_id="codex",
    ).ok

    item = _workflow_item(context, "task_open_mixed")

    assert "open_issues=real issue" in item.content
    assert "open_issues=None" not in item.content
    assert "open_issues=real issue | 3" not in item.content


def test_retrieve_memory_reports_missing_outcome_fields(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_login", "goal": "Fix login redirect"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_login", "summary": "fixed redirect"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="login redirect", top_k=3)

    assert result.ok is True, result.error
    assert result.data is not None
    hints = result.data["outcome_hints"]
    assert isinstance(hints, list)
    assert all(hint["id"].startswith("workflow:") for hint in hints)
    assert hints[0]["id"] == "workflow:task_login"
    assert hints[0]["missing_fields"] == ["root_cause", "solution", "verification"]


def test_retrieve_memory_omits_outcome_hints_when_outcome_is_complete(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_login", "goal": "Fix login redirect"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={
            "task_id": "task_login",
            "root_cause": "redirect loop",
            "solution": "clear stale cookie",
            "verification": "pytest tests/test_login.py passed",
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="login redirect", top_k=3)

    assert result.ok is True, result.error
    assert result.data is not None
    assert "outcome_hints" not in result.data


def test_outcome_hints_use_structured_fields_not_free_text(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_parser", "goal": "Fix parser"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={
            "task_id": "task_parser",
            "summary": "fixed parser",
            "open_issues": ["verification= pending"],
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="parser fix", top_k=3)

    assert result.ok is True, result.error
    assert result.data is not None
    hints = result.data["outcome_hints"]
    assert hints[0]["missing_fields"] == ["root_cause", "solution", "verification"]


def test_retrieve_memory_reports_outcome_hints_for_durable_records(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    saved = remember_impl(
        context,
        kind="bug_root_cause",
        title="Cache stampede root cause",
        content="Cache stampede triggered the retry storm in cache_manager.py.",
        tags=["root_cause"],
    )
    assert saved.ok, saved.error

    result = retrieve_memory_impl(context, query="cache stampede", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    hints = result.data["outcome_hints"]
    assert hints == [{"id": saved.data["id"], "missing_fields": ["solution", "verification"]}]
    assert saved.data["id"] not in {item["id"] for item in result.data["similar_workflows"]}


def test_retrieve_memory_outcome_hints_cover_durable_and_workflow_without_duplicates(
    tmp_path: Path,
) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_login", "goal": "Fix login redirect"},
        agent_id="codex",
    ).ok
    assert save_event_impl(
        context,
        type="task_completed",
        payload={"task_id": "task_login", "summary": "fixed redirect"},
        agent_id="codex",
    ).ok
    saved = remember_impl(
        context,
        kind="decision",
        title="Login redirect fix",
        content="Login redirect fix decision for the authentication flow.",
        tags=["solution"],
    )
    assert saved.ok, saved.error

    result = retrieve_memory_impl(context, query="login redirect", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    hint_ids = [hint["id"] for hint in result.data["outcome_hints"]]
    assert len(hint_ids) == len(set(hint_ids))
    assert "workflow:task_login" in hint_ids
    assert saved.data["id"] in hint_ids


def test_retrieve_memory_documents_durable_memory_location() -> None:
    doc = retrieve_memory_impl.__doc__ or ""
    assert "memories" in doc
    assert "similar_workflows" in doc


def test_retrieve_memory_tool_description_guides_query_language(tmp_path: Path) -> None:
    import asyncio

    from allbrain.server import create_mcp_server

    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="core")
        tools = asyncio.run(server.list_tools())
        description = next(tool.description or "" for tool in tools if tool.name == "retrieve_memory")
    finally:
        context.repository.close()

    assert "both languages in one query" in description
    assert "exact names" in description
    assert 'search["hint"]' in description


def test_normalize_event_workflow_preserves_source_scope() -> None:
    global_item = _normalize_event_workflow({"id": "workflow:g", "scope": "global", "tags": {"kind": "workflow"}})
    assert global_item["scope"] == "global"

    project_item = _normalize_event_workflow(
        {"id": "workflow:p", "tags": {"kind": "workflow", "project": "/repo/project"}}
    )
    assert project_item["scope"] == "project"

    default_item = _normalize_event_workflow({"id": "workflow:d", "tags": {"kind": "workflow"}})
    assert default_item["scope"] == "project"


def test_outcome_hints_cap_at_three_workflows(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for index in range(4):
        task_id = f"task_hint_{index}"
        assert save_event_impl(
            context,
            type="task_created",
            payload={"task_id": task_id, "goal": "shared memory query"},
            agent_id="codex",
        ).ok
        assert save_event_impl(
            context,
            type="task_completed",
            payload={"task_id": task_id, "summary": "shared memory query result"},
            agent_id="codex",
        ).ok

    result = retrieve_memory_impl(context, query="shared memory query", top_k=10)

    assert result.ok is True, result.error
    assert result.data is not None
    hints = result.data["outcome_hints"]
    assert len(hints) == 3
    assert all(hint["id"].startswith("workflow:") for hint in hints)


def test_outcome_hints_ignore_session_items(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert context.active_session is not None
    assert save_event_impl(
        context,
        type="session_summary",
        payload={
            "session_id": context.active_session.id,
            "goals": ["shared memory query"],
            "status": "complete",
            "agent": "codex",
        },
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="shared memory query", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert "outcome_hints" not in result.data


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


_FEW_MATCHES_HINT = (
    "Few query words match the stored notes. If the query is in one language and the notes may be in another, search "
    "again with both languages in one query. Otherwise use exact names such as files, error texts, or identifiers."
)


def test_retrieve_memory_weak_match_gives_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_weak", "goal": "alpha beta gamma delta epsilon"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="alpha one two three four", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["similar_workflows"][0]["match_coverage"] == 0.2
    assert result.data["search"]["hint"] == _FEW_MATCHES_HINT


def test_retrieve_memory_unmatched_event_search_gives_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_stored", "goal": "alpha beta"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="zebra", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["similar_workflows"] == []
    assert result.data["search"]["hint"] == _FEW_MATCHES_HINT


def test_retrieve_memory_good_match_has_no_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_good", "goal": "alpha beta gamma delta epsilon"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="alpha beta gamma", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["similar_workflows"][0]["match_coverage"] > 0.2
    assert "hint" not in result.data["search"]


def test_retrieve_memory_durable_hit_has_no_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    saved = remember_impl(
        context,
        kind="fact",
        title="Recovery runbook",
        content="Recovery worker flushes writes.",
    )
    assert saved.ok, saved.error
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_weak", "goal": "one"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="recovery one two three four", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["memories"]
    assert result.data["similar_workflows"][0]["match_coverage"] == 0.2
    assert "hint" not in result.data["search"]


def test_retrieve_memory_empty_project_has_no_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)

    result = retrieve_memory_impl(context, query="alpha beta gamma")

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["memories"] == []
    assert result.data["similar_workflows"] == []
    assert "hint" not in result.data["search"]


def test_retrieve_memory_dense_backend_has_no_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Encoder:
        def encode(self, texts):
            return [[1.0, 0.0] for _ in texts]

    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task_dense", "goal": "car repair"},
        agent_id="codex",
    ).ok
    monkeypatch.setenv("ALLBRAIN_MEMORY_BACKEND", "dense")
    monkeypatch.setattr("allbrain.server.tools.memory.load_local_encoder", lambda: Encoder())

    result = retrieve_memory_impl(context, query="vehicle", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["retrieval_backend"] == "dense"
    assert result.data["similar_workflows"][0]["match_coverage"] == 0.0
    assert "hint" not in result.data["search"]


def test_retrieve_memory_failure_pattern_hit_has_no_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="failure",
        payload={"error": "SQLite database locked", "root_cause": "missing busy_timeout"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="busy_timeout", kind="failure_pattern", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["failure_patterns"]
    assert result.data["similar_workflows"] == []
    assert "hint" not in result.data["search"]


def test_retrieve_memory_failure_pattern_miss_gives_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="failure",
        payload={"error": "SQLite database locked", "root_cause": "missing busy_timeout"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="zebra", kind="failure_pattern", top_k=5)

    assert result.ok is True, result.error
    assert result.data is not None
    assert result.data["failure_patterns"] == []
    assert result.data["similar_workflows"] == []
    assert result.data["search"]["hint"] == _FEW_MATCHES_HINT


@pytest.mark.parametrize("filters", [{"file_path": "src/other.py"}, {"since": "2099-01-01"}, {"kind": "decision"}])
def test_retrieve_memory_filtered_out_note_gives_no_hint(tmp_path: Path, filters: dict[str, str]) -> None:
    context = make_context(tmp_path)
    saved = remember_impl(
        context, kind="fact", title="Auth rules", content="Tokens expire daily.", files=["src/auth.py"]
    )
    assert saved.ok, saved.error

    result = retrieve_memory_impl(context, query="auth", **filters)

    assert result.ok is True, result.error
    assert result.data["memories"] == []
    assert "hint" not in result.data["search"]


@pytest.mark.parametrize(
    ("event_type", "payload", "kind"),
    [
        ("file_modified", {"path": "src/app.py"}, None),
        ("task_created", {"task_id": "task_only", "goal": "alpha beta"}, "failure_pattern"),
    ],
)
def test_retrieve_memory_gives_no_hint_when_no_searched_kind_is_stored(
    tmp_path: Path, event_type: str, payload: dict[str, str], kind: str | None
) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(context, type=event_type, payload=payload, agent_id="codex").ok

    result = retrieve_memory_impl(context, query="zebra", kind=kind)

    assert result.ok is True, result.error
    assert "hint" not in result.data["search"]


def test_retrieve_memory_weak_failure_pattern_does_not_silence_the_hint(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(
        context,
        type="failure",
        payload={"error": "veritabani baglanti zamani asimi", "root_cause": "havuz dolu"},
        agent_id="codex",
    ).ok

    result = retrieve_memory_impl(context, query="authentication failure database migration timeout")

    assert result.ok is True, result.error
    assert result.data["failure_patterns"]
    assert result.data["search"]["hint"] == _FEW_MATCHES_HINT
