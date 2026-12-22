from __future__ import annotations

from allbrain.domains.governance.mitigation_learning.model import StrategyStats
from allbrain.domains.reasoning.objective_system import Objective
from allbrain.domains.reasoning.objective_system.model import ObjectiveWeights
from allbrain.domains.reasoning.tradeoff_engine import ParetoAnalyzer, UtilityResult


def _ur(id, safety, stability, success, eff, safety_pass=True):
    return UtilityResult(id, "rl", "timeout", 0.0, safety, stability, success, eff, safety_pass)


def test_prepruning_does_not_combine_maxima_from_different_candidates() -> None:
    candidates = [
        _ur("A", 0.9, 1.0, 0.1, 0.5),
        _ur("B", 0.8, 0.1, 1.0, 0.5),
        _ur("C", 0.7, 0.5, 0.5, 0.5),
    ]

    result = ParetoAnalyzer.analyze(candidates)

    assert {item.policy_id for item in result.frontier} == {"A", "B", "C"}
    assert "C" not in {item.policy_id for item in result.dominated}
    assert candidates[2].dominated is False
