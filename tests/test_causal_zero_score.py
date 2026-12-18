from __future__ import annotations

from datetime import datetime

import pytest

from allbrain.domains.analysis.causal import simulate_intervention
from allbrain.events.schemas import EventType


class E:
    def __init__(self, t, i, p):
        self.type = t
        self.id = i
        self.payload = p
        self.created_at = datetime(2020, 1, 1)


def _events(agent_payloads):
    return [
        E(
            EventType.TASK_COMPLETED.value,
            f"t{i}",
            {"agent_id": aid, "task_type": "bug_fix", **payload},
        )
        for i, (aid, payload) in enumerate(agent_payloads)
    ]


class TestZeroOutcomeScore:
    def test_zero_outcome_score_is_not_discarded(self):
        evts = _events(
            [("a", {"outcome_score": 0.0, "success_score": 1.0, "runtime_score": 1.0})] * 5
            + [("b", {"outcome_score": 0.5, "success_score": 0.5, "runtime_score": 0.5})] * 5
        )
        r = simulate_intervention(
            agent_id="a",
            task_type="bug_fix",
            actual_agent="a",
            alternative_agent="b",
            events=evts,
        )
        assert r.actual_outcome == 0.0
        assert r.alternative_outcome == 0.5

    def test_missing_outcome_score_falls_back_to_success_score(self):
        evts = _events(
            [("a", {"success_score": 0.8, "runtime_score": 0.1})] * 5
            + [("b", {"success_score": 0.6, "runtime_score": 0.1})] * 5
        )
        r = simulate_intervention(
            agent_id="a",
            task_type="bug_fix",
            actual_agent="a",
            alternative_agent="b",
            events=evts,
        )
        assert r.actual_outcome == pytest.approx(0.8)
        assert r.alternative_outcome == pytest.approx(0.6)

    def test_null_outcome_score_falls_back_to_success_score(self):
        evts = _events(
            [("a", {"outcome_score": None, "success_score": 0.7, "runtime_score": 0.1})] * 5
            + [("b", {"outcome_score": None, "success_score": 0.4, "runtime_score": 0.1})] * 5
        )
        r = simulate_intervention(
            agent_id="a",
            task_type="bug_fix",
            actual_agent="a",
            alternative_agent="b",
            events=evts,
        )
        assert r.actual_outcome == pytest.approx(0.7)
        assert r.alternative_outcome == pytest.approx(0.4)
