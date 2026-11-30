"""Regression tests: raw observability span attributes must not leak payload errors or cost."""

from __future__ import annotations

from datetime import UTC, datetime

from allbrain.domains.memory.observability import SpanExporter, Tracer
from allbrain.events import EventType
from allbrain.models.schemas import EventRead

_SECRET_ERROR = "skretty-secret-key-123"


def _event(event_id: str, type: str, payload: dict, agent_id: str = "builder") -> EventRead:
    return EventRead(
        id=event_id,
        project_id=1,
        session_id=1,
        agent_id=agent_id,
        type=type,
        source="test",
        file_path=None,
        payload=payload,
        task_hint=None,
        importance=None,
        impact_score=None,
        caused_by=None,
        branch=None,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _failed_execution_events() -> list[EventRead]:
    started = _event(
        "evt-start",
        EventType.AGENT_EXECUTION_STARTED.value,
        {"task_id": "wf1", "workflow_id": "wf1", "node_id": "n1"},
    )
    failed = _event(
        "evt-fail",
        EventType.AGENT_EXECUTION_FAILED.value,
        {
            "task_id": "wf1",
            "workflow_id": "wf1",
            "node_id": "n1",
            "error": _SECRET_ERROR,
            "cost_usd": 999.99,
        },
    )
    return [started, failed]


def test_execution_span_attributes_exclude_raw_error() -> None:
    spans = Tracer().build_spans(_failed_execution_events())
    exec_spans = [span for span in spans if span.kind == "agent_execution"]
    assert exec_spans, "expected an agent_execution span"
    for span in exec_spans:
        assert "error" not in span.attributes, f"raw error leaked into span attributes: {span.attributes}"
        assert _SECRET_ERROR not in str(span.attributes)


def test_exported_output_excludes_raw_error_and_keeps_cost_metric() -> None:
    spans = Tracer().build_spans(_failed_execution_events())
    json_out = SpanExporter().to_json(spans)
    otel_out = SpanExporter().to_otel(spans)
    prom_out = SpanExporter().to_prometheus(spans)

    serialized = str(json_out) + str(otel_out) + prom_out
    assert _SECRET_ERROR not in serialized, "raw error text leaked into exported observability output"

    exec_span = next(span for span in spans if span.kind == "agent_execution")
    assert exec_span.cost_usd == 999.99, "cost_usd span metric must remain intact"
