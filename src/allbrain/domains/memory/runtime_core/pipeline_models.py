from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from allbrain.domains.memory.runtime_core.contracts import RuntimeContext
from allbrain.domains.memory.runtime_core.event_bus import RuntimeEventBus
from allbrain.domains.memory.runtime_core.state import RuntimeStateMachine, RuntimeStatus
from allbrain.events import EventType
from allbrain.models.schemas import EventRead


class _SkippedEvent:
    """Placeholder returned by :meth:`PipelineRunState.publish` when the run is
    aborted (timeout).  No DB write is performed; the placeholder is benign
    enough for callers that only read ``.id`` (e.g. for ``caused_by`` chaining)
    and never persists anything.
    """

    id = None

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    def __getattr__(self, name: str) -> Any:
        return None


class _StateEventBus:
    """Bus view that routes every publish through ``PipelineRunState``'s monotonic
    guard.  The underlying raw bus performs the repository write while the state
    holds its write lock, so rollback can never race a late side effect.
    """

    __slots__ = ("_state", "_raw_bus")

    def __init__(self, state: PipelineRunState, raw_bus: RuntimeEventBus) -> None:
        self._state = state
        self._raw_bus = raw_bus

    @property
    def project_path(self) -> str:
        return self._raw_bus.project_path

    @property
    def session_id(self) -> int:
        return self._raw_bus.session_id

    def _publish_unchecked(
        self,
        *,
        type: str,
        payload: dict[str, Any],
        caused_by: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
        **extra: Any,
    ) -> EventRead:
        return self._raw_bus.publish(
            type=type,
            payload=payload,
            caused_by=caused_by,
            importance=importance,
            impact_score=impact_score,
            agent_id=agent_id,
            task_hint=task_hint,
            **extra,
        )

    def publish(
        self,
        *,
        type: str,
        payload: dict[str, Any],
        caused_by: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
        **extra: Any,
    ) -> EventRead:
        return self._state.publish(
            type,
            payload,
            caused_by=caused_by,
            importance=importance,
            impact_score=impact_score,
            agent_id=agent_id,
            task_hint=task_hint,
            **extra,
        )


@dataclass(frozen=True)
class PipelineRunOptions:
    execute_mode: str = "event_only"
    project_path: str | None = None
    limit: int = 5000
    simulate_before_execute: bool = False
    risk_threshold: float = 0.7
    enable_counterfactual: bool = False
    counterfactual_limit: int = 3
    regret_threshold: float = 0.20
    enable_scenarios: bool = False
    scenarios_limit: int = 4
    scenario_recommendation_threshold: float = 0.50
    enable_foresight: bool = False
    foresight_limit: int = 5
    max_horizon: int = 5
    enable_meta_reasoning: bool = False
    enable_uncertainty: bool = False
    enable_information_seeking: bool = False

    def validate(self) -> None:
        if self.execute_mode not in {"event_only", "mock_runtime", "queued_runtime"}:
            raise ValueError("execute_mode must be 'event_only', 'mock_runtime', or 'queued_runtime'")
        for name, value in (
            ("risk_threshold", self.risk_threshold),
            ("regret_threshold", self.regret_threshold),
            ("scenario_recommendation_threshold", self.scenario_recommendation_threshold),
        ):
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be between 0.0 and 1.0")
        for name, value in (
            ("counterfactual_limit", self.counterfactual_limit),
            ("scenarios_limit", self.scenarios_limit),
            ("foresight_limit", self.foresight_limit),
            ("max_horizon", self.max_horizon),
        ):
            if value < 1:
                raise ValueError(f"{name} must be >= 1")


