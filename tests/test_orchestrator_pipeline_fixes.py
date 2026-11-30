from __future__ import annotations

import re
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep
from unittest.mock import patch

from sqlmodel import select

from allbrain.domains.analysis.world import (
    BetaPredictor,
    EnvironmentTracker,
    TransitionLearner,
)
from allbrain.domains.analysis.world.environment import _git_state
from allbrain.domains.governance.governance import GovernanceMetrics, GovernanceStateBuilder
from allbrain.domains.governance.reliability import ReliabilityMetrics
from allbrain.domains.memory.observability import ObservabilityBuilder, SpanExporter, Tracer
from allbrain.domains.memory.resume.orchestrated import OrchestratedResumeEngine
from allbrain.domains.memory.runtime_core import SystemDecisionPipeline
from allbrain.domains.memory.runtime_core.bridge_executor import _shutdown_executor, execute_bridge
from allbrain.domains.memory.runtime_core.contracts import EconomicEvaluation
from allbrain.events import EventType
from allbrain.models.entities import QueueItemRecord, WorkerLeaseRecord, utc_now
from allbrain.orchestrator.task_state import TaskStateReducer
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.knowledge import (
    detect_knowledge_gaps_impl,
    estimate_uncertainty_impl,
)
from allbrain.server.tools.knowledge import (
    register_tools as register_knowledge_tools,
)
from allbrain.server.tools.orchestrator import (
    orchestrate_project_impl,
    run_decision_pipeline_impl,
)
from allbrain.server.tools.orchestrator import (
    register_tools as register_orchestrator_tools,
)
from allbrain.server.tools.tasks import assign_task_impl, create_task_impl, delete_task_impl
from allbrain.server.tools.world import simulate_action_impl
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context


def _objective(**overrides):
    base = {
        "objective_id": "obj_fix",
        "task_id": "task_fix",
        "goal": "Validate orchestrator and pipeline fixes",
        "kind": "implementation",
        "priority": 4,
        "risk_level": "low",
        "expected_value": 120,
        "estimated_cost": 10,
        "confidence": 0.9,
        "agent_id": "codex",
    }
    base.update(overrides)
    return base


# ── Plan 4A: Soft-deleted tasks excluded from queue & orchestrator ─────────


