from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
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
# Pairs grow with the square of the intents on one file or goal; the newest ones are the ones that matter.
# The share per agent keeps one busy agent from hiding the others.
_MAX_INTENTS_PER_GROUP = 200
_MAX_INTENTS_PER_AGENT = 50

INCOMPATIBLE_LIFECYCLE: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({EventType.TASK_COMPLETED.value, EventType.TASK_BLOCKED.value}),
        frozenset({EventType.TASK_COMPLETED.value, EventType.FAILURE.value}),
    }
)
_INCOMPATIBLE_LIFECYCLE_VALUES: frozenset[str] = frozenset(
    {
        EventType.TASK_COMPLETED.value,
        EventType.TASK_BLOCKED.value,
        EventType.FAILURE.value,
    }
)
_PARTNER_LIFECYCLES: frozenset[str] = frozenset(
    {
        EventType.TASK_BLOCKED.value,
        EventType.FAILURE.value,
    }
)
_SUPPORTIVE_TERMS: frozenset[str] = frozenset({"test", "tests", "doc", "docs", "documentation"})
_RISKY_TERMS: frozenset[str] = frozenset({"refactor", "fix", "cleanup", "migrate", "implement"})
_MIN_UTC = datetime.min.replace(tzinfo=UTC)
_MAX_UTC = datetime.max.replace(tzinfo=UTC)


def _as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _safe_sub_delta(ts: datetime, delta: timedelta) -> datetime:
    try:
        return ts - delta
    except OverflowError:
        return _MIN_UTC


def _safe_add_delta(ts: datetime, delta: timedelta) -> datetime:
    try:
        return ts + delta
    except OverflowError:
        return _MAX_UTC


def _prep_completion_index(
    groups: dict[Any, list[tuple[int, datetime]]],
) -> dict[Any, tuple[list[tuple[int, datetime]], list[datetime] | None]]:
    indexed: dict[Any, tuple[list[tuple[int, datetime]], list[datetime] | None]] = {}
    for key, items in groups.items():
        ts_only: list[datetime] = []
        monotonic = True
        prev_ts: datetime | None = None
        for _, item_ts in items:
            if prev_ts is not None and item_ts < prev_ts:
                monotonic = False
                break
            ts_only.append(item_ts)
            prev_ts = item_ts
        indexed[key] = (items, ts_only if monotonic else None)
    return indexed


def _first_completion_match(
    entry: tuple[list[tuple[int, datetime]], list[datetime] | None] | None,
    start_ts: datetime,
) -> tuple[datetime, int] | None:
    if entry is None:
        return None
    items, ts_only = entry
    if ts_only is not None:
        pos = bisect_left(ts_only, start_ts)
        if pos < len(items):
            c_idx, c_ts = items[pos]
            return (c_ts, c_idx)
        return None
    for c_idx, c_ts in items:
        if c_ts >= start_ts:
            return (c_ts, c_idx)
    return None


def _completion_bounds(intents: list[Intent]) -> dict[str, tuple[datetime, int]]:
    bounds: dict[str, tuple[datetime, int]] = {}
    by_agent_goal: dict[tuple[str, str], list[tuple[int, datetime]]] = defaultdict(list)
    by_agent: dict[str, list[tuple[int, datetime]]] = defaultdict(list)
    starts: list[tuple[Intent, datetime]] = []

    for idx, intent in enumerate(intents):
        ts = _as_utc(intent.created_at)
        if intent.sub_goal == "task_completed":
            by_agent_goal[(intent.agent_id, intent.goal)].append((idx, ts))
            by_agent[intent.agent_id].append((idx, ts))
        if intent.sub_goal == "task_started" and intent.status == "completed":
            starts.append((intent, ts))

    if not starts or not by_agent:
        return bounds

    goal_index = _prep_completion_index(by_agent_goal)
    agent_index = _prep_completion_index(by_agent)

    for intent, start_ts in starts:
        match = _first_completion_match(goal_index.get((intent.agent_id, intent.goal)), start_ts)
        if match is None:
            match = _first_completion_match(agent_index.get(intent.agent_id), start_ts)
        if match is not None:
            bounds[intent.intent_id] = match
    return bounds


