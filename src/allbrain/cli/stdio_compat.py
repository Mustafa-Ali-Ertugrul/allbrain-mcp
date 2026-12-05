"""Compatibility shim for newline-safe MCP stdio on older Windows Python."""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from io import TextIOWrapper
from typing import Any

import anyio


def patch_stdio_newlines_for_windows() -> None:
    """Patch the tested FastMCP/MCP stdio symbols only where required.

    Python 3.14+ has native universal newline behavior on Windows.  Older
    interpreters use this narrowly-scoped compatibility adapter.  The symbol
    checks make package-internal API drift fail at startup with a useful error.
    """
    if sys.version_info >= (3, 14):
        return

    try:
        import fastmcp.server.mixins.transport as fastmcp_transport
        import mcp.server.stdio as mcp_stdio
        import mcp.types as types
        from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
        from mcp.shared.message import SessionMessage
    except ImportError as exc:  # pragma: no cover - depends on installed extras
        raise RuntimeError("The installed FastMCP/MCP packages do not expose the stdio compatibility API") from exc

    if not callable(getattr(mcp_stdio, "stdio_server", None)) or not callable(
        getattr(fastmcp_transport, "stdio_server", None)
    ):
        raise RuntimeError("The installed FastMCP/MCP packages changed their stdio transport API")
    if getattr(mcp_stdio.stdio_server, "__allbrain_lf_only__", False):
        return

    @asynccontextmanager
    async def lf_stdio_server(
        stdin: anyio.AsyncFile[str] | None = None,
        stdout: anyio.AsyncFile[str] | None = None,
    ):
        if not stdin:
            stdin = anyio.wrap_file(TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace", newline="\n"))
        if not stdout:
            stdout = anyio.wrap_file(TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n"))

        read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
        read_stream_writer: MemoryObjectSendStream[SessionMessage | Exception]
        write_stream: MemoryObjectSendStream[SessionMessage]
        write_stream_reader: MemoryObjectReceiveStream[SessionMessage]
        read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
        write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

        async def stdin_reader() -> None:
            try:
                async with read_stream_writer:
                    async for line in stdin:
                        try:
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            request_id = _recover_jsonrpc_request_id(line)
                            if request_id is not None:
                                # pydantic-core/jiter rejects structurally valid but
                                # adversarially deep JSON ("recursion limit exceeded").
                                # The stdlib parser has no such depth limit, so recover
                                # the request id and answer -32602 instead of dropping
                                # the frame and leaving the client hanging.
                                await _write_json_response(
                                    stdout,
                                    {
                                        "jsonrpc": "2.0",
                                        "id": request_id,
                                        "error": {
                                            "code": -32602,
                                            "message": "Invalid request parameters",
                                        },
                                    },
                                )
                            else:
                                await read_stream_writer.send(exc)
                            continue
                        await read_stream_writer.send(SessionMessage(message))
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async def stdout_writer() -> None:
            try:
                async with write_stream_reader:
                    async for session_message in write_stream_reader:
                        text = session_message.message.model_dump_json(by_alias=True, exclude_none=True)
                        await stdout.write(text + "\n")
                        await stdout.flush()
            except anyio.ClosedResourceError:
                await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as tg:
            tg.start_soon(stdin_reader)
            tg.start_soon(stdout_writer)
            yield read_stream, write_stream

    lf_stdio_server.__allbrain_lf_only__ = True
    mcp_stdio.stdio_server = lf_stdio_server
    fastmcp_transport.stdio_server = lf_stdio_server


def _recover_jsonrpc_request_id(line: str) -> Any:
    """Recover a JSON-RPC request id from a line pydantic-core could not parse.

    The stdlib parser has no recursion depth limit, so a deep-but-valid frame
    still yields its id so the server can answer with -32602.
    """
    try:
        parsed = json.loads(line)
    except Exception:
        return None
    if isinstance(parsed, dict):
        return parsed.get("id")
    return None


async def _write_json_response(stdout: Any, obj: dict[str, Any]) -> None:
    try:
        await stdout.write(json.dumps(obj) + "\n")
        await stdout.flush()
    except Exception:  # pragma: no cover - best-effort error response
        pass


__all__ = ["patch_stdio_newlines_for_windows"]