def test_soft_deleted_task_excluded_from_agent_queue_and_decision_view(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert create_task_impl(context, task_id="task_del", goal="Temporary task", kind="implementation", priority=5).ok
    assert assign_task_impl(context, task_id="task_del", agent_id="codex").ok
    assert delete_task_impl(context, task_id="task_del", reason="obsolete").ok

    events = context.repository.list_visible_events(project_path=context.project_path, limit=100)
    state = TaskStateReducer().build(events)

    assert "task_del" in state["deleted_task_ids"]
    assert "task_del" not in state["open_task_ids"]
    assert state["agent_queue"] == {}

    resumed = OrchestratedResumeEngine().build(events=events)
    assert resumed["decision_view"]["required_action"] == "none"
    assert resumed["decision_view"]["next_step"] == "no active task"

    orchestrated = orchestrate_project_impl(context, detail="full", include_git=False, use_snapshot=False)
    assert orchestrated.ok
    assert orchestrated.data["decision_view"]["required_action"] == "none"
    assert "task_del" not in str(orchestrated.data["decision_view"])


# ── Plan 4B: WorkerLeaseRecord expired on _recover_expired ─────────────────


def test_recover_expired_marks_worker_lease_record_expired(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    coordinator = QueueCoordinator(context, max_attempts=3)
    queued = coordinator.enqueue_task(
        task_id="task_lease",
        goal="Check lease expiry cleanup",
        agent_id="codex",
    )
    claimed = coordinator.claim(agent_id="codex", server_instance_id="worker-1", lease_ttl_seconds=30)
    assert claimed is not None
    first_lease_id = claimed["lease_id"]

    with open_write_session(context.repository.engine) as db:
        record = db.get(QueueItemRecord, queued["queue_item_id"])
        assert record is not None
        record.lease_expires_at = utc_now() - timedelta(seconds=5)
        db.add(record)

    reclaimed = coordinator.claim(agent_id="codex", server_instance_id="worker-2", lease_ttl_seconds=30)
    assert reclaimed is not None
    assert reclaimed["lease_id"] != first_lease_id

    with open_session(context.repository.engine) as db:
        old_lease = db.get(WorkerLeaseRecord, first_lease_id)
        assert old_lease is not None
        assert old_lease.state == "expired"
        assert old_lease.released_at is not None

        active_leases = db.exec(
            select(WorkerLeaseRecord).where(
                WorkerLeaseRecord.queue_item_id == queued["queue_item_id"],
                WorkerLeaseRecord.state == "active",
            )
        ).all()
        assert len(active_leases) == 1
        assert active_leases[0].id == reclaimed["lease_id"]


# ── Plan 4C: Decision pipeline fixes ───────────────────────────────────────


def test_rejected_pipeline_run_does_not_emit_orphan_tasks(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = SystemDecisionPipeline().run(
        context,
        _objective(task_id="task_orphan", risk_level="high", alignment_decay_risk=0.95, confidence=0.8),
        execute_mode="event_only",
    )
    assert result["status"] == "BLOCKED"
    assert result["final_decision"]["action"] == "reject"

    events = context.repository.list_events(project_path=context.project_path, limit=200)
    event_types = {e.type for e in events}
    assert EventType.TASK_CREATED.value not in event_types
    assert EventType.SUBTASK_CREATED.value not in event_types
    assert EventType.TASK_DEPENDENCY_ADDED.value not in event_types


def test_subtask_dependency_edges_reference_real_subtask_ids(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = SystemDecisionPipeline().run(
        context,
        _objective(task_id="task_dep", kind="implementation", risk_level="low"),
        execute_mode="event_only",
    )
    assert result["status"] == "COMPLETED"

    events = context.repository.list_events(project_path=context.project_path, limit=200)
    task_state = TaskStateReducer().build(events)

    assert {"task_id": "task_dep:tests", "depends_on": "task_dep:main"} in task_state["dependencies"]
    assert {"task_id": "task_dep", "depends_on": "task_dep:main"} not in task_state["dependencies"]
    subtasks = task_state["tasks"]["task_dep"]["subtasks"]
    assert subtasks["task_dep:tests"]["depends_on"] == ["task_dep:main"]


def test_foresight_meta_reasoning_forwards_plans_and_spread(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    result = SystemDecisionPipeline().run(
        context,
        _objective(kind="deploy"),
        execute_mode="event_only",
        enable_foresight=True,
        enable_meta_reasoning=True,
        enable_uncertainty=True,
    )
    assert result["status"] == "COMPLETED"
    assert len(result["foresight"]["plans"]) == 4
    assert result["foresight"]["plan_spread"] > 0.0
    assert len(result["meta_reasoning"]["rejected"]) >= 1
    assert result["meta_reasoning"]["confidence"]["evidence_count"] == 4


def test_governance_coordinator_persists_across_pipeline_calls_per_project(tmp_path: Path) -> None:
    context_a = make_context(tmp_path / "proj_a")
    context_b = make_context(tmp_path / "proj_b")
    bad_obj = _objective(
        change_type="architecture_change",
        risk_level="high",
        alignment_decay_risk=0.95,
        confidence=0.3,
        trajectory_confidence=0.3,
    )

    first = run_decision_pipeline_impl(context_a, objective=bad_obj, execute_mode="event_only")
    second = run_decision_pipeline_impl(context_a, objective=bad_obj, execute_mode="event_only")
    third = run_decision_pipeline_impl(context_a, objective=bad_obj, execute_mode="event_only")

    assert first.data["governance"]["governance_decision"]["decision"] == "reject_expansion"
    assert second.data["governance"]["governance_decision"]["decision"] == "reject_expansion"
    assert third.data["governance"]["governance_decision"]["decision"] == "escalate_to_supervision"
    assert "supervisor escalation required" in third.data["governance"]["governance_decision"]["reasoning"]

    isolated = run_decision_pipeline_impl(context_b, objective=bad_obj, execute_mode="event_only")
    assert isolated.data["governance"]["governance_decision"]["decision"] == "reject_expansion"


def test_governance_metrics_and_state_recognize_precheck_completed(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    run_decision_pipeline_impl(context, objective=_objective(), execute_mode="event_only")
    events = context.repository.list_events(project_path=context.project_path, limit=200)

    metrics = GovernanceMetrics().build(events)
    state = GovernanceStateBuilder().build(events)

    assert sum(metrics["decision_counts"].values()) == 1
    assert len(state["decisions"]) == 1
    assert len(state["reviews"]) == 1


def test_bridge_executor_recycles_on_timeout_without_pool_starvation() -> None:
    def hung_call():
        sleep(0.08)
        return {}

    def fallback_call():
        return EconomicEvaluation(
            objective_id="obj",
            decision="invest",
            risk_level="low",
            expected_value=10.0,
            estimated_cost=2.0,
            roi=4.0,
            net_value=8.0,
            risk_adjusted_value=7.2,
            confidence=0.9,
            engine_id="fallback",
        )

    for _ in range(3):
        out = execute_bridge(
            hung_call,
            fallback=fallback_call,
            model_type=EconomicEvaluation,
            engine_id="hung",
            timeout_ms=5,
        )
        assert out["fallback_used"] is True
        assert out["fallback_reason"] == "timeout"

    fast = execute_bridge(
        fallback_call,
        fallback=fallback_call,
        model_type=EconomicEvaluation,
        engine_id="fast",
        timeout_ms=200,
    )
    assert fast["fallback_used"] is False
    assert fast["engine_id"] == "fast"
    assert callable(_shutdown_executor)


def test_orchestrator_and_knowledge_docstrings_are_accurate(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    registered: dict[str, object] = {}

    class DummyMCP:
        def tool(self, fn=None, **kwargs):
            def register(candidate):
                registered[candidate.__name__] = candidate
                return candidate

            return register if fn is None else register(fn)

    register_orchestrator_tools(DummyMCP(), context)
    register_knowledge_tools(DummyMCP(), context)

    pipeline_doc = registered["run_decision_pipeline"].__doc__ or ""
    assert "'mock_runtime'" in pipeline_doc
    assert "'queued_runtime'" in pipeline_doc
    assert "enable_foresight" in pipeline_doc

    info_gain_doc = registered["estimate_information_gain"].__doc__ or ""
    assert "estimate_information_gain_v2" not in info_gain_doc
    for action in (
        "request_feedback",
        "collect_history",
        "run_simulation",
        "gather_samples",
        "observe_environment",
    ):
        assert action in info_gain_doc


# ── Plan 4D: World model security & learning fixes ─────────────────────────


def test_environment_tracker_scopes_git_and_preserves_socket_timeout(tmp_path: Path) -> None:
    non_repo = tmp_path / "isolated_non_repo"
    non_repo.mkdir()
    prev_timeout = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(None)
        tracker = EnvironmentTracker(project_path=str(non_repo))
        state = tracker.capture()
        assert socket.getdefaulttimeout() is None
        assert _git_state(str(non_repo)) == {}
        assert state.environment_state == {}
    finally:
        socket.setdefaulttimeout(prev_timeout)


def test_simulate_action_includes_action_in_event_payload(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    res = simulate_action_impl(context, action="run_tests")
    assert res.ok
    events = context.repository.list_events(project_path=context.project_path, limit=50)
    sim_event = next(e for e in events if e.type == EventType.WORLD_SIMULATION_RUN.value)
    assert sim_event.payload.get("action") == "run_tests"


def test_world_learners_prioritize_real_outcomes_over_synthetic_simulations(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for _ in range(4):
        assert simulate_action_impl(context, action="run_tests").ok

    events_only_sim = context.repository.list_events(project_path=context.project_path, limit=100)
    predictor = BetaPredictor()
    predictor.learn_from_events(events_only_sim)
    assert predictor.total_observations == 0

    learner = TransitionLearner()
    learner.learn(events_only_sim)
    assert learner.total_transitions == 0

    for idx in range(3):
        assert save_event_impl(
            context,
            type=EventType.TASK_FAILED.value,
            payload={"task_id": f"t_{idx}", "action": "run_tests", "reason": "flake"},
        ).ok

    events_with_outcomes = context.repository.list_events(project_path=context.project_path, limit=100)
    predictor2 = BetaPredictor()
    predictor2.learn_from_events(events_with_outcomes)
    pred = predictor2.predict("run_tests")
    assert pred is not None
    success_prob, risk, _, _ = pred
    assert success_prob < 0.3
    assert risk > 0.7


# ── Plan 4E: Live knowledge tools ──────────────────────────────────────────


def test_knowledge_tools_derive_live_metrics_and_filter_quarantine(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    cold_gaps = detect_knowledge_gaps_impl(context, decision_id="dec_live")
    assert cold_gaps.ok
    cold_topics = {g["topic"] for g in cold_gaps.data["gaps"]}
    assert {"insufficient_samples", "missing_history", "missing_feedback"} <= cold_topics

    for idx in range(6):
        assert save_event_impl(
            context,
            type=EventType.TASK_COMPLETED.value,
            payload={"task_id": f"task_{idx}", "decision_id": "dec_live"},
        ).ok
        assert save_event_impl(
            context,
            type=EventType.FINAL_DECISION_RECORDED.value,
            payload={"decision_id": "dec_live", "action": "accept", "confidence": 0.9},
        ).ok

    warm_u = estimate_uncertainty_impl(context, decision_id="dec_live")
    warm_gaps = detect_knowledge_gaps_impl(context, decision_id="dec_live")
    assert warm_u.ok and warm_gaps.ok
    warm_topics = {g["topic"] for g in warm_gaps.data["gaps"]}
    assert "insufficient_samples" not in warm_topics
    assert "missing_history" not in warm_topics
    assert "missing_feedback" not in warm_topics
    assert warm_u.data["confidence"] > 0.75


# ── Plan 4F: Reliability metrics & observability exporter fixes ────────────


def test_reliability_metrics_active_leases_queue_depth_and_restarted_workers(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    assert save_event_impl(context, type=EventType.WORKER_STARTED.value, payload={"worker_id": "w1"}).ok
    assert save_event_impl(context, type=EventType.WORKER_STOPPED.value, payload={"worker_id": "w1"}).ok
    assert save_event_impl(context, type=EventType.WORKER_STARTED.value, payload={"worker_id": "w1"}).ok

    assert save_event_impl(context, type=EventType.LEASE_ACQUIRED.value, payload={"lease_id": "l1"}).ok
    assert save_event_impl(context, type=EventType.LEASE_RENEWED.value, payload={"lease_id": "l1"}).ok
    assert save_event_impl(context, type=EventType.LEASE_RENEWED.value, payload={"lease_id": "l1"}).ok

    assert save_event_impl(context, type=EventType.QUEUE_ITEM_ENQUEUED.value, payload={"queue_backend": "sqlite"}).ok
    assert save_event_impl(context, type=EventType.QUEUE_ITEM_DEQUEUED.value, payload={"queue_backend": "sqlite"}).ok
    assert save_event_impl(
        context, type=EventType.TASK_REQUEUED.value, payload={"task_id": "t1", "queue_backend": "sqlite"}
    ).ok

    events = context.repository.list_events(project_path=context.project_path, limit=100)
    metrics = ReliabilityMetrics().build(events)

    assert metrics["active_workers"] == 1
    assert metrics["active_leases"] == 1
    assert metrics["queue_depth_by_backend"]["sqlite"] == 1


def test_observability_builder_builds_spans_once_and_exports_valid_otel_and_prometheus(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for idx in range(2):
        tid = f"wf_{idx}"
        assert save_event_impl(
            context,
            type=EventType.TASK_CREATED.value,
            payload={"task_id": tid, "workflow_id": tid, "goal": f"Goal {idx}"},
        ).ok
        assert save_event_impl(
            context,
            type=EventType.AGENT_EXECUTION_COMPLETED.value,
            payload={"task_id": tid, "workflow_id": tid, "node_id": "n1", "agent_id": "codex", "duration_ms": 100},
        ).ok

    events = context.repository.list_events(project_path=context.project_path, limit=100)
    real_build_spans = Tracer.build_spans
    with patch.object(Tracer, "build_spans", autospec=True, side_effect=real_build_spans) as spy:
        built = ObservabilityBuilder().build(events)
        assert spy.call_count == 1

    otel_spans = built["exports"]["otel"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert otel_spans
    for span in otel_spans:
        assert re.fullmatch(r"[0-9a-f]{32}", span["traceId"])
        assert re.fullmatch(r"[0-9a-f]{16}", span["spanId"])
        if span["parentSpanId"] is not None:
            assert re.fullmatch(r"[0-9a-f]{16}", span["parentSpanId"])

    prom_lines = [line for line in built["exports"]["prometheus"].splitlines() if line and not line.startswith("#")]
    series_keys = [line.split(" ")[0] for line in prom_lines]
    assert len(series_keys) == len(set(series_keys))