def _is_sequential_completed_ts(
    idx_a: int,
    a: Intent,
    ts_a: datetime,
    idx_b: int,
    b: Intent,
    ts_b: datetime,
    end_bounds: dict[str, tuple[datetime, int]],
) -> bool:
    early_idx, early, late_idx, late_ts = (idx_a, a, idx_b, ts_b) if ts_a <= ts_b else (idx_b, b, idx_a, ts_a)
    if early.status != "completed":
        return False
    end_info = end_bounds.get(early.intent_id)
    if end_info is None:
        return False
    end_ts, end_idx = end_info
    return end_ts < late_ts or (end_ts == late_ts and end_idx < late_idx)


def _is_sequential_completed(
    idx_a: int,
    a: Intent,
    idx_b: int,
    b: Intent,
    end_bounds: dict[str, tuple[datetime, int]],
) -> bool:
    return _is_sequential_completed_ts(
        idx_a,
        a,
        _as_utc(a.created_at),
        idx_b,
        b,
        _as_utc(b.created_at),
        end_bounds,
    )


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


_AgentSplit = tuple[list[datetime], list[int], list[datetime], list[int]]


def _split_agent_bucket(
    agent_map: dict[str, list[int]],
    ts_list: list[datetime],
    bounded_list: list[bool],
) -> dict[str, _AgentSplit]:
    splits: dict[str, _AgentSplit] = {}
    for agent_id, indices in agent_map.items():
        b_pairs = sorted((ts_list[idx], idx) for idx in indices if bounded_list[idx])
        u_pairs = sorted((ts_list[idx], idx) for idx in indices if not bounded_list[idx])
        splits[agent_id] = (
            [t for t, _ in b_pairs],
            [i for _, i in b_pairs],
            [t for t, _ in u_pairs],
            [i for _, i in u_pairs],
        )
    return splits


def _window_pair(
    ts_small: list[datetime],
    idx_small: list[int],
    ts_large: list[datetime],
    idx_large: list[int],
    max_delta: timedelta,
    candidate_pairs: set[tuple[int, int]],
) -> None:
    if not idx_small or not idx_large or max_delta < timedelta(0):
        return
    if len(idx_small) > len(idx_large):
        ts_small, idx_small, ts_large, idx_large = ts_large, idx_large, ts_small, idx_small
    for t, i in zip(ts_small, idx_small, strict=True):
        lo = bisect_left(ts_large, _safe_sub_delta(t, max_delta))
        hi = bisect_right(ts_large, _safe_add_delta(t, max_delta))
        for j in idx_large[lo:hi]:
            candidate_pairs.add((i, j) if i < j else (j, i))


def _pair_two_agents(
    split_a: _AgentSplit,
    split_b: _AgentSplit,
    max_delta: timedelta | None,
    candidate_pairs: set[tuple[int, int]],
) -> None:
    b_ts_a, b_idx_a, u_ts_a, u_idx_a = split_a
    b_ts_b, b_idx_b, u_ts_b, u_idx_b = split_b
    if max_delta is None:
        all_a = b_idx_a + u_idx_a
        all_b = b_idx_b + u_idx_b
        for i in all_a:
            for j in all_b:
                candidate_pairs.add((i, j) if i < j else (j, i))
        return
    for i in u_idx_a:
        for j in u_idx_b:
            candidate_pairs.add((i, j) if i < j else (j, i))
    _window_pair(b_ts_a, b_idx_a, b_ts_b, b_idx_b, max_delta, candidate_pairs)
    _window_pair(b_ts_a, b_idx_a, u_ts_b, u_idx_b, max_delta, candidate_pairs)
    _window_pair(u_ts_a, u_idx_a, b_ts_b, b_idx_b, max_delta, candidate_pairs)


