"""D7: dependency-chain violations in run_decision_pipeline are reported, not silent.

When a reflective stage is requested but its prerequisite stage was not
requested (or produced nothing), the pipeline keeps the old behaviour of not
running it, but now reports each requested-but-skipped stage with its unmet
prerequisite in ``stages_skipped``. The happy path (all prerequisites met) is
unchanged.
"""

from __future__ import annotations

from allbrain.server.tools.orchestrator import run_decision_pipeline_impl
from tests._helpers import make_context


def _pipeline_objective() -> dict[str, object]:
    return {
        "objective_id": "obj_d7",
        "task_id": "task_d7",
        "goal": "Decide whether to refactor the cache layer",
        "kind": "implementation",
        "priority": 5,
        "risk_level": "low",
        "expected_value": 50,
        "estimated_cost": 5,
        "confidence": 0.8,
        "agent_id": "codex",
    }


def test_d7_pipeline_reports_skipped_reflection_chain(tmp_path) -> None:
    context = make_context(tmp_path)
    result = run_decision_pipeline_impl(
        context,
        objective=_pipeline_objective(),
        execute_mode="event_only",
        enable_meta_reasoning=True,  # foresight not requested
        enable_uncertainty=True,     # meta_reasoning absent
        enable_information_seeking=True,
    )
    assert result.ok
    data = result.data
    assert data["status"] == "COMPLETED"
    assert data["foresight"] is None
    assert data["meta_reasoning"] is None
    assert data["uncertainty"] is None
    assert data["information_seeking"] is None
    assert data["stages_skipped"] == [
        {"stage": "meta_reasoning", "skipped_because": "foresight unavailable (enable_foresight is required)"},
        {"stage": "uncertainty", "skipped_because": "meta_reasoning unavailable (enable_meta_reasoning is required)"},
        {
            "stage": "information_seeking",
            "skipped_because": "uncertainty unavailable (enable_uncertainty is required)",
        },
    ]


def test_d7_pipeline_reports_single_missing_prerequisite(tmp_path) -> None:
    context = make_context(tmp_path)
    result = run_decision_pipeline_impl(
        context,
        objective=_pipeline_objective(),
        execute_mode="event_only",
        enable_foresight=True,
        enable_meta_reasoning=True,
        enable_information_seeking=True,  # uncertainty not requested
    )
    assert result.ok
    data = result.data
    assert data["status"] == "COMPLETED"
    assert data["foresight"] is not None
    assert data["meta_reasoning"] is not None
    assert data["uncertainty"] is None
    assert data["information_seeking"] is None
    assert data["stages_skipped"] == [
        {
            "stage": "information_seeking",
            "skipped_because": "uncertainty unavailable (enable_uncertainty is required)",
        }
    ]


def test_d7_pipeline_happy_path_has_no_skips(tmp_path) -> None:
    context = make_context(tmp_path)
    result = run_decision_pipeline_impl(
        context,
        objective=_pipeline_objective(),
        execute_mode="event_only",
        enable_foresight=True,
        enable_meta_reasoning=True,
        enable_uncertainty=True,
    )
    assert result.ok
    data = result.data
    assert data["status"] == "COMPLETED"
    assert data["stages_skipped"] == []
    assert data["foresight"] is not None
    assert data["meta_reasoning"] is not None
    assert data["uncertainty"] is not None
