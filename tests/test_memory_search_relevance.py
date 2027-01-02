"""Note search ranks every match and workflow ranking reports its ordering number."""

from __future__ import annotations

from pathlib import Path

from allbrain.domains.memory.memory import MemoryRetriever, SemanticMemory
from allbrain.server.tools.memory import retrieve_memory_impl
from tests._helpers import make_context


def test_pinned_note_survives_candidate_prelimit(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    root = context.project_path
    decoy = " ".join(["alpha", "beta", "gamma", "delta"] * 60)
    for index in range(300):
        context.repository.memories.create_memory(
            root, kind="fact", title=f"Decoy {index}", content=decoy, importance=1, pinned=False, agent_id="a"
        )
    target = context.repository.memories.create_memory(
        root,
        kind="fact",
        title="Alpha runbook",
        content="alpha " + " ".join(f"word{j}" for j in range(400)),
        importance=5,
        pinned=True,
        agent_id="a",
    )

    result = retrieve_memory_impl(context, query="alpha", top_k=5)

    assert result.ok is True, result.error
    memories = result.data["memories"]
    assert memories, "pinned memory was dropped before boosts were applied"
    assert memories[0]["id"] == target["id"]


def test_similar_workflow_ranking_exposes_relevance_apart_from_cosine_score() -> None:
    semantic = SemanticMemory()
    workflow = semantic.make_item(
        id="workflow:long", content="alpha beta gamma delta epsilon", tags={"kind": "workflow"}
    )
    session = semantic.make_item(id="session:short", content="alpha beta", tags={"kind": "session"})

    ranked = MemoryRetriever([workflow, session]).retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["workflow:long", "session:short"]
    assert ranked[0]["score"] < ranked[1]["score"]
    assert ranked[0]["relevance"] > ranked[1]["relevance"]


def test_other_retriever_paths_set_relevance_to_score() -> None:
    semantic = SemanticMemory()
    failures = [semantic.make_item(id="failure:a", content="alpha beta", tags={"kind": "failure_pattern"})]
    ranked_failures = MemoryRetriever(failures).retrieve_failure_patterns("alpha beta", top_k=1)
    assert ranked_failures[0]["relevance"] == ranked_failures[0]["score"]

    agent_items = [semantic.make_item(id="session:s", content="alpha", tags={"kind": "session", "agent": "a"})]
    ranked_agent = MemoryRetriever(agent_items).retrieve_agent_experience("a", top_k=1)
    assert ranked_agent[0]["relevance"] == ranked_agent[0]["score"]

    class Encoder:
        def encode(self, texts):
            return [[1.0, 0.0] for _ in texts]

    dense_items = [semantic.make_item(id="workflow:d", content="alpha", tags={"kind": "workflow"})]
    ranked_dense = MemoryRetriever(dense_items, encoder=Encoder()).retrieve_similar_workflows("alpha", top_k=1)
    assert ranked_dense[0]["relevance"] == ranked_dense[0]["score"]
