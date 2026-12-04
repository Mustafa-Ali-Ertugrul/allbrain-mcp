from __future__ import annotations

from typing import Any

from allbrain.domains.analysis.attention.reducer import AttentionReducer
from allbrain.domains.analysis.attribution.reducer import AttributionReducer
from allbrain.domains.analysis.belief.reducer import BeliefReducer
from allbrain.domains.analysis.causal.reducer import CausalReducer
from allbrain.domains.analysis.contradiction.reducer import ContradictionReducer
from allbrain.domains.analysis.dynamics.reducer import CapabilityDynamicsReducer
from allbrain.domains.analysis.episodic.reducer import EpisodicReducer
from allbrain.domains.analysis.evidence.reducer import EvidenceReducer
from allbrain.domains.analysis.failure_memory.reducer import FailureMemoryReducer
from allbrain.domains.analysis.fusion.reducer import FusionReducer
from allbrain.domains.analysis.predictive_failure.reducer import PredictiveFailureReducer
from allbrain.domains.analysis.semantic.reducer import SemanticReducer
from allbrain.domains.analysis.world.manager import WorldStateBuilder
from allbrain.domains.collaboration.arbitration import ArbitrationReducer
from allbrain.domains.collaboration.collaboration import CollaborationStateBuilder
from allbrain.domains.collaboration.reputation import ReputationReducer
from allbrain.domains.collaboration.routing import RoutingReducer
from allbrain.domains.collaboration.workspace import WorkspaceReducer
from allbrain.domains.governance.adaptive_recovery.reducer import AdaptiveRecoveryReducer
from allbrain.domains.governance.governance.state import GovernanceStateBuilder
from allbrain.domains.governance.mitigation_learning.reducer import MitigationLearningReducer
from allbrain.domains.governance.policy_competition.reducer import PolicyCompetitionReducer
from allbrain.domains.governance.policy_routing.reducer import PolicyRoutingReducer
from allbrain.domains.governance.recovery_consensus.reducer import RecoveryConsensusReducer
from allbrain.domains.governance.resilience.reducer import ResilienceReducer
from allbrain.domains.governance.self_repair.reducer import SelfRepairReducer
from allbrain.domains.governance.soft_repair.reducer import SoftRepairReducer
from allbrain.domains.governance.value_alignment.reducer import ValueAlignmentReducer
from allbrain.domains.learning.calibration.reducer import CalibrationReducer
from allbrain.domains.learning.capabilities.reducer import CapabilityReducer
from allbrain.domains.learning.evolution.learning_state import LearningStateBuilder
from allbrain.domains.learning.learning.reducer import CapabilityLearningReducer
from allbrain.domains.learning.learning_safety.reducer import LearningSafetyReducer
from allbrain.domains.learning.meta_meta_scoring.reducer import MetaMetaScoringReducer
from allbrain.domains.learning.meta_optimizer.reducer import MetaOptimizerReducer
from allbrain.domains.learning.meta_policy.reducer import MetaPolicyReducer
from allbrain.domains.learning.meta_scoring.reducer import MetaScoringReducer
from allbrain.domains.learning.self_play.reducer import SelfPlayReducer
from allbrain.domains.memory.foundations.ordering import canonical_event_sort
from allbrain.domains.memory.foundations.tolerance import is_known_event as _is_known_event
from allbrain.domains.memory.revision.reducer import RevisionReducer
from allbrain.domains.memory.runtime_core.projections import RuntimeCoreStateBuilder
from allbrain.domains.memory.telemetry.reducer import TelemetryReducer
from allbrain.domains.reasoning.counterfactual.projection import CounterfactualProjection
from allbrain.domains.reasoning.decision.reducer import DecisionReducer
from allbrain.domains.reasoning.foresight.projection import ForesightProjection
from allbrain.domains.reasoning.information_seeking.projection import InformationSeekingProjection
from allbrain.domains.reasoning.meta_reasoning.projection import MetaReasoningProjection
from allbrain.domains.reasoning.objective_system.reducer import ObjectiveSystemReducer
from allbrain.domains.reasoning.scenarios.projection import ScenarioProjection
from allbrain.domains.reasoning.tradeoff_engine.reducer import TradeoffReducer
from allbrain.domains.reasoning.uncertainty.projection import UncertaintyProjection
from allbrain.events import EventType
from allbrain.models.schemas import EventRead


