from __future__ import annotations

import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from allbrain.domains.governance.policy.agent_selection_policy import AgentSelectionPolicy
from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever, SemanticMemory
from allbrain.models.schemas import EventRead


def _event(index: int, event_type: str, **payload: Any) -> EventRead:
    return EventRead(
        id=f"event-{index}",
        project_id=1,
        session_id=1,
        agent_id="builder",
        type=event_type,
        source="test",
        file_path=None,
        task_hint=None,
        importance=3,
        payload=payload,
        created_at=datetime(2026, 10, 31, tzinfo=UTC) + timedelta(seconds=index),
    )


def test_latest_terminal_outcome_does_not_mix_attempts() -> None:
    events = [
        _event(0, "task_created", task_id="csv", goal="CSV encoding"),
        _event(1, "task_failed", task_id="csv", verification="pytest FAILED", root_cause="old failure"),
        _event(2, "task_started", task_id="csv"),
        _event(3, "task_completed", task_id="csv", solution="decode utf-8-sig"),
    ]
    item = next(item for item in MemoryBuilder().build(events) if item.id == "workflow:csv")
    assert "solution=decode utf-8-sig" in item.content
    assert "pytest FAILED" not in item.content
    assert "old failure" not in item.content
    assert item.source_event_ids == [event.id for event in events]
    assert item.tags["outcome_event_id"] == "event-3"


def test_empty_terminal_outcome_does_not_reuse_old_fields() -> None:
    events = [
        _event(0, "task_failed", task_id="csv", verification="pytest FAILED"),
        _event(1, "task_completed", task_id="csv"),
    ]
    item = MemoryBuilder().build(events)[0]
    assert "pytest FAILED" not in item.content


@pytest.mark.parametrize("field", ["reason", "error"])
@pytest.mark.parametrize("completed", [False, True])
def test_retry_keeps_historical_failure_out_of_current_workflow(field: str, completed: bool) -> None:
    events = [
        _event(0, "task_failed", task_id="csv", **{field: "obsoletefailure"}),
        _event(1, "task_started", task_id="csv"),
    ]
    if completed:
        events.append(_event(2, "task_completed", task_id="csv", solution="utf8"))
    items = MemoryBuilder().build(events)
    workflow = next(item for item in items if item.id == "workflow:csv")
    assert "obsoletefailure" not in workflow.content
    retriever = MemoryRetriever(items)
    assert retriever.retrieve_workflow_experience("obsoletefailure") == []
    assert retriever.retrieve_failure_patterns("obsoletefailure")


@pytest.mark.parametrize(
    ("latest", "status"),
    [
        ("task_failed", "failed"),
        ("task_started", "active"),
        ("task_assigned", "active"),
        ("task_blocked", "blocked"),
    ],
)
def test_latest_task_state_overrides_old_completion(latest: str, status: str) -> None:
    events = [
        _event(0, "task_completed", task_id="csv", solution="obsolete solution"),
        _event(1, latest, task_id="csv"),
    ]
    item = MemoryBuilder().build(list(reversed(events)))[0]
    assert item.tags["status"] == status
    assert "obsolete solution" not in item.content


@pytest.mark.parametrize("closing", ["task_completed", "task_failed"])
@pytest.mark.parametrize("late", ["agent_execution_failed", "agent_execution_started", "agent_execution_completed"])
def test_late_worker_event_keeps_the_outcome_of_a_closed_task(closing: str, late: str) -> None:
    events = [_event(0, closing, task_id="csv", solution="decode utf-8-sig"), _event(1, late, task_id="csv")]
    item = MemoryBuilder().build(events)[0]
    assert item.tags["status"] == {"task_completed": "success", "task_failed": "failed"}[closing]
    assert "decode utf-8-sig" in item.content


def test_requeue_does_not_reopen_or_empty_a_completed_task() -> None:
    events = [
        _event(0, "task_completed", task_id="csv", solution="decode utf-8-sig"),
        _event(1, "task_requeued", task_id="csv"),
    ]
    item = MemoryBuilder().build(events)[0]
    assert item.tags["status"] == "success"
    assert "decode utf-8-sig" in item.content