@dataclass
class PipelineRunState:
    context: RuntimeContext
    objective: dict[str, Any]
    options: PipelineRunOptions
    run_id: str
    bus: RuntimeEventBus
    machine: RuntimeStateMachine
    emitted: list[EventRead] = field(default_factory=list)
    last_event_id: str | None = None
    aborted: threading.Event = field(default_factory=threading.Event, repr=False)
    _seal_epoch: int = field(default=0, repr=False)
    _write_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    status: str = "RUNNING"
    governance: dict[str, Any] = field(default_factory=dict)
    economic: dict[str, Any] = field(default_factory=dict)
    strategic_plan: dict[str, Any] = field(default_factory=dict)
    decomposition: dict[str, Any] = field(default_factory=dict)
    execution_plan: dict[str, Any] = field(default_factory=dict)
    arbitration: dict[str, Any] = field(default_factory=dict)
    final_decision: dict[str, Any] = field(default_factory=dict)
    scheduler: dict[str, Any] | None = None
    feedback: dict[str, Any] | None = None
    learning: dict[str, Any] | None = None
    world_simulation: dict[str, Any] | None = None
    world_payload: dict[str, Any] | None = field(default=None, repr=False)
    counterfactual: dict[str, Any] | None = None
    scenarios: dict[str, Any] | None = None
    foresight: dict[str, Any] | None = None
    meta_reasoning: dict[str, Any] | None = None
    uncertainty: dict[str, Any] | None = None
    information_seeking: dict[str, Any] | None = None
    # Requested stages that could not run because an unrequested prerequisite
    # stage was missing (for example meta_reasoning without foresight). Kept
    # out of the executed stages so the caller can tell "ran" from "skipped".
    skipped_stages: list[dict[str, str]] = field(default_factory=list)

    @classmethod
    def create(
        cls,
        context: RuntimeContext,
        objective: dict[str, Any],
        options: PipelineRunOptions,
        uuid7_generator: Callable[[], Any],
    ) -> PipelineRunState:
        run_id = str(uuid7_generator())
        raw_bus = RuntimeEventBus(context, project_path=options.project_path)
        state = cls(
            context=context,
            objective=objective,
            options=options,
            run_id=run_id,
            bus=raw_bus,
            machine=RuntimeStateMachine(run_id),
        )
        # Every writer goes through ``state.publish``.  The wrapped bus delegates
        # back to ``state.publish`` so raw bus calls from simulation steps are
        # guarded by the same monotonic epoch.
        state.bus = _StateEventBus(state, raw_bus)
        return state

    def publish(
        self,
        type: str,
        payload: dict[str, Any],
        caused_by: str | None = None,
        *,
        importance: int | None = None,
        impact_score: float | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
    ) -> EventRead:
        """Publish an event and track it so a failed run can be rolled back.

        Every write is guarded by the run's monotonic seal epoch.  Once the run
        has been sealed by rollback, ``aborted.clear()`` cannot resurrect it and
        a benign placeholder is returned instead of persisting a late event.
        """
        with self._write_lock:
            if not self._writable_locked():
                return _SkippedEvent()  # type: ignore[return-value]
            event = self.bus._publish_unchecked(
                type=type,
                payload={"run_id": self.run_id, **payload},
                caused_by=caused_by,
                importance=importance,
                impact_score=impact_score,
                agent_id=agent_id,
                task_hint=task_hint,
            )
            self.emitted.append(event)
            self.last_event_id = event.id
            return event

    def track_events(self, events: Iterable[EventRead]) -> None:
        """Register simulation/step events written through ``state.bus``.

        Events are appended to ``emitted`` at publication time by the guarded
        bus; this call is idempotent and no-ops once the run is sealed.
        """
        if not events:
            return
        with self._write_lock:
            if not self._writable_locked():
                return
            known_ids = {event.id for event in self.emitted if event.id is not None}
            appended: list[EventRead] = []
            for event in events:
                if event.id is None or event.id in known_ids:
                    continue
                self.emitted.append(event)
                known_ids.add(event.id)
                appended.append(event)
            if appended:
                self.last_event_id = appended[-1].id

    def track(self, event: EventRead) -> None:
        """Register an event written outside :meth:`publish` (e.g. a direct
        ``repository.append_event_read`` call) so it is included in rollback."""
        self.track_events([event])

    def seal(self) -> None:
        """Permanently mark this run state as rolled back.

        Increments the monotonic seal epoch so that a later ``aborted.clear()``
        cannot re-arm the state; every writer rejects writes once the epoch
        moved.
        """
        with self._write_lock:
            self.aborted.set()
            self._seal_epoch += 1

    def _writable_locked(self) -> bool:
        """Caller must hold ``_write_lock``."""
        return not self.aborted.is_set() and self._seal_epoch == 0

    def transition(self, target: RuntimeStatus, reason: str) -> str:
        payload = self.machine.transition(target, reason=reason)
        return self.publish(
            EventType.PIPELINE_STATE_CHANGED.value,
            payload,
            caused_by=self.last_event_id,
        ).id

    def result(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "objective": self.objective,
            "governance": self.governance,
            "economic": self.economic,
            "strategic_plan": self.strategic_plan,
            "decomposition": self.decomposition,
            "execution_plan": self.execution_plan,
            "arbitration": self.arbitration,
            "final_decision": self.final_decision,
            "scheduler": self.scheduler,
            "feedback": self.feedback,
            "learning": self.learning,
            "world_simulation": self.world_simulation,
            "counterfactual": self.counterfactual,
            "scenarios": self.scenarios,
            "foresight": self.foresight,
            "meta_reasoning": self.meta_reasoning,
            "uncertainty": self.uncertainty,
            "information_seeking": self.information_seeking,
            "stages_skipped": [dict(entry) for entry in self.skipped_stages],
            "events": [event.model_dump(mode="json") for event in self.emitted],
        }