class EventReplayEngine:
    def replay(
        self,
        events: list[EventRead],
        *,
        cursor: int = 0,
        step_count: int | None = None,
        deterministic: bool = True,
    ) -> dict[str, Any]:
        ordered = self._ordered(events, deterministic=deterministic)
        end = len(ordered) if step_count is None else min(len(ordered), cursor + step_count)
        state: dict[str, Any] = {
            "tasks": {},
            "decisions": [],
            "failures": [],
            "collaboration": {},
            "organizational_learning": {},
            "recommendations": {},
            "policy_updates": {},
            "governance": {},
            "runtime_core": {},
            "world": {},
            "counterfactual": {},
            "scenarios": {},
            "foresight": {},
            "reasoning": {},
            "uncertainty": {},
            "knowledge_gaps": {},
            "information_seeking": {},
            "unknown_events": [],
            "belief": {},
            "contradiction": {},
            "revision": {},
            "evidence": {},
            "calibration": {},
            "drift": {},
            "reputation": {},
            "arbitration": {},
            "telemetry": {},
            "routing": {},
            "capabilities": {},
            "learning": {},
            "dynamics": {},
            "causal": {},
            "fusion": {},
            "decision": {},
            "meta_policy": {},
            "attribution": {},
            "attention": {},
            "workspace": {
                "active": {},
                "capacity": 7,
                "seen": 0,
                "evicted": 0,
            },
            "episodic": {
                "episodes": [],
                "total": 0,
                "retained": 0,
                "forgotten": 0,
            },
            "semantic": {
                "concepts": [],
                "total": 0,
                "retained": 0,
                "forgotten": 0,
            },
            "recovery_consensus": {
                "candidates": [],
                "decisions": [],
                "total_decisions": 0,
                "consensus_reached": 0,
            },
            "failure_memory": {
                "records": [],
                "experiences": [],
                "patterns": [],
                "total_stored": 0,
                "total_retrieved": 0,
                "total_patterns": 0,
                "total_experiences": 0,
            },
            "adaptive_recovery": {
                "active_chains": [],
                "completed_chains": [],
                "failed_chains": [],
                "escalated_chains": [],
                "total_created": 0,
                "total_completed": 0,
                "total_failed": 0,
                "total_escalated": 0,
            },
            "predictive_failure": {
                "signals": [],
                "risk_scores": [],
                "predictions": [],
                "mitigations": [],
                "actions": [],
                "avoided_events": [],
                "total_signals": 0,
                "total_high_risk": 0,
                "total_predictions": 0,
                "total_mitigations": 0,
                "total_avoided": 0,
                "total_failed_mitigations": 0,
            },
            "mitigation_learning": {
                "outcomes": [],
                "evaluations": [],
                "strategy_updates": [],
                "policy_versions": [],
                "total_outcomes": 0,
                "total_evaluations": 0,
                "total_strategy_updates": 0,
                "total_policy_versions": 0,
            },
            "learning_safety": {
                "explorations": [],
                "caps": [],
                "drifts": [],
                "total_explorations": 0,
                "total_exploration_triggered": 0,
                "total_caps": 0,
                "total_drifts": 0,
            },
            "self_repair": {
                "snapshots": [],
                "validation_failures": [],
                "rollbacks": [],
                "recoveries": [],
                "total_snapshots": 0,
                "total_validation_failures": 0,
                "total_rollbacks": 0,
                "total_recoveries": 0,
            },
            "policy_routing": {
                "family_selections": [],
                "candidate_evaluations": [],
                "total_selections": 0,
                "total_evaluations": 0,
            },
            "policy_competition": {
                "competitions": [],
                "total_competitions": 0,
            },
            "soft_repair": {"blends": [], "total_blends": 0},
            "meta_scoring": {
                "profiles": {},
                "total_updates": 0,
            },
            "self_play": {"matches": [], "total_matches": 0},
            "meta_optimizer": {
                "adaptations": [],
                "total_adaptations": 0,
                "total_guards": 0,
            },
            "meta_meta_scoring": {
                "profiles": {},
                "total_updates": 0,
            },
            "objective_system": {
                "objectives": [],
                "rebalances": [],
                "total_objectives": 0,
                "total_rebalances": 0,
            },
            "tradeoff": {
                "tradeoffs": [],
                "utilities": [],
                "total_tradeoffs": 0,
                "total_utilities": 0,
            },
            "value_alignment": {
                "failures": [],
                "total_failures": 0,
            },
            "resilience": {
                "faults": [],
                "plans": [],
                "snapshots": [],
                "total_faults": 0,
                "recovered": 0,
                "failed_recoveries": 0,
                "open_incidents": 0,
            },
            "foundations": {
                "ordering": "uuid7",
                "payload_version": 1,
                "unknown_event_count": 0,
            },
        }
        reducers: list[tuple[str, Any]] = [
            ("belief", BeliefReducer()),
            ("contradiction", ContradictionReducer()),
            ("revision", RevisionReducer()),
            ("evidence", EvidenceReducer()),
            ("calibration", CalibrationReducer()),
            ("reputation", ReputationReducer()),
            ("arbitration", ArbitrationReducer()),
            ("telemetry", TelemetryReducer()),
            ("routing", RoutingReducer()),
            ("capabilities", CapabilityReducer()),
            ("learning", CapabilityLearningReducer()),
            ("dynamics", CapabilityDynamicsReducer()),
            ("causal", CausalReducer()),
            ("fusion", FusionReducer()),
            ("decision", DecisionReducer()),
            ("meta_policy", MetaPolicyReducer()),
            ("attribution", AttributionReducer()),
            ("attention", AttentionReducer()),
            ("workspace", WorkspaceReducer()),
            ("episodic", EpisodicReducer()),
            ("semantic", SemanticReducer()),
            ("resilience", ResilienceReducer()),
            ("recovery_consensus", RecoveryConsensusReducer()),
            ("failure_memory", FailureMemoryReducer()),
            ("adaptive_recovery", AdaptiveRecoveryReducer()),
            ("predictive_failure", PredictiveFailureReducer()),
            ("mitigation_learning", MitigationLearningReducer()),
            ("learning_safety", LearningSafetyReducer()),
            ("self_repair", SelfRepairReducer()),
            ("policy_routing", PolicyRoutingReducer()),
            ("policy_competition", PolicyCompetitionReducer()),
            ("soft_repair", SoftRepairReducer()),
            ("meta_scoring", MetaScoringReducer()),
            ("self_play", SelfPlayReducer()),
            ("meta_optimizer", MetaOptimizerReducer()),
            ("meta_meta_scoring", MetaMetaScoringReducer()),
            ("objective_system", ObjectiveSystemReducer()),
            ("tradeoff", TradeoffReducer()),
            ("value_alignment", ValueAlignmentReducer()),
        ]
        event_buffers: dict[str, list[EventRead]] = {
            "collaboration": [],
            "learning": [],
            "governance": [],
            "runtime_core": [],
            "world": [],
            "counterfactual": [],
            "scenarios": [],
            "foresight": [],
            "meta_reasoning": [],
            "uncertainty": [],
            "knowledge_gaps": [],
            "information_seeking": [],
        }
        for event in ordered[:cursor]:
            _ingest_pre_cursor(state, event, reducers, event_buffers)
        _flush_pre_cursor(state, reducers, event_buffers, cursor)
        frames: list[dict[str, Any]] = []
        for index, event in enumerate(ordered[cursor:end], start=cursor):
            self._apply(state, event, reducers, event_buffers)
            frames.append(
                {
                    "cursor": index + 1,
                    "event_id": event.id,
                    "type": event.type,
                    "created_at": event.created_at.isoformat(),
                    "state": _copy_state(state),
                }
            )
        return {"cursor": end, "has_more": end < len(ordered), "frames": frames, "final_state": _copy_state(state)}

    def diff(self, left: list[EventRead], right: list[EventRead]) -> dict[str, Any]:
        left_state = self.replay(left)["final_state"]
        right_state = self.replay(right)["final_state"]
        return {
            "status_delta": _dict_delta(_task_statuses(left_state), _task_statuses(right_state)),
            "decision_delta": _list_delta(left_state["decisions"], right_state["decisions"]),
            "failure_delta": _list_delta(left_state["failures"], right_state["failures"]),
        }

    def _ordered(self, events: list[EventRead], *, deterministic: bool) -> list[EventRead]:
        if not deterministic:
            return list(events)
        return canonical_event_sort(events)

    def _apply(
        self,
        state: dict[str, Any],
        event: EventRead,
        reducers: list[tuple[str, Any]],
        event_buffers: dict[str, list[EventRead]],
    ) -> None:
        _apply_reducers(state, event, reducers)
        if str(getattr(event, "type", "")) == EventType.BELIEF_DRIFT_DETECTED.value:
            payload = getattr(event, "payload", None)
            if isinstance(payload, dict):
                context_key = payload.get("context_key", "default")
                if not isinstance(context_key, str) or not context_key:
                    context_key = "default"
                prev = state["drift"].get(context_key, {"context_key": context_key, "count": 0})
                state["drift"][context_key] = {"context_key": context_key, "count": int(prev.get("count", 0)) + 1}
        task_id = event.payload.get("task_id")
        if isinstance(task_id, str) and task_id:
            task = state["tasks"].setdefault(task_id, {"task_id": task_id, "status": "unknown"})
            if event.type == EventType.TASK_CREATED.value:
                task["status"] = "created"
                task["goal"] = event.payload.get("goal")
            elif event.type == EventType.TASK_ASSIGNED.value:
                task["status"] = "assigned"
                task["agent_id"] = event.payload.get("agent_id") or event.agent_id
            elif event.type == EventType.TASK_STARTED.value:
                task["status"] = "started"
            elif event.type == EventType.TASK_COMPLETED.value:
                task["status"] = "completed"
            elif event.type == EventType.TASK_FAILED.value:
                task["status"] = "failed"
                task["failure"] = event.payload.get("reason") or event.payload.get("error")
                state["failures"].append({"task_id": task_id, "event_id": event.id, "reason": task["failure"]})
            elif event.type == EventType.TASK_BLOCKED.value:
                task["status"] = "blocked"
        if _is_collaboration_event(event):
            event_buffers["collaboration"].append(event)
            state["collaboration"] = CollaborationStateBuilder().build(event_buffers["collaboration"])
        if _is_learning_event(event):
            event_buffers["learning"].append(event)
            learning_state = LearningStateBuilder().build(event_buffers["learning"])
            state["organizational_learning"] = learning_state
            state["recommendations"] = learning_state["recommendations"]
            state["policy_updates"] = learning_state["policy_updates"]
        if _is_governance_event(event):
            event_buffers["governance"].append(event)
            state["governance"] = GovernanceStateBuilder().build(event_buffers["governance"])
        if _is_runtime_core_event(event):
            event_buffers["runtime_core"].append(event)
            state["runtime_core"] = RuntimeCoreStateBuilder().build(event_buffers["runtime_core"])
        if _is_world_event(event):
            event_buffers["world"].append(event)
            state["world"] = WorldStateBuilder().build(event_buffers["world"])
        if _is_counterfactual_event(event):
            event_buffers["counterfactual"].append(event)
            state["counterfactual"] = CounterfactualProjection().build(event_buffers["counterfactual"])
        if _is_scenario_event(event):
            event_buffers["scenarios"].append(event)
            state["scenarios"] = ScenarioProjection().build(event_buffers["scenarios"])
        if _is_foresight_event(event):
            event_buffers["foresight"].append(event)
            state["foresight"] = ForesightProjection().build(event_buffers["foresight"])
        if _is_meta_reasoning_event(event):
            event_buffers["meta_reasoning"].append(event)
            state["reasoning"] = MetaReasoningProjection().build(event_buffers["meta_reasoning"])
        if _is_uncertainty_event(event):
            event_buffers["uncertainty"].append(event)
            state["uncertainty"] = UncertaintyProjection().build(event_buffers["uncertainty"])
        if _is_knowledge_gap_event(event):
            event_buffers["knowledge_gaps"].append(event)
            state["knowledge_gaps"] = _build_knowledge_gap_projection(event_buffers["knowledge_gaps"])
        if _is_information_seeking_event(event):
            event_buffers["information_seeking"].append(event)
            state["information_seeking"] = InformationSeekingProjection().build(event_buffers["information_seeking"])
        if not _is_known_event(event.type):
            state.setdefault("unknown_events", []).append({"id": event.id, "type": event.type})
            foundations = state.setdefault(
                "foundations",
                {"ordering": "uuid7", "payload_version": 1, "unknown_event_count": 0},
            )
            foundations["unknown_event_count"] = int(foundations.get("unknown_event_count", 0)) + 1
        if event.type == EventType.SELECTION_DECISION.value:
            state["decisions"].append(
                {
                    "task_id": event.payload.get("task_id"),
                    "agent_id": event.payload.get("agent_id"),
                    "total_score": event.payload.get("total_score"),
                    "event_id": event.id,
                }
            )


