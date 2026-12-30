from __future__ import annotations

from allbrain.domains.memory.memory import MemoryRetriever, SemanticMemory


def _item(semantic: SemanticMemory, item_id: str, content: str, kind: str, **extra: object):
    tags = {"kind": kind}
    status = extra.pop("status", None)
    if status is not None:
        tags["status"] = str(status)
    return semantic.make_item(id=item_id, content=content, tags=tags, **extra)


def test_rare_word_beats_several_common_words() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:rare", "zebracrossing", "fact"),
        _item(semantic, "fact:common", "the database how", "fact"),
        *[_item(semantic, f"fact:filler{i}", "the database how filler note", "fact") for i in range(8)],
    ]

    ranked = MemoryRetriever(items).retrieve_similar_workflows("the database how zebracrossing", top_k=3)

    assert ranked[0]["id"] == "fact:rare"
    assert ranked[0]["match_coverage"] == 1 / 3


def test_long_note_repeating_common_words_does_not_beat_short_exact_one() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:exact", "zzunique", "fact"),
        _item(semantic, "fact:long", "the database timeout " * 10, "fact"),
        *[_item(semantic, f"fact:filler{i}", "the database timeout filler", "fact") for i in range(8)],
    ]

    ranked = MemoryRetriever(items).retrieve_similar_workflows("the database timeout zzunique", top_k=3)

    assert ranked[0]["id"] == "fact:exact"
    assert ranked[0]["match_coverage"] == 1 / 3


def test_session_inventory_does_not_score() -> None:
    semantic = SemanticMemory()
    session = _item(
        semantic,
        "session:inventory",
        "session: goals=alpha; files=zzinventory.py",
        "session",
        match_content="session: goals=alpha",
    )
    short_session = _item(semantic, "session:short", "alpha", "session")

    ranked = MemoryRetriever([session, short_session]).retrieve_similar_workflows("alpha zzinventory", top_k=2)

    assert [item["id"] for item in ranked] == ["session:short", "session:inventory"]
    assert [item["match_coverage"] for item in ranked] == [0.5, 0.5]


def test_finished_workflow_outranks_open_workflow_at_about_equal_match() -> None:
    semantic = SemanticMemory()
    finished = _item(
        semantic,
        "workflow:finished",
        "alpha beta filler",
        "workflow",
        status="success",
    )
    open_workflow = _item(semantic, "workflow:open", "alpha beta", "workflow", status="active")

    ranked = MemoryRetriever([open_workflow, finished]).retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["workflow:finished", "workflow:open"]


def test_kind_priority_outranks_session_at_about_equal_match() -> None:
    semantic = SemanticMemory()
    decision = _item(semantic, "decision:long", "alpha beta filler", "decision")
    session = _item(semantic, "session:short", "alpha beta", "session")

    ranked = MemoryRetriever([session, decision]).retrieve_similar_workflows("alpha beta", top_k=2)

    assert [item["id"] for item in ranked] == ["decision:long", "session:short"]


def test_equal_items_have_deterministic_order() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:c", "alpha beta", "fact"),
        _item(semantic, "fact:a", "alpha beta", "fact"),
        _item(semantic, "fact:b", "alpha beta", "fact"),
    ]
    retriever = MemoryRetriever(items)

    first = [item["id"] for item in retriever.retrieve_similar_workflows("alpha beta", top_k=3)]
    second = [item["id"] for item in retriever.retrieve_similar_workflows("alpha beta", top_k=3)]

    assert first == second == ["fact:a", "fact:b", "fact:c"]


def test_empty_and_single_item_lists() -> None:
    semantic = SemanticMemory()
    assert MemoryRetriever([]).retrieve_similar_workflows("alpha beta") == []

    item = _item(semantic, "workflow:single", "alpha beta", "workflow", status="success")
    retriever = MemoryRetriever([item])

    ranked = retriever.retrieve_similar_workflows("alpha beta", top_k=5)

    assert [hit["id"] for hit in ranked] == ["workflow:single"]
    assert ranked[0]["match_coverage"] == 1.0
    assert ranked[0]["why_matched"] == ["matched:alpha,beta", "kind:workflow"]
    assert retriever.retrieve_similar_workflows("gamma", top_k=5) == []


def test_turkish_function_words_do_not_match_a_wrong_note() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:stopwords", "ve bu ve bu", "fact"),
        _item(semantic, "fact:dogru", "veritabani gocu hatasi", "fact"),
    ]

    ranked = MemoryRetriever(items).retrieve_similar_workflows("veritabanı göçü ve bu hata", top_k=3)

    assert [item["id"] for item in ranked] == ["fact:dogru"]


def test_english_function_words_do_not_match_a_wrong_note() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:stopwords", "the of it the of it", "fact"),
        _item(semantic, "fact:signal", "zebra report notes", "fact"),
    ]

    ranked = MemoryRetriever(items).retrieve_similar_workflows("what about the zebra report of it", top_k=3)

    assert [item["id"] for item in ranked] == ["fact:signal"]


def test_match_coverage_ignores_function_words() -> None:
    semantic = SemanticMemory()
    item = _item(semantic, "fact:coverage", "alpha beta notes", "fact")

    ranked = MemoryRetriever([item]).retrieve_similar_workflows("the alpha of beta and", top_k=1)

    assert ranked[0]["match_coverage"] == 1.0


def test_version_digits_still_tell_notes_apart() -> None:
    semantic = SemanticMemory()
    items = [
        _item(semantic, "fact:other", "version 3.4.5 released", "fact"),
        _item(semantic, "fact:wanted", "version 2.0.1 released", "fact"),
    ]

    ranked = MemoryRetriever(items).retrieve_similar_workflows("version 2.0.1", top_k=2)

    assert [item["id"] for item in ranked] == ["fact:wanted", "fact:other"]
    assert ranked[0]["match_coverage"] == 1.0
    assert ranked[1]["match_coverage"] == 0.25
