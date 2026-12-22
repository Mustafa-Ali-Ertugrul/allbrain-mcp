"""Regression tests for Wave 1A defects 3 and 4: pipeline deadlock and
small-limit crash, plus atomicity (no partial event writes on failure).

Defect 3: run_decision_pipeline with enable_counterfactual/enable_scenarios/
enable_foresight/simulate_before_execute=true deadlocked (block, not CPU spin)
after writing partial events. The pipeline must answer within a hard timeout.

Defect 4: run_decision_pipeline(limit=1) and (limit=2) crashed with
KeyError 'objective' after partial writes. Both limits are in-bounds (1..50000)
and must return a successful result.

Atomicity: a failed pipeline run must not leave partial event writes behind.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.domains.memory.runtime_core import SystemDecisionPipeline
from allbrain.domains.memory.runtime_core.pipeline_steps.decision import DecisionPreparationStep
from allbrain.events import EventType
from tests.runtime_core.test_system_decision_pipeline import objective
from tests.test_sprint12_memory_policy_ui import events, make_context
from tests.wave1a_support import call, handshake, kill, start_server

OBJECTIVE = {
    "goal": "verify lane D claims",
    "constraints": ["no repo writes"],
    "options": ["a", "b"],
    "risk": 0.4,
}


@pytest.mark.parametrize("flag", ["enable_counterfactual", "enable_scenarios", "enable_foresight"])
def test_simulation_stage_responds_within_timeout(tmp_path: Path, flag: str) -> None:
    p, recv, d, stderr_path = start_server(tmp_path, agent="pipe")
    try:
        assert handshake(p, recv) is True
        args = {"objective": OBJECTIVE, flag: True, "limit": 5000}
        reply = call(p, recv, 2, "run_decision_pipeline", args, 45)
        assert reply is not None, f"{flag}: pipeline did not respond within 45 s"
        assert '"internal_error"' not in reply, reply
    finally:
        kill(p, stderr_path)


def test_simulate_before_execute_responds_within_timeout(tmp_path: Path) -> None:
    """run_decision_pipeline(simulate_before_execute=true) must not hang the server.

    Exercises the WorldModel/EnvironmentTracker git subprocess path (defect 3).
    """
    p, recv, d, stderr_path = start_server(tmp_path, agent="pipe")
    try:
        assert handshake(p, recv) is True
        args = {"objective": OBJECTIVE, "simulate_before_execute": True, "limit": 5000}
        reply = call(p, recv, 2, "run_decision_pipeline", args, 60)
        assert reply is not None, "simulate_before_execute did not respond within 60 s"
        assert '"internal_error"' not in reply, reply
        # The server stays responsive afterwards.
        assert call(p, recv, 3, "list_events", {"limit": 1}, 10) is not None
    finally:
        kill(p, stderr_path)


@pytest.mark.parametrize("limit", [1, 2])
def test_small_limit_does_not_crash(tmp_path: Path, limit: int) -> None:
    p, recv, d, stderr_path = start_server(tmp_path, agent="pipe")
    try:
        assert handshake(p, recv) is True
        reply = call(
            p,
            recv,
            2,
            "run_decision_pipeline",
            {"objective": OBJECTIVE, "limit": limit},
            45,
        )
        assert reply is not None, f"limit={limit}: server did not reply"
        assert '"internal_error"' not in reply, reply
        assert '"ok":true' in reply, reply
    finally:
        kill(p, stderr_path)


def _broken_step_execute(_state, _services):
    raise RuntimeError("pipeline step exploded")


def test_pipeline_failure_rolls_back_partial_writes(tmp_path: Path) -> None:
    """A failed pipeline run must not leave partial event writes behind."""
    context = make_context(tmp_path)
    broken = type("BrokenStep", (), {"execute": staticmethod(_broken_step_execute)})()
    with pytest.raises(RuntimeError):
        SystemDecisionPipeline(steps=[broken]).run(context, objective())
    after_events = events(context)
    # The intermediate PIPELINE_RUN_STARTED event (emitted before the step
    # exploded) must be rolled back, leaving no partial writes behind.
    assert not any(e.type == EventType.PIPELINE_RUN_STARTED.value for e in after_events), after_events
    # The failure record itself remains.
    failures = [e for e in after_events if e.type == EventType.PIPELINE_RUN_FAILED.value]
    assert len(failures) == 1, after_events


def test_real_pipeline_failure_rolls_back_all_events(tmp_path: Path) -> None:
    """P-B: a failing real pipeline step must roll back every event it emitted,
    including PIPELINE_RUN_STARTED and the task-graph events, leaving no dangling
    ``caused_by`` references."""
    context = make_context(tmp_path)

    def failing_execute(_state, _services):
        raise RuntimeError("boom after task graph")

    steps = [
        DecisionPreparationStep(),
        type("FailingStep", (), {"execute": staticmethod(failing_execute)})(),
    ]
    with pytest.raises(RuntimeError):
        SystemDecisionPipeline(steps=steps).run(context, objective())

    after = events(context)
    types_after = [e.type for e in after]
    # PIPELINE_RUN_STARTED was emitted before the failure: it must be rolled back.
    assert EventType.PIPELINE_RUN_STARTED.value not in types_after, after
    # Task-graph events (emitted by DecisionPreparationStep) must be rolled back too.
    assert EventType.TASK_CREATED.value not in types_after, after
    assert EventType.SELECTION_DECISION.value not in types_after, after
    # Only the failure records remain.
    failures = [e for e in after if e.type == EventType.PIPELINE_RUN_FAILED.value]
    assert len(failures) == 1, after
    states = [e for e in after if e.type == EventType.PIPELINE_STATE_CHANGED.value]
    assert len(states) == 1, after
    # No dangling caused_by: every reference points to a surviving event.
    ids = {e.id for e in after}
    for e in after:
        assert e.caused_by is None or e.caused_by in ids, f"dangling caused_by {e.caused_by} on {e.id}"


def test_timeout_rollback_leaves_zero_step_events(tmp_path: Path) -> None:
    """P-C: a step that keeps emitting after the hard timeout must leave ZERO
    events from its own emissions (publishes no-op under ``aborted``, then
    rollback deletes anything written before the timeout)."""
    import time

    context = make_context(tmp_path)
    SLOW_TYPE = "allbrain.test.slow_emit"

    def slow_execute(state, _services):
        deadline = time.time() + 35  # well beyond the 30 s hard timeout
        while time.time() < deadline:
            state.publish(SLOW_TYPE, {"i": 0}, caused_by=state.last_event_id)
            time.sleep(0.05)
        return True

    with pytest.raises(TimeoutError):
        SystemDecisionPipeline(steps=[type("SlowStep", (), {"execute": staticmethod(slow_execute)})()]).run(
            context, objective()
        )

    after = events(context)
    assert not any(e.type == SLOW_TYPE for e in after), f"slow step events persisted: {after}"
    assert not any(e.type == EventType.PIPELINE_RUN_STARTED.value for e in after), after


def test_simulate_before_execute_short_timeout_rolls_back_zero_events(tmp_path: Path) -> None:
    """R1: ``simulate_before_execute=True`` (plus foresight) past a patched short
    timeout must leave ZERO step events after rollback, including events written
    through ``state.bus``.  All publishes now route through ``state.publish``,
    which no-ops once ``aborted`` is set.
    """
    import allbrain.domains.memory.runtime_core.pipeline as pipe_mod

    context = make_context(tmp_path)
    original_timeout = pipe_mod._PIPELINE_TIMEOUT_S
    pipe_mod._PIPELINE_TIMEOUT_S = 0.05  # force an immediate timeout
    try:
        with pytest.raises(TimeoutError):
            SystemDecisionPipeline().run(
                context,
                objective(),
                simulate_before_execute=True,
                enable_foresight=True,
            )
    finally:
        pipe_mod._PIPELINE_TIMEOUT_S = original_timeout

    after = events(context)
    # No step-level events may survive rollback (PIPELINE_RUN_STARTED,
    # WORLD_STATE_OBSERVED, WORLD_SIMULATION_RUN, FORESIGHT_GENERATED, etc.).
    step_types = {e.type for e in after}
    allowed = {
        EventType.PIPELINE_STATE_CHANGED.value,
        EventType.PIPELINE_RUN_FAILED.value,
    }
    assert step_types <= allowed, f"step events persisted after rollback: {step_types}"
    # Every remaining reference must point to a surviving event.
    ids = {e.id for e in after}
    for e in after:
        assert e.caused_by is None or e.caused_by in ids, f"dangling caused_by {e.caused_by} on {e.id}"