def _is_collaboration_event(event: EventRead) -> bool:
    return event.type.startswith(("collaboration_", "delegation_", "negotiation_", "proposal_")) or event.type in {
        EventType.VOTE_CAST.value,
        EventType.CONSENSUS_REACHED.value,
        EventType.CONSENSUS_FAILED.value,
        EventType.SUPERVISOR_INTERVENTION.value,
    }


def _is_learning_event(event: EventRead) -> bool:
    return (
        event.type.startswith(("learning_cycle_", "recommendation_", "policy_update_"))
        or event.type == EventType.ORGANIZATIONAL_PATTERN_DISCOVERED.value
    )


def _copy_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "tasks": {key: dict(value) for key, value in state["tasks"].items()},
        "decisions": [dict(item) for item in state["decisions"]],
        "failures": [dict(item) for item in state["failures"]],
        "collaboration": dict(state.get("collaboration", {})),
        "organizational_learning": dict(state.get("organizational_learning", {})),
        "recommendations": dict(state.get("recommendations", {})),
        "policy_updates": dict(state.get("policy_updates", {})),
        "governance": dict(state.get("governance", {})),
        "runtime_core": dict(state.get("runtime_core", {})),
        "world": dict(state.get("world", {})),
        "counterfactual": dict(state.get("counterfactual", {})),
        "scenarios": dict(state.get("scenarios", {})),
        "foresight": dict(state.get("foresight", {})),
        "reasoning": dict(state.get("reasoning", {})),
        "uncertainty": dict(state.get("uncertainty", {})),
        "knowledge_gaps": dict(state.get("knowledge_gaps", {})),
        "information_seeking": dict(state.get("information_seeking", {})),
        "unknown_events": [dict(item) for item in state.get("unknown_events", [])],
        "belief": dict(state.get("belief", {})),
        "contradiction": dict(state.get("contradiction", {})),
        "revision": dict(state.get("revision", {})),
        "evidence": dict(state.get("evidence", {})),
        "calibration": dict(state.get("calibration", {})),
        "drift": {key: dict(value) for key, value in state.get("drift", {}).items()},
        "reputation": dict(state.get("reputation", {})),
        "arbitration": dict(state.get("arbitration", {})),
        "telemetry": dict(state.get("telemetry", {})),
        "routing": dict(state.get("routing", {})),
        "capabilities": dict(state.get("capabilities", {})),
        "learning": dict(state.get("learning", {})),
        "dynamics": dict(state.get("dynamics", {})),
        "causal": dict(state.get("causal", {})),
        "fusion": dict(state.get("fusion", {})),
        "decision": dict(state.get("decision", {})),
        "meta_policy": dict(state.get("meta_policy", {})),
        "attribution": dict(state.get("attribution", {})),
        "attention": dict(state.get("attention", {})),
        "workspace": dict(state.get("workspace", {})),
        "episodic": dict(state.get("episodic", {})),
        "semantic": dict(state.get("semantic", {})),
        "resilience": dict(state.get("resilience", {})),
        "recovery_consensus": dict(state.get("recovery_consensus", {})),
        "failure_memory": dict(state.get("failure_memory", {})),
        "adaptive_recovery": dict(state.get("adaptive_recovery", {})),
        "predictive_failure": dict(state.get("predictive_failure", {})),
        "mitigation_learning": dict(state.get("mitigation_learning", {})),
        "learning_safety": dict(state.get("learning_safety", {})),
        "self_repair": dict(state.get("self_repair", {})),
        "policy_routing": dict(state.get("policy_routing", {})),
        "policy_competition": dict(state.get("policy_competition", {})),
        "soft_repair": dict(state.get("soft_repair", {})),
        "meta_scoring": dict(state.get("meta_scoring", {})),
        "self_play": dict(state.get("self_play", {})),
        "meta_optimizer": dict(state.get("meta_optimizer", {})),
        "meta_meta_scoring": dict(state.get("meta_meta_scoring", {})),
        "objective_system": dict(state.get("objective_system", {})),
        "tradeoff": dict(state.get("tradeoff", {})),
        "value_alignment": dict(state.get("value_alignment", {})),
        "foundations": dict(state.get("foundations", {})),
    }


