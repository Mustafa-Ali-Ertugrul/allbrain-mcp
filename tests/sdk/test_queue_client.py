"""SDK queue surface: targeted claim, preview, and empty-result compatibility."""

from __future__ import annotations

import pytest
from allbrain_sdk import AllBrainClient, AllBrainProtocolError

from .conftest import FakeMCPClient, response


@pytest.mark.asyncio
async def test_claim_task_sends_targeting_options() -> None:
    client = AllBrainClient(project=".", agent="worker")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "queue_item_id": "q-1",
                        "workflow_id": "wf-1",
                        "task_id": "t-1",
                        "node_id": "t-1",
                        "agent_id": "worker",
                        "state": "leased",
                        "attempts": 1,
                        "lease_id": "l-1",
                        "lease_expires_at": "2026-11-29T13:00:00+00:00",
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]

    claimed = await client.claim_task(
        task_id="t-1",
        workflow_id="wf-1",
        lease_ttl_seconds=60,
        include_shared_pool=False,
        rescue_expired=False,
    )

    assert claimed is not None
    assert claimed["queue_item_id"] == "q-1"
    assert fake.calls == [
        (
            "claim_task",
            {
                "task_id": "t-1",
                "workflow_id": "wf-1",
                "lease_ttl_seconds": 60,
                "include_shared_pool": False,
                "rescue_expired": False,
            },
        )
    ]


@pytest.mark.asyncio
async def test_claim_task_returns_none_when_queue_empty() -> None:
    client = AllBrainClient(project=".", agent="worker")
    client._client = FakeMCPClient([response({"ok": True, "data": None})])  # type: ignore[assignment]

    assert await client.claim_task() is None


@pytest.mark.asyncio
async def test_preview_claimable_tasks_maps_arguments_and_returns_items() -> None:
    client = AllBrainClient(project=".", agent="worker")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "items": [
                            {
                                "queue_item_id": "q-1",
                                "workflow_id": "wf-1",
                                "task_id": "t-1",
                                "node_id": "t-1",
                                "agent_id": "worker",
                                "state": "queued",
                                "attempts": 0,
                                "priority": 3,
                                "expired_lease": False,
                            }
                        ],
                        "count": 1,
                    },
                }
            ),
            response({"ok": True, "data": {"items": [], "count": 0}}),
        ]
    )
    client._client = fake  # type: ignore[assignment]

    preview = await client.preview_claimable_tasks(workflow_id="wf-1", include_shared_pool=False, limit=10)
    assert preview["count"] == 1
    assert preview["items"][0]["task_id"] == "t-1"
    assert fake.calls[0] == (
        "preview_claimable_tasks",
        {"workflow_id": "wf-1", "include_shared_pool": False, "limit": 10},
    )

    unscoped = await client.preview_claimable_tasks()
    assert unscoped == {"items": [], "count": 0}
    assert fake.calls[1] == ("preview_claimable_tasks", {"include_shared_pool": True, "limit": 50})


@pytest.mark.asyncio
async def test_other_tools_still_reject_null_data() -> None:
    client = AllBrainClient(project=".", agent="worker")
    client._client = FakeMCPClient([response({"ok": True, "data": None})])  # type: ignore[assignment]

    with pytest.raises(AllBrainProtocolError, match="returned no data"):
        await client.close_session(1)
