from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from allbrain.domains.memory.runtime_core import SystemDecisionPipeline
from allbrain.domains.memory.runtime_core.pipeline_models import PipelineRunOptions, PipelineRunState
from allbrain.domains.memory.runtime_core.pipeline_steps.execution import ExecutionFeedbackStep
from allbrain.events import EventType
from tests.runtime_core.test_system_decision_pipeline import objective
from tests.test_sprint12_memory_policy_ui import events, make_context

LATE_TYPE = "allbrain.test.late_after_rollback"


def test_grace_timeout_late_worker_writes_and_track_are_blocked(tmp_path: Path, monkeypatch) -> None:
    import allbrain.domains.memory.runtime_core.pipeline as pipe_mod

    context = make_context(tmp_path)
    rolled_back = threading.Event()
    allow_late_write = threading.Event()
    finished = threading.Event()
    states = []

    original_rollback = SystemDecisionPipeline._rollback

    def rollback_and_signal(state) -> None:
        original_rollback(state)
        rolled_back.set()

    monkeypatch.setattr(SystemDecisionPipeline, "_rollback", staticmethod(rollback_and_signal))
    monkeypatch.setattr(pipe_mod, "_PIPELINE_TIMEOUT_S", 0.02)
    monkeypatch.setattr(pipe_mod, "_PIPELINE_GRACE_S", 0.02)

    def slow_execute(state, _services):
        states.append(state)
        assert state.aborted.wait(2)
        assert rolled_back.wait(2)
        assert allow_late_write.wait(2)
        for _ in range(3):
            state.publish(LATE_TYPE, {"late": True})
            state.track(SimpleNamespace(id="late-track"))
        finished.set()
        return True

    step = type("SlowStep", (), {"execute": staticmethod(slow_execute)})()
    with pytest.raises(TimeoutError):
        SystemDecisionPipeline(steps=[step]).run(context, objective())

    allow_late_write.set()
    assert finished.wait(2)
    assert states
    assert not any(event.type == LATE_TYPE for event in events(context))
    assert not any(getattr(event, "id", None) == "late-track" for event in states[0].emitted)


def test_rolled_back_state_stays_dead_after_aborted_clear(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    states = []

    def fail_execute(state, _services):
        states.append(state)
        raise RuntimeError("boom")

    step = type("FailingStep", (), {"execute": staticmethod(fail_execute)})()
    with pytest.raises(RuntimeError):
        SystemDecisionPipeline(steps=[step]).run(context, objective())

    state = states[0]
    state.aborted.clear()
    late = state.publish(LATE_TYPE, {"late": True})
    state.track(SimpleNamespace(id="late-track"))

    assert late.id is None
    assert not any(event.type == LATE_TYPE for event in events(context))
    assert not any(getattr(event, "id", None) == "late-track" for event in state.emitted)


def test_second_run_gets_fresh_state_and_first_state_cannot_be_rearmed(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    states = []

    def fail_once_execute(state, _services):
        states.append(state)
        if len(states) == 1:
            raise RuntimeError("first run fails")
        return True

    step = type("FailOnceStep", (), {"execute": staticmethod(fail_once_execute)})()
    pipeline = SystemDecisionPipeline(steps=[step])
    with pytest.raises(RuntimeError):
        pipeline.run(context, objective())
    first_state = states[0]

    result = pipeline.run(context, objective())
    second_state = states[1]

    assert second_state is not first_state
    assert second_state.run_id != first_state.run_id
    assert result["run_id"] == second_state.run_id
    assert first_state.aborted.is_set()

    first_state.aborted.clear()
    late = first_state.publish(LATE_TYPE, {"late": True})
    assert late.id is None
    assert not any(event.type == LATE_TYPE for event in events(context))
    assert any(
        event.type == EventType.PIPELINE_RUN_STARTED.value and event.payload["run_id"] == second_state.run_id
        for event in events(context)
    )


def test_append_event_read_path_after_abort_writes_nothing(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    state = PipelineRunState.create(
        context,
        objective(),
        PipelineRunOptions(),
        lambda: "run-append-event-read",
    )
    state.decomposition = {"task_id": "task_auth"}
    state.execution_plan = {"execution_plan_id": "plan-1"}
    state.aborted.set()

    ExecutionFeedbackStep._schedule(state)

    assert not any(event.type == EventType.SELECTION_DECISION.value for event in events(context))
    assert not state.emitted
