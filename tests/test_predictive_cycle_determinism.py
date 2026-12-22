from __future__ import annotations

from unittest.mock import patch

from allbrain.domains.analysis.predictive_failure import PredictiveFailureManager
from allbrain.domains.analysis.predictive_failure.model import RiskSignal
from allbrain.domains.governance.mitigation_learning import LearningEngine, OutcomeTracker
from allbrain.domains.learning.coevolution import CoEvolutionState, CouplingMatrix, Dynamics
from allbrain.events.schemas import EventType

COEVOLUTION_EVENTS = {
    EventType.COEVOLUTION_STATE_UPDATED.value,
    EventType.OSCILLATION_DETECTED.value,
}


class RecordingDynamics:
    def __init__(self, inner):
        self._inner = inner
        self.calls: list[bool] = []

    def step(self, state, policy_update):
        self.calls.append(policy_update)
        return self._inner.step(state, policy_update)


def _run_cycle(wall_clock: float):
    coupling = CouplingMatrix()
    dynamics = RecordingDynamics(Dynamics(coupling))
    mgr = PredictiveFailureManager(
        outcome_tracker=OutcomeTracker(),
        learning_engine=LearningEngine(),
        coupling_matrix=coupling,
        dynamics=dynamics,
    )
    with patch("allbrain.domains.analysis.predictive_failure.manager.time.time", return_value=wall_clock):
        result = mgr.run_cycle(
            fault_id="f1",
            fault_type="timeout",
            signals=[RiskSignal("retry_spike", 0.85, 5)],
        )
    coevolution_events = [e for e in result["events"] if e["event_type"] in COEVOLUTION_EVENTS]
    return coevolution_events, dynamics.calls


def test_replay_produces_identical_state_and_events_despite_wall_clock():
    events_first, calls_first = _run_cycle(1_000_000.001)
    events_second, calls_second = _run_cycle(1_700_000_000.0)

    assert calls_first == calls_second
    assert len(calls_first) == 1
    assert events_first == events_second


def test_state_matches_the_deterministic_policy_update_branch():
    events, calls = _run_cycle(1_000_000.0)

    expected = Dynamics(CouplingMatrix()).step(CoEvolutionState(), policy_update=calls[0])
    payload = events[0]
    assert payload["policy_strength"] == expected.policy_strength
    assert payload["scorer_strength"] == expected.scorer_strength
    assert payload["cycle"] == expected.cycle
    assert payload["version"] == expected.version
