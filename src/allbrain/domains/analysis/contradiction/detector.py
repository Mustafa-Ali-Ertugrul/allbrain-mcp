from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from allbrain.domains.reasoning.intent.models import Intent
from allbrain.events import EventType

SEVERITY_GOAL_DIVERGENCE = 50
SEVERITY_LIFECYCLE_INCOMPATIBLE_SAME_GOAL = 85
SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED = 70

CONTRADICTION_TEMPLATE_VERSION = 1
DEFAULT_MAX_AGE_HOURS = 24.0
_UNSET: Any = object()

INCOMPATIBLE_LIFECYCLE: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({EventType.TASK_COMPLETED.value, EventType.TASK_BLOCKED.value}),
        frozenset({EventType.TASK_COMPLETED.value, EventType.FAILURE.value}),
    }
)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _completion_bounds(intents: list[Intent]) -> dict[str, tuple[datetime, int]]:
    bounds: dict[str, tuple[datetime, int]] = {}
    completions: list[tuple[int, Intent]] = [
        (idx, intent) for idx, intent in enumerate(intents) if intent.sub_goal == "task_completed"
    ]
    for intent in intents:
        if intent.sub_goal != "task_started" or intent.status != "completed":
            continue
        start_ts = _as_utc(intent.created_at)
        match = next(
            (
                (c_idx, c)
                for c_idx, c in completions
                if c.agent_id == intent.agent_id and c.goal == intent.goal and _as_utc(c.created_at) >= start_ts
            ),
            None,
        )
        if match is None:
            match = next(
                (
                    (c_idx, c)
                    for c_idx, c in completions
                    if c.agent_id == intent.agent_id and _as_utc(c.created_at) >= start_ts
                ),
                None,
            )
        if match is not None:
            bounds[intent.intent_id] = (_as_utc(match[1].created_at), match[0])
    return bounds


def _is_sequential_completed(
    idx_a: int,
    a: Intent,
    idx_b: int,
    b: Intent,
    end_bounds: dict[str, tuple[datetime, int]],
) -> bool:
    early_idx, early, late_idx, late = (
        (idx_a, a, idx_b, b) if _as_utc(a.created_at) <= _as_utc(b.created_at) else (idx_b, b, idx_a, a)
    )
    if early.status != "completed":
        return False
    end_info = end_bounds.get(early.intent_id)
    if end_info is None:
        return False
    end_ts, end_idx = end_info
    late_ts = _as_utc(late.created_at)
    return end_ts < late_ts or (end_ts == late_ts and end_idx < late_idx)


def _lifecycle_value(intent: Intent) -> str | None:
    sub_goal = intent.sub_goal
    if not sub_goal:
        return None
    return sub_goal


def _pair_signature(contradiction: dict) -> frozenset[str]:
    return frozenset(contradiction.get("evidence_intent_ids", []))


def dedup_contradictions(contradictions: list[dict]) -> list[dict]:
    """Drop duplicate contradictions over the same intent pair, keeping highest severity."""
    by_key: dict[frozenset[str], dict] = {}
    for contradiction in contradictions:
        key = _pair_signature(contradiction)
        if not key:
            continue
        existing = by_key.get(key)
        if existing is None or contradiction.get("severity_score", 0) > existing.get("severity_score", 0):
            by_key[key] = contradiction
    return list(by_key.values())


class ContradictionDetector:
    def __init__(self, max_age_hours: float | None = DEFAULT_MAX_AGE_HOURS) -> None:
        self.max_age_hours = max_age_hours

    def detect(self, intents: list[Intent], max_age_hours: float | None = _UNSET) -> list[dict]:
        window_hours = self.max_age_hours if max_age_hours is _UNSET else max_age_hours
        scoped = self._filter_stale_intents(intents, window_hours)
        end_bounds = _completion_bounds(scoped)
        max_delta = timedelta(hours=window_hours) if window_hours is not None else None
        contradictions: list[dict] = []
        for index, a in enumerate(scoped):
            for offset, b in enumerate(scoped[index + 1 :], start=index + 1):
                if a.agent_id == b.agent_id or self._pair_stale(a, b, max_delta):
                    continue
                shared_files = sorted(set(a.related_files) & set(b.related_files))
                same_goal = a.goal == b.goal
                lifecycle_frozenset = frozenset((_lifecycle_value(a) or "", _lifecycle_value(b) or ""))
                if (
                    shared_files
                    and not same_goal
                    and not self._supportive_pair(a.goal, b.goal)
                    and not _is_sequential_completed(index, a, offset, b, end_bounds)
                ):
                    contradictions.append(self._contradiction(a, b, shared_files, SEVERITY_GOAL_DIVERGENCE))
                elif same_goal and lifecycle_frozenset in INCOMPATIBLE_LIFECYCLE:
                    contradictions.append(
                        self._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SAME_GOAL)
                    )
                elif shared_files and lifecycle_frozenset in INCOMPATIBLE_LIFECYCLE:
                    contradictions.append(
                        self._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED)
                    )
        return contradictions

    def _filter_stale_intents(self, intents: list[Intent], max_age_hours: float | None) -> list[Intent]:
        if max_age_hours is None or not intents:
            return intents
        latest_ts = max(_as_utc(intent.created_at) for intent in intents)
        cutoff = timedelta(hours=max_age_hours)
        return [
            intent
            for intent in intents
            if not (intent.sub_goal == "file_modified" and (latest_ts - _as_utc(intent.created_at)) > cutoff)
        ]

    def _pair_stale(self, a: Intent, b: Intent, max_delta: timedelta | None) -> bool:
        if max_delta is None:
            return False
        if abs(_as_utc(b.created_at) - _as_utc(a.created_at)) <= max_delta:
            return False
        return (
            a.sub_goal == "file_modified"
            or b.sub_goal == "file_modified"
            or a.status == "completed"
            or b.status == "completed"
        )

    def _contradiction(self, a: Intent, b: Intent, related_files: list[str], severity_score: int) -> dict:
        return {
            "severity": self._severity_label(severity_score),
            "severity_score": severity_score,
            "agents": sorted([a.agent_id, b.agent_id]),
            "related_files": related_files,
            "a_goal": a.goal,
            "b_goal": b.goal,
            "evidence_intent_ids": [a.intent_id, b.intent_id],
        }

    def _severity_label(self, severity_score: int) -> str:
        if severity_score >= 90:
            return "fatal"
        if severity_score >= 75:
            return "critical"
        if severity_score >= 50:
            return "warning"
        return "info"

    def _supportive_pair(self, a_goal: str, b_goal: str) -> bool:
        a_words = set(a_goal.lower().split())
        b_words = set(b_goal.lower().split())
        supportive_terms = {"test", "tests", "doc", "docs", "documentation"}
        risky_terms = {"refactor", "fix", "cleanup", "migrate", "implement"}
        a_support = bool(a_words & supportive_terms)
        b_support = bool(b_words & supportive_terms)
        a_risky = bool(a_words & risky_terms)
        b_risky = bool(b_words & risky_terms)
        return (a_support and b_risky) or (b_support and a_risky)