def _build_candidate_indices(
    scoped: list[Intent],
    files_list: list[frozenset[str]],
    lifecycles: list[str],
) -> tuple[dict[str, dict[str, list[int]]], dict[tuple[str, str], dict[str, list[int]]]]:
    by_file_agent: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    by_goal_lc_agent: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    sizes: Counter[Any] = Counter()

    def fits(group: Any, agent_id: str) -> bool:
        if sizes[group] >= _MAX_INTENTS_PER_GROUP or sizes[(group, agent_id)] >= _MAX_INTENTS_PER_AGENT:
            return False
        sizes.update((group, (group, agent_id)))
        return True

    for idx in range(len(scoped) - 1, -1, -1):
        intent = scoped[idx]
        for path in files_list[idx]:
            if fits(("file", path), intent.agent_id):
                by_file_agent[path][intent.agent_id].append(idx)
        lc = lifecycles[idx]
        if lc in _INCOMPATIBLE_LIFECYCLE_VALUES and fits((intent.goal, lc), intent.agent_id):
            by_goal_lc_agent[(intent.goal, lc)][intent.agent_id].append(idx)
    return by_file_agent, by_goal_lc_agent


def _collect_file_candidates(
    by_file_agent: dict[str, dict[str, list[int]]],
    ts_list: list[datetime],
    bounded_list: list[bool],
    max_delta: timedelta | None,
    candidate_pairs: set[tuple[int, int]],
) -> None:
    for agent_map in by_file_agent.values():
        if len(agent_map) < 2:
            continue
        splits = _split_agent_bucket(agent_map, ts_list, bounded_list)
        agents = list(splits.keys())
        for a_idx in range(len(agents)):
            split_a = splits[agents[a_idx]]
            for b_idx in range(a_idx + 1, len(agents)):
                _pair_two_agents(split_a, splits[agents[b_idx]], max_delta, candidate_pairs)


def _collect_lifecycle_candidates(
    by_goal_lc_agent: dict[tuple[str, str], dict[str, list[int]]],
    ts_list: list[datetime],
    bounded_list: list[bool],
    max_delta: timedelta | None,
    candidate_pairs: set[tuple[int, int]],
) -> None:
    for (goal, lc), completed_map in by_goal_lc_agent.items():
        if lc != EventType.TASK_COMPLETED.value:
            continue
        completed_splits: dict[str, _AgentSplit] | None = None
        for partner_lc in _PARTNER_LIFECYCLES:
            partner_map = by_goal_lc_agent.get((goal, partner_lc))
            if not partner_map:
                continue
            if completed_splits is None:
                completed_splits = _split_agent_bucket(completed_map, ts_list, bounded_list)
            partner_splits = _split_agent_bucket(partner_map, ts_list, bounded_list)
            for agent_a, split_a in completed_splits.items():
                for agent_b, split_b in partner_splits.items():
                    if agent_a != agent_b:
                        _pair_two_agents(split_a, split_b, max_delta, candidate_pairs)


def _goal_support_risk(goal: str, goal_flags: dict[str, tuple[bool, bool]]) -> tuple[bool, bool]:
    flags = goal_flags.get(goal)
    if flags is None:
        words = set(goal.lower().split())
        flags = (bool(words & _SUPPORTIVE_TERMS), bool(words & _RISKY_TERMS))
        goal_flags[goal] = flags
    return flags


def _shared_files_for_pair(
    files_a: frozenset[str],
    files_b: frozenset[str],
    sorted_files_a: list[str],
) -> list[str]:
    if not files_a or not files_b:
        return []
    if files_a == files_b:
        return list(sorted_files_a)
    return sorted(files_a & files_b)


def _is_incompatible_lifecycle(lc_a: str, lc_b: str) -> bool:
    return (lc_a == EventType.TASK_COMPLETED.value and lc_b in _PARTNER_LIFECYCLES) or (
        lc_b == EventType.TASK_COMPLETED.value and lc_a in _PARTNER_LIFECYCLES
    )