def _is_governance_event(event: EventRead) -> bool:
    return event.type.startswith("governance_")


def _is_runtime_core_event(event: EventRead) -> bool:
    return event.type in {
        "pipeline_run_started",
        "pipeline_state_changed",
        "objective_received",
        "governance_precheck_completed",
        "economic_evaluation_completed",
        "strategic_plan_created",
        "goal_decomposition_completed",
        "execution_plan_created",
        "arbitration_completed",
        "final_decision_recorded",
        "scheduler_execution_started",
        "runtime_feedback_recorded",
        "prediction_error_detected",
        "model_update_proposed",
        "pipeline_run_completed",
        "pipeline_run_failed",
    }


def _is_world_event(event: EventRead) -> bool:
    return event.type in {
        EventType.WORLD_STATE_OBSERVED.value,
        EventType.WORLD_SIMULATION_RUN.value,
    }


def _is_counterfactual_event(event: EventRead) -> bool:
    return event.type.startswith("counterfactual_")


def _is_scenario_event(event: EventRead) -> bool:
    return event.type.startswith("scenario_")


def _is_foresight_event(event: EventRead) -> bool:
    return event.type.startswith("foresight_")


def _is_meta_reasoning_event(event: EventRead) -> bool:
    return event.type in {
        EventType.META_REASONING_STARTED.value,
        EventType.META_REASONING_COMPLETED.value,
        EventType.DECISION_EXPLAINED.value,
    }


