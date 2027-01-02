"""Arguments the database cannot hold, and stored values of the wrong type, must not end in an internal error."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client

from allbrain.domains.analysis.contradiction.detector import ContradictionDetector
from allbrain.domains.collaboration.conflict.detector import MAX_CONFLICTS, ConflictDetector
from allbrain.domains.memory.replay.event_replay_engine import EventReplayEngine
from allbrain.domains.reasoning.intent.extractor import IntentExtractor
from allbrain.domains.reasoning.intent.models import Intent
from allbrain.events import EventType
from allbrain.models.entities import Session
from allbrain.models.schemas import EventRead
from allbrain.models.session_summary import build_session_summary
from allbrain.security.quarantine import is_quarantined, mark_quarantined
from allbrain.server.app import create_mcp_server
from allbrain.server.tools.knowledge import query_belief_impl
from allbrain.storage.database import open_session
from tests._helpers import make_context


def _call(context: Any, *calls: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
    async def run() -> list[dict[str, Any]]:
        async with Client(create_mcp_server(context)) as client:
            results = [await client.call_tool(name, args, raise_on_error=False) for name, args in calls]
        return [json.loads(result.content[0].text) for result in results]

    return asyncio.run(run())


@pytest.mark.parametrize(
    ("tool", "args", "field"),
    [
        ("get_task_graph", {"limit": 10**30}, "limit"),
        ("list_events", {"session_id": 10**30}, "session_id"),
        ("wait_for_events", {"since_position": 10**30, "timeout_seconds": 0}, "since_position"),
        ("close_session", {"session_id": 10**30}, "session_id"),
        ("list_events", {"agent_id": "\ud800"}, "agent_id"),
        ("list_events", {"type": "\ud800"}, "type"),
        ("save_events", {"events": [], "batch_key": "\ud800"}, "batch_key"),
        ("workflow_info", {"workflow_id": "\ud800"}, "workflow_id"),
        ("promote_memory", {"memory_id": "\ud800"}, "memory_id"),
        ("save_event", {"type": "file_modified", "payload": {"a": [{"b": "\ud800"}]}}, "payload"),
        ("retrieve_memory", {"query": "x", "file_path": "x" * 70_000}, "file_path"),
    ],
)
def test_unusable_arguments_are_refused_by_name(tmp_path, tool, args, field):
    (result,) = _call(make_context(tmp_path), (tool, args))
    assert result["ok"] is False
    assert result["error_code"] == "user_input_error"
    assert field in result["error"]


def test_paired_surrogates_and_large_valid_numbers_still_work(tmp_path):
    (saved, listed) = _call(
        make_context(tmp_path),
        ("save_event", {"type": "file_modified", "payload": {"file_path": "a.py", "note": "ok 😀"}}),
        ("list_events", {"limit": 5}),
    )
    assert saved["ok"] is True
    assert listed["ok"] is True


def test_stored_values_of_the_wrong_type_do_not_break_readers(tmp_path):
    bad = {
        "confidence": "abc",
        "alignment_score": "abc",
        "constitutional_violations": 5,
        "recommendation_id": "r1",
        "subject": "s",
        "kind": "k",
    }
    types = [
        EventType.RECOMMENDATION_GENERATED,
        EventType.ORGANIZATIONAL_PATTERN_DISCOVERED,
        EventType.GOVERNANCE_DECISION_SYNTHESIZED,
        EventType.GOVERNANCE_ALIGNMENT_EVALUATED,
        EventType.FINAL_DECISION_RECORDED,
    ]
    results = _call(
        make_context(tmp_path),
        *[("save_event", {"type": item.value, "payload": bad}) for item in types],
        ("build_memory", {}),
        ("retrieve_memory", {"query": "s"}),
        ("recommend_policy", {"task": {}}),
        ("get_observability_dashboard", {}),
        ("ui_view", {}),
        ("workflow_info", {}),
    )
    assert [r["ok"] for r in results[: len(types)]] == [True] * len(types)
    assert [r for r in results if r.get("error_code") == "internal_error"] == []


def test_a_stored_event_replay_cannot_read_is_skipped(tmp_path):
    anomaly = {"component": "c", "severity": "low", "fault_type": "f", "detected_at": 1}
    review = {"review_id": "r", "decision": "approved"}
    events = [
        ("resilience_anomaly_detected", {**anomaly, "fault_id": "bad", "context": 5}),
        ("resilience_anomaly_detected", {**anomaly, "fault_id": "good"}),
        ("resilience_snapshot_created", {"snapshot_id": "s", "component": "c", "created_at": 1, "state": "x"}),
        ("governance_decision_synthesized", {**review, "decision_id": "bad", "autonomy_level_allowed": "abc"}),
        ("governance_decision_synthesized", {**review, "decision_id": "good", "autonomy_level_allowed": 1}),
        ("workspace_item_added", {"item_id": "x", "activation": "abc", "source": "y"}),
        ("policy_evaluated", {"agent_id": "a", "task_type": "t", "mode": "greedy", "exploration_rate": "x"}),
        ("belief_computed", {"context_key": "k", "successes": "many"}),
        ("belief_computed", {"context_key": ["k"]}),
        ("contradiction_detected", {"context_key": "k", "evidence_event_ids": [1, {}], "contradictions": [5]}),
        ("agent_arbitration_decision", {"context_key": "x", "winner": "a", "vote_count": "abc"}),
    ]
    *saved, whole, late = _call(
        context := make_context(tmp_path),
        *[("save_event", {"type": kind, "payload": payload}) for kind, payload in events],
        ("workflow_info", {"view": "replay"}),
        ("workflow_info", {"view": "replay", "cursor": len(events)}),
    )
    assert [item["ok"] for item in saved] == [True] * len(events)
    belief = query_belief_impl(context, context_key="k")
    assert belief.ok is True, belief.error
    for result in (whole, late):
        assert result["ok"] is True, result
        state = result["data"]["replay"]["final_state"]
        assert state["resilience"]["default"]["total_faults"] == 1
        assert list(state["governance"]["decisions"]) == ["good"]


def test_a_stored_change_kind_of_the_wrong_type_does_not_keep_a_session_open(tmp_path):
    (saved,) = _call(context := make_context(tmp_path), ("save_event", {"type": "file_modified", "payload": {}}))
    session_id = saved["data"]["session_id"]
    context.active_session = None
    row = context.repository.append_event(
        project_path=context.project_path,
        session_id=session_id,
        type="file_modified",
        source="agent",
        payload={"change_kind": []},
    )
    assert row.id
    with open_session(context.repository.engine) as db:
        session = db.get(Session, session_id)
    assert build_session_summary(
        session, context.repository.list_session_events(session_id), status="closed", reason="x"
    )["file_changes"] == {"added": 0, "modified": 0, "deleted": 0}


def test_a_stored_plan_that_is_no_plan_is_left_out(tmp_path):
    plan = {"analysis_id": "a", "actions": ["x"], "predicted_success": 0.5}
    *_saved, explained, estimated = _call(
        make_context(tmp_path),
        ("save_event", {"type": "foresight_evaluated", "payload": {**plan, "plan_id": "plan_0"}}),
        ("save_event", {"type": "foresight_evaluated", "payload": {**plan, "plan_id": "plan_1", "actions": 5}}),
        ("save_event", {"type": "foresight_evaluated", "payload": {**plan, "plan_id": "plan_0", "actions": 5}}),
        ("explain_decision", {"plan_id": "plan_0"}),
        ("estimate_confidence", {"plan_id": "plan_0"}),
    )
    assert explained["ok"] is True, explained
    assert estimated["ok"] is True, estimated


def test_many_events_on_one_file_do_not_stall_the_conflict_search():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        EventRead(
            id=str(number),
            project_id=1,
            session_id=1 + number % 2,
            agent_id=f"agent-{number % 2}",
            type="file_modified",
            source="agent",
            file_path="a.py",
            payload={},
            task_hint=None,
            importance=None,
            created_at=start,
            stream_position=number,
        )
        for number in range(5000)
    ]
    started = time.process_time()
    conflicts = ConflictDetector().detect(events)
    assert time.process_time() - started < 5
    assert len(conflicts) == MAX_CONFLICTS
    assert conflicts[-1]["evidence_event_ids"] == ["4998", "4999"]


def test_many_events_on_one_task_do_not_stall_intents_and_contradictions():
    kinds = ["file_modified", "task_started", "task_completed", "task_blocked", "failure"]
    start = datetime(2026, 1, 1, tzinfo=UTC)
    events = [
        EventRead(
            id=f"{number:08d}",
            project_id=1,
            session_id=1,
            agent_id=f"agent-{number % 2}",
            type=kinds[number % 5],
            source="agent",
            file_path="a.py",
            payload={"task_id": f"T{number % 7}", "goal": "use the cache"},
            task_hint=None,
            importance=None,
            created_at=start,
            stream_position=number,
        )
        for number in range(5000)
    ]
    started = time.process_time()
    intents = IntentExtractor().extract(events)
    contradictions = ContradictionDetector().detect(intents)
    assert time.process_time() - started < 5
    assert intents
    assert contradictions


def test_a_huge_stored_confidence_does_not_break_the_dashboard(tmp_path):
    *_saved, dashboard = _call(
        make_context(tmp_path),
        ("save_event", {"type": "pipeline_run_started", "payload": {"run_id": "r"}}),
        ("save_event", {"type": "final_decision_recorded", "payload": {"run_id": "r", "confidence": 10**400}}),
        ("get_observability_dashboard", {}),
    )
    assert dashboard["ok"] is True, dashboard


def test_a_file_with_odd_event_metadata_is_still_marked():
    assert is_quarantined(mark_quarantined({"_meta": "x", "text": "y"}))


def test_a_long_replay_keeps_its_end_state_and_drops_old_frames():
    kinds = ["governance_decision_synthesized", "recommendation_generated", "task_started"]
    events = [
        EventRead(
            id=f"{number:06d}",
            project_id=1,
            session_id=1,
            agent_id="a",
            type=kinds[number % 3],
            source="agent",
            file_path=None,
            payload={"task_id": f"T{number}", "decision_id": f"d{number}", "recommendation_id": f"r{number}"},
            task_hint=None,
            importance=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            stream_position=number,
        )
        for number in range(3000)
    ]
    started = time.process_time()
    replay = EventReplayEngine().replay(events)
    assert time.process_time() - started < 20
    # Only task events make a task; the other 2,000 events merely mention one.
    assert len(replay["final_state"]["tasks"]) == 1000
    assert replay["frames"][-1]["cursor"] == 3000
    assert len(replay["frames"]) + replay["frames_omitted"] == 3000
    assert len(json.dumps(replay["frames"])) < 2_100_000
    page = EventReplayEngine().replay(events, cursor=5, step_count=3)
    assert [frame["cursor"] for frame in page["frames"]] == [6, 7, 8]
    assert page["frames_omitted"] == 0


def test_a_busy_agent_does_not_hide_another_agents_contradiction():
    def intent(number: int, agent: str, goal: str) -> Intent:
        return Intent(
            intent_id=f"i{number}",
            agent_id=agent,
            goal=goal,
            sub_goal="task_started",
            status="active",
            related_files=["a.py"],
            confidence=0.5,
            source_event_id=f"e{number}",
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    intents = [intent(0, "quiet", "remove it"), *(intent(number, "busy", "keep it") for number in range(1, 400))]
    found = ContradictionDetector().detect(intents)
    assert {tuple(item["agents"]) for item in found} == {("busy", "quiet")}


def test_the_newest_conflicts_are_kept_when_there_are_too_many():
    paths = ["new.py"] + ["old.py"] * 200 + ["new.py"]
    events = [
        EventRead(
            id=f"{number:06d}",
            project_id=1,
            session_id=1 + number % 2,
            agent_id=f"agent-{number % 2}",
            type="file_modified",
            source="agent",
            file_path=path,
            payload={},
            task_hint=None,
            importance=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            stream_position=number,
        )
        for number, path in enumerate(paths)
    ]
    conflicts = ConflictDetector().detect(events)
    assert len(conflicts) == MAX_CONFLICTS
    assert conflicts[-1]["file"] == "new.py"
