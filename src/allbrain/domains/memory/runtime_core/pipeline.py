from __future__ import annotations

import contextlib
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import delete as sqla_delete

from allbrain.domains.memory.runtime_core.contracts import EconomicEvaluator, RuntimeContext, StrategicPlanner
from allbrain.domains.memory.runtime_core.pipeline_models import PipelineRunOptions, PipelineRunState
from allbrain.domains.memory.runtime_core.pipeline_services import PipelineServices
from allbrain.domains.memory.runtime_core.pipeline_steps import (
    DecisionPreparationStep,
    ExecutionFeedbackStep,
    LearningCompletionStep,
    ReasoningStep,
)
from allbrain.domains.memory.runtime_core.state import RuntimeStatus
from allbrain.events import EventType
from allbrain.models.entities import Event
from allbrain.storage.database import open_write_session

# Hard cap on a single pipeline run.  The blocking primitives inside the steps
# (git subprocesses, socket checks) are bounded on their own, but this timeout
# guarantees a run can never hang the serving thread no matter what.
_PIPELINE_TIMEOUT_S = 30.0
# Grace given to the worker thread to observe ``aborted`` and drain before
# rollback runs on the serving thread.
_PIPELINE_GRACE_S = 5.0


class SystemDecisionPipeline:
    """Backward-compatible facade for the live decision pipeline."""

    def __init__(
        self,
        *,
        economic_evaluator: EconomicEvaluator | None = None,
        strategic_planner: StrategicPlanner | None = None,
        bridge_timeout_ms: int = 500,
        services: PipelineServices | None = None,
        steps: Iterable[object] | None = None,
    ) -> None:
        self.services = services or PipelineServices.defaults(
            economic_evaluator=economic_evaluator,
            strategic_planner=strategic_planner,
            bridge_timeout_ms=bridge_timeout_ms,
        )
        if services is not None:
            if bridge_timeout_ms <= 0:
                raise ValueError("bridge_timeout_ms must be positive")
            self.services.bridge_timeout_ms = bridge_timeout_ms
            if economic_evaluator is not None:
                self.services.economics = economic_evaluator
            if strategic_planner is not None:
                self.services.strategy = strategic_planner
        self.steps = tuple(
            steps
            or (
                DecisionPreparationStep(),
                ReasoningStep(),
                ExecutionFeedbackStep(),
                LearningCompletionStep(),
            )
        )

    def run(
        self,
        context: RuntimeContext,
        objective: dict[str, Any],
        *,
        execute_mode: str = "event_only",
        project_path: str | None = None,
        limit: int = 5000,
        simulate_before_execute: bool = False,
        risk_threshold: float = 0.7,
        enable_counterfactual: bool = False,
        counterfactual_limit: int = 3,
        regret_threshold: float = 0.20,
        enable_scenarios: bool = False,
        scenarios_limit: int = 4,
        scenario_recommendation_threshold: float = 0.50,
        enable_foresight: bool = False,
        foresight_limit: int = 5,
        max_horizon: int = 5,
        enable_meta_reasoning: bool = False,
        enable_uncertainty: bool = False,
        enable_information_seeking: bool = False,
    ) -> dict[str, Any]:
        options = PipelineRunOptions(
            execute_mode=execute_mode,
            project_path=project_path,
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
        options.validate()
        state = PipelineRunState.create(context, objective, options, self.services.uuid7_generator)
        state.publish(EventType.PIPELINE_RUN_STARTED.value, {"execute_mode": execute_mode})
        try:
            self._run_steps(state)
            return state.result()
        except BaseException as exc:
            # Roll back every event appended during this run so a failed run
            # never leaves partial state behind, then record the failure on the
            # serving thread (the worker is already stopped by ``aborted``).
            self._rollback(state)
            state.aborted.clear()
            with contextlib.suppress(Exception):
                self._record_failure(state, exc)
            raise

    def _run_steps(self, state: PipelineRunState) -> None:
        """Run the pipeline steps under a hard timeout with cooperative cancel.

        The worker thread executes the steps; the main thread waits with a hard
        deadline.  On timeout the worker is asked to stop (``aborted``) so its
        subsequent publishes no-op, then rollback runs on the serving thread
        without racing a live writer.
        """
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="allbrain-pipeline")
        future = executor.submit(self._execute_steps, state)
        try:
            # Do not use the ``with`` context manager here: on timeout it would
            # call ``shutdown(wait=True)`` and block on the still-running worker,
            # re-introducing the very hang this guard is meant to prevent.
            future.result(timeout=_PIPELINE_TIMEOUT_S)
        except TimeoutError:
            # Ask the worker to stop publishing, then wait a bounded grace so it
            # can observe ``aborted`` and exit before we roll back.
            state.aborted.set()
            with contextlib.suppress(TimeoutError):
                future.result(timeout=_PIPELINE_GRACE_S)
            # worker is stuck but its publishes no-op under ``aborted``
            raise
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _execute_steps(self, state: PipelineRunState) -> None:
        for step in self.steps:
            if not step.execute(state, self.services):
                break

    @staticmethod
    def _rollback(state: PipelineRunState) -> None:
        """Delete every event appended during this run so no partial state remains.

        Clears ``last_event_id`` so ``_record_failure`` does not reference a
        deleted event as ``caused_by`` (which would raise
        ``caused_by event ... does not exist in project``).
        """
        ids = [event.id for event in state.emitted]
        if ids:
            engine = state.context.repository.engine
            with open_write_session(engine) as db:
                db.execute(sqla_delete(Event).where(Event.id.in_(ids)))
                db.commit()
        state.emitted.clear()
        state.last_event_id = None

    @staticmethod
    def _record_failure(state: PipelineRunState, exc: Exception) -> None:
        if state.machine.status != RuntimeStatus.FAILED:
            state.transition(RuntimeStatus.FAILED, "pipeline_execution_failed")
        state.publish(
            EventType.PIPELINE_RUN_FAILED.value,
            {"error": "Pipeline execution failed", "error_type": type(exc).__name__},
            caused_by=state.last_event_id,
        )