class ContradictionDetector:
    def __init__(self, max_age_hours: float | None = DEFAULT_MAX_AGE_HOURS) -> None:
        self.max_age_hours = max_age_hours

    def detect(self, intents: list[Intent], max_age_hours: float | None = _UNSET) -> list[dict]:
        window_hours = self.max_age_hours if max_age_hours is _UNSET else max_age_hours
        scoped = self._filter_stale_intents(intents, window_hours)
        if len(scoped) < 2:
            return []

        end_bounds = _completion_bounds(scoped)
        max_delta = timedelta(hours=window_hours) if window_hours is not None else None
        ts_list = [_as_utc(intent.created_at) for intent in scoped]
        files_list = [frozenset(intent.related_files) for intent in scoped]
        lifecycles = [_lifecycle_value(intent) or "" for intent in scoped]
        bounded_list = [intent.sub_goal == "file_modified" or intent.status == "completed" for intent in scoped]

        by_file_agent, by_goal_lc_agent = _build_candidate_indices(scoped, files_list, lifecycles)
        candidate_pairs: set[tuple[int, int]] = set()
        _collect_file_candidates(by_file_agent, ts_list, bounded_list, max_delta, candidate_pairs)
        _collect_lifecycle_candidates(by_goal_lc_agent, ts_list, bounded_list, max_delta, candidate_pairs)
        if not candidate_pairs:
            return []

        goal_flags: dict[str, tuple[bool, bool]] = {}
        sorted_files_cache = [sorted(files) if files else [] for files in files_list]
        contradictions: list[dict] = []
        for index, offset in sorted(candidate_pairs):
            item = self._evaluate_candidate(
                index,
                offset,
                scoped=scoped,
                ts_list=ts_list,
                files_list=files_list,
                sorted_files_cache=sorted_files_cache,
                lifecycles=lifecycles,
                end_bounds=end_bounds,
                goal_flags=goal_flags,
            )
            if item is not None:
                contradictions.append(item)
        return contradictions

    def _evaluate_candidate(
        self,
        index: int,
        offset: int,
        *,
        scoped: list[Intent],
        ts_list: list[datetime],
        files_list: list[frozenset[str]],
        sorted_files_cache: list[list[str]],
        lifecycles: list[str],
        end_bounds: dict[str, tuple[datetime, int]],
        goal_flags: dict[str, tuple[bool, bool]],
    ) -> dict | None:
        a = scoped[index]
        b = scoped[offset]
        shared_files = _shared_files_for_pair(files_list[index], files_list[offset], sorted_files_cache[index])
        same_goal = a.goal == b.goal
        incompatible = _is_incompatible_lifecycle(lifecycles[index], lifecycles[offset])

        if shared_files and not same_goal:
            flags_a = _goal_support_risk(a.goal, goal_flags)
            flags_b = _goal_support_risk(b.goal, goal_flags)
            supportive = (flags_a[0] and flags_b[1]) or (flags_b[0] and flags_a[1])
            if not supportive and not _is_sequential_completed_ts(
                index, a, ts_list[index], offset, b, ts_list[offset], end_bounds
            ):
                return self._contradiction(a, b, shared_files, SEVERITY_GOAL_DIVERGENCE)
        if same_goal and incompatible:
            return self._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SAME_GOAL)
        if shared_files and incompatible:
            return self._contradiction(a, b, shared_files, SEVERITY_LIFECYCLE_INCOMPATIBLE_SHARED)
        return None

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
        a_support = bool(a_words & _SUPPORTIVE_TERMS)
        b_support = bool(b_words & _SUPPORTIVE_TERMS)
        a_risky = bool(a_words & _RISKY_TERMS)
        b_risky = bool(b_words & _RISKY_TERMS)
        return (a_support and b_risky) or (b_support and a_risky)
