from __future__ import annotations

from typing import Any

from allbrain.core.state_machine import ProjectState, StateMachine
from allbrain.models.schemas import EventRead


class StateEngine:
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

        # The machine starts from the stored state, so its result is already complete.
        # Merging only the appended items would bring back entries that a delta event
        # removed (a fixed failure, a finished blocker) and lose as many new ones.
        machine = StateMachine(ProjectState.from_dict(base_state))
        for event in events:
            machine.apply(event)
        return {
            **base_state,
            **machine.get_state().to_dict(),
            "event_count": int(base_state.get("event_count", 0)) + len(events),
            "git": git or {},
        }


class EventReducer:
    def ingest_events(self, events: list[EventRead]) -> dict[str, Any]:
        return StateEngine().build_state({"events": events, "git": {}})
