from __future__ import annotations

import hashlib
from collections import defaultdict

from allbrain.domains.memory.observability.span import Span
from allbrain.security.redaction import sanitize_payload

_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _otel_trace_id(raw_id: str) -> str:
    cleaned = raw_id.replace("-", "").strip()
    if len(cleaned) == 32 and all(ch in _HEX_CHARS for ch in cleaned) and cleaned != "0" * 32:
        return cleaned.lower()
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:32]


def _otel_span_id(raw_id: str) -> str:
    cleaned = raw_id.replace("-", "").strip()
    if len(cleaned) == 16 and all(ch in _HEX_CHARS for ch in cleaned) and cleaned != "0" * 16:
        return cleaned.lower()
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:16]


class SpanExporter:
    def to_json(self, spans: list[Span]) -> list[dict[str, object]]:
        return [span.to_dict() for span in spans]

    def to_otel(self, spans: list[Span]) -> dict[str, object]:
        return {
            "resourceSpans": [
                {
                    "scopeSpans": [
                        {
                            "spans": [
                                {
                                    "traceId": _otel_trace_id(span.trace_id),
                                    "spanId": _otel_span_id(span.span_id),
                                    "parentSpanId": _otel_span_id(span.parent_span_id) if span.parent_span_id else None,
                                    "name": span.kind,
                                    "startTimeUnixNano": _unix_nano(span.start_time),
                                    "endTimeUnixNano": _unix_nano(span.end_time or span.start_time),
                                    "status": {"code": "ERROR" if span.status == "error" else "OK"},
                                    "attributes": _attributes(span),
                                }
                                for span in spans
                            ]
                        }
                    ]
                }
            ]
        }

    def to_prometheus(self, spans: list[Span]) -> str:
        lines = [
            "# HELP allbrain_span_latency_ms Event-derived span latency.",
            "# TYPE allbrain_span_latency_ms gauge",
            "# HELP allbrain_span_cost_usd Event-derived span cost.",
            "# TYPE allbrain_span_cost_usd gauge",
            "# HELP allbrain_spans_total Event-derived span count.",
            "# TYPE allbrain_spans_total counter",
        ]
        grouped_latency: dict[tuple[str, str], int] = defaultdict(int)
        grouped_cost: dict[tuple[str, str], float] = defaultdict(float)
        grouped_count: dict[tuple[str, str], int] = defaultdict(int)
        for span in spans:
            key = (span.kind, span.status)
            grouped_latency[key] += int(span.latency_ms or 0)
            grouped_cost[key] += float(span.cost_usd or 0.0)
            grouped_count[key] += 1
        for kind, status in sorted(grouped_count):
            labels = f'kind="{kind}",status="{status}"'
            lines.append(f"allbrain_span_latency_ms{{{labels}}} {grouped_latency[(kind, status)]}")
            lines.append(f"allbrain_span_cost_usd{{{labels}}} {round(grouped_cost[(kind, status)], 6)}")
            lines.append(f"allbrain_spans_total{{{labels}}} {grouped_count[(kind, status)]}")
        return "\n".join(lines)


def _unix_nano(value) -> int:
    return int(value.timestamp() * 1_000_000_000)


def _attributes(span: Span) -> list[dict[str, object]]:
    base = {
        "workflow_id": span.workflow_id,
        "task_id": span.task_id,
        "node_id": span.node_id,
        "agent_id": span.agent_id,
        "latency_ms": span.latency_ms,
        "cost_usd": span.cost_usd,
    } | span.attributes
    return [
        {"key": key, "value": {"stringValue": str(sanitize_payload(value))}}
        for key, value in base.items()
        if value is not None
    ]
