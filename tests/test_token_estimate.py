"""One UTF-8 size based token estimate is used for context budgets and agent metrics."""

from __future__ import annotations

import copy
import json
import math
from datetime import UTC, datetime

import pytest

from allbrain.domains.collaboration.agents.metrics import MetricsCollector
from allbrain.domains.collaboration.agents.registry import AgentRegistry
from allbrain.domains.collaboration.agents.runtime import AgentRuntime
from allbrain.domains.collaboration.agents.safety import estimate_input_tokens
from allbrain.domains.collaboration.workflow.models import SubtaskResult
from allbrain.server.tools.context_pack import _trim_pack_to_budget


def _estimate(text: str) -> int:
    from allbrain.core.tokens import estimate_tokens

    return estimate_tokens(text)


ENGLISH = "The quick brown fox jumps over the lazy dog while the memory worker checks every event type."
TURKISH = (
    "Türkçe metinlerde karakter sayısına göre yapılan tahmin gerçek değerden düşük kalıyor; "
    "bu yüzden bütçe aşımı fark edilmiyor."
)
JSON_TEXT = json.dumps(
    {
        "query": "invoice export stream",
        "memory": {
            "kind": "gotcha",
            "title": "Cache keys must include the project path",
            "files": ["src/app/export.py", "tests/test_export.py"],
            "importance": 3,
        },
    },
    ensure_ascii=False,
    indent=2,
)


def test_estimate_tokens_uses_utf8_size_and_rounds_up() -> None:
    assert _estimate("") == 0
    assert _estimate("a" * 33) == 10
    assert _estimate("a" * 34) == 11
    turkish = "çğıöşü"
    assert _estimate(turkish) == math.ceil(len(turkish.encode("utf-8")) / 3.3)
    assert _estimate(turkish) > math.ceil(len(turkish) / 4)


def test_estimate_tokens_accepts_lone_surrogates() -> None:
    text = "before \ud800 after"
    assert _estimate(text) == math.ceil(len(text.encode("utf-8", "surrogatepass")) / 3.3)


@pytest.mark.parametrize(
    ("text", "lowest_chars_per_token"),
    [(ENGLISH, 4.19), (TURKISH, 3.31), (JSON_TEXT, 3.48)],
)
def test_estimated_budget_is_not_clearly_exceeded(text: str, lowest_chars_per_token: float) -> None:
    assert _estimate(text) >= math.ceil(len(text) / lowest_chars_per_token)


@pytest.mark.parametrize("text", [ENGLISH, TURKISH, JSON_TEXT])
def test_context_pack_budget_never_exceeds_for_english_turkish_and_json(text: str) -> None:
    pack = {
        "query": text,
        "memory": {"memories": [{"kind": "gotcha", "title": "note", "content": text * 6}]},
        "recent_events": [{"id": "e1", "type": "task_updated", "payload_preview": text * 2}],
        "project": {"open_tasks": [text], "next_step": text},
    }
    budget = 900

    trimmed = _trim_pack_to_budget(copy.deepcopy(pack), budget)

    serialized = json.dumps(trimmed, ensure_ascii=False, default=str)
    assert trimmed["token_count"] == _estimate(serialized)
    assert trimmed["token_count"] <= budget
    assert math.ceil(len(serialized) / 3.31) <= budget


def test_safety_and_runtime_token_accounting_use_the_shared_estimate() -> None:
    assert estimate_input_tokens(TURKISH) == _estimate(TURKISH)
    assert estimate_input_tokens(TURKISH) > len(TURKISH) // 4
    assert estimate_input_tokens("") == 1

    metrics = MetricsCollector()
    runtime = AgentRuntime(registry=AgentRegistry(), metrics_collector=metrics)
    runtime._record_success(
        agent_id="agent",
        node_id="node",
        workflow_id="workflow",
        task={"goal": TURKISH},
        start=datetime.now(UTC),
        result=SubtaskResult(node_id="node", agent_id="agent", output=JSON_TEXT),
    )

    recorded = metrics.all()[0]
    assert recorded.input_tokens == _estimate(TURKISH)
    assert recorded.output_tokens == _estimate(JSON_TEXT)
    assert recorded.input_tokens > len(TURKISH) // 4
