"""Tool answers are short; what is stored stays whole."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import brief_event
from allbrain.server.tools.context_pack import _trim_stage_5_drop_memory_and_shrink_project, get_context_pack_impl
from allbrain.server.tools.events import get_event_impl, save_event_impl, save_events_impl
from allbrain.server.tools.memory import remember_impl, retrieve_memory_impl
from allbrain.server.tools.queue import claim_task_impl
from allbrain.server.tools.tasks import assign_task_impl, create_task_impl, handoff_task_impl, update_task_impl
from tests._helpers import make_context

LONG = "word " * 200


@pytest.fixture
def context(tmp_path: Path) -> BrainContext:
    return make_context(tmp_path)


def _stored(context: BrainContext, event: dict[str, Any]) -> dict[str, Any]:
    return get_event_impl(context, event_id=event["id"]).data["payload"]


def test_only_long_values_are_cut() -> None:
    event = {"id": "e", "payload": {"a": "x" * 300, "b": [{"c": "y" * 300}] * 20, "d": 1, "e": None}, "task_hint": None}
    assert brief_event(event) is event

    event = {"id": "e", "payload": {"a": [{"b": "x" * 301}], "n": list(range(21))}, "task_hint": "z" * 301}
    before = copy.deepcopy(event)
    brief = brief_event(event)
    assert event == before
    assert brief["payload"] == {"a": [{"b": f"{'x' * 200}… [301 characters stored]"}], "n": list(range(20))}
    assert brief["task_hint"].endswith("[301 characters stored]") and brief["payload_shortened"] is True


def test_a_long_event_is_stored_whole(context: BrainContext) -> None:
    payload = {"task_id": "t", "goal": "p: work", "done": LONG}
    answer = save_event_impl(context, type="task_started", payload=payload).data
    assert answer["payload_shortened"] is True and len(str(answer["payload"])) < 400
    assert _stored(context, answer)["done"] == LONG
    assert "payload_shortened" not in save_event_impl(context, type="file_modified", payload={"text": "short"}).data


def test_a_repeated_batch_gets_the_same_answer(context: BrainContext) -> None:
    events = [
        {"type": "file_modified", "payload": {"text": LONG}},
        {"type": "file_modified", "payload": {"text": "short"}},
    ]
    first = save_events_impl(context, events=events, batch_key="k").data
    again = save_events_impl(context, events=events, batch_key="k").data
    assert first["events"] == again["events"]
    assert [event.get("payload_shortened", False) for event in first["events"]] == [True, False]
    assert _stored(context, first["events"][0])["text"] == LONG


def test_long_goals_come_back_short(context: BrainContext) -> None:
    created = create_task_impl(context, task_id="t", goal=LONG).data
    updated = update_task_impl(context, task_id="t", goal=LONG + "!").data
    assert created["payload_shortened"] and updated["payload_shortened"]
    assert max(len(str(answer)) for answer in (created, updated)) < 1500


def test_the_assignment_is_described_once(context: BrainContext) -> None:
    assert create_task_impl(context, task_id="t", goal="p: work").ok
    assigned = assign_task_impl(context, task_id="t").data
    handed = handoff_task_impl(context, task_id="t", from_agent=assigned["assignment"]["agent_id"]).data

    for assignment in (assigned["assignment"], handed["handoff"]["assignment"]):
        assert assignment["breakdown"] and "selection_decision" not in assignment
        assert all(set(item) == {"agent_id", "score"} for item in assignment["candidate_agents"])
    events = [assigned["event"], assigned["decision_event"], handed["assigned_event"], handed["decision_event"]]
    for event in [*events, handed["handoff_event"]]:
        assert not {"assignment", "breakdown", "candidate_agents", "selection_decision"} & set(event["payload"])
    assert all(_stored(context, event)["breakdown"] for event in events)
    assert _stored(context, handed["handoff_event"])["assignment"]


def test_handoff_to_a_named_agent(context: BrainContext) -> None:
    assert create_task_impl(context, task_id="t", goal="p: work").ok
    handed = handoff_task_impl(context, task_id="t", from_agent="codex", to_agent="claude")
    assert handed.ok and handed.data["handoff"]["assignment"]["candidate_agents"] == ["claude"]


def test_a_hit_names_its_newest_events(context: BrainContext) -> None:
    ids = [
        save_event_impl(context, type="task_updated", payload={"task_id": "t", "goal": f"p: parser step {n}"}).data[
            "id"
        ]
        for n in range(4)
    ]
    hit = retrieve_memory_impl(context, query="parser step").data["similar_workflows"][0]
    assert (hit["source_event_ids"], hit["source_event_count"]) == (ids[-3:], 4)


def _pack(context: BrainContext, **arguments: Any) -> dict[str, Any]:
    return get_context_pack_impl(context, include_git=False, **arguments).data


def test_queue_bookkeeping_is_left_out_unless_asked_for(context: BrainContext) -> None:
    assert create_task_impl(context, task_id="t", goal="p: work", enqueue=True, agent_id="codex").ok
    assert claim_task_impl(context, task_id="t").data
    types = {event["type"] for event in _pack(context)["recent_events"]}
    assert {"task_created", "task_started"} <= types and not {"lease_acquired", "queue_item_enqueued"} & types
    everything = {event["type"] for event in _pack(context, exclude_audit=False)["recent_events"]}
    assert {"lease_acquired", "queue_item_enqueued"} <= everything


def test_only_the_newest_events_have_a_preview(context: BrainContext) -> None:
    for number in range(12):
        assert save_event_impl(context, type="file_modified", payload={"number": number}).ok
    events = _pack(context)["recent_events"]
    assert [("payload_preview" in event) for event in events[:12]] == [True] * 10 + [False] * 2
    assert all(None not in event.values() for event in events)


def test_long_notes_are_cut_in_the_pack_only(context: BrainContext) -> None:
    for title, size in (("parser short", 2000), ("parser long", 2001)):
        assert remember_impl(context, kind="fact", title=title, content="x" * size).ok
    pack = _pack(context, query="parser")
    assert {note["title"]: note["content"][-1] for note in pack["memory"]["memories"]} == {
        "parser short": "x",
        "parser long": "…",
    }
    assert pack["trimmed"] is False and pack["trimmed_sections"] == []
    whole = retrieve_memory_impl(context, query="parser").data["memories"]
    assert sorted(len(note["content"]) for note in whole) == [2000, 2001]


def test_the_newest_five_finished_tasks_are_listed(context: BrainContext) -> None:
    for number in range(6):
        for event_type in ("task_started", "task_completed"):
            payload = {"task_id": f"t{number}", "goal": f"p: done {number}"}
            assert save_event_impl(context, type=event_type, payload=payload).ok
        project = _pack(context)["project"]
        assert project["completed_truncated"] is (number == 5)
    assert project["completed"] == [f"p: done {number}" for number in range(1, 6)]
    assert project["completed_task_count"] == 6


def test_a_small_budget_keeps_the_longest_forgotten_tasks() -> None:
    project = {"stale_open_tasks": ["oldest", "older", "old"], "completed": ["a", "b", "c"]}
    _trim_stage_5_drop_memory_and_shrink_project({"project": project})
    assert project == {"stale_open_tasks": ["oldest", "older"], "completed": ["b", "c"], "completed_truncated": True}
