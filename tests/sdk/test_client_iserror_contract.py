"""SDK keeps the ok=false envelope contract now that the server sets isError=true.

Regression guarded: commit 8306977 made ok=false tool results carry MCP
``isError=true``. fastmcp's ``Client.call_tool`` defaults to
``raise_on_error=True`` and raised ``ToolError`` before the SDK could read the
envelope. The SDK must pass ``raise_on_error=False`` and map the envelope to
``AllBrainToolError`` as it did before.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from allbrain_sdk import AllBrainClient, AllBrainProtocolError, AllBrainToolError
from fastmcp import Client
from fastmcp.exceptions import ToolError

from allbrain.server.app import create_mcp_server
from tests._helpers import make_context

from .conftest import FakeMCPClient


@pytest.mark.asyncio
async def test_rejected_call_returns_envelope_error_not_tool_error(tmp_path) -> None:
    ctx = make_context(tmp_path, central_audit_enabled=False)
    async with Client(create_mcp_server(ctx)) as fastmcp_client:
        client = AllBrainClient(project=str(tmp_path), agent="sdk-contract")
        client._client = fastmcp_client  # type: ignore[assignment]

        with pytest.raises(AllBrainToolError, match="unknown event type 'BOGUS_TYPE'") as info:
            await client.save_event("BOGUS_TYPE", {})

    assert not isinstance(info.value, ToolError)


@pytest.mark.asyncio
async def test_successful_call_unchanged_over_real_transport(tmp_path) -> None:
    ctx = make_context(tmp_path, central_audit_enabled=False)
    async with Client(create_mcp_server(ctx)) as fastmcp_client:
        client = AllBrainClient(project=str(tmp_path), agent="sdk-contract")
        client._client = fastmcp_client  # type: ignore[assignment]

        event = await client.save_event("task_started", {"task": "contract check"})

    assert event.type == "task_started"
    assert event.id


@pytest.mark.asyncio
async def test_ok_false_iserror_envelope_is_parsed_from_structured_content() -> None:
    envelope = {"ok": False, "data": None, "error": "invalid event", "error_code": "validation_error"}
    fake = FakeMCPClient([SimpleNamespace(data=None, structured_content=envelope, is_error=True, content=[])])
    client = AllBrainClient(project=".", agent="security-agent")
    client._client = fake  # type: ignore[assignment]

    with pytest.raises(AllBrainToolError, match="invalid event"):
        await client.save_event("not-valid", {})

    assert fake.call_kwargs == [{"raise_on_error": False}]


@pytest.mark.asyncio
async def test_iserror_without_envelope_stays_protocol_error() -> None:
    fake = FakeMCPClient([SimpleNamespace(data=None, structured_content=None, is_error=True, content=[])])
    client = AllBrainClient(project=".", agent="security-agent")
    client._client = fake  # type: ignore[assignment]

    with pytest.raises(AllBrainProtocolError, match="MCP tool 'list_events' failed"):
        await client.list_events()
