from __future__ import annotations

from typing import Any

from allbrain.core.merge import StateMerger
from allbrain.core.state_machine import ProjectState, StateMachine
from allbrain.models.schemas import EventRead


class StateEngine:
    def __init__(self, merger: StateMerger | None = None):
        self.merger = merger or StateMerger()

    def build_state(self, context: dict[str, Any]) -> dict[str, Any]:
        events = context.get("events", [])
        machine = StateMachine()
        for event in events:
            machine.apply(event)
        state = machine.get_state().to_dict()
        state["event_count"] = len(events)
        state["git"] = context.get("git", {})
        return state

    def apply_events(
        self, base_state: dict[str, Any], events: list[EventRead], git: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not events:
            state = dict(base_state)
            state["git"] = git or {}
            return state

        # Single pass: apply delta events onto a copy of base_state and slice
        # out only newly appended items for append-strategy merger fields.
        initial_state = ProjectState.from_dict(base_state)
        completed_offset = len(initial_state.completed_tasks)
        failures_offset = len(initial_state.failures)
        blocked_offset = len(initial_state.blocked)
        tool_usage_offset = len(initial_state.tool_usage)

        machine = StateMachine(initial_state)
        for event in events:
            machine.apply(event)
        final_state = machine.get_state().to_dict()

        delta_state: dict[str, Any] = {
            "goal": final_state["goal"],
            "working_files": final_state["working_files"],
            "open_tasks": final_state["open_tasks"],
            "open_task_refs": final_state.get("open_task_refs", {}),
            "completed_tasks": final_state["completed_tasks"][completed_offset:],
            "failures": final_state["failures"][failures_offset:],
            "blocked": final_state["blocked"][blocked_offset:],
            "tool_usage": final_state["tool_usage"][tool_usage_offset:],
            "last_event_id": final_state["last_event_id"],
            "last_working_file": final_state["last_working_file"],
            "event_count": len(events),
            "git": git or {},
        }
        return self.merger.merge(base_state, delta_state)


class EventReducer:
    def ingest_events(self, events: list[EventRead]) -> dict[str, Any]:
        return StateEngine().build_state({"events": events, "git": {}})
