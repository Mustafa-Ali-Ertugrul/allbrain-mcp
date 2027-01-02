import random
from datetime import UTC, datetime, timezone

from allbrain.core import StateEngine
from allbrain.domains.memory.resume import ResumeEngine
from allbrain.models.schemas import EventRead


def make_event(
    event_id: str,
    type: str,
    payload: dict,
    file_path: str | None = None,
) -> EventRead:
    return EventRead(
        id=event_id,
        project_id=1,
        session_id=1,
        type=type,
        source="test",
        file_path=file_path,
        payload=payload,
        task_hint=None,
        importance=None,
        created_at=datetime.now(UTC),
    )


def test_state_engine_keeps_tool_usage_without_mutating_task_state() -> None:
    events = [
        make_event("1", "task_started", {"task": "JWT Refactor"}),
        make_event("2", "tool_call", {"tool_name": "list_events", "tool_args": {}, "timestamp": "now"}),
        make_event("3", "file_modified", {}, file_path="auth.py"),
    ]

    state = StateEngine().build_state({"events": events, "git": {}})

    assert state["open_tasks"] == ["JWT Refactor"]
    assert state["working_files"] == ["auth.py"]
    assert state["tool_usage"][0]["event_id"] == "2"
    assert state["last_event_id"] == "3"


def test_resume_engine_scores_failure_over_file_fallback() -> None:
    events = [
        make_event("1", "file_modified", {}, file_path="auth.py"),
        make_event("2", "failure", {"error": "Redis limiter failed"}),
    ]

    result = ResumeEngine().resume(events=events, project_path=".", include_git=False)

    assert result["next_step"] == "Investigate the latest failure"


def test_quality_gate_state_machine_integrity_restart_same_task() -> None:
    events = [
        make_event("1", "task_started", {"task": "JWT Refactor"}),
        make_event("2", "task_completed", {"task": "JWT Refactor"}),
        make_event("3", "task_started", {"task": "JWT Refactor"}),
    ]

    result = ResumeEngine().resume(events=events, project_path=".", include_git=False)

    assert result["open_tasks"] == ["JWT Refactor"]
    assert result["completed"] == ["JWT Refactor"]
    assert result["next_step"] == "Continue task: JWT Refactor"


def test_quality_gate_next_step_scores_blocker_over_all_other_signals() -> None:
    events = [
        make_event("1", "task_started", {"task": "Update middleware"}),
        make_event("2", "file_modified", {}, file_path="middleware.py"),
        make_event("3", "failure", {"error": "Redis limiter failed"}),
        make_event("4", "task_blocked", {"reason": "Redis unavailable"}),
    ]

    result = ResumeEngine().resume(events=events, project_path=".", include_git=False)

    assert result["next_step"] == "Resolve blockers first"
    assert result["open_tasks"] == ["Update middleware"]
    assert result["working_files"] == ["middleware.py"]
    assert result["failures"] == [{"error": "Redis limiter failed"}]
    assert result["blocked"] == [{"reason": "Redis unavailable"}]


def test_apply_events_uses_explicit_merge_strategy() -> None:
    base = {
        "goal": "Base goal",
        "working_files": ["auth.py"],
        "open_tasks": ["Old task"],
        "completed_tasks": ["Done task"],
        "blocked": [{"reason": "old"}],
        "failures": [{"error": "old"}],
        "tool_usage": [{"tool_name": "old"}],
        "last_event_id": "1",
        "last_working_file": "auth.py",
        "event_count": 10,
        "git": {},
    }
    events = [
        make_event("2", "task_started", {"task": "New task"}),
        make_event("3", "file_modified", {}, file_path="auth.py"),
        make_event("4", "file_modified", {}, file_path="middleware.py"),
        make_event("5", "failure", {"error": "new"}),
    ]

    state = StateEngine().apply_events(base, events, git={})

    assert state["working_files"] == ["auth.py", "middleware.py"]
    assert state["open_tasks"] == ["Old task", "New task"]
    assert state["completed_tasks"] == ["Done task"]
    assert state["failures"] == [{"error": "old"}, {"error": "new"}]
    assert state["event_count"] == 14


