from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from allbrain.core import StateEngine
from allbrain.domains.analysis.context import ParallelContextBuilder
from allbrain.domains.collaboration.conflict import ConflictDetector, ConflictResolver
from allbrain.domains.collaboration.merge import EventMergeEngine
from allbrain.domains.memory.resume.incremental import IncrementalResumeEngine
from allbrain.models.schemas import EventRead


class MultiAgentResumeEngine:
    def __init__(
        self,
        incremental_engine: IncrementalResumeEngine,
        detector: ConflictDetector | None = None,
        resolver: ConflictResolver | None = None,
        parallel_builder: ParallelContextBuilder | None = None,
        merge_engine: EventMergeEngine | None = None,
    ):
        self.incremental_engine = incremental_engine
        self.detector = detector or ConflictDetector()
        self.resolver = resolver or ConflictResolver()
        self.parallel_builder = parallel_builder or ParallelContextBuilder()
        self.merge_engine = merge_engine or EventMergeEngine()
        self.state_engine = StateEngine()

    def resume(
        self,
        *,
        project_path: str,
        project_id: int,
        events: list[EventRead],
        limit: int,
        include_git: bool,
        use_snapshot: bool,
        threshold: float = 0.7,
        newest_event_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Build the layered resume.

        ``newest_event_at`` is the time of the project's newest event; pass it when *events* is only a selection,
        because it decides which conflicts are recent.
        """
        global_state = self.incremental_engine.resume(
            project_path=project_path,
            project_id=project_id,
            events=None if use_snapshot else events,
            limit=limit,
            include_git=include_git,
            use_snapshot=use_snapshot,
        )
        agent_view = self.parallel_builder.build_agent_view(events)
        conflicts = self.detector.detect(events, threshold=threshold)
        resolved = self.resolver.resolve(conflicts, events, agent_view)
        merged_events = self.merge_engine.merge(events, resolved)
        merged_state = self.state_engine.build_state({"events": merged_events, "git": global_state.get("git", {})})
        if newest_event_at is None:
            newest_event_at = max((_as_utc(event.created_at) for event in events), default=None)
        decision_view = self._decision_view(
            global_state=global_state,
            conflicts=conflicts,
            resolved=resolved,
            newest_event_at=newest_event_at,
        )
        layered = {
            "global_view": global_state,
            "agent_view": agent_view,
            "conflict_view": {"conflicts": conflicts, "count": len(conflicts)},
            "decision_view": decision_view,
            "merged_state": merged_state,
            "resolved_conflicts": resolved,
        }
        return global_state | {"next_step": decision_view["next_step"]} | layered

    def _decision_view(
        self,
        *,
        global_state: dict[str, Any],
        conflicts: list[dict[str, Any]],
        resolved: list[dict[str, Any]],
        newest_event_at: datetime | None = None,
    ) -> dict[str, Any]:
        recent_conflicts = [
            conflict
            for conflict in conflicts
            if (conflict_at := _conflict_time(conflict.get("at"))) is not None
            and newest_event_at is not None
            and timedelta() <= _as_utc(newest_event_at) - conflict_at <= timedelta(hours=24)
        ]
        if recent_conflicts:
            newest = max(
                recent_conflicts,
                key=lambda conflict: (
                    _conflict_time(conflict.get("at")) or datetime.min.replace(tzinfo=UTC),
                    _conflict_key(conflict),
                ),
            )
            target = newest.get("file") or newest.get("task") or newest.get("level", "conflict")
            recent_keys = {_conflict_key(conflict) for conflict in recent_conflicts}
            unresolved = [
                item
                for item in resolved
                if _conflict_key(item.get("conflict") or {}) in recent_keys and item.get("status") != "resolved"
            ]
            return {
                "next_step": f"resolve conflict in {target}",
                "required_action": "manual_conflict_review" if unresolved else "resolve_conflict",
                "resolved_conflicts": resolved,
                "confidence": 0.45 if unresolved else 0.7,
            }
        return {
            "next_step": global_state.get("next_step", "Start next task"),
            "required_action": "continue",
            "resolved_conflicts": resolved,
            "confidence": 1.0,
        }


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _conflict_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(parsed)


def _conflict_key(conflict: dict[str, Any]) -> tuple[str, ...]:
    evidence = conflict.get("evidence_event_ids")
    if not isinstance(evidence, list):
        return ()
    return tuple(str(event_id) for event_id in evidence)
