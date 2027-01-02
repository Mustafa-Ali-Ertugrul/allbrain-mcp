"""The middleware counts every tool once, before validation and before any side effect."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastmcp import Client

import allbrain.security.rate_limit as rate_limit
from allbrain.security.rate_limit import check_tool_rate, reset_rate_limits
from allbrain.server import create_mcp_server
from tests._helpers import make_context


def _error_code(result) -> str | None:
    structured = result.structured_content
    return structured.get("error_code") if isinstance(structured, dict) else None


def _set_burst_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    # Freeze the clock so a slow runner cannot let the 1-second burst window slide.
    monkeypatch.setattr(rate_limit._BURST_LIMITER, "_clock", lambda: 0.0)
    monkeypatch.setattr(rate_limit._MINUTE_LIMITER, "_clock", lambda: 0.0)
    monkeypatch.setattr(rate_limit._BURST_LIMITER, "_max", limit)
    monkeypatch.setattr(rate_limit._MINUTE_LIMITER, "_max", 1000)
    reset_rate_limits()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("save_event", {"type": "file_modified", "payload": {"file": "x.py"}}),
        ("claim_paths", {"paths": ["a.py"]}),
    ],
)
async def test_tool_that_checks_itself_is_counted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict
) -> None:
    _set_burst_limit(monkeypatch, 1)
    context = make_context(tmp_path)
    try:
        async with Client(create_mcp_server(context)) as client:
            first = await client.call_tool(tool, arguments)
            assert first.data["ok"] is True, "self-checked tool must not be counted twice"
            second = await client.call_tool(tool, arguments, raise_on_error=False)
            assert second.is_error is True
            assert _error_code(second) == "rate_limited"
    finally:
        reset_rate_limits()


@pytest.mark.anyio
async def test_invalid_arguments_consume_the_rate_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_burst_limit(monkeypatch, 2)
    context = make_context(tmp_path)
    invalid = {"type": "file_modified", "payload": "not-a-dict"}
    try:
        async with Client(create_mcp_server(context)) as client:
            for _ in range(2):
                result = await client.call_tool("save_event", invalid, raise_on_error=False)
                assert _error_code(result) != "rate_limited"
            refused = await client.call_tool("save_event", invalid, raise_on_error=False)
            assert refused.is_error is True
            assert _error_code(refused) == "rate_limited"
    finally:
        reset_rate_limits()


@pytest.mark.anyio
async def test_refused_invalid_calls_leave_no_rows_and_no_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_burst_limit(monkeypatch, 1)
    context = make_context(tmp_path, active=False)
    invalid = {"type": "file_modified", "payload": "not-a-dict"}
    try:
        check_tool_rate("save_event")
        async with Client(create_mcp_server(context)) as client:
            for _ in range(50):
                result = await client.call_tool("save_event", invalid, raise_on_error=False)
                assert result.is_error is True
                assert _error_code(result) == "rate_limited"
        assert context.repository.list_events(project_path=context.project_path, limit=100) == []
        assert context.repository.list_sessions(project_path=context.project_path) == []
        assert context.active_session is None
    finally:
        reset_rate_limits()


@pytest.mark.anyio
async def test_two_tools_do_not_share_a_counter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_burst_limit(monkeypatch, 1)
    context = make_context(tmp_path)
    try:
        async with Client(create_mcp_server(context)) as client:
            saved = await client.call_tool("save_event", {"type": "file_modified", "payload": {"file": "x.py"}})
            assert saved.data["ok"] is True
            claimed = await client.call_tool("claim_paths", {"paths": ["a.py"]})
            assert claimed.data["ok"] is True
            again = await client.call_tool("claim_paths", {"paths": ["b.py"]}, raise_on_error=False)
            assert _error_code(again) == "rate_limited"
    finally:
        reset_rate_limits()


@pytest.mark.anyio
async def test_counted_tool_does_not_leak_into_the_next_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_burst_limit(monkeypatch, 1)
    context = make_context(tmp_path)
    invalid = {"type": "file_modified", "payload": "not-a-dict"}
    try:
        async with Client(create_mcp_server(context)) as client:
            first = await client.call_tool("save_event", {"type": "file_modified", "payload": {"file": "x.py"}})
            assert first.data["ok"] is True
            reset_rate_limits()
            allowed = await client.call_tool("save_event", invalid, raise_on_error=False)
            assert _error_code(allowed) != "rate_limited"
            refused = await client.call_tool("save_event", invalid, raise_on_error=False)
            assert refused.is_error is True
            assert _error_code(refused) == "rate_limited"
    finally:
        reset_rate_limits()