@pytest.mark.parametrize("audit_type", ["tool_call", "tool_call_outcome"])
def test_audit_records_do_not_create_or_modify_workflow_memory(audit_type: str) -> None:
    events = [
        _event(0, "task_completed", task_id="csv", solution="decode utf-8-sig"),
        _event(1, audit_type, task_id="csv", agent_id="auditor", result="audit noise"),
        _event(2, audit_type, task_id="audit-only", result="audit noise"),
    ]
    items = MemoryBuilder().build(events)
    assert len(items) == 1
    assert items[0].source_event_ids == ["event-0"]
    assert items[0].tags["agent"] == "builder"
    assert "audit noise" not in items[0].content


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("\u00e9cole na\u00efve", {"ecole", "naive"}),
        (unicodedata.normalize("NFD", "\u0130stanbul"), {"istanbul"}),
        ("Kimlik do\u011frulama \u00e7\u00f6z\u00fcm\u00fc", {"kimlik", "dogrulama", "cozumu"}),
        ("\u6771\u4eac", {"\u6771\u4eac"}),
        ("\u041c\u043e\u0441\u043a\u0432\u0430", {"\u043c\u043e\u0441\u043a\u0432\u0430"}),
    ],
)
def test_unicode_tokens_preserve_words(content: str, expected: set[str]) -> None:
    assert SemanticMemory().tokens(content) == expected


@pytest.mark.parametrize("query", ["", "   ", "!!!", "\U0001f600", "\u0301"])
def test_tokenless_query_does_not_return_unrelated_memory(query: str) -> None:
    item = SemanticMemory().make_item(id="workflow:csv", content="CSV encoding", tags={"kind": "workflow"})
    retriever = MemoryRetriever([item])
    assert retriever.retrieve_similar_workflows(query) == []


def test_empty_failure_query_keeps_default_pattern_lookup() -> None:
    item = SemanticMemory().make_item(
        id="failure:csv", content="failure pattern timeout", tags={"kind": "failure_pattern"}
    )
    assert MemoryRetriever([item]).retrieve_failure_patterns()[0]["id"] == "failure:csv"


@pytest.mark.parametrize("payload", [{"status": "closed"}, {"files": ["auth.py"]}, {"tools": ["pytest"]}])
def test_session_summaries_remain_available_to_agent_experience(payload: dict[str, Any]) -> None:
    items = MemoryBuilder().build([_event(0, "session_summary", **payload)])
    assert [item["id"] for item in MemoryRetriever(items).retrieve_agent_experience("builder")] == ["session:1"]


@pytest.mark.parametrize("kind", ["session", "goal"])
def test_non_workflow_recall_does_not_change_policy_agent(kind: str) -> None:
    item = SemanticMemory().make_item(id=f"{kind}:csv", content="CSV encoding", tags={"kind": kind, "agent": "z"})
    memory = MemoryRetriever([item])
    assert memory.retrieve_similar_workflows("CSV encoding")[0]["id"] == item.id
    result = AgentSelectionPolicy().recommend(
        task={"goal": "CSV encoding"}, metrics={"a": {}, "z": {}}, advanced_metrics={}, memory=memory
    )
    assert result["recommended_agent"] == "a"
    assert result["memory"]["similar_workflows"] == []


def test_policy_workflow_lookup_filters_before_top_k() -> None:
    semantic = SemanticMemory()
    items = [
        semantic.make_item(id=f"session:{i}", content="CSV", tags={"kind": "session", "agent": "a"}) for i in range(4)
    ]
    items.append(semantic.make_item(id="workflow:csv", content="CSV encoding", tags={"kind": "workflow", "agent": "z"}))
    memory = MemoryRetriever(items)
    result = AgentSelectionPolicy().recommend(
        task={"goal": "CSV"}, metrics={"a": {}, "z": {}}, advanced_metrics={}, memory=memory
    )
    assert result["recommended_agent"] == "z"
    assert [item["id"] for item in result["memory"]["similar_workflows"]] == ["workflow:csv"]
