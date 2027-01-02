"""A small budget shortens the pack step by step and gives up the most useful parts last."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from allbrain.core.tokens import estimate_tokens
from allbrain.server.tools.context_pack import _trim_pack_to_budget


def _pack() -> dict[str, Any]:
    note = {"kind": "gotcha", "content": "c" * 600, "rationale": "r" * 1500}
    return {
        "query": "q",
        "project": {
            "open_tasks": [f"goal {index} " + "g" * 80 for index in range(5)],
            "open_task_ids": [f"t{index}" for index in range(5)],
            "next_step": "continue task t4",
        },
        "pinned_memories": [{"id": f"p{index}", **note} for index in range(3)],
        "active_locks": [{"path_pattern": f"src/{index}.py", "owner_agent": "codex"} for index in range(4)],
        "sessions": {"details": []},
        "memory": {"memories": [{"id": f"m{index}", **note} for index in range(5)], "similar_workflows": []},
        "knowledge_graph": {"relations": [], "conflicts": []},
        "recent_events": [{"id": f"e{index}", "payload_preview": "x" * 180} for index in range(30)],
        "file_history": [],
        "next_step_provenance": {"source": "s" * 200},
        "verification": {"status": "v" * 200},
    }


def _sizes(pack: dict[str, Any]) -> tuple[int, int, int, int]:
    return (
        len(pack["memory"]["memories"]),
        len(pack["pinned_memories"]),
        len(pack["project"]["open_tasks"]),
        len(pack["active_locks"]),
    )


def test_a_small_budget_keeps_something_of_everything_important() -> None:
    pack = _trim_pack_to_budget(_pack(), 700)

    _memories, pinned, tasks, locks = _sizes(pack)
    assert pack["token_count"] <= 700
    assert pinned and tasks and locks


def test_parts_are_given_up_in_order_and_a_larger_budget_never_keeps_less() -> None:
    previous = (0, 0, 0, 0)
    for budget in range(100, 6000, 50):
        source = _pack()
        pack = _trim_pack_to_budget(source, budget)
        sizes = _sizes(pack)
        memories, pinned, tasks, locks = sizes

        assert all(now >= before for now, before in zip(sizes, previous, strict=True)), budget
        assert not (memories and not pinned), budget
        assert not (pinned and not tasks), budget
        assert not (tasks and not locks), budget
        assert pack["token_count"] == estimate_tokens(json.dumps(pack, ensure_ascii=False, default=str))
        assert pack["token_budget_exceeded"] == (pack["token_count"] > budget)
        assert pack["next_step_provenance"] == _pack()["next_step_provenance"]
        assert pack["verification"] == _pack()["verification"]
        previous = sizes
    assert previous == (5, 3, 5, 4)


def test_content_and_rationale_are_shortened_without_changing_the_caller_s_items() -> None:
    source = _pack()
    pinned = source["pinned_memories"]
    before = copy.deepcopy(pinned)

    pack = _trim_pack_to_budget(source, 1200)

    assert pack["pinned_memories"]
    assert all(len(item["content"]) <= 160 and len(item["rationale"]) <= 160 for item in pack["pinned_memories"])
    assert "pinned_memories" in pack["trimmed_sections"]
    assert pinned == before


def test_pinned_memories_stay_whole_when_other_cuts_are_enough() -> None:
    pack = _trim_pack_to_budget(_pack(), 2800)

    assert pack["trimmed"] is True
    assert pack["pinned_memories"] == _pack()["pinned_memories"]


@pytest.mark.parametrize(
    "change",
    [{"pinned_memories": None}, {"memory": {"error": "x"}}, {"project": None}, {"active_locks": None}],
)
def test_unusual_sections_do_not_break_trimming(change: dict[str, Any]) -> None:
    assert _trim_pack_to_budget({**_pack(), **change}, 100)["token_budget_exceeded"] is True