def _is_uncertainty_event(event: EventRead) -> bool:
    return event.type in {
        EventType.UNCERTAINTY_ESTIMATED.value,
        EventType.CONFIDENCE_CALIBRATED.value,
    }


def _is_knowledge_gap_event(event: EventRead) -> bool:
    return event.type == EventType.KNOWLEDGE_GAP_DETECTED.value


def _is_information_seeking_event(event: EventRead) -> bool:
    return event.type.startswith("information_")


def _build_knowledge_gap_projection(events: list[EventRead]) -> dict[str, Any]:
    gaps: list[dict[str, Any]] = []
    topics: list[str] = []
    seen_topics: set[str] = set()
    for event in canonical_event_sort(events):
        gaps.append(event.payload)
        topic = event.payload.get("topic")
        if isinstance(topic, str) and topic not in seen_topics:
            topics.append(topic)
            seen_topics.add(topic)
    return {"gaps": gaps, "topics": topics, "count": len(gaps)}


def _task_statuses(state: dict[str, Any]) -> dict[str, str]:
    return {task_id: task.get("status", "unknown") for task_id, task in state["tasks"].items()}


def _dict_delta(left: dict[str, Any], right: dict[str, Any]) -> dict[str, dict[str, Any]]:
    keys = sorted(set(left) | set(right))
    return {key: {"left": left.get(key), "right": right.get(key)} for key in keys if left.get(key) != right.get(key)}


