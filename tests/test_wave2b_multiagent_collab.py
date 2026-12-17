"""Wave 2B tests: unified task<->queue state machine, collaboration tools, and conflict/contradiction scoping."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlmodel import select

from allbrain.domains.analysis.contradiction.detector import ContradictionDetector
from allbrain.domains.collaboration.conflict.detector import ConflictDetector
from allbrain.domains.memory.resume import ResumeEngine
from allbrain.domains.reasoning.intent.models import Intent
from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord, WorkerLeaseRecord, utc_now
from allbrain.models.schemas import EventRead, ToolResult
from allbrain.orchestrator.task_state import TaskStateReducer
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.collaboration import (
    ack_message_impl,
    claim_paths_impl,
    list_approvals_impl,
    list_locks_impl,
    read_inbox_impl,
    release_paths_impl,
    request_approval_impl,
    resolve_approval_impl,
    send_message_impl,
    wait_for_events_impl,
)
from allbrain.server.tools.collaboration import (
    register_tools as register_collaboration_tools,
)
from allbrain.server.tools.conflicts import resolve_conflicts_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.intents import detect_contradictions_impl
from allbrain.server.tools.queue import (
    claim_task_impl,
    complete_task_impl,
    fail_task_impl,
    renew_task_lease_impl,
)
from allbrain.server.tools.snapshots import resume_project_impl
from allbrain.server.tools.tasks import (
    add_task_dependency_impl,
    assign_task_impl,
    create_task_impl,
    get_task_graph_impl,
    handoff_task_impl,
)
from allbrain.server.tools.tasks import (
    register_tools as register_task_tools,
)
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context, make_context_from_repo, make_repo


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, fn):
        self.tools[fn.__name__] = fn
        return fn


def _data(result: ToolResult) -> dict[str, Any]:
    assert result.ok, result.error
    assert result.data is not None
    return result.data


def _event_read(
    event_id: str,
    event_type: str,
    *,
    agent_id: str = "codex",
    session_id: int = 1,
    file_path: str | None = None,
    payload: dict[str, Any] | None = None,
    task_hint: str | None = None,
    created_at: datetime | None = None,
) -> EventRead:
    return EventRead(
        id=event_id,
        project_id=1,
        session_id=session_id,
        agent_id=agent_id,
        type=event_type,
        source="test",
        file_path=file_path,
        payload=payload or {},
        task_hint=task_hint,
        importance=None,
        created_at=created_at or datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC),
    )


# ── 1. Unified Task <-> Queue State Machine ──────────────────────────────────


def test_shared_pool_any_and_claim_updates_task_graph(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    planner = make_context_from_repo(repo, project_root, "antigravity")
    worker = make_context_from_repo(repo, project_root, "claude-code")

    created = _data(
        create_task_impl(
            planner,
            task_id="task-pool-1",
            goal="Implement shared pool claim",
            agent_id="any",
            enqueue=True,
            priority=4,
        )
    )
    assert created["queue"]["agent_id"] == "any"

    assert claim_task_impl(worker, include_shared_pool=False).data is None
    claimed = _data(claim_task_impl(worker))
    assert claimed["task_id"] == "task-pool-1"
    assert claimed["agent_id"] == "claude-code"

    graph = _data(get_task_graph_impl(planner))
    task_entry = graph["task_view"]["tasks"]["task-pool-1"]
    assert task_entry["status"] == "in_progress"
    assert task_entry["owner"] == "claude-code"

    completed = _data(
        complete_task_impl(
            worker,
            queue_item_id=claimed["queue_item_id"],
            lease_id=claimed["lease_id"],
            output="done",
        )
    )
    assert completed["state"] == "completed"
    graph_after = _data(get_task_graph_impl(planner))
    assert graph_after["task_view"]["tasks"]["task-pool-1"]["status"] == "completed"


def test_queue_claim_orders_by_priority_desc_then_fifo_and_respects_dependencies(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex", auto_snapshot_threshold=10_000)

    assert create_task_impl(context, task_id="t-low", goal="Low priority", priority=1, enqueue=True).ok
    assert create_task_impl(context, task_id="t-high-1", goal="High first", priority=5, enqueue=True).ok
    assert create_task_impl(context, task_id="t-high-2", goal="High second", priority=5, enqueue=True).ok
    assert create_task_impl(context, task_id="t-dep", goal="Blocked by t-low", priority=5, enqueue=True).ok
    assert add_task_dependency_impl(context, task_id="t-dep", depends_on="t-low").ok

    c1 = _data(claim_task_impl(context))
    c2 = _data(claim_task_impl(context))
    c3 = _data(claim_task_impl(context))
    c4 = claim_task_impl(context)

    assert [c1["task_id"], c2["task_id"], c3["task_id"]] == ["t-high-1", "t-high-2", "t-low"]
    assert c4.data is None

    # Complete t-low -> t-dep becomes claimable.
    assert complete_task_impl(
        context,
        queue_item_id=c3["queue_item_id"],
        lease_id=c3["lease_id"],
        output="finished prereq",
    ).ok
    c5 = _data(claim_task_impl(context))
    assert c5["task_id"] == "t-dep"


def test_quarantined_completion_does_not_unblock_dependent_task(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex", auto_snapshot_threshold=10_000)
    assert create_task_impl(context, task_id="t-base", goal="Base", priority=2, enqueue=True).ok
    assert create_task_impl(context, task_id="t-next", goal="Next", priority=5, enqueue=True).ok
    assert add_task_dependency_impl(context, task_id="t-next", depends_on="t-base").ok

    # Inject a quarantined completion for t-base.
    context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session_id or 0,
        type=EventType.TASK_COMPLETED.value,
        source="test",
        payload={"task_id": "t-base", "_meta": {"quarantined": True}},
    )
    claimed = _data(claim_task_impl(context))
    assert claimed["task_id"] == "t-base"


def test_rescue_expired_allows_cross_agent_rescue_without_stealing_fresh(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    ctx_a = make_context_from_repo(repo, project_root, "agent-a", server_instance_id="inst-a")
    ctx_b = make_context_from_repo(repo, project_root, "agent-b", server_instance_id="inst-b")

    assert create_task_impl(ctx_a, task_id="t-fresh", goal="Fresh", agent_id="agent-a", enqueue=True).ok
    # Fresh item owned by agent-a (attempts == 0) must never be stolen by agent-b.
    assert claim_task_impl(ctx_b, rescue_expired=True).data is None

    claimed_a = _data(claim_task_impl(ctx_a))
    with open_write_session(repo.engine) as db:
        row = db.get(QueueItemRecord, claimed_a["queue_item_id"])
        assert row is not None
        row.lease_expires_at = utc_now() - timedelta(seconds=10)
        db.add(row)

    assert claim_task_impl(ctx_b, rescue_expired=False).data is None
    rescued = _data(claim_task_impl(ctx_b, rescue_expired=True))
    assert rescued["task_id"] == "t-fresh"
    assert rescued["agent_id"] == "agent-b"
    assert rescued["attempts"] == 2


def test_restart_resilient_lease_allows_same_agent_new_instance_and_rejects_others(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    ctx_1 = make_context_from_repo(repo, project_root, "codex", server_instance_id="inst-1")
    assert create_task_impl(ctx_1, task_id="t-restart", goal="Survive restart", enqueue=True).ok
    claimed = _data(claim_task_impl(ctx_1))
    qid = claimed["queue_item_id"]
    lid = claimed["lease_id"]

    # Simulate server restart: new BrainContext, new server_instance_id, same agent_name.
    ctx_2 = make_context_from_repo(repo, project_root, "codex", server_instance_id="inst-2")
    renewed = renew_task_lease_impl(ctx_2, queue_item_id=qid, lease_id=lid, lease_ttl_seconds=180)
    assert renewed.ok

    # Different agent must still be rejected even with the valid lease_id.
    ctx_other = make_context_from_repo(repo, project_root, "claude", server_instance_id="inst-3")
    rejected = complete_task_impl(ctx_other, queue_item_id=qid, lease_id=lid, output="hijack")
    assert not rejected.ok

    # Wrong lease_id on same agent must still be rejected.
    wrong_lease = complete_task_impl(ctx_2, queue_item_id=qid, lease_id="wrong-lease-id", output="bad")
    assert not wrong_lease.ok

    # Restarted same agent can also fail(requeue=True) and re-claim/complete cleanly.
    failed = _data(fail_task_impl(ctx_2, queue_item_id=qid, lease_id=lid, reason="retry after restart", requeue=True))
    assert failed["state"] == "queued"
    reclaimed = _data(claim_task_impl(ctx_2))
    completed = _data(
        complete_task_impl(
            ctx_2, queue_item_id=reclaimed["queue_item_id"], lease_id=reclaimed["lease_id"], output="done"
        )
    )
    assert completed["state"] == "completed"


def test_task_state_reducer_marks_lease_acquired_in_progress() -> None:
    events = [
        _event_read("1", EventType.TASK_CREATED.value, payload={"task_id": "t1", "goal": "Build"}),
        _event_read(
            "2",
            EventType.LEASE_ACQUIRED.value,
            agent_id="gemini",
            payload={"task_id": "t1", "agent_id": "gemini", "queue_item_id": "q1", "lease_id": "l1"},
        ),
    ]
    state = TaskStateReducer().build(events)
    assert state["tasks"]["t1"]["status"] == "in_progress"
    assert state["tasks"]["t1"]["owner"] == "gemini"


def test_handoff_structured_fields_reassigns_queue_and_discovers_active_peers(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    ctx_a = make_context_from_repo(repo, project_root, "antigravity", server_instance_id="inst-a")
    ctx_g = make_context_from_repo(repo, project_root, "gemini", server_instance_id="inst-g")

    assert QueueCoordinator(ctx_a).reassign_task_queue_item("missing-task", "gemini", enqueue_if_missing=False) is None
    assert create_task_impl(
        ctx_a,
        task_id="t-handoff",
        goal="Handoff feature",
        agent_id="antigravity",
        enqueue=True,
    ).ok
    claimed = _data(claim_task_impl(ctx_a))
    old_lease_id = claimed["lease_id"]

    # to_agent=None discovers active project peer "gemini" rather than defaulting to "codex".
    handed = _data(
        handoff_task_impl(
            ctx_a,
            task_id="t-handoff",
            from_agent="antigravity",
            to_agent=None,
            reason="peer review needed",
            modified_files=["src/allbrain/server/queueing.py"],
            commit_sha="deadbeef",
            verification_commands=["pytest -p no:cacheprovider -q"],
            open_questions=["TTL upper bound?"],
            invariants=["Preserve lease exclusivity"],
        )
    )
    assert handed["handoff"]["to_agent"] == "gemini"
    handoff_payload = handed["handoff_event"]["payload"]
    assert handoff_payload["modified_files"] == ["src/allbrain/server/queueing.py"]
    assert handoff_payload["commit_sha"] == "deadbeef"
    assert handoff_payload["verification_commands"] == ["pytest -p no:cacheprovider -q"]
    assert handoff_payload["open_questions"] == ["TTL upper bound?"]
    assert handoff_payload["invariants"] == ["Preserve lease exclusivity"]
    assert handed["queue"]["state"] == "queued"
    assert handed["queue"]["agent_id"] == "gemini"

    with open_session(repo.engine) as db:
        old_lease = db.get(WorkerLeaseRecord, old_lease_id)
        assert old_lease is not None
        assert old_lease.state == "released"

    claimed_g = _data(claim_task_impl(ctx_g))
    assert claimed_g["task_id"] == "t-handoff"
    assert claimed_g["payload"]["metadata"]["commit_sha"] == "deadbeef"
    assert claimed_g["payload"]["metadata"]["modified_files"] == ["src/allbrain/server/queueing.py"]

    # assign_task(agent_id=None) also discovers active project peers.
    assert create_task_impl(ctx_a, task_id="t-assign", goal="Peer assignment").ok
    assigned = _data(assign_task_impl(ctx_a, task_id="t-assign"))
    assert assigned["assignment"]["agent_id"] in {"antigravity", "gemini"}


def test_tasks_docstring_no_longer_references_get_workflow_graph(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    mcp = _FakeMCP()
    register_task_tools(mcp, context)
    doc = mcp.tools["get_task_graph"].__doc__ or ""
    assert "get_workflow_graph" not in doc
    assert 'workflow_info(view="graph")' in doc


def test_state_machine_tracks_task_created_and_clears_completed_task_failures(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex", auto_snapshot_threshold=10_000)
    assert create_task_impl(context, task_id="t-retry", goal="Recoverable task", enqueue=True).ok

    resumed_open = _data(resume_project_impl(context, detail="full", include_git=False, use_snapshot=False))
    assert "Recoverable task" in resumed_open["open_tasks"]

    claimed = _data(claim_task_impl(context))
    assert fail_task_impl(
        context,
        queue_item_id=claimed["queue_item_id"],
        lease_id=claimed["lease_id"],
        reason="transient error",
        requeue=True,
    ).ok

    resumed_failed = _data(resume_project_impl(context, detail="full", include_git=False, use_snapshot=False))
    assert resumed_failed["failures"]
    assert resumed_failed["next_step"] == "Investigate the latest failure"

    reclaimed = _data(claim_task_impl(context))
    assert complete_task_impl(
        context,
        queue_item_id=reclaimed["queue_item_id"],
        lease_id=reclaimed["lease_id"],
        output="succeeded on retry",
    ).ok

    resumed_done = _data(resume_project_impl(context, detail="full", include_git=False, use_snapshot=False))
    assert resumed_done["open_tasks"] == []
    assert resumed_done["failures"] == []
    assert resumed_done["next_step"] == "Start next task"


def test_state_machine_preserves_unrelated_failure_when_other_task_completes() -> None:
    events = [
        _event_read("1", EventType.TASK_CREATED.value, payload={"task_id": "t1", "goal": "Task 1"}),
        _event_read("2", EventType.TASK_FAILED.value, payload={"task_id": "t1", "reason": "boom"}),
        _event_read("3", EventType.FAILURE.value, payload={"error": "unscoped infra failure"}),
        _event_read("4", EventType.TASK_COMPLETED.value, payload={"task_id": "t1"}),
    ]
    resumed = ResumeEngine().resume(events=events, project_path=".", include_git=False)
    assert resumed["failures"] == [{"error": "unscoped infra failure"}]
    assert resumed["next_step"] == "Investigate the latest failure"


# ── 2. Collaboration MCP Tools ───────────────────────────────────────────────


def test_collaboration_tools_registration_and_end_to_end_flows(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    alice = make_context_from_repo(repo, project_root, "alice")
    bob = make_context_from_repo(repo, project_root, "bob")

    mcp = _FakeMCP()
    register_collaboration_tools(mcp, alice)
    expected_tools = {
        "claim_paths",
        "release_paths",
        "list_locks",
        "send_message",
        "read_inbox",
        "ack_message",
        "wait_for_events",
        "request_approval",
        "resolve_approval",
        "list_approvals",
    }
    assert set(mcp.tools) == expected_tools

    # Path locks
    lock_a = _data(claim_paths_impl(alice, paths=["src/auth/login.py"], task_id="t1", reason="editing"))
    assert len(lock_a["acquired"]) == 1 and lock_a["conflicts"] == []
    lock_b = _data(claim_paths_impl(bob, paths=["src/auth/"], task_id="t2"))
    assert len(lock_b["conflicts"]) == 1
    assert lock_b["conflicts"][0]["held_by"] == "alice"

    listed_locks = _data(list_locks_impl(bob, path_prefix="src/auth"))
    assert listed_locks["count"] == 1

    released = _data(release_paths_impl(alice, lock_ids=[lock_a["acquired"][0]["id"]]))
    assert released["released_count"] == 1
    assert _data(claim_paths_impl(bob, paths=["src/auth/"]))["conflicts"] == []

    # Messaging, broadcast, & ack
    msg = _data(
        send_message_impl(
            alice,
            to_agent="bob",
            body="Please review auth.py",
            subject="Review",
            channel="review",
            thread_id="thr-1",
            task_id="t1",
            requires_ack=True,
        )
    )
    _data(send_message_impl(alice, to_agent="*", body="Deploy freeze active", channel="broadcast"))
    inbox = _data(read_inbox_impl(bob, unread_only=True, channel="review", thread_id="thr-1", mark_read=True))
    assert inbox["count"] == 1
    assert _data(read_inbox_impl(bob, unread_only=True, channel="review"))["count"] == 0
    assert _data(read_inbox_impl(bob, unread_only=True))["count"] == 1  # broadcast message
    acked = _data(ack_message_impl(bob, message_id=msg["id"]))
    assert acked["acked_at"] is not None
    assert not ack_message_impl(alice, message_id=msg["id"]).ok

    # wait_for_events (timeout and immediate match)
    timed_out = _data(wait_for_events_impl(bob, timeout_seconds=0.05))
    assert timed_out["timed_out"] is True
    pos = timed_out["last_position"]
    save_event_impl(alice, type="task_created", payload={"task_id": "t-wait", "goal": "Wake up"})
    matched = _data(
        wait_for_events_impl(bob, since_position=pos, types=["task_created"], task_id="t-wait", timeout_seconds=0.5)
    )
    assert matched["timed_out"] is False
    assert len(matched["events"]) == 1

    # Approvals (approve + reject + validation)
    req = _data(request_approval_impl(alice, action="drop_index", summary="Drop legacy index", task_id="t1"))
    assert req["status"] == "pending"
    assert _data(list_approvals_impl(bob, status="pending"))["count"] == 1
    resolved = _data(resolve_approval_impl(bob, approval_id=req["id"], decision="approved", comment="LGTM"))
    assert resolved["status"] == "approved"
    assert not resolve_approval_impl(bob, approval_id=req["id"], decision="rejected").ok
    req2 = _data(request_approval_impl(alice, action="force_push", summary="Force push"))
    rejected = _data(resolve_approval_impl(bob, approval_id=req2["id"], decision="rejected", comment="Unsafe"))
    assert rejected["status"] == "rejected"
    assert _data(list_approvals_impl(bob, status=None))["count"] == 2
    bad_decision = resolve_approval_impl(bob, approval_id="missing", decision="invalid")
    assert not bad_decision.ok and bad_decision.error_code == "validation_error"


# ── 3. Spurious Conflicts, Contradictions & Persisted Resolution ─────────────


def test_conflict_detector_ignores_sequential_completed_tasks_and_keeps_concurrent() -> None:
    base_ts = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    sequential_events = [
        _event_read(
            "1",
            EventType.TASK_STARTED.value,
            agent_id="claude",
            session_id=1,
            payload={"task_id": "queue-v1"},
            created_at=base_ts,
        ),
        _event_read(
            "2",
            EventType.FILE_MODIFIED.value,
            agent_id="claude",
            session_id=1,
            file_path="queue.py",
            created_at=base_ts + timedelta(seconds=5),
        ),
        _event_read(
            "3",
            EventType.TASK_COMPLETED.value,
            agent_id="claude",
            session_id=1,
            payload={"task_id": "queue-v1"},
            created_at=base_ts + timedelta(seconds=10),
        ),
        _event_read(
            "4",
            EventType.TASK_STARTED.value,
            agent_id="codex",
            session_id=2,
            payload={"task_id": "queue-v2"},
            created_at=base_ts + timedelta(seconds=15),
        ),
        _event_read(
            "5",
            EventType.FILE_MODIFIED.value,
            agent_id="codex",
            session_id=2,
            file_path="queue.py",
            created_at=base_ts + timedelta(seconds=20),
        ),
        _event_read(
            "6",
            EventType.TASK_COMPLETED.value,
            agent_id="codex",
            session_id=2,
            payload={"task_id": "queue-v2"},
            created_at=base_ts + timedelta(seconds=25),
        ),
    ]
    assert ConflictDetector().detect(sequential_events) == []

    sequential_sessions = [
        _event_read("s1", EventType.FILE_MODIFIED.value, agent_id="claude", session_id=1, file_path="app.py"),
        _event_read("s2", EventType.SESSION_SUMMARY.value, agent_id="claude", session_id=1),
        _event_read("s3", EventType.FILE_MODIFIED.value, agent_id="codex", session_id=2, file_path="app.py"),
    ]
    assert ConflictDetector().detect(sequential_sessions) == []

    concurrent_events = [
        _event_read(
            "1",
            EventType.TASK_STARTED.value,
            agent_id="claude",
            session_id=1,
            payload={"task_id": "queue-v1"},
            created_at=base_ts,
        ),
        _event_read(
            "2",
            EventType.TASK_STARTED.value,
            agent_id="codex",
            session_id=2,
            payload={"task_id": "queue-v2"},
            created_at=base_ts + timedelta(seconds=2),
        ),
        _event_read(
            "3",
            EventType.FILE_MODIFIED.value,
            agent_id="claude",
            session_id=1,
            file_path="queue.py",
            created_at=base_ts + timedelta(seconds=4),
        ),
        _event_read(
            "4",
            EventType.FILE_MODIFIED.value,
            agent_id="codex",
            session_id=2,
            file_path="queue.py",
            created_at=base_ts + timedelta(seconds=6),
        ),
        _event_read(
            "5",
            EventType.TASK_COMPLETED.value,
            agent_id="claude",
            session_id=1,
            payload={"task_id": "queue-v1"},
            created_at=base_ts + timedelta(seconds=10),
        ),
    ]
    conflicts = ConflictDetector().detect(concurrent_events)
    assert len(conflicts) == 1
    assert conflicts[0]["level"] == "L1"
    assert conflicts[0]["file"] == "queue.py"


def test_contradiction_detector_ignores_stale_file_modified_and_completed_intents() -> None:
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    stale_edit = Intent(
        intent_id="i_old",
        agent_id="codex",
        goal="file modification",
        sub_goal="file_modified",
        status="active",
        related_files=["queue.py"],
        confidence=0.5,
        source_event_id="e_old",
        created_at=now - timedelta(days=30),
    )
    stale_completed = Intent(
        intent_id="i_done",
        agent_id="opencode",
        goal="Old queue refactor",
        sub_goal="task_started",
        status="completed",
        related_files=["queue.py"],
        confidence=0.8,
        source_event_id="e_done",
        created_at=now - timedelta(days=30),
    )
    active_task = Intent(
        intent_id="i_new",
        agent_id="claude",
        goal="Implement shared pool",
        sub_goal="task_started",
        status="active",
        related_files=["queue.py"],
        confidence=0.7,
        source_event_id="e_new",
        created_at=now,
    )
    assert ContradictionDetector().detect([stale_edit, stale_completed, active_task]) == []
    assert len(ContradictionDetector().detect([stale_edit, active_task], max_age_hours=None)) == 1


def test_sequential_completed_queue_tasks_emit_zero_contradictions(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    ctx_a = make_context_from_repo(repo, project_root, "claude")
    ctx_b = make_context_from_repo(repo, project_root, "antigravity")

    assert create_task_impl(ctx_a, task_id="t-v1", goal="Setup queue backend", agent_id="claude", enqueue=True).ok
    c1 = _data(claim_task_impl(ctx_a))
    assert save_event_impl(
        ctx_a,
        type="file_modified",
        file_path="src/queue/config.py",
        payload={"task_id": "t-v1", "change_kind": "edit"},
    ).ok
    assert complete_task_impl(ctx_a, queue_item_id=c1["queue_item_id"], lease_id=c1["lease_id"], output="v1 done").ok

    assert create_task_impl(
        ctx_b, task_id="t-v2", goal="Migrate queue backend to SQLite", agent_id="antigravity", enqueue=True
    ).ok
    c2 = _data(claim_task_impl(ctx_b))
    assert save_event_impl(
        ctx_b,
        type="file_modified",
        file_path="src/queue/config.py",
        payload={"task_id": "t-v2", "change_kind": "edit"},
    ).ok
    assert complete_task_impl(ctx_b, queue_item_id=c2["queue_item_id"], lease_id=c2["lease_id"], output="v2 done").ok

    contradictions = _data(detect_contradictions_impl(ctx_b))
    assert contradictions["count"] == 0
    assert contradictions["contradictions"] == []


def test_resolve_conflicts_persist_flag(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    ctx_a = make_context_from_repo(repo, project_root, "agent-a")
    ctx_b = make_context_from_repo(repo, project_root, "agent-b")
    save_event_impl(ctx_a, type="file_modified", payload={}, file_path="shared.py")
    save_event_impl(ctx_b, type="file_modified", payload={}, file_path="shared.py")

    ro = _data(resolve_conflicts_impl(ctx_a))
    assert ro["count"] == 1
    assert "persisted" not in ro
    assert repo.list_events(project_path=project_root, type="conflict_resolved", limit=50) == []

    persisted = _data(resolve_conflicts_impl(ctx_a, persist=True))
    assert persisted["persisted"] is True
    assert persisted["count"] == 1
    saved = repo.list_events(project_path=project_root, type="conflict_resolved", limit=50)
    assert len(saved) == 1
    assert saved[0].id == persisted["event_id"]
    assert saved[0].payload["count"] == 1
