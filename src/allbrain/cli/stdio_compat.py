"""Compatibility shim for newline-safe MCP stdio on older Windows Python."""

from __future__ import annotations

import json
import re
import sys
from contextlib import asynccontextmanager
from io import TextIOWrapper
from typing import Any

import anyio

# Bounded scan for the JSON-RPC request id when stdlib's recursive parser
# cannot handle adversarially deep input.  Only the line's head is inspected
# so this never recurses no matter how deep the frame nests.
_ID_RE = re.compile(r'"id"\s*:\s*(".*?"|\d+)')

# Chosen above the sanitize depth cap (32) and below the shallowest platform parser boundary.
_MAX_REQUEST_NESTING_DEPTH = 64


def _exceeds_nesting_depth(line: str, limit: int) -> bool:
    """Return True when *line* nests ``{``/``[`` deeper than *limit*.

    Non-recursive, and string-aware so braces inside JSON strings (payload
    text) are not counted.  Normal frames exit on the cheap bracket count before
    the character scan runs.  Keeping the boundary server-side makes the -32602
    reply independent of platform stack sizes; the sanitize limit caps accepted
    payloads at 32, well under this limit.
    """
    if line.count("{") + line.count("[") <= limit:
        return False
    depth = 0
    in_string = False
    escaped = False
    for char in line:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
            if depth > limit:
                return True
        elif char in "}]":
            depth -= 1
    return False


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
        # Serialize all stdout writes (error responses and normal responses)
        # through a single lock so the two writer coroutines cannot interleave
        # and corrupt a frame.
        write_lock = anyio.Lock()

        async def stdin_reader() -> None:
            try:
                async with read_stream_writer:
                    async for line in stdin:
                        try:
                            if _exceeds_nesting_depth(line, _MAX_REQUEST_NESTING_DEPTH):
                                raise ValueError("request nesting depth exceeds the accepted limit")
                            message = types.JSONRPCMessage.model_validate_json(line)
                        except Exception as exc:
                            request_id = _recover_jsonrpc_request_id(line)
                            if request_id is not None:
                                # pydantic-core/jiter rejects structurally valid but
                                # adversarially deep JSON ("recursion limit exceeded").
                                # The stdlib parser has no such depth limit, so recover
                                # the request id and answer -32602 instead of dropping
                                # the frame and leaving the client hanging.
                                async with write_lock:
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
                        async with write_lock:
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

    Only JSON-RPC *requests* (which carry ``"method"``) deserve a reply;
    notifications and responses (no ``"method"``) are not answered.  When
    stdlib's recursive parser cannot handle adversarially deep input
    (``RecursionError`` beyond ~1k nesting), a bounded head scan recovers the id
    without ever recursing into the frame.
    """
    try:
        parsed = json.loads(line)
    except RecursionError:
        parsed = None
    except Exception:
        return None
    if isinstance(parsed, dict) and "method" in parsed:
        return parsed.get("id")
    if parsed is None:
        head = line[:512]
        if '"method"' in head:
            match = _ID_RE.search(head)
            if match:
                value = match.group(1)
                if value.startswith('"') and value.endswith('"'):
                    return value[1:-1]
                try:
                    return int(value)
                except ValueError:
                    return value
    return None


async def _write_json_response(stdout: Any, obj: dict[str, Any]) -> None:
    try:
        await stdout.write(json.dumps(obj) + "\n")
        await stdout.flush()
    except Exception:  # pragma: no cover - best-effort error response
        pass


__all__ = ["patch_stdio_newlines_for_windows"]
