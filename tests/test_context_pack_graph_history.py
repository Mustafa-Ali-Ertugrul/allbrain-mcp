"""Context pack reads graph events over history and a wider typed memory window."""

from __future__ import annotations

from pathlib import Path

from allbrain.server.tools.context_pack import get_context_pack_impl
from allbrain.server.tools.knowledge_graph import upsert_relation_impl
from tests._helpers import make_context


def _append(context, event_type: str, payload: dict, *, file_path: str | None = None, source: str = "agent"):
    return context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type=event_type,
        source=source,
        payload=payload,
        file_path=file_path,
    )


def test_context_pack_knowledge_graph_reads_old_relation_beneath_file_noise(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    relation = upsert_relation_impl(context, subject="svc-a", predicate="depends_on", object="db-a")
    assert relation.ok is True, relation.error
    for index in range(600):
        _append(
            context,
            "file_modified",
            {"change_kind": "edit"},
            file_path=f"src/file{index % 20}.py",
            source="git_observer",
        )

    result = get_context_pack_impl(context, include_git=False)

    assert result.ok is True, result.error
    graph = result.data["knowledge_graph"]
    assert graph["scan_mode"] == "full_history"
    assert any(edge["subject"] == "svc-a" and edge["object"] == "db-a" for edge in graph["relations"])


def test_context_pack_default_memory_limit_reads_2000_typed_events(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    goal = "zzinvoice export stream to CSV"
    _append(context, "task_created", {"task_id": "task-invoice", "goal": goal})
    _append(context, "task_completed", {"task_id": "task-invoice", "summary": "finished zzinvoice export"})
    for index in range(600):
        _append(context, "goal_set", {"goal": f"unrelated goal {index}", "status": "active"})

    default_result = get_context_pack_impl(context, query="zzinvoice", include_git=False)
    limited_result = get_context_pack_impl(context, query="zzinvoice", include_git=False, limit=500)

    assert default_result.ok is True, default_result.error
    workflows = default_result.data["memory"]["similar_workflows"]
    assert any(item["id"] == "workflow:task-invoice" for item in workflows), workflows
    assert limited_result.ok is True, limited_result.error
    limited_workflows = limited_result.data["memory"]["similar_workflows"]
    assert not any(item["id"] == "workflow:task-invoice" for item in limited_workflows)