def test_state_machine_idempotent_under_duplicated_events() -> None:
    from allbrain.core.state_machine import StateMachine

    failure_event = make_event("evt-fail-1", "failure", {"error": "boom"})
    tool_event = make_event("evt-tool-1", "tool_call", {"tool_name": "search", "tool_args": {}, "timestamp": "t0"})

    machine = StateMachine()
    machine.apply(failure_event)
    machine.apply(tool_event)
    machine.apply(failure_event)
    machine.apply(tool_event)

    state = machine.get_state()
    assert len(state.failures) == 1
    assert len(state.tool_usage) == 1
    assert state.tool_usage[0]["event_id"] == "evt-tool-1"


def test_state_machine_tolerates_unknown_event_type() -> None:
    from allbrain.core import StateEngine

    unknown_event = make_event("evt-future-1", "future_unknown_event", {})

    state = StateEngine().build_state({"events": [unknown_event], "git": {}})

    assert state["last_event_id"] == "evt-future-1"
    assert state["open_tasks"] == []
    assert state["completed_tasks"] == []
    assert state["failures"] == []
    assert state["blocked"] == []


def test_state_machine_drops_deleted_task_from_open_tasks() -> None:
    events = [
        make_event("1", "task_updated", {"task_id": "smoke-1", "goal": "Smoke test task"}),
        make_event("2", "task_deleted", {"task_id": "smoke-1", "reason": "cleanup"}),
    ]

    state = StateEngine().build_state({"events": events, "git": {}})

    assert state["open_tasks"] == []
    assert state["completed_tasks"] == []


def test_state_machine_label_only_completion_closes_task_opened_by_id() -> None:
    events = [
        make_event("1", "task_updated", {"task_id": "smoke-1", "goal": "Smoke test task"}),
        make_event("2", "task_completed", {"task": "Smoke test task", "status": "completed"}),
    ]

    state = StateEngine().build_state({"events": events, "git": {}})

    assert state["open_tasks"] == []
    assert state["completed_tasks"] == ["Smoke test task"]


def test_reducer_7_2_snapshots_are_rebuilt() -> None:
    from allbrain.snapshot.versions import COMPRESSION_VERSION, SNAPSHOT_SCHEMA_VERSION, is_compatible

    stale = {"snapshot_schema_version": SNAPSHOT_SCHEMA_VERSION, "reducer_version": "7.2"}
    stale["compression_version"] = COMPRESSION_VERSION

    assert not is_compatible(stale)


def test_finished_or_restarted_task_is_no_longer_blocked() -> None:
    blocked = [
        make_event("1", "task_started", {"task_id": "t1", "goal": "Wait"}),
        make_event("2", "task_blocked", {"task_id": "t1", "reason": "API down"}),
        make_event("3", "task_started", {"task_id": "t2", "goal": "Other"}),
        make_event("4", "task_blocked", {"task_id": "t2", "reason": "review"}),
    ]
    for end_type in (
        "task_completed",
        "task_deleted",
        "task_started",
        "task_failed",
        "task_assigned",
        "task_requeued",
        "lease_acquired",
        "lease_expired",
    ):
        events = [*blocked, make_event("5", end_type, {"task_id": "t1"})]
        state = StateEngine().build_state({"events": events, "git": {}})
        assert state["blocked"] == [{"task_id": "t2", "reason": "review"}], end_type


def test_state_from_any_snapshot_equals_a_full_replay() -> None:
    chooser = random.Random(7)
    kinds = ("task_started", "task_completed", "task_failed", "task_blocked", "file_modified", "tool_call", "goal_set")
    for _ in range(60):
        events = []
        for index in range(25):
            task = f"t{chooser.randrange(4)}"
            # Half of the tasks are known by label only, as older clients saved them.
            payload = {"task_id": task} if task in ("t0", "t1") else {"task": f"Label {task}"}
            events.append(
                make_event(
                    f"{index:03}", chooser.choice(kinds), payload | {"error": str(index)}, file_path=f"{task}.py"
                )
            )
        full = StateEngine().build_state({"events": events, "git": {}})
        cut = chooser.randrange(1, 25)
        snapshot = StateEngine().build_state({"events": events[:cut], "git": {}})
        assert StateEngine().apply_events(snapshot, events[cut:]) == full