def _list_delta(left: list[dict[str, Any]], right: list[dict[str, Any]]) -> dict[str, Any]:
    return {"left_count": len(left), "right_count": len(right), "changed": left != right}


_SEEN_ID_BUCKETS: dict[str, str] = {
    "arbitration": "_contexts",
    "belief": "_contexts",
    "calibration": "_contexts",
    "capabilities": "_agents",
    "contradiction": "_contexts",
    "learning": "_pairs",
    "reputation": "_agents",
    "revision": "_contexts",
    "routing": "_types",
    "telemetry": "_agents",
}

_REDUCER_EVENT_TYPES: dict[str, frozenset[str]] = {
    "adaptive_recovery": frozenset(
        {
            EventType.RECOVERY_CHAIN_CREATED.value,
            EventType.RECOVERY_STEP_STARTED.value,
            EventType.RECOVERY_STEP_FAILED.value,
            EventType.RECOVERY_STEP_SUCCEEDED.value,
            EventType.RECOVERY_STRATEGY_SWITCHED.value,
            EventType.ADAPTIVE_RECOVERY_COMPLETED.value,
        }
    ),
    "attention": frozenset(
        {
            EventType.ATTENTION_ALLOCATED.value,
            EventType.RESOURCE_BUDGET_UPDATED.value,
            EventType.ATTENTION_REALLOCATED.value,
        }
    ),
    "attribution": frozenset(
        {
            EventType.SIGNAL_CREDIT_ASSIGNED.value,
            EventType.SIGNAL_ATTRIBUTION_UPDATED.value,
            EventType.SIGNAL_IMPORTANCE_CHANGED.value,
        }
    ),
    "causal": frozenset(
        {
            EventType.AGENT_COUNTERFACTUAL_RUN.value,
            EventType.AGENT_CAUSAL_IMPACT_RECORDED.value,
        }
    ),
    "decision": frozenset({EventType.DECISION_COMPUTED.value}),
    "dynamics": frozenset(
        {
            EventType.AGENT_CAPABILITY_DRIFT_DETECTED.value,
            EventType.AGENT_CAPABILITY_TREND_UPDATED.value,
            EventType.AGENT_CAPABILITY_FORECAST_UPDATED.value,
        }
    ),
    "episodic": frozenset(
        {
            EventType.EPISODE_CREATED.value,
            EventType.EPISODE_RETRIEVED.value,
            EventType.EPISODE_FORGOTTEN.value,
        }
    ),
    "evidence": frozenset(
        {
            EventType.EVIDENCE_RECORDED.value,
            EventType.TRUST_UPDATED.value,
        }
    ),
    "failure_memory": frozenset(
        {
            EventType.FAILURE_MEMORY_STORED.value,
            EventType.FAILURE_MEMORY_RETRIEVED.value,
            EventType.FAILURE_PATTERN_DETECTED.value,
            EventType.RECOVERY_EXPERIENCE_UPDATED.value,
            EventType.RECOVERY_LEARNING_APPLIED.value,
            EventType.RECOVERY_COMPLETED.value,
            EventType.RECOVERY_FAILED.value,
        }
    ),
    "fusion": frozenset(
        {
            EventType.FUSION_COMPUTED.value,
            EventType.SIGNAL_CALIBRATED.value,
        }
    ),
    "learning_safety": frozenset(
        {
            EventType.EXPLORATION_TRIGGERED.value,
            EventType.SIMULATION_WEIGHT_CAPPED.value,
            EventType.LEARNING_DRIFT_DETECTED.value,
        }
    ),
    "meta_meta_scoring": frozenset({EventType.EVALUATOR_PROFILE_UPDATED.value}),
    "meta_optimizer": frozenset(
        {
            EventType.WEIGHTS_ADAPTED.value,
            EventType.META_OPTIMIZER_GUARDED.value,
        }
    ),
    "meta_policy": frozenset(
        {
            EventType.POLICY_EVALUATED.value,
            EventType.POLICY_UPDATED.value,
            EventType.POLICY_DIVERGENCE_DETECTED.value,
        }
    ),
    "meta_scoring": frozenset({EventType.SCORING_PROFILE_UPDATED.value}),
    "mitigation_learning": frozenset(
        {
            EventType.OUTCOME_MEASURED.value,
            EventType.MITIGATION_EVALUATED.value,
            EventType.STRATEGY_UPDATED.value,
            EventType.POLICY_IMPROVED.value,
        }
    ),
    "objective_system": frozenset(
        {
            EventType.OBJECTIVE_UPDATED.value,
            EventType.OBJECTIVE_REBALANCED.value,
        }
    ),
    "policy_competition": frozenset({EventType.COMPETITION_HELD.value}),
    "policy_routing": frozenset(
        {
            EventType.POLICY_FAMILY_SELECTED.value,
            EventType.FAMILY_CANDIDATE_EVALUATED.value,
        }
    ),
    "predictive_failure": frozenset(
        {
            EventType.PREDICTIVE_SIGNAL_DETECTED.value,
            EventType.FAILURE_RISK_COMPUTED.value,
            EventType.FAILURE_PREDICTED.value,
            EventType.PROACTIVE_MITIGATION_PLANNED.value,
            EventType.PROACTIVE_RECOVERY_EXECUTED.value,
            EventType.FAILURE_AVOIDED.value,
        }
    ),
    "recovery_consensus": frozenset(
        {
            EventType.RECOVERY_STRATEGIES_GENERATED.value,
            EventType.RECOVERY_STRATEGY_EVALUATED.value,
            EventType.RECOVERY_CONSENSUS_REACHED.value,
            EventType.RECOVERY_STRATEGY_REJECTED.value,
            EventType.RECOVERY_STRATEGY_SELECTED.value,
        }
    ),
    "resilience": frozenset(
        {
            EventType.RESILIENCE_ANOMALY_DETECTED.value,
            EventType.RESILIENCE_RECOVERY_PLANNED.value,
            EventType.RESILIENCE_RECOVERY_CANCELLED.value,
            EventType.RESILIENCE_SNAPSHOT_CREATED.value,
            EventType.RESILIENCE_FAILURE_ANALYZED.value,
            EventType.RECOVERY_FAILED.value,
        }
    ),
    "self_play": frozenset({EventType.MATCH_PLAYED.value}),
    "self_repair": frozenset(
        {
            EventType.POLICY_SNAPSHOTTED.value,
            EventType.POLICY_VALIDATION_FAILED.value,
            EventType.ROLLBACK_TRIGGERED.value,
            EventType.ROLLBACK_COMPLETED.value,
            EventType.SYSTEM_RECOVERED.value,
        }
    ),
    "semantic": frozenset(
        {
            EventType.SEMANTIC_CONCEPT_CREATED.value,
            EventType.SEMANTIC_CONCEPT_UPDATED.value,
            EventType.SEMANTIC_CONCEPT_FORGOTTEN.value,
        }
    ),
    "soft_repair": frozenset({EventType.POLICY_BLENDED.value}),
    "tradeoff": frozenset(
        {
            EventType.TRADEOFF_ANALYZED.value,
            EventType.UTILITY_COMPUTED.value,
        }
    ),
    "value_alignment": frozenset({EventType.ALIGNMENT_FAILED.value}),
    "workspace": frozenset(
        {
            EventType.WORKSPACE_UPDATED.value,
            EventType.WORKSPACE_ITEM_ADDED.value,
            EventType.WORKSPACE_ITEM_REMOVED.value,
        }
    ),
}


