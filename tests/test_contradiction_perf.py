from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from allbrain.domains.analysis.contradiction.detector import (
    INCOMPATIBLE_LIFECYCLE,
    SEVERITY_GOAL_DIVERGENCE,
    SEVERITY_LIFECYCLE_INCOMPATIBLE_SAME_GOAL,
    SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED,
    ContradictionDetector,
    _as_utc,
    _completion_bounds,
    _is_sequential_completed,
    _lifecycle_value,
)
from allbrain.domains.reasoning.intent.models import Intent


def _brute_force_detect(
    detector: ContradictionDetector,
    intents: list[Intent],
    max_age_hours: float | None,
) -> list[dict]:
    scoped = detector._filter_stale_intents(intents, max_age_hours)
    end_bounds = _completion_bounds(scoped)
    max_delta = timedelta(hours=max_age_hours) if max_age_hours is not None else None
    contradictions: list[dict] = []
    for index, a in enumerate(scoped):
        for offset, b in enumerate(scoped[index + 1 :], start=index + 1):
            if a.agent_id == b.agent_id or detector._pair_stale(a, b, max_delta):
                continue
            shared_files = sorted(set(a.related_files) & set(b.related_files))
            same_goal = a.goal == b.goal
            lifecycle_frozenset = frozenset((_lifecycle_value(a) or "", _lifecycle_value(b) or ""))
            if (
                shared_files
                and not same_goal
                and not detector._supportive_pair(a.goal, b.goal)
                and not _is_sequential_completed(index, a, offset, b, end_bounds)
            ):
                contradictions.append(detector._contradiction(a, b, shared_files, SEVERITY_GOAL_DIVERGENCE))
            elif same_goal and lifecycle_frozenset in INCOMPATIBLE_LIFECYCLE:
                contradictions.append(
                    detector._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SAME_GOAL)
                )
            elif shared_files and lifecycle_frozenset in INCOMPATIBLE_LIFECYCLE:
                contradictions.append(
                    detector._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED)
                )
    return contradictions


