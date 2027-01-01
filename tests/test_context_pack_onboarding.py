"""Focused onboarding tests for get_context_pack.

Covers file history, path locks, next-step provenance, verification evidence,
legacy kwargs, and token-budget trimming. All tests run against a temporary
SQLite database (no live DB, no network, no fake session closure).

"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import Session

from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.server.context import BrainContext
from allbrain.server.tools.context_pack import _parse_iso, get_context_pack_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.memory import remember_impl
from allbrain.server.tools.tasks import create_task_impl
from tests._helpers import make_context


def _seed_onboarding_history(context: BrainContext) -> list[str]:
    created = save_event_impl(
        context,
        type="task_created",
        payload={"task_id": "task-csv", "goal": "implement csv parser"},
        file_path="parser.py",
        task_hint="csv parser",
    )
    modified = save_event_impl(
        context,
        type="file_modified",
        payload={"edit": "decode utf-8-sig with cp1254 fallback"},
        file_path="parser.py",
        task_hint="csv parser",
    )
    completed = save_event_impl(
        context,
        type="task_completed",
        payload={
            "task_id": "task-csv",
            "root_cause": "cp1254 decoding raised UnicodeDecodeError",
            "solution": "decode utf-8-sig with cp1254 fallback",
            "verification": "pytest tests/test_csv.py passed",
        },
        file_path="parser.py",
        task_hint="csv parser",
    )
    assert created.ok and modified.ok and completed.ok
    return [event.data["id"] for event in (created, modified, completed)]


def test_context_pack_file_history_and_path_locks(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    csv_ids = _seed_onboarding_history(context)
    first_other = context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type="file_modified",
        source="agent",
        file_path="other.py",
        payload={},
    )
    first_other_id = first_other.id
    latest_parser = context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type="file_modified",
        source="agent",
        file_path="parser.py",
        payload={"internal": "unneeded in file history"},
    )
    latest_parser_id = latest_parser.id
    with Session(context.repository.engine) as db:
        db.add(latest_parser)
        latest_parser.created_at = datetime.now(UTC) - timedelta(hours=2)
        db.commit()
    context.repository.collab.claim_paths(
        context.project_path,
        paths=["parser.py"],
        owner_agent="codex",
        task_id="task-csv",
        reason="editing csv parser",
        ttl_seconds=3600,
    )

    result = get_context_pack_impl(context, include_git=False, event_limit=50, limit=200)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["pack_version"] == 1
    assert pack["sources"]["resume_ok"] is True
    assert pack["sources"]["memory_ok"] is True

    history = pack["file_history"]
    assert [item["file_path"] for item in history] == ["parser.py", "other.py"]
    parser, other = history
    assert parser["event_count"] == 4
    assert parser["latest_event_id"] == latest_parser_id
    assert other["latest_event_id"] == first_other_id
    assert [event["id"] for event in parser["events"]] == [latest_parser_id, *reversed(csv_ids)][:3]
    for event in parser["events"]:
        assert {"id", "type", "source", "created_at"} <= set(event)
        assert None not in event.values()

    assert isinstance(pack["active_locks"], list)
    assert any(lock["path_pattern"] == "parser.py" and lock["owner_agent"] == "codex" for lock in pack["active_locks"])


def test_context_pack_next_step_provenance_explicit_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    _seed_onboarding_history(context)
    created = create_task_impl(context, goal="ship csv parser", kind="implementation", priority=3)
    assert created.ok
    task_id = created.data["payload"]["task_id"]
    blocked = save_event_impl(
        context, type="task_blocked", payload={"task_id": "task-index", "reason": "waiting on design"}
    )
    assert blocked.ok

    result = get_context_pack_impl(context, task_id=task_id, include_git=False, event_limit=50)
    assert result.ok is True, result.error
    pack = result.data
    provenance = pack["next_step_provenance"]
    assert pack["project"]["next_step"] == "Resolve blockers first"
    assert provenance["scope"] == "task"
    assert provenance["source"] == "task_graph"
    assert provenance["explicit_task"] == task_id
    assert provenance["blocker"] is None
    assert provenance["event_id"] == created.data["id"]
    assert pack["verification"] == _no_verification()

    result = get_context_pack_impl(context, task_id="task-index", include_git=False)
    assert result.ok, result.error
    assert result.data["next_step_provenance"] == {
        "scope": "task",
        "source": "task_graph",
        "explicit_task": "task-index",
        "blocker": "task is blocked",
        "event_id": blocked.data["id"],
    }

    result = get_context_pack_impl(context, include_git=False)
    assert result.ok, result.error
    assert result.data["next_step_provenance"] == {
        "scope": "project",
        "source": "resume_project",
        "explicit_task": None,
        "blocker": "project has blockers",
        "event_id": None,
    }

    result = get_context_pack_impl(context, task_id="task-missing", include_git=False)
    assert result.ok, result.error
    assert result.data["task"] is None
    assert result.data["next_step_provenance"] == {
        "scope": "missing_task",
        "source": "unknown",
        "explicit_task": "task-missing",
        "blocker": None,
        "event_id": None,
    }
    assert result.data["verification"] == _no_verification()


def test_context_pack_next_step_provenance_no_fabrication_without_events(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    result = get_context_pack_impl(context, include_git=False)
    assert result.ok is True, result.error
    pack = result.data
    provenance = pack["next_step_provenance"]
    assert pack["project"]["next_step"] == "Start next task"
    assert provenance["scope"] == "project"
    assert provenance["source"] == "resume_project"
    assert provenance["explicit_task"] is None
    assert provenance["blocker"] is None
    assert provenance["event_id"] is None
    assert pack["verification"] == _no_verification()


def _no_verification() -> dict[str, None]:
    return {"evidence_event_id": None, "evidence_source": None, "evidence_created_at": None}


def test_context_pack_verification_uses_latest_visible_evidence_for_exact_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    completed_id = _seed_onboarding_history(context)[-1]
    unrelated = save_event_impl(context, type="task_completed", payload={"task_id": "task-index"}, task_hint="task-csv")
    assert unrelated.ok

    result = get_context_pack_impl(context, task_id="task-csv", include_git=False)
    assert result.ok, result.error
    assert result.data["verification"]["evidence_event_id"] == completed_id

    evidence = save_event_impl(
        context, type="evidence_recorded", payload={"task_id": "task-csv", "summary": "CSV parser tests passed"}
    )
    assert evidence.ok
    modification = save_event_impl(
        context, type="file_modified", payload={"task_id": "task-csv"}, file_path="parser.py"
    )
    assert modification.ok
    hidden = context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session.id,
        type="evidence_recorded",
        source="agent",
        payload={"task_id": "task-csv", "_meta": {"quarantined": True}},
    )

    result = get_context_pack_impl(context, task_id="task-csv", include_git=False)
    assert result.ok, result.error
    pack = result.data
    visible = {event["id"]: event for event in pack["recent_events"]}
    assert hidden.id not in visible
    assert pack["verification"]["evidence_event_id"] == evidence.data["id"]
    assert pack["verification"]["evidence_source"] == "recent_events"
    assert pack["verification"]["evidence_created_at"].endswith("Z")
    assert _parse_iso(pack["verification"]["evidence_created_at"]) == _parse_iso(
        visible[evidence.data["id"]]["created_at"]
    )

    result = get_context_pack_impl(context, task_id="task-csv", include_git=False, event_limit=1)
    assert result.ok, result.error
    assert result.data["recent_events"][0]["id"] == modification.data["id"]
    assert result.data["verification"] == _no_verification()


def test_context_pack_human_selected_handoff_query_flow(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    _seed_onboarding_history(context)
    result = get_context_pack_impl(context, query="csv parser", include_git=False, event_limit=20)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["query"] == "csv parser"
    assert pack["sessions"]["details"]
    assert pack["next_step_provenance"]["source"] == "resume_project"
    assert pack["next_step_provenance"]["event_id"] is None
    assert pack["verification"] == _no_verification()
    assert pack["file_history"][0]["file_path"] == "parser.py"


def test_context_pack_memory_hits_do_not_become_next_step_source(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    _seed_onboarding_history(context)
    remembered = remember_impl(
        context,
        kind="gotcha",
        title="csv decode fallback",
        content="decode utf-8-sig with cp1254 fallback for csv files",
        pinned=True,
    )
    assert remembered.ok, remembered.error

    result = get_context_pack_impl(context, query="csv decode fallback", include_git=False, event_limit=20)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["memory"]["memories"]
    assert pack["next_step_provenance"] == {
        "scope": "project",
        "source": "resume_project",
        "explicit_task": None,
        "blocker": None,
        "event_id": None,
    }
    assert pack["verification"] == _no_verification()


def test_context_pack_does_not_duplicate_git_fingerprint_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path, agent="codex")
    _seed_onboarding_history(context)

    def _fail_fingerprint(brain: GitBrain) -> dict[str, Any]:
        raise AssertionError("get_context_pack must not run a git fingerprint scan")

    monkeypatch.setattr(GitBrain, "build_fingerprint", _fail_fingerprint)
    result = get_context_pack_impl(context, include_git=True, event_limit=20)
    assert result.ok is True, result.error
    staleness = result.data["staleness"]
    assert set(staleness) == {
        "is_stale",
        "reasons",
        "latest_event_at",
        "hours_since_last_event",
        "source_latest_event_at",
        "returned_latest_event_at",
        "returned_event_count",
    }
    assert "dirty_git_files" not in staleness


def test_context_pack_trim_keeps_legacy_response_shape(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    _seed_onboarding_history(context)
    result = get_context_pack_impl(
        context,
        window_hours=24,
        limit=200,
        top_k=3,
        event_limit=20,
        max_tokens=200,
        include_git=False,
    )
    assert result.ok is True, result.error
    pack = result.data
    assert pack["trimmed"] is True
    assert pack["token_budget"] == 200
    assert pack["token_budget_exceeded"] is True
    for key in (
        "pack_version",
        "query",
        "task_id",
        "task",
        "project",
        "sessions",
        "memory",
        "recent_events",
        "sources",
        "active_locks",
        "file_history",
        "next_step_provenance",
        "verification",
    ):
        assert key in pack, key
    assert {"source", "explicit_task", "blocker", "event_id"} <= pack["next_step_provenance"].keys()

    roomy = get_context_pack_impl(context, include_git=False, event_limit=5, max_tokens=100000)
    assert roomy.ok is True, roomy.error
    assert roomy.data["trimmed"] is False
    assert roomy.data["token_budget"] == 100000
    assert roomy.data["token_budget_exceeded"] is False
    assert roomy.data["trimmed_sections"] == []