def _should_snapshot_reducer(key: str, reducer: Any, event_type: str) -> bool:
    bucket_attr = _SEEN_ID_BUCKETS.get(key)
    if bucket_attr is not None:
        return bool(getattr(reducer, bucket_attr, None))
    handled = _REDUCER_EVENT_TYPES.get(key)
    return handled is None or event_type in handled


def _apply_reducers(
    state: dict[str, Any],
    event: EventRead,
    reducers: list[tuple[str, Any]],
) -> None:
    first_pass = "default" not in state.get("workspace", {})
    event_type = str(getattr(event, "type", ""))
    for key, reducer in reducers:
        reducer.apply(event)
        if first_pass or _should_snapshot_reducer(key, reducer, event_type):
            state[key] = reducer.all_snapshots()


def _rebuild_learning_buffer(state: dict[str, Any], events: list[EventRead]) -> None:
    learning_state = LearningStateBuilder().build(events)
    state["organizational_learning"] = learning_state
    state["recommendations"] = learning_state["recommendations"]
    state["policy_updates"] = learning_state["policy_updates"]


_BUFFER_DISPATCH: tuple[tuple[Any, str, Any], ...] = (
    (
        _is_collaboration_event,
        "collaboration",
        lambda s, evts: s.__setitem__("collaboration", CollaborationStateBuilder().build(evts)),
    ),
    (_is_learning_event, "learning", _rebuild_learning_buffer),
    (
        _is_governance_event,
        "governance",
        lambda s, evts: s.__setitem__("governance", GovernanceStateBuilder().build(evts)),
    ),
    (
        _is_runtime_core_event,
        "runtime_core",
        lambda s, evts: s.__setitem__("runtime_core", RuntimeCoreStateBuilder().build(evts)),
    ),
    (_is_world_event, "world", lambda s, evts: s.__setitem__("world", WorldStateBuilder().build(evts))),
    (
        _is_counterfactual_event,
        "counterfactual",
        lambda s, evts: s.__setitem__("counterfactual", CounterfactualProjection().build(evts)),
    ),
    (
        _is_scenario_event,
        "scenarios",
        lambda s, evts: s.__setitem__("scenarios", ScenarioProjection().build(evts)),
    ),
    (
        _is_foresight_event,
        "foresight",
        lambda s, evts: s.__setitem__("foresight", ForesightProjection().build(evts)),
    ),
    (
        _is_meta_reasoning_event,
        "meta_reasoning",
        lambda s, evts: s.__setitem__("reasoning", MetaReasoningProjection().build(evts)),
    ),
    (
        _is_uncertainty_event,
        "uncertainty",
        lambda s, evts: s.__setitem__("uncertainty", UncertaintyProjection().build(evts)),
    ),
    (
        _is_knowledge_gap_event,
        "knowledge_gaps",
        lambda s, evts: s.__setitem__("knowledge_gaps", _build_knowledge_gap_projection(evts)),
    ),
    (
        _is_information_seeking_event,
        "information_seeking",
        lambda s, evts: s.__setitem__("information_seeking", InformationSeekingProjection().build(evts)),
    ),
)