def _build_diverse_fixture() -> list[Intent]:
    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    return [
        # Sequential completed pair on shared file (should NOT conflict on goal divergence)
        Intent(
            intent_id="seq_start",
            agent_id="alice",
            goal="Implement auth cache",
            sub_goal="task_started",
            status="completed",
            related_files=["src/auth.py", "src/cache.py"],
            confidence=0.9,
            source_event_id="e1",
            created_at=base,
        ),
        Intent(
            intent_id="seq_end",
            agent_id="alice",
            goal="Implement auth cache",
            sub_goal="task_completed",
            status="completed",
            related_files=["src/auth.py"],
            confidence=0.9,
            source_event_id="e2",
            created_at=base + timedelta(minutes=30),
        ),
        Intent(
            intent_id="after_seq",
            agent_id="bob",
            goal="Migrate session store",
            sub_goal="task_started",
            status="active",
            related_files=["src/auth.py"],
            confidence=0.8,
            source_event_id="e3",
            created_at=base + timedelta(hours=1),
        ),
        # Concurrent divergent goals on shared files
        Intent(
            intent_id="div_a",
            agent_id="alice",
            goal="Refactor billing",
            sub_goal="task_started",
            status="active",
            related_files=["src/billing.py", "src/models.py"],
            confidence=0.85,
            source_event_id="e4",
            created_at=base + timedelta(hours=2),
        ),
        Intent(
            intent_id="div_b",
            agent_id="carol",
            goal="Optimize invoice queries",
            sub_goal="task_started",
            status="active",
            related_files=["src/billing.py", "src/models.py"],
            confidence=0.85,
            source_event_id="e5",
            created_at=base + timedelta(hours=3),
        ),
        # Supportive pair (tests + refactor) -> no goal divergence
        Intent(
            intent_id="sup_tests",
            agent_id="dave",
            goal="Write tests for billing",
            sub_goal="task_started",
            status="active",
            related_files=["src/billing.py"],
            confidence=0.9,
            source_event_id="e6",
            created_at=base + timedelta(hours=3, minutes=15),
        ),
        # Incompatible lifecycle, same goal, NO shared files
        Intent(
            intent_id="lc_same_done",
            agent_id="alice",
            goal="Deploy API v2",
            sub_goal="task_completed",
            status="completed",
            related_files=[],
            confidence=0.95,
            source_event_id="e7",
            created_at=base + timedelta(hours=4),
        ),
        Intent(
            intent_id="lc_same_blocked",
            agent_id="bob",
            goal="Deploy API v2",
            sub_goal="task_blocked",
            status="blocked",
            related_files=[],
            confidence=0.95,
            source_event_id="e8",
            created_at=base + timedelta(hours=5),
        ),
        # Incompatible lifecycle, different goal, shared files -> SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED
        # (only triggers when goal divergence doesn't fire, e.g. supportive or sequential)
        Intent(
            intent_id="lc_shared_done",
            agent_id="eve",
            goal="Refactor parser tests",
            sub_goal="task_completed",
            status="completed",
            related_files=["src/parser.py"],
            confidence=0.9,
            source_event_id="e9",
            created_at=base + timedelta(hours=6),
        ),
        Intent(
            intent_id="lc_shared_fail",
            agent_id="frank",
            goal="Fix parser edge case",
            sub_goal="failure",
            status="failed",
            related_files=["src/parser.py"],
            confidence=0.9,
            source_event_id="e10",
            created_at=base + timedelta(hours=7),
        ),
        # Old unbounded active intents (>48h earlier) + old file_modified + old completed
        Intent(
            intent_id="old_unbounded_a",
            agent_id="alice",
            goal="Long running migration",
            sub_goal="task_started",
            status="active",
            related_files=["src/legacy.py"],
            confidence=0.7,
            source_event_id="e11",
            created_at=base - timedelta(days=5),
        ),
        Intent(
            intent_id="old_unbounded_b",
            agent_id="bob",
            goal="Cleanup legacy module",
            sub_goal="task_started",
            status="active",
            related_files=["src/legacy.py"],
            confidence=0.7,
            source_event_id="e12",
            created_at=base + timedelta(hours=8),
        ),
        Intent(
            intent_id="old_file_mod",
            agent_id="carol",
            goal="Edit legacy",
            sub_goal="file_modified",
            status="active",
            related_files=["src/legacy.py"],
            confidence=0.6,
            source_event_id="e13",
            created_at=base - timedelta(days=5),
        ),
        Intent(
            intent_id="old_completed",
            agent_id="dave",
            goal="Finished legacy work",
            sub_goal="task_started",
            status="completed",
            related_files=["src/legacy.py"],
            confidence=0.8,
            source_event_id="e14",
            created_at=base - timedelta(days=5),
        ),
        # Out-of-order completion timestamp to verify exact first-match order in _completion_bounds
        Intent(
            intent_id="ooo_start",
            agent_id="grace",
            goal="Out of order task",
            sub_goal="task_started",
            status="completed",
            related_files=["src/ooo.py"],
            confidence=0.8,
            source_event_id="e15",
            created_at=base + timedelta(hours=1),
        ),
        Intent(
            intent_id="ooo_comp_late",
            agent_id="grace",
            goal="Out of order task",
            sub_goal="task_completed",
            status="completed",
            related_files=["src/ooo.py"],
            confidence=0.8,
            source_event_id="e16",
            created_at=base + timedelta(hours=10),
        ),
        Intent(
            intent_id="ooo_comp_early",
            agent_id="grace",
            goal="Out of order task",
            sub_goal="task_completed",
            status="completed",
            related_files=["src/ooo.py"],
            confidence=0.8,
            source_event_id="e17",
            created_at=base + timedelta(hours=2),
        ),
        Intent(
            intent_id="ooo_other",
            agent_id="heidi",
            goal="Check ooo file",
            sub_goal="task_started",
            status="active",
            related_files=["src/ooo.py"],
            confidence=0.8,
            source_event_id="e18",
            created_at=base + timedelta(hours=5),
        ),
    ]


@pytest.mark.parametrize("max_age_hours", [24.0, None])
def test_indexed_detector_matches_brute_force_oracle_exactly(max_age_hours: float | None) -> None:
    intents = _build_diverse_fixture()
    detector = ContradictionDetector()
    actual = detector.detect(intents, max_age_hours=max_age_hours)
    expected = _brute_force_detect(detector, intents, max_age_hours)
    assert actual == expected
    assert len(actual) > 0


def test_indexed_detector_5000_intents_under_one_second() -> None:
    base = _as_utc(datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    agents = ["codex", "claude", "opencode", "antigravity", "gemini"]
    hot_files = ["src/hot_router.py", "src/hot_db.py"]
    intents: list[Intent] = []

    for i in range(5000):
        agent = agents[i % len(agents)]
        # Spread evenly across 90 days (~26 minutes apart)
        ts = base + timedelta(minutes=26 * i)
        if i % 10 == 0:
            files = [hot_files[i % len(hot_files)], f"src/mod_{i % 200}.py"]
        else:
            files = [f"src/mod_{i % 200}.py"]
        sub_goal = "task_completed" if i % 4 == 0 else ("file_modified" if i % 4 == 1 else "task_started")
        status = "completed" if sub_goal in {"task_completed", "task_started"} else "active"
        intents.append(
            Intent(
                intent_id=f"intent_{i}",
                agent_id=agent,
                goal=f"Feature {i % 50} work",
                sub_goal=sub_goal,
                status=status,
                related_files=files,
                confidence=0.85,
                source_event_id=f"evt_{i}",
                created_at=ts,
            )
        )

    detector = ContradictionDetector()
    started = time.process_time()  # processor time: other tests run at the same moment
    results = detector.detect(intents)
    elapsed = time.process_time() - started

    assert elapsed < 1.0, f"ContradictionDetector.detect took {elapsed:.3f}s on 5,000 intents (expected < 1.0s)"
    assert isinstance(results, list)
