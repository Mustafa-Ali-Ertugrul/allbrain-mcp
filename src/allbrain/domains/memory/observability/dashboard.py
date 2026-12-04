from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from allbrain.domains.collaboration.collaboration import CollaborationMetrics
from allbrain.domains.governance.governance.metrics import GovernanceMetrics
from allbrain.domains.governance.reliability.metrics import ReliabilityMetrics
from allbrain.domains.learning.evolution.metrics import LearningMetrics
from allbrain.domains.memory.metrics import AdvancedMetrics, AgentRanking
from allbrain.domains.memory.observability.dashboard_data_builder import DashboardDataBuilder
from allbrain.domains.memory.observability.exporter import SpanExporter
from allbrain.domains.memory.observability.span import Span
from allbrain.domains.memory.observability.tracer import Tracer
from allbrain.domains.memory.runtime_core.projections import RuntimeCoreMetrics
from allbrain.events import EventType
from allbrain.models.schemas import EventRead
from allbrain.orchestrator.metrics import AgentPerformanceReducer


class ObservabilityBuilder:
    def build(self, events: list[EventRead]) -> dict[str, Any]:
        decisions = self.selection_decisions(events)
        spans = Tracer().build_spans(events)
        exporter = SpanExporter()
        return {
            "selection_decisions": decisions,
            "workflow_replay": self.workflow_replay(events, decisions=decisions),
            "agent_comparison": self.agent_comparison(events, decisions=decisions),
            "trace": self._trace_tree_from_spans(spans),
            "dashboard_metrics": self._dashboard_metrics_from_spans(events, spans),
            "advanced_metrics": AdvancedMetrics().build(events),
            "agent_ranking": AgentRanking().leaderboard(events),
            "exports": {
                "json": exporter.to_json(spans),
                "otel": exporter.to_otel(spans),
                "prometheus": exporter.to_prometheus(spans),
            },
        }

    @staticmethod
    def _trace_tree_from_spans(spans: list[Span]) -> dict[str, object]:
        children: dict[str | None, list[dict[str, object]]] = defaultdict(list)
        for span in spans:
            children[span.parent_span_id].append(span.to_dict())
        for grouped in children.values():
            grouped.sort(key=lambda item: (str(item["start_time"]), str(item["span_id"])))
        return {
            "spans": [span.to_dict() for span in spans],
            "roots": children[None],
            "children": {key: value for key, value in children.items() if key is not None},
        }

    @staticmethod
    def _dashboard_metrics_from_spans(events: list[EventRead], spans: list[Span]) -> dict[str, Any]:
        builder = DashboardDataBuilder()
        latencies = sorted(span.latency_ms or 0 for span in spans)
        cost_by_kind: dict[str, float] = defaultdict(float)
        failures: Counter[tuple[str, str]] = Counter()
        for span in spans:
            cost_by_kind[span.kind] += span.cost_usd
            if span.status == "error":
                failures[(span.kind, span.agent_id or "unknown")] += 1
        return {
            "latency_histogram": builder._histogram(latencies),
            "latency_p95_ms": builder._percentile(latencies, 0.95),
            "latency_p99_ms": builder._percentile(latencies, 0.99),
            "cost_breakdown": dict(sorted(cost_by_kind.items())),
            "failure_heatmap": [
                {"kind": kind, "agent_id": agent_id, "count": count}
                for (kind, agent_id), count in sorted(failures.items())
            ],
            "reliability": ReliabilityMetrics().build(events),
            "collaboration": CollaborationMetrics().build(events),
            "learning": LearningMetrics().build(events),
            "governance": GovernanceMetrics().build(events),
            "runtime_core": RuntimeCoreMetrics().build(events),
        }

    def selection_decisions(self, events: list[EventRead]) -> list[dict[str, Any]]:
        decisions: list[dict[str, Any]] = []
        for event in events:
            if event.type == EventType.SELECTION_DECISION.value:
                decisions.append(self._decision_from_selection_event(event))
            elif event.type == EventType.TASK_ASSIGNED.value and "breakdown" in event.payload:
                decisions.append(self._decision_from_assignment_event(event))
        return decisions

    def workflow_replay(
        self,
        events: list[EventRead],
        *,
        decisions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        decision_by_event = {
            decision.get("assignment_event_id"): decision
            for decision in decisions or self.selection_decisions(events)
            if decision.get("assignment_event_id")
        }
        timelines: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for event in events:
            task_id = event.payload.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                continue
            item = {
                "event_id": event.id,
                "type": event.type,
                "created_at": event.created_at.isoformat(),
                "agent_id": event.agent_id or event.payload.get("agent_id"),
                "summary": self._summary(event),
            }
            if event.id in decision_by_event:
                item["selection_decision"] = decision_by_event[event.id]
            timelines[task_id].append(item)
        return {
            "tasks": {
                task_id: {"task_id": task_id, "timeline": timeline} for task_id, timeline in sorted(timelines.items())
            },
            "task_count": len(timelines),
        }

    def agent_comparison(
        self,
        events: list[EventRead],
        *,
        decisions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        metrics = AgentPerformanceReducer().reduce(events)
        decision_counts = Counter(
            decision["agent_id"]
            for decision in decisions or self.selection_decisions(events)
            if isinstance(decision.get("agent_id"), str)
        )
        agents = sorted(set(metrics) | set(decision_counts))
        return {
            agent_id: {
                "agent_id": agent_id,
                "selection_count": decision_counts[agent_id],
                "success_rate": metrics.get(agent_id, {}).get("success_rate", 0.0),
                "total_tasks": metrics.get(agent_id, {}).get("total_tasks", 0),
                "confidence": metrics.get(agent_id, {}).get("confidence", 0.0),
                "consecutive_failures": metrics.get(agent_id, {}).get("consecutive_failures", 0),
                "last_failure_reason": metrics.get(agent_id, {}).get("last_failure_reason"),
            }
            for agent_id in agents
        }

    def _decision_from_selection_event(self, event: EventRead) -> dict[str, Any]:
        payload = event.payload
        return {
            "event_id": event.id,
            "assignment_event_id": payload.get("assignment_event_id"),
            "task_id": payload.get("task_id"),
            "agent_id": payload.get("agent_id"),
            "total_score": payload.get("total_score", payload.get("score")),
            "breakdown": payload.get("breakdown", {}),
            "reason": payload.get("reason"),
            "fallback_mode": payload.get("fallback_mode", False),
            "created_at": event.created_at.isoformat(),
        }

    def _decision_from_assignment_event(self, event: EventRead) -> dict[str, Any]:
        payload = event.payload
        return {
            "event_id": event.id,
            "assignment_event_id": event.id,
            "task_id": payload.get("task_id"),
            "agent_id": payload.get("agent_id") or event.agent_id,
            "total_score": payload.get("score"),
            "breakdown": payload.get("breakdown", {}),
            "reason": payload.get("reason"),
            "fallback_mode": payload.get("fallback_mode", False),
            "created_at": event.created_at.isoformat(),
        }

    def _summary(self, event: EventRead) -> str:
        payload = event.payload
        if event.type == EventType.TASK_CREATED.value:
            return f"created: {payload.get('goal')}"
        if event.type == EventType.TASK_ASSIGNED.value:
            return f"assigned to {payload.get('agent_id') or event.agent_id}"
        if event.type == EventType.TASK_STARTED.value:
            return f"started by {event.agent_id}"
        if event.type == EventType.TASK_COMPLETED.value:
            return "completed"
        if event.type == EventType.TASK_FAILED.value:
            return f"failed: {payload.get('reason') or payload.get('error')}"
        if event.type == EventType.TASK_BLOCKED.value:
            return f"blocked: {payload.get('reason')}"
        if event.type == EventType.HANDOFF_CREATED.value:
            return f"handoff {payload.get('from_agent')} -> {payload.get('to_agent')}"
        return event.type
