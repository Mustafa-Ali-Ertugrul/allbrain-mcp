"""claim_task says why it returned nothing; a successful claim looks as before."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from itertools import product
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from allbrain.models.entities import QueueItemRecord, utc_now
from allbrain.server.app import create_mcp_server
from allbrain.server.context import BrainContext
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.queue import claim_task_impl, complete_task_impl, fail_task_impl
from allbrain.server.tools.tasks import add_task_dependency_impl, create_task_impl, delete_task_impl
from tests._helpers import make_context, make_context_from_repo


@pytest.fixture
def agents(tmp_path: Path) -> tuple[BrainContext, BrainContext]:
    first = make_context(tmp_path, agent="codex", server_instance_id="one")
    second = make_context_from_repo(first.repository, Path(first.project_path), "claude", server_instance_id="two")
    return first, second


def _create(context: BrainContext, *, goal: str = "Repair it", agent_id: str = "codex", enqueue: bool = True) -> None:
    created = create_task_impl(context, task_id="t", goal=goal, agent_id=agent_id, enqueue=enqueue)
    assert created.ok, created.error


def _miss(context: BrainContext, **kwargs: Any) -> dict[str, Any]:
    answer = claim_task_impl(context, **{"task_id": "t", **kwargs}).model_dump(mode="json")
    assert (answer["ok"], answer["data"], answer["error"]) == (True, None, None)
    assert answer["reason"]["message"]
    return answer["reason"]


def _hit(context: BrainContext) -> dict[str, Any]:
    answer = claim_task_impl(context, task_id="t").model_dump(mode="json")
    assert answer["ok"] and answer["data"] and "reason" not in answer
    return {"queue_item_id": answer["data"]["queue_item_id"], "lease_id": answer["data"]["lease_id"]}


def _event(context: BrainContext, event_type: str) -> None:
    assert save_event_impl(context, type=event_type, payload={"task_id": "t", "goal": "Repair it", "reason": "x"}).ok


def _wait_for_other_task(context: BrainContext) -> None:
    _create(context)
    assert create_task_impl(context, task_id="first", goal="Prepare it").ok
    assert add_task_dependency_impl(context, task_id="t", depends_on="first").ok


def _use_up_attempts(context: BrainContext) -> None:
    _create(context)
    for _ in range(3):
        assert fail_task_impl(context, reason="broken", requeue=True, **_hit(context)).ok


SITUATIONS: dict[str, Callable[[BrainContext], Any]] = {
    "unknown_task": lambda context: None,
    "not_queued": lambda context: _create(context, enqueue=False),
    "invalid_goal": lambda context: _create(context, goal="t"),
    "deleted": lambda context: (_create(context), delete_task_impl(context, task_id="t", reason="old")),
    "blocked": lambda context: (_create(context), _event(context, "task_blocked")),
    "waiting_for_dependencies": _wait_for_other_task,
    "already_completed": lambda context: (
        _create(context),
        complete_task_impl(context, output="done", **_hit(context)),
    ),
    "failed": lambda context: (
        _create(context),
        fail_task_impl(context, reason="broken", requeue=False, **_hit(context)),
    ),
    "attempts_exhausted": _use_up_attempts,
}


@pytest.mark.parametrize("code", SITUATIONS)
def test_reason_for_a_task_that_cannot_be_claimed(agents: tuple[BrainContext, BrainContext], code: str) -> None:
    codex, _claude = agents
    SITUATIONS[code](codex)

    assert _miss(codex)["code"] == code


def test_reasons_that_depend_on_the_caller(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    assert _miss(codex, task_id=None)["code"] == "no_claimable_task"
    _create(codex)

    assigned = _miss(claude)
    other_workflow = _miss(codex, workflow_id="other")
    _hit(codex)
    leased = _miss(claude)

    assert (assigned["code"], assigned["assigned_to"]) == ("assigned_to_other_agent", "codex")
    assert other_workflow["code"] == "workflow_mismatch"
    assert (leased["code"], leased["held_by"]) == ("leased", "codex")
    assert leased["lease_expires_at"]


def test_the_shared_pool_can_be_the_reason(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, _claude = agents
    _create(codex, agent_id="any")

    assert _miss(codex, include_shared_pool=False)["code"] == "shared_pool_excluded"


def test_a_second_row_for_work_in_progress_reports_the_lease(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    _create(codex)
    _hit(codex)
    QueueCoordinator(claude).enqueue_task(
        task_id="t", goal="Repair it", agent_id="claude", workflow_id="t", node_id="t", idempotency_prefix="again"
    )

    assert (_miss(claude)["code"], _miss(claude)["held_by"]) == ("leased", "codex")


def test_a_reopened_task_is_not_called_completed(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, _claude = agents
    SITUATIONS["already_completed"](codex)
    _event(codex, "task_updated")

    answer = claim_task_impl(codex, task_id="t").model_dump(mode="json")
    assert answer["ok"] and answer["data"] and answer["data"]["task_id"] == "t"
    assert "reason" not in answer


def test_a_task_reopened_after_the_last_attempt_did_not_fail(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, _claude = agents
    _create(codex)
    for _ in range(2):
        assert fail_task_impl(codex, reason="broken", requeue=True, **_hit(codex)).ok
    assert complete_task_impl(codex, output="done", **_hit(codex)).ok
    _event(codex, "task_updated")

    answer = claim_task_impl(codex, task_id="t").model_dump(mode="json")
    assert answer["ok"] and answer["data"] and answer["data"]["task_id"] == "t"
    assert answer["data"]["attempts"] == 1


@pytest.mark.parametrize("finish", ["completed", "deleted"])
def test_a_finished_task_is_not_reported_as_leased(agents: tuple[BrainContext, BrainContext], finish: str) -> None:
    codex, claude = agents
    _create(codex)
    _hit(codex)
    if finish == "completed":
        _event(codex, "task_completed")
    else:
        assert delete_task_impl(codex, task_id="t", reason="old").ok

    assert _miss(claude)["code"] == {"completed": "already_completed", "deleted": "deleted"}[finish]


def test_the_lease_of_another_workflow_is_not_the_reason(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, claude = agents
    for context, agent in ((codex, "codex"), (claude, "claude")):
        QueueCoordinator(context).enqueue_task(
            task_id="t", goal="Repair it", agent_id=agent, workflow_id=f"for-{agent}", node_id=f"n-{agent}"
        )
        assert claim_task_impl(context, task_id="t", workflow_id=f"for-{agent}").data

    assert _miss(codex, workflow_id="for-claude")["held_by"] == "claude"
    assert _miss(codex, workflow_id="for-nobody")["code"] == "workflow_mismatch"
    _event(codex, "task_completed")
    assert _miss(codex, workflow_id="for-claude")["code"] == "already_completed"


def test_a_task_of_another_project_is_unknown(agents: tuple[BrainContext, BrainContext], tmp_path: Path) -> None:
    codex, _claude = agents
    _create(codex)
    (tmp_path / "second").mkdir()
    stranger = make_context_from_repo(codex.repository, tmp_path / "second", "codex")

    assert _miss(stranger) == _miss(stranger, task_id="no-such-task")


def test_lost_race_is_named(agents: tuple[BrainContext, BrainContext], monkeypatch: pytest.MonkeyPatch) -> None:
    codex, _claude = agents
    _create(codex)
    monkeypatch.setattr("allbrain.server.queueing.QueueProcessor._try_claim_record", lambda *_args, **_kwargs: None)

    assert _miss(codex)["code"] == "lost_race"


def test_every_combination_of_row_and_task_state_gives_a_reason_without_an_error(
    agents: tuple[BrainContext, BrainContext],
) -> None:
    processor = QueueCoordinator(agents[0]).processor
    claimable = 0
    for state, attempts, owner, status, blocked in product(
        ("queued", "leased", "completed", "failed", "deleted", "other"),
        (0, 1, 3),
        ("codex", "any", "claude"),
        (None, "active", "blocked", "completed", "deleted", "failed"),
        (set(), {"t"}),
    ):
        record = QueueItemRecord(
            id="q", task_id="t", node_id="n", workflow_id="w", agent_id=owner, state=state, attempts=attempts,
            project_id=1, payload_json="{}", idempotency_key="k", lease_expires_at=utc_now(),
        )  # fmt: skip
        tasks = {"t": {"task_id": "t", "goal": "Repair it", "status": status}} if status else {}
        reason = processor._unclaimable_reason(record, "codex", None, True, False, blocked, set(), set(), tasks)
        expected = (
            state == "queued"
            and attempts < 3
            and owner != "claude"
            and status not in ("completed", "deleted")
            and not blocked
        )
        assert (reason is None) == expected, (state, attempts, owner, status, blocked, reason)
        claimable += expected
    assert claimable == 16


def test_the_mcp_answer_carries_the_reason(agents: tuple[BrainContext, BrainContext]) -> None:
    codex, _claude = agents
    server = create_mcp_server(codex)

    async def call() -> Any:
        async with Client(server) as client:
            return (await client.call_tool("claim_task", {"task_id": "nope"})).structured_content

    answer = asyncio.run(call())

    assert answer["ok"] is True
    assert answer["data"] is None
    assert answer["reason"]["code"] == "unknown_task"
