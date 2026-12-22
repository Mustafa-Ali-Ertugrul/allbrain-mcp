from __future__ import annotations

from allbrain.domains.memory.memory.memory_retriever import _KIND_PRIORITY, MemoryRetriever
from allbrain.domains.memory.memory.semantic_memory import SemanticMemory


def test_kind_priority_contains_all_experience_kinds() -> None:
    assert _KIND_PRIORITY == {
        "decision": 2,
        "gotcha": 2,
        "bug_root_cause": 2,
        "convention": 2,
        "preference": 2,
        "rejected_alternative": 2,
        "fact": 2,
        "workflow": 2,
        "runtime_final_decision": 1,
        "goal": 1,
        "session": 0,
    }


def test_decision_outranks_session_on_equal_lexical_coverage() -> None:
    semantic = SemanticMemory()
    decision = semantic.make_item(
        id="z:decision",
        content="alpha beta",
        tags={"kind": "decision"},
    )
    session = semantic.make_item(
        id="a:session",
        content="alpha beta",
        tags={"kind": "session"},
    )

    ranked = MemoryRetriever([decision, session]).retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["z:decision", "a:session"]
    assert [item["match_coverage"] for item in ranked] == [1.0, 1.0]
