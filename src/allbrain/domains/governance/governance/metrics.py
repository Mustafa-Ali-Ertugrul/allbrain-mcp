from __future__ import annotations

from collections import Counter
from typing import Any

from allbrain.models.schemas import EventRead


class GovernanceMetrics:
    def build(self, events: list[EventRead]) -> dict[str, Any]:
        decisions: list[dict[str, Any]] = []
        alignment_scores: list[float] = []
        trajectory_scores: list[float] = []
        identity_scores: list[float] = []
        constitutional_violations = 0
        autonomy_levels: list[int] = []

        for event in events:
            payload = event.payload
            if event.type == "governance_decision_synthesized":
                decisions.append(payload)
                if isinstance(payload.get("alignment_score"), int | float):
                    alignment_scores.append(float(payload["alignment_score"]))
                if isinstance(payload.get("trajectory_score"), int | float):
                    trajectory_scores.append(float(payload["trajectory_score"]))
                if isinstance(payload.get("autonomy_level_allowed"), int):
                    autonomy_levels.append(int(payload["autonomy_level_allowed"]))
            elif event.type == "governance_precheck_completed":
                constitutional_violations += _record_precheck(
                    payload,
                    decisions=decisions,
                    alignment_scores=alignment_scores,
                    trajectory_scores=trajectory_scores,
                    identity_scores=identity_scores,
                    autonomy_levels=autonomy_levels,
                )
            elif event.type == "governance_alignment_evaluated":
                if isinstance(payload.get("alignment_score"), int | float):
                    alignment_scores.append(float(payload["alignment_score"]))
                if isinstance(payload.get("identity_consistency_score"), int | float):
                    identity_scores.append(float(payload["identity_consistency_score"]))
                violations = payload.get("constitutional_violations")
                constitutional_violations += len(violations) if isinstance(violations, list) else 0
            elif event.type == "governance_post_check_completed" and payload.get("constitutional_violation"):
                constitutional_violations += 1

        counts = Counter(str(item.get("decision")) for item in decisions)
        total = max(1, len(decisions))
        return {
            "alignment_drift_rate": round(1.0 - _average(alignment_scores, 1.0), 6),
            "trajectory_deviation_index": round(1.0 - _average(trajectory_scores, 1.0), 6),
            "autonomy_expansion_velocity": _velocity(autonomy_levels),
            "rejected_mutation_ratio": round(counts["reject_expansion"] / total, 6),
            "constrained_mutation_ratio": round(
                (counts["approve_with_constraints"] + counts["partial_approval"]) / total, 6
            ),
            "constitutional_violation_frequency": constitutional_violations,
            "system_identity_stability_score": _average(identity_scores, 1.0),
            "decision_counts": dict(sorted(counts.items())),
        }


def _record_precheck(
    payload: dict[str, Any],
    *,
    decisions: list[dict[str, Any]],
    alignment_scores: list[float],
    trajectory_scores: list[float],
    identity_scores: list[float],
    autonomy_levels: list[int],
) -> int:
    gov_decision = payload.get("governance_decision")
    decision_data = gov_decision if isinstance(gov_decision, dict) else payload
    if decision_data.get("decision") is not None:
        decisions.append(decision_data)
    alignment_report = payload.get("alignment_report") if isinstance(payload.get("alignment_report"), dict) else {}
    alignment_val = decision_data.get("alignment_score", alignment_report.get("alignment_score"))
    if isinstance(alignment_val, int | float):
        alignment_scores.append(float(alignment_val))
    trajectory_val = decision_data.get("trajectory_score")
    if isinstance(trajectory_val, int | float):
        trajectory_scores.append(float(trajectory_val))
    autonomy_action = payload.get("autonomy_action") if isinstance(payload.get("autonomy_action"), dict) else {}
    level = decision_data.get("autonomy_level_allowed", autonomy_action.get("autonomy_level_allowed"))
    if isinstance(level, int) and not isinstance(level, bool):
        autonomy_levels.append(int(level))
    meta = payload.get("meta_governance_feedback") if isinstance(payload.get("meta_governance_feedback"), dict) else {}
    identity = meta.get("identity") if isinstance(meta.get("identity"), dict) else {}
    identity_val = identity.get("identity_consistency_score", alignment_report.get("identity_consistency_score"))
    if isinstance(identity_val, int | float):
        identity_scores.append(float(identity_val))
    violations = alignment_report.get("constitutional_violations")
    if not isinstance(violations, list):
        const_meta = meta.get("constitutional_reasoning")
        violations = const_meta.get("violations", []) if isinstance(const_meta, dict) else []
    return len(violations or [])


def _average(values: list[float], default: float) -> float:
    return round(sum(values) / len(values), 6) if values else default


def _velocity(levels: list[int]) -> float:
    if len(levels) < 2:
        return 0.0
    return round((levels[-1] - levels[0]) / (len(levels) - 1), 6)
