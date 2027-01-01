from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlmodel import select

from allbrain.domains.collaboration.conflict.detector import ConflictDetector
from allbrain.domains.memory.foundations import current_payload_version
from allbrain.domains.memory.resume.multi_agent import MultiAgentResumeEngine
from allbrain.models.entities import Event
from allbrain.models.schemas import EventRead
from allbrain.server.tools.projections import _cap_conflict_view, apply_canonical_task_view
from allbrain.server.tools.snapshots import resume_project_impl
from allbrain.storage.database import open_write_session
from tests._helpers import make_context


def _event(index: int, created_at: datetime, *, agent_id: str, file_path: str | None = None) -> EventRead:
    return EventRead(
        id=str(uuid4()),
        project_id=1,
        session_id=1,
        type="file_modified",
        source="test",
        file_path=file_path,
        payload={"file_path": file_path} if file_path else {},
        task_hint=None,
        agent_id=agent_id,
        importance=1,
        created_at=created_at,
        payload_version=current_payload_version(),
        stream_position=index,
    )


def _conflict(file_path: str, at: datetime, evidence: tuple[str, str]) -> dict[str, object]:
    return {"level": "L1", "file": file_path, "at": at.isoformat(), "evidence_event_ids": list(evidence)}


def test_conflict_detector_records_time_of_newer_event() -> None:
    older_at = datetime(2026, 1, 1, tzinfo=UTC)
    newer_at = older_at + timedelta(seconds=20)
    conflicts = ConflictDetector().detect(
        [
            _event(0, older_at, agent_id="a", file_path="shared.py"),
            _event(1, newer_at, agent_id="b", file_path="shared.py"),
        ]
    )

    assert conflicts[0]["at"] == newer_at.isoformat()


def test_decision_uses_newest_conflict_within_24_hours_only() -> None:
    now = datetime(2026, 1, 2, 12, tzinfo=UTC)
    old = _conflict("old.py", now - timedelta(hours=30), ("e0", "e1"))
    recent = _conflict("recent.py", now - timedelta(hours=12), ("e2", "e3"))
    newest = _conflict("newest.py", now - timedelta(hours=1), ("e4", "e5"))
    resolved = [{"conflict": item, "status": "needs_review"} for item in (old, recent, newest)]

    decision = MultiAgentResumeEngine._decision_view(
        None,
        global_state={"next_step": "continue work"},
        conflicts=[old, recent, newest],
        resolved=resolved,
        newest_event_at=now,
    )

    assert decision["next_step"] == "resolve conflict in newest.py"
    assert decision["required_action"] == "manual_conflict_review"

    boundary = _conflict("boundary.py", now - timedelta(hours=24), ("e6", "e7"))
    outside = _conflict("outside.py", now - timedelta(hours=24, seconds=1), ("e8", "e9"))
    boundary_decision = MultiAgentResumeEngine._decision_view(
        None,
        global_state={"next_step": "continue work"},
        conflicts=[boundary],
        resolved=[{"conflict": boundary, "status": "needs_review"}],
        newest_event_at=now,
    )
    outside_decision = MultiAgentResumeEngine._decision_view(
        None,
        global_state={"next_step": "continue work"},
        conflicts=[outside],
        resolved=[{"conflict": outside, "status": "needs_review"}],
        newest_event_at=now,
    )
    assert boundary_decision["next_step"] == "resolve conflict in boundary.py"
    assert outside_decision["next_step"] == "continue work"


def test_canonical_task_view_keeps_only_recent_conflict_next_step_and_fills_resume_point() -> None:
    task_view = {
        "tasks": {
            "t1": {
                "task_id": "t1",
                "goal": "ship release | next: run tests",
                "status": "started",
                "owner": "agent-a",
            }
        },
        "open_task_ids": ["t1"],
        "completed_task_ids": [],
        "deleted_task_ids": [],
    }
    recent = apply_canonical_task_view(
        {
            "next_step": "resolve conflict in shared.py",
            "decision_view": {"next_step": "resolve conflict in shared.py", "required_action": "resolve_conflict"},
            "conflict_view": {"count": 1},
        },
        task_view,
        {},
    )
    old = apply_canonical_task_view(
        {
            "next_step": "resolve conflict in old.py",
            "decision_view": {"next_step": "continue work", "required_action": "continue"},
            "conflict_view": {"count": 1},
        },
        task_view,
        {},
    )
    recoverable = apply_canonical_task_view(
        {"decision_view": {"next_step": "review failure", "required_action": "none"}},
        {
            "tasks": {"failed": {"task_id": "failed", "goal": "recover work", "status": "failed"}},
            "open_task_ids": [],
            "completed_task_ids": [],
            "deleted_task_ids": [],
        },
        {},
    )

    assert recent["next_step"] == "resolve conflict in shared.py"
    assert recent["resume_point"]["task_id"] == "t1"
    assert old["next_step"] == "continue task t1"
    assert old["resume_point"]["task_id"] == "t1"
    assert recoverable["resume_point"]["task_id"] == "failed"


def test_slim_conflict_view_keeps_newest_ten() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    conflicts = [
        {"at": (start + timedelta(hours=index)).isoformat(), "file": f"file-{index}.py"}
        for index in reversed(range(12))
    ]

    capped = _cap_conflict_view({"conflicts": conflicts, "count": 12})

    assert [item["file"] for item in capped["conflicts"]] == [f"file-{index}.py" for index in range(2, 12)]
    assert capped["truncated"] is True
    assert capped["total_conflicts"] == 12


def test_old_conflict_does_not_hide_task_resume_point(tmp_path) -> None:
    context = make_context(tmp_path, auto_snapshot_threshold=10**6)

    def append(event_type: str, payload: dict[str, object], agent_id: str, file_path: str | None = None):
        return context.repository.append_event(
            project_path=context.project_path,
            session_id=context.active_session_id,
            type=event_type,
            payload=payload,
            source="test",
            agent_id=agent_id,
            file_path=file_path,
        )

    append("file_modified", {"file_path": "shared.py"}, "agent-a", "shared.py")
    append("file_modified", {"file_path": "shared.py"}, "agent-b", "shared.py")
    with open_write_session(context.repository.engine) as db:
        for event in db.exec(select(Event).where(Event.type == "file_modified")).all():
            event.created_at -= timedelta(days=120)
            db.add(event)
        db.commit()
    append("task_started", {"task_id": "t1", "goal": "ship release | next: run tests"}, "agent-a")

    resumed = resume_project_impl(context, include_git=False, use_snapshot=False)

    assert resumed.ok and resumed.data is not None
    assert resumed.data["conflict_count"] == 1
    assert resumed.data["resume_point"]["task_id"] == "t1"
    assert resumed.data["next_step"] == "continue task t1"
