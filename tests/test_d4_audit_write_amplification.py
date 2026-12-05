"""D4: audit write amplification — every save_event call must write at most 2 rows.

Through the real MCP server (middleware included) a save_event call historically
wrote 3 rows: the event itself, a tool_call "started" audit row, and a
tool_call_outcome audit row. After the fix the middleware writes a single
combined audit row per call, so the total is 2 rows per write (event +
combined outcome). Failures stay fully auditable (ok + error_type + error in
the same row) and calls stay correlatable via the stable call_id.
"""

from __future__ import annotations

from fastmcp import Client

from allbrain.server.app import create_mcp_server
from tests._helpers import make_context


def _count_events(context, *, type: str, tool_name: str | None = None) -> int:
    events = context.repository.list_events(
        project_path=context.project_path, type=type, limit=10000
    )
    if tool_name is None:
        return len(events)
    return sum(1 for event in events if event.payload.get("tool_name") == tool_name)


def _audit_counts(context) -> dict[str, int]:
    return {
        "event": _count_events(context, type="file_modified"),
        "tool_call_start": _count_events(context, type="tool_call", tool_name="save_event"),
        "tool_call_outcome": _count_events(context, type="tool_call_outcome", tool_name="save_event"),
    }


def _assert_at_most_two_rows_per_write(context, calls: int) -> None:
    counts = _audit_counts(context)
    assert counts["event"] == calls, counts
    assert counts.get("tool_call_start", 0) == 0, counts
    assert counts["tool_call_outcome"] == calls, counts
    total = counts["event"] + counts["tool_call_outcome"] + counts.get("tool_call_start", 0)
    assert total == 2 * calls, counts


import anyio  # noqa: E402


def test_d4_save_event_writes_two_rows_per_call(tmp_path) -> None:
    anyio.run(_run_d4_measurement, tmp_path, 200)


async def _run_d4_measurement(tmp_path, calls: int) -> None:
    context = make_context(tmp_path, central_audit_enabled=True)
    server = create_mcp_server(context)
    async with Client(server) as client:
        for index in range(calls):
            result = await client.call_tool(
                "save_event",
                {
                    "type": "file_modified",
                    "payload": {"file": f"file_{index}.py", "index": index},
                    "source": "agent",
                },
            )
            assert result.data is not None and result.data["ok"] is True
    _assert_at_most_two_rows_per_write(context, calls)
    print(
        f"\nD4_BEFORE_SHAPE event + tool_call + tool_call_outcome = 3 rows per save_event (baseline)\n"
        f"D4_AFTER_SHAPE  event + tool_call_outcome     = 2 rows per save_event (calls={calls}, rows={2 * calls})"
    )
