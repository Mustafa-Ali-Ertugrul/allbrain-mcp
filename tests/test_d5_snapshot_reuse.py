"""D5: create_snapshot can report ``reused: true`` when nothing changed.

The reuse delta counts every event written after the last snapshot cursor,
including this tool's own audit row (and the middleware's ``tool_call`` /
``tool_call_outcome`` rows), so a second ``create_snapshot`` with no other
activity previously always rebuilt. Audit rows are excluded from the delta so
``reused: true`` is reachable and the snapshot count does not grow.
"""

from __future__ import annotations

from fastmcp import Client
from sqlmodel import select

from allbrain.models.entities import SnapshotRecord
from allbrain.server.app import create_mcp_server
from allbrain.server.tools.snapshots import create_snapshot_impl
from allbrain.storage.database import open_session
from tests._helpers import make_context


def _snapshot_count(context, project_id) -> int:
    with open_session(context.repository.engine) as db:
        return len(db.exec(select(SnapshotRecord).where(SnapshotRecord.project_id == project_id)).all())


def test_d5_create_snapshot_reused_without_middleware(tmp_path) -> None:
    context = make_context(tmp_path)
    project_id = context.repository.get_project_by_path(context.project_path).id

    assert create_snapshot_impl(context, force=True).data["reused"] is False
    before = _snapshot_count(context, project_id)

    assert create_snapshot_impl(context).data["reused"] is True
    assert _snapshot_count(context, project_id) == before


import anyio  # noqa: E402


def test_d5_create_snapshot_reused_through_server(tmp_path) -> None:
    anyio.run(_run_d5_server, tmp_path)


async def _run_d5_server(tmp_path) -> None:
    context = make_context(tmp_path, central_audit_enabled=True)
    server = create_mcp_server(context)
    project_id = context.repository.get_project_by_path(context.project_path).id

    async with Client(server) as client:
        assert (await client.call_tool("save_event", {"type": "task_started", "payload": {"task": "T1"}})).data[
            "ok"
        ] is True
        first = await client.call_tool("create_snapshot", {})
        assert first.data["data"]["reused"] is False
        cursor = first.data["data"]["event_cursor"]
        second = await client.call_tool("create_snapshot", {})
        assert second.data["data"]["reused"] is True
        assert second.data["data"]["event_cursor"] == cursor
    assert _snapshot_count(context, project_id) == 1
