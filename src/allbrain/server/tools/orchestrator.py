"""Domain module: orchestrator and decision pipeline tools."""

from __future__ import annotations

import logging
from typing import Any

# is_compatible, OrchestratedResumeEngine imported locally to avoid circular import
from allbrain.domains.memory.runtime_core import SystemDecisionPipeline
from allbrain.domains.memory.runtime_core.constants import (
    DEFAULT_COUNTERFACTUAL_LIMIT,
    DEFAULT_FORESIGHT_LIMIT,
    DEFAULT_MAX_HORIZON,
    DEFAULT_PIPELINE_EVENT_LIMIT,
    DEFAULT_REGRET_THRESHOLD,
    DEFAULT_RISK_THRESHOLD,
    DEFAULT_SCENARIO_RECOMMENDATION_THRESHOLD,
    DEFAULT_SCENARIOS_LIMIT,
)
from allbrain.models.schemas import (
    OrchestratorInput,
    RunDecisionPipelineInput,
    ToolResult,
    UserInputError,
)
from allbrain.server.context import BrainContext
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools._events import load_task_projection
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools._snapshot import maybe_auto_snapshot
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.projections import (
    canonical_open_task_ids,
    count_invalid_open_tasks,
    is_recoverable_task,
    select_next_open_task,
    select_recoverable_task,
    slim_orchestrate_view,
    split_dangling_edges,
    valid_open_task_ids,
)

logger = logging.getLogger(__name__)

_RECOVERY_ACTIONS = frozenset({"handoff_task", "assign_task", "escalate"})


def _rebuild_recovery_decision(
    task: dict[str, Any], task_view: dict[str, Any], metrics: dict[str, Any] | None
) -> dict[str, Any]:
    """Rebuild a recovery recommendation for a chosen blocked/failed task."""
    task_id = str(task["task_id"])
    owner = task.get("owner")
    if not owner:
        return {
            "next_step": f"assign blocked task {task_id}",
            "required_action": "assign_task",
            "task_id": task_id,
            "confidence": 0.7,
        }
    from allbrain.orchestrator import DeterministicScheduler

    try:
        recommendation = DeterministicScheduler().choose_agent(
            task=task,
            task_state=task_view,
            exclude_agent_id=owner,
            metrics=metrics or {},
        )
    except ValueError:
        return {
            "next_step": f"no eligible agent for handoff of {task_id}",
            "required_action": "escalate",
            "task_id": task_id,
            "confidence": 0.5,
        }
    return {
        "next_step": f"handoff task {task_id} to {recommendation['agent_id']}",
        "required_action": "handoff_task",
        "task_id": task_id,
        "recommended_agent": recommendation["agent_id"],
        "score": recommendation["score"],
        "breakdown": recommendation["breakdown"],
        "confidence": 0.85,
    }