def _apply_pre_cursor_state(state: dict[str, Any], event: EventRead) -> None:
    if str(getattr(event, "type", "")) == EventType.BELIEF_DRIFT_DETECTED.value:
        payload = getattr(event, "payload", None)
        if isinstance(payload, dict):
            context_key = payload.get("context_key", "default")
            if not isinstance(context_key, str) or not context_key:
                context_key = "default"
            prev = state["drift"].get(context_key, {"context_key": context_key, "count": 0})
            state["drift"][context_key] = {"context_key": context_key, "count": int(prev.get("count", 0)) + 1}
    _apply_pre_cursor_task(state, event)
    if not _is_known_event(event.type):
        state.setdefault("unknown_events", []).append({"id": event.id, "type": event.type})
        foundations = state.setdefault(
            "foundations",
            {"ordering": "uuid7", "payload_version": 1, "unknown_event_count": 0},
        )
        foundations["unknown_event_count"] = int(foundations.get("unknown_event_count", 0)) + 1
    if event.type == EventType.SELECTION_DECISION.value:
        state["decisions"].append(
            {
                "task_id": event.payload.get("task_id"),
                "agent_id": event.payload.get("agent_id"),
                "total_score": event.payload.get("total_score"),
                "event_id": event.id,
            }
        )


def _apply_pre_cursor_task(state: dict[str, Any], event: EventRead) -> None:
    task_id = event.payload.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return
    task = state["tasks"].setdefault(task_id, {"task_id": task_id, "status": "unknown"})
    if event.type == EventType.TASK_CREATED.value:
        task["status"] = "created"
        task["goal"] = event.payload.get("goal")
    elif event.type == EventType.TASK_ASSIGNED.value:
        task["status"] = "assigned"
        task["agent_id"] = event.payload.get("agent_id") or event.agent_id
    elif event.type == EventType.TASK_STARTED.value:
        task["status"] = "started"
    elif event.type == EventType.TASK_COMPLETED.value:
        task["status"] = "completed"
    elif event.type == EventType.TASK_FAILED.value:
        task["status"] = "failed"
        task["failure"] = event.payload.get("reason") or event.payload.get("error")
        state["failures"].append({"task_id": task_id, "event_id": event.id, "reason": task["failure"]})
    elif event.type == EventType.TASK_BLOCKED.value:
        task["status"] = "blocked"


def _ingest_pre_cursor(
    state: dict[str, Any],
    event: EventRead,
    reducers: list[tuple[str, Any]],
    event_buffers: dict[str, list[EventRead]],
) -> None:
    for _key, reducer in reducers:
        reducer.apply(event)
    _apply_pre_cursor_state(state, event)
    for matches, buffer_key, _rebuild in _BUFFER_DISPATCH:
        if matches(event):
            event_buffers[buffer_key].append(event)


def _flush_pre_cursor(
    state: dict[str, Any],
    reducers: list[tuple[str, Any]],
    event_buffers: dict[str, list[EventRead]],
    cursor: int,
) -> None:
    if cursor <= 0:
        return
    for key, reducer in reducers:
        state[key] = reducer.all_snapshots()
    for _matches, buffer_key, rebuild in _BUFFER_DISPATCH:
        if event_buffers[buffer_key]:
            rebuild(state, event_buffers[buffer_key])
