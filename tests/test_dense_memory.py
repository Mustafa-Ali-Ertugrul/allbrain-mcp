from pathlib import Path

import pytest

from allbrain.domains.memory.memory.memory_retriever import MemoryRetriever
from allbrain.domains.memory.memory.semantic_memory import SemanticMemory
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context
from tests.test_memory_visibility import append


class Encoder:
    def encode(self, texts):
        return [[1.0, 0.0] if text in {"automobile", "car repair"} else [0.0, 1.0] for text in texts]


def test_dense_search_matches_without_shared_word():
    semantic = SemanticMemory()
    items = [
        semantic.make_item(id="car", content="car repair", tags={"kind": "workflow"}),
        semantic.make_item(id="cake", content="baking cake", tags={"kind": "workflow"}),
    ]
    result = MemoryRetriever(items, encoder=Encoder()).retrieve_similar_workflows("automobile", top_k=1)
    assert result[0]["id"] == "car"
    assert result[0]["score"] == 1.0
    assert result[0]["match_coverage"] == 0.0


def test_lexical_default_still_requires_shared_word():
    item = SemanticMemory().make_item(id="car", content="car repair", tags={"kind": "workflow"})
    assert MemoryRetriever([item]).retrieve_similar_workflows("automobile") == []


@pytest.mark.parametrize("vectors", [[], [[1.0]], [[float("nan"), 1.0]], [[0.0, 0.0]]])
def test_invalid_dense_vectors_rejected(vectors):
    class InvalidEncoder:
        def encode(self, texts):
            return vectors

    item = SemanticMemory().make_item(id="car", content="car repair", tags={"kind": "workflow"})
    with pytest.raises(ValueError):
        MemoryRetriever([item], encoder=InvalidEncoder()).retrieve_similar_workflows("automobile")


def test_tool_dense_mode_uses_visible_memories_only(tmp_path: Path, monkeypatch):
    context = make_context(tmp_path)
    visible = append(context, payload={"task_id": "car", "goal": "car repair"})
    hidden = append(context, payload={"task_id": "hidden", "goal": "automobile"}, quarantined=True)
    captured = []

    class CapturingEncoder:
        def encode(self, texts):
            captured.extend(texts)
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setenv("ALLBRAIN_MEMORY_BACKEND", "dense")
    monkeypatch.setattr("allbrain.server.tools.memory.load_local_encoder", lambda: CapturingEncoder())
    result = retrieve_memory_impl(context, query="vehicle")
    assert result.ok
    assert result.data["retrieval_backend"] == "dense"
    ids = {source for item in result.data["similar_workflows"] for source in item["source_event_ids"]}
    assert visible.id in ids
    assert hidden.id not in ids
    assert all("automobile" not in text for text in captured)


def test_invalid_backend_fails_explicitly(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ALLBRAIN_MEMORY_BACKEND", "unknown")
    result = retrieve_memory_impl(make_context(tmp_path), query="car")
    assert not result.ok