def _aligned_decision_view(
    decision: dict[str, Any], task_view: dict[str, Any], metrics: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return a decision view that only recommends workable open or recoverable tasks."""
    aligned = dict(decision)
    action = aligned.get("required_action")
    if action in _RECOVERY_ACTIONS:
        if is_recoverable_task(task_view, aligned.get("task_id")):
            return aligned
        # The engine may pick an invalid blocked/failed task (for example one
        # whose goal repeats its task_id). Fall back to the best recoverable task
        # instead of letting the invalid one hide it.
        fallback = select_recoverable_task(task_view)
        if fallback is not None:
            return _rebuild_recovery_decision(fallback, task_view, metrics)
    open_ids = canonical_open_task_ids(task_view)
    recommended = aligned.get("task_id")
    if recommended in valid_open_task_ids(task_view) and action not in (None, "none"):
        return aligned
    candidate = select_next_open_task(task_view)
    if candidate is not None:
        return {
            "next_step": f"continue task {candidate['task_id']}",
            "required_action": "continue",
            "task_id": candidate["task_id"],
            "confidence": 1.0,
        }
    if open_ids:
        return {"next_step": "no valid open task to continue", "required_action": "none", "confidence": 1.0}
    return {"next_step": "no active task", "required_action": "none", "confidence": 1.0}


def _align_orchestration_view(
    result: dict[str, Any], metrics: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Make one canonical open-task answer across every orchestration subview."""
    task_view = result.get("task_view") if isinstance(result.get("task_view"), dict) else {}
    open_ids = canonical_open_task_ids(task_view)

    global_view = result.get("global_view") if isinstance(result.get("global_view"), dict) else {}
    global_view["open_tasks"] = list(open_ids)
    global_view["open_task_count"] = len(open_ids)
    global_view["invalid_open_task_count"] = count_invalid_open_tasks(task_view)

    assignment_view = result.get("assignment_view") if isinstance(result.get("assignment_view"), dict) else {}
    agent_queue = assignment_view.get("agent_queue") if isinstance(assignment_view.get("agent_queue"), dict) else {}
    assignment_view["agent_queue_task_count"] = sum(
        len(task_ids) for task_ids in agent_queue.values() if isinstance(task_ids, list)
    )
    assignment_view["agent_queue_scope"] = "open_tasks_with_owner"
    result["assignment_view"] = assignment_view

    decision_view = _aligned_decision_view(
        result.get("decision_view") if isinstance(result.get("decision_view"), dict) else {},
        task_view,
        metrics,
    )
    result["decision_view"] = decision_view
    global_view["next_step"] = decision_view["next_step"]
    result["global_view"] = global_view

    graph = result.get("task_graph")
    if isinstance(graph, dict):
        result["task_graph"] = split_dangling_edges(graph)
    return result


@handle_tool_errors
def orchestrate_project_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Build orchestrated project view with task state and agent assignments.

    Combines snapshot-based state (if available) with incremental event replay
    to construct the full orchestration view. Uses OrchestratedResumeEngine
    to merge task state, agent metrics, and global context.

    Returns:
        ToolResult with orchestration data including task_view, agent_queue,
        and global_view, or error if project doesn't exist or resume fails.

    Raises:
        ValueError: If project does not exist or base resume fails.
    """
    kwargs.pop("project_path", None)  # backward compat: old clients may send project_path
    data = OrchestratorInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    project_path = context.project_path
    project = context.repository.get_project_by_path(project_path)
    if project is None or project.id is None:
        raise UserInputError("project does not exist")
    task_state, metrics = load_task_projection(
        context,
        project_id=project.id,
        batch_size=data.limit,
        use_snapshot=data.use_snapshot,
    )
    from allbrain.domains.memory.resume.orchestrated import OrchestratedResumeEngine
    from allbrain.server.tools.snapshots import resume_project_impl

    base = resume_project_impl(
        context,
        limit=data.limit,
        include_git=data.include_git,
        use_snapshot=data.use_snapshot,
        detail="full",
    )
    if not base.ok:
        raise UserInputError(base.error or "resume failed")
    engine = OrchestratedResumeEngine()
    result = engine.build_from_task_state(task_state=task_state, base=base.data, metrics=metrics)
    result = _align_orchestration_view(result, metrics=metrics)
    result["global_view"]["orchestrator_snapshot_used"] = bool(data.use_snapshot)
    audit_tool_call(
        context,
        tool_name="orchestrate_project",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    payload = slim_orchestrate_view(result) if data.detail == "slim" else result
    return ToolResult(ok=True, data=payload)


@handle_tool_errors
def run_decision_pipeline_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Run decision pipeline with optional reasoning stages.

    Executes the system decision pipeline with configurable stages including
    counterfactual reasoning, scenario planning, foresight, meta-reasoning,
    uncertainty estimation, and information seeking.

    Returns:
        ToolResult with pipeline execution results or error message.
    """
    data = RunDecisionPipelineInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)

    result = SystemDecisionPipeline().run(
        context,
        data.objective,
        execute_mode=data.execute_mode,
        limit=data.limit,
        simulate_before_execute=data.simulate_before_execute,
        risk_threshold=data.risk_threshold,
        enable_counterfactual=data.enable_counterfactual,
        counterfactual_limit=data.counterfactual_limit,
        regret_threshold=data.regret_threshold,
        enable_scenarios=data.enable_scenarios,
        scenarios_limit=data.scenarios_limit,
        scenario_recommendation_threshold=data.scenario_recommendation_threshold,
        enable_foresight=data.enable_foresight,
        foresight_limit=data.foresight_limit,
        max_horizon=data.max_horizon,
        enable_meta_reasoning=data.enable_meta_reasoning,
        enable_uncertainty=data.enable_uncertainty,
        enable_information_seeking=data.enable_information_seeking,
    )
    if data.execute_mode == "queued_runtime" and result.get("status") not in ("BLOCKED", "FAILED"):
        result["queue"] = QueueCoordinator(context).enqueue_pipeline_result(result)
    audit_tool_call(
        context,
        tool_name="run_decision_pipeline",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    maybe_auto_snapshot(context, project_path=context.project_path)
    return ToolResult(ok=True, data=result)


def _register_orchestrate_project_tool(mcp, context: BrainContext) -> None:
    @mcp.tool(annotations={"readOnlyHint": True, "title": "orchestrate_project"})
    def orchestrate_project(
        limit: int = DEFAULT_PIPELINE_EVENT_LIMIT,
        include_git: bool = True,
        use_snapshot: bool = True,
        detail: str = "slim",
    ) -> dict[str, Any]:
        """Build orchestration view (tasks, agents, state). Read-only.

        The tool reads project state (snapshots and event replay) and returns an
        orchestration view without mutating tasks or agents. readOnlyHint
        describes this intent. An audit tool_call event is appended only when
        central audit is disabled; the default server enables central audit,
        so the call then writes nothing.

        Args:
            limit: Max events to process (default 10000).
            include_git: Include git context (default True).
            use_snapshot: Prefer snapshot resume (default True).
            detail: \"slim\" task counts and next_step (default); \"full\" nested views.
        """
        result = orchestrate_project_impl(
            context, limit=limit, include_git=include_git, use_snapshot=use_snapshot, detail=detail
        )
        return result.model_dump(mode="json")


def _register_run_decision_pipeline_tool(mcp, context: BrainContext) -> None:
    @mcp.tool(annotations={"readOnlyHint": False, "title": "run_decision_pipeline"})
    def run_decision_pipeline(
        objective: dict[str, Any],
        execute_mode: str = "event_only",
        limit: int = DEFAULT_PIPELINE_EVENT_LIMIT,
        simulate_before_execute: bool = False,
        risk_threshold: float = DEFAULT_RISK_THRESHOLD,
        enable_counterfactual: bool = False,
        counterfactual_limit: int = DEFAULT_COUNTERFACTUAL_LIMIT,
        regret_threshold: float = DEFAULT_REGRET_THRESHOLD,
        enable_scenarios: bool = False,
        scenarios_limit: int = DEFAULT_SCENARIOS_LIMIT,
        scenario_recommendation_threshold: float = DEFAULT_SCENARIO_RECOMMENDATION_THRESHOLD,
        enable_foresight: bool = False,
        foresight_limit: int = DEFAULT_FORESIGHT_LIMIT,
        max_horizon: int = DEFAULT_MAX_HORIZON,
        enable_meta_reasoning: bool = False,
        enable_uncertainty: bool = False,
        enable_information_seeking: bool = False,
    ) -> dict[str, Any]:
        """Run a multi-stage decision pipeline with configurable reasoning stages.

        Orchestrates counterfactual reasoning, scenario generation, foresight planning,
        meta-reasoning, uncertainty estimation, and information-need detection into a
        single pipeline run. The pipeline evaluates the provided objective and returns
        a ranked recommendation with evidence.

        Use this for high-stakes decisions where multiple perspectives add value. For
        simpler individual analyses, use the standalone tools (evaluate_plan,
        generate_scenarios, etc.) instead.

        Side effects: Records decision events (pipeline run started, task assignment
        and selection decision events). With the default execute_mode='event_only'
        these task and decision events are appended but no worker is enqueued; only
        execute_mode='queued_runtime' enqueues follow-up tasks via QueueCoordinator.
        simulate_before_execute runs the world simulation and records simulation
        events and can block the pipeline; it is not a dry-run.

        Args:
            objective: The decision objective dict describing what to decide.
            execute_mode: 'event_only' (record only), 'mock_runtime' (simulate runtime),
                          or 'queued_runtime' (queue tasks) (default 'event_only').
            limit: Maximum events to process (default 10000).
            simulate_before_execute: Simulate effects before committing (default False).
            risk_threshold: Maximum acceptable risk score 0-1 (default 0.7).
            enable_counterfactual: Run counterfactual what-if analysis (default False).
            counterfactual_limit: Max alternative outcomes to generate (default 3).
            regret_threshold: Regret threshold 0-1 for counterfactual filtering (default 0.2).
            enable_scenarios: Run scenario generation (default False).
            scenarios_limit: Max scenarios to generate (default 4).
            scenario_recommendation_threshold: Min score 0-1 for scenario inclusion (default 0.5).
            enable_foresight: Run foresight planning (default False).
            foresight_limit: Max action chains per branch (default 5).
            max_horizon: Max planning depth (default 5).
            enable_meta_reasoning: Apply meta-reasoning; requires enable_foresight=True.
            enable_uncertainty: Estimate uncertainty; requires foresight and meta_reasoning.
            enable_information_seeking: Identify info gaps; requires foresight, meta_reasoning,
                                        and enable_uncertainty=True (default False).

        Returns:
            Pipeline results with ranked recommendation, scenario evaluations,
            counterfactual analysis, foresight plans, and evidence summary.
        """
        result = run_decision_pipeline_impl(
            context,
            objective=objective,
            execute_mode=execute_mode,
            limit=limit,
            simulate_before_execute=simulate_before_execute,
            risk_threshold=risk_threshold,
            enable_counterfactual=enable_counterfactual,
            counterfactual_limit=counterfactual_limit,
            regret_threshold=regret_threshold,
            enable_scenarios=enable_scenarios,
            scenarios_limit=scenarios_limit,
            scenario_recommendation_threshold=scenario_recommendation_threshold,
            enable_foresight=enable_foresight,
            foresight_limit=foresight_limit,
            max_horizon=max_horizon,
            enable_meta_reasoning=enable_meta_reasoning,
            enable_uncertainty=enable_uncertainty,
            enable_information_seeking=enable_information_seeking,
        )
        return result.model_dump(mode="json")


def register_tools(mcp, context: BrainContext) -> None:
    _register_orchestrate_project_tool(mcp, context)
    _register_run_decision_pipeline_tool(mcp, context)
