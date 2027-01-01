"""Memory retrieval reads only the event types that can produce memory items."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

from allbrain.domains.memory.memory import memory_builder, memory_domain_items, memory_helpers
from allbrain.domains.memory.memory.memory_builder import MemoryBuilder
from allbrain.events import EventType
from allbrain.models.schemas import EventRead
from allbrain.orchestrator.task_state import TASK_EVENT_TYPES
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context, make_context_from_repo


def _append(context, event_type: str, payload: dict, *, file_path: str | None = None, source: str = "agent"):
    return context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type=event_type,
        source=source,
        payload=payload,
        file_path=file_path,
    )


def _probe_event(event_type: EventType) -> EventRead:
    payload: dict[str, object] = {
        "session_id": "probe-session",
        "goals": ["probe goal"],
        "files": ["probe.py"],
        "tools": ["pytest"],
        "errors": [],
        "status": "closed",
        "agent": "probe",
        "goal": "probe goal",
        "description": "probe description",
        "summary": "probe summary",
        "title": "probe title",
        "content": "probe content",
        "rationale": "probe rationale",
        "decision": "probe decision",
        "action": "probe action",
        "reason": "probe reason",
        "claim": "probe claim",
        "evidence": "probe evidence",
        "source": "probe source",
        "context_key": "probe context",
        "root_cause": "probe root cause",
        "error": "probe error",
        "message": "probe message",
        "concept": "probe concept",
        "concept_id": "probe-concept",
        "decision_id": "probe-decision",
        "review_id": "probe-review",
        "report_id": "probe-report",
        "alignment_score": 0.5,
        "trajectory_score": 0.5,
        "long_term_drift_score": 0.1,
        "safety_alignment_score": 0.9,
        "pattern_id": "probe-pattern",
        "recommendation_id": "probe-recommendation",
        "subject": "probe subject",
        "confidence": 0.8,
        "run_id": "probe-run",
        "execute_mode": "live",
        "error_delta": 0.1,
    }
    if event_type.value in TASK_EVENT_TYPES:
        payload["task_id"] = f"probe-{event_type.value}"
    return EventRead(
        id=f"probe-{event_type.value}",
        project_id=1,
        session_id=1,
        type=event_type.value,
        source="test",
        file_path="probe.py",
        payload=payload,
        task_hint=None,
        agent_id="probe",
        importance=3,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        stream_position=1,
    )


def test_memory_event_types_cover_every_event_type_the_builder_uses() -> None:
    from allbrain.domains.memory.memory.memory_builder import EXTRA_KIND_EVENT_TYPES, MEMORY_EVENT_TYPES

    skipped = {EventType.TOOL_CALL.value, EventType.TOOL_CALL_OUTCOME.value}
    memory_types = set(MEMORY_EVENT_TYPES) | set().union(*EXTRA_KIND_EVENT_TYPES.values())
    allowed = memory_types | skipped

    referenced: set[str] = set()
    for module in (memory_builder, memory_domain_items, memory_helpers):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "EventType":
                referenced.add(getattr(EventType, node.attr).value)
    assert referenced - allowed == set()

    used: set[str] = set()
    for event_type in EventType:
        event = _probe_event(event_type)
        for item in MemoryBuilder().build([event]):
            if event.id in item.source_event_ids:
                used.add(event_type.value)
    assert used <= memory_types, used - memory_types


def test_memory_event_types_map_explicit_kinds_and_leave_unknown_kinds_unfiltered() -> None:
    from allbrain.domains.memory.memory.memory_builder import EXTRA_KIND_EVENT_TYPES, MEMORY_EVENT_TYPES
    from allbrain.server.tools.memory import _memory_event_types

    assert _memory_event_types(None) == set(MEMORY_EVENT_TYPES)
    assert _memory_event_types("workflow") == set(MEMORY_EVENT_TYPES)
    for kind, event_types in EXTRA_KIND_EVENT_TYPES.items():
        resolved = _memory_event_types(kind)
        assert resolved is not None, kind
        assert event_types <= resolved, kind
        assert MEMORY_EVENT_TYPES <= resolved, kind
    assert _memory_event_types("not_a_memory_kind") is None


def test_explicit_file_modification_kind_reads_file_events(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(
        context,
        "file_modified",
        {"change_kind": "edit"},
        file_path="src/zzuniquefile.py",
        source="git_observer",
    )
    for _ in range(5):
        _append(context, "tool_call", {"tool_name": "read_file"})

    result = retrieve_memory_impl(context, query="zzuniquefile", kind="file_modification", limit=1)

    assert result.ok is True, result.error
    workflows = result.data["similar_workflows"]
    assert [item["id"] for item in workflows] == ["file:src/zzuniquefile.py"]


def test_retrieve_memory_finds_finished_task_beneath_audit_noise(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    goal = "zzinvoice export stream to CSV"
    _append(context, "task_created", {"task_id": "task-invoice", "goal": goal})
    _append(context, "task_started", {"task_id": "task-invoice", "goal": goal})
    _append(context, "task_completed", {"task_id": "task-invoice", "summary": "finished zzinvoice export"})
    for index in range(600):
        event_type = "tool_call_outcome" if index % 2 else "file_modified"
        if event_type == "file_modified":
            _append(context, event_type, {"change_kind": "edit"}, file_path=f"src/f{index}.py", source="git_observer")
        else:
            _append(context, event_type, {"tool_name": "read_file", "ok": True})

    result = retrieve_memory_impl(context, query="zzinvoice", limit=500)

    assert result.ok is True, result.error
    workflows = result.data["similar_workflows"]
    assert any(item["id"] == "workflow:task-invoice" for item in workflows), workflows


def test_retrieve_memory_all_projects_finds_finished_task_beneath_audit_noise(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    other_root = tmp_path / "other"
    other_root.mkdir()
    other = make_context_from_repo(context.repository, other_root)
    goal = "zzledger reconcile stream"
    _append(context, "task_created", {"task_id": "task-ledger", "goal": goal})
    _append(context, "task_completed", {"task_id": "task-ledger", "summary": "finished zzledger export"})
    _append(other, "task_created", {"task_id": "task-other", "goal": "other project work"})
    for index in range(600):
        _append(context, "tool_call", {"tool_name": "read_file", "index": index})

    result = retrieve_memory_impl(context, query="zzledger", limit=500, all_projects=True)

    assert result.ok is True, result.error
    workflows = result.data["similar_workflows"]
    assert any(item["id"] == "workflow:task-ledger" for item in workflows), workflows
