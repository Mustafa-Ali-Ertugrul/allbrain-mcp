from __future__ import annotations

from typing import Any

from allbrain.domains.governance.governance.autonomy import AutonomyBoundaryController
from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.events import EventType
from allbrain.models.schemas import EventRead


class GovernanceStateBuilder:
    def build(self, events: list[EventRead]) -> dict[str, Any]:
        state: dict[str, Any] = {
            "reviews": {},
            "decisions": {},
            "constraints": {},
            "post_checks": {},
            "current_autonomy_level": 0,
        }
        successful_post_checks = 0
        for event in canonical_event_sort(events):
            payload = event.payload
            review_id = payload.get("review_id")
            decision_id = payload.get("decision_id")
            if event.type == EventType.GOVERNANCE_PRECHECK_COMPLETED.value:
                _apply_precheck(state, event)
            elif event.type == EventType.GOVERNANCE_REVIEW_INITIATED.value and isinstance(review_id, str):
                state["reviews"][review_id] = {
                    "review_id": review_id,
                    "status": "initiated",
                    "events": [event.id],
                    **payload,
                }
            elif event.type == EventType.GOVERNANCE_ALIGNMENT_EVALUATED.value and isinstance(review_id, str):
                review = state["reviews"].setdefault(
                    review_id, {"review_id": review_id, "status": "initiated", "events": []}
                )
                review["alignment_report"] = dict(payload)
                review["events"].append(event.id)
            elif event.type == EventType.GOVERNANCE_TRAJECTORY_SIMULATED.value and isinstance(review_id, str):
                review = state["reviews"].setdefault(
                    review_id, {"review_id": review_id, "status": "initiated", "events": []}
                )
                review["trajectory"] = dict(payload)
                review["events"].append(event.id)
            elif event.type == EventType.GOVERNANCE_AUTONOMY_ASSESSED.value and isinstance(review_id, str):
                review = state["reviews"].setdefault(
                    review_id, {"review_id": review_id, "status": "initiated", "events": []}
                )
                review["autonomy"] = dict(payload)
                review["events"].append(event.id)
            elif event.type == EventType.GOVERNANCE_DECISION_SYNTHESIZED.value and isinstance(decision_id, str):
                _apply_synthesized_decision(state, event, review_id, decision_id)
            elif event.type == EventType.GOVERNANCE_CONSTRAINTS_APPLIED.value and isinstance(review_id, str):
                state["constraints"][review_id] = {"event_id": event.id, **payload}
            elif event.type == EventType.GOVERNANCE_POST_CHECK_COMPLETED.value and isinstance(review_id, str):
                state["post_checks"][review_id] = {"event_id": event.id, **payload}
                if payload.get("status") == "success" or payload.get("alignment_preserved") is True:
                    successful_post_checks += 1
        state["current_autonomy_level"] = AutonomyBoundaryController().next_allowed_level_from_events(
            successful_post_checks, state["current_autonomy_level"]
        )
        return state


def _apply_synthesized_decision(state: dict[str, Any], event: EventRead, review_id: Any, decision_id: str) -> None:
    payload = event.payload
    state["decisions"][decision_id] = {"event_id": event.id, **payload}
    if isinstance(review_id, str):
        review = state["reviews"].setdefault(review_id, {"review_id": review_id, "status": "initiated", "events": []})
        review["status"] = str(payload.get("decision", "decided"))
        review["decision_id"] = decision_id
        review["events"].append(event.id)
    state["current_autonomy_level"] = max(
        state["current_autonomy_level"], int(payload.get("autonomy_level_allowed", 0) or 0)
    )


def _apply_precheck(state: dict[str, Any], event: EventRead) -> None:
    payload = event.payload
    gov_decision = payload.get("governance_decision")
    decision_data = gov_decision if isinstance(gov_decision, dict) else payload
    autonomy_action = payload.get("autonomy_action") if isinstance(payload.get("autonomy_action"), dict) else {}
    review_id = decision_data.get("review_id") or payload.get("review_id") or payload.get("run_id")
    decision_id = autonomy_action.get("decision_id") or decision_data.get("decision_id") or review_id
    if isinstance(review_id, str) and review_id:
        _record_precheck_review(state, event.id, review_id, decision_id, payload, decision_data, autonomy_action)
    if isinstance(decision_id, str) and decision_id:
        state["decisions"][decision_id] = {
            "event_id": event.id,
            **decision_data,
            "decision_id": decision_id,
            "review_id": review_id,
        }
    level = decision_data.get("autonomy_level_allowed", autonomy_action.get("autonomy_level_allowed"))
    if isinstance(level, int) and not isinstance(level, bool):
        state["current_autonomy_level"] = max(state["current_autonomy_level"], int(level))


def _record_precheck_review(
    state: dict[str, Any],
    event_id: str,
    review_id: str,
    decision_id: Any,
    payload: dict[str, Any],
    decision_data: dict[str, Any],
    autonomy_action: dict[str, Any],
) -> None:
    review = state["reviews"].setdefault(review_id, {"review_id": review_id, "status": "initiated", "events": []})
    review["status"] = str(decision_data.get("decision", "decided"))
    if isinstance(decision_id, str) and decision_id:
        review["decision_id"] = decision_id
    if isinstance(payload.get("alignment_report"), dict):
        review["alignment_report"] = dict(payload["alignment_report"])
    if isinstance(payload.get("autonomy_action"), dict):
        review["autonomy"] = dict(payload["autonomy_action"])
    review["events"].append(event_id)
    constraints_update = payload.get("system_constraints_update")
    constraints = (
        constraints_update.get("constraints")
        if isinstance(constraints_update, dict)
        else autonomy_action.get("constraints_applied")
    )
    if isinstance(constraints, list) and constraints:
        state["constraints"][review_id] = {"event_id": event_id, "review_id": review_id, "constraints": constraints}


def is_governance_event(event: EventRead) -> bool:
    return event.type.startswith("governance_")
