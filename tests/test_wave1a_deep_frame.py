"""Regression test for Wave 1A defect 1: deep JSON-RPC frame gets no reply.

A ``tools/call`` frame whose payload nesting is >= 198 produced no JSON-RPC
reply (only a ``notifications/message`` log event and stderr
``Invalid JSON: recursion limit exceeded``). Depth <= 197 returned a clean
``-32602``. The server must answer every well-formed request id.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.wave1a_support import call, handshake, kill, start_server


def _deep_payload(depth: int) -> dict:
    payload = {"a": 1}
    inner = payload
    for _ in range(depth):
        inner["n"] = {}
        inner = inner["n"]
    return payload


@pytest.mark.parametrize("depth", [197, 198, 200, 250])
def test_deep_frame_returns_32602_and_stays_alive(tmp_path: Path, depth: int) -> None:
    p, recv, d, stderr_path = start_server(tmp_path, agent="deep")
    try:
        assert handshake(p, recv) is True

        # The server must still be serving before the deep frame.
        assert call(p, recv, 2, "list_events", {"limit": 1}, 10) is not None

        frame = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "save_event",
                       "arguments": {"type": "task_started", "payload": _deep_payload(depth)}},
        }
        p.stdin.write(json.dumps(frame) + "\n")
        p.stdin.flush()
        reply = recv(15)
        assert reply is not None, f"depth {depth}: server dropped the frame"
        parsed = json.loads(reply)
        assert parsed.get("error", {}).get("code") == -32602, f"depth {depth}: expected -32602, got {reply[:200]}"

        # The server keeps serving later requests.
        assert call(p, recv, 4, "list_events", {"limit": 1}, 10) is not None
    finally:
        kill(p, stderr_path)


def _deep_frame(depth: int) -> str:
    """Build a deep JSON-RPC request line without recursive ``json.dumps``.

    ``json.dumps`` recurses on dict nesting and would itself raise
    ``RecursionError`` past ~1k depth, so we assemble the line as text.  Only
    the line's head (which carries ``id`` and ``method``) matters for id
    recovery; the deep tail is just nested ``"n": {`` objects.
    """
    payload = '{"a": 1, "n": ' + '{"n": ' * (depth - 1) + '{}' + '}' * depth
    return (
        '{"jsonrpc": "2.0", "id": 3, "method": "tools/call", '
        '"params": {"name": "save_event", "arguments": {"type": "task_started", "payload": '
        + payload
        + "}}}"
    )


@pytest.mark.parametrize("depth", [198, 1200, 5000])
def test_deep_frame_id_recovered_at_extreme_depth(tmp_path: Path, depth: int) -> None:
    """Depths beyond stdlib json's recursion limit (~1k) must still be answered.

    ``json.loads`` raises ``RecursionError`` past ~1k, so the bounded head scan
    in ``_recover_jsonrpc_request_id`` must recover the id instead of hanging.
    """
    p, recv, d, stderr_path = start_server(tmp_path, agent="deep")
    try:
        assert handshake(p, recv) is True
        p.stdin.write(_deep_frame(depth) + "\n")
        p.stdin.flush()
        reply = recv(20)
        assert reply is not None, f"depth {depth}: server did not respond"
        parsed = json.loads(reply)
        assert parsed.get("id") == 3, f"depth {depth}: wrong id in reply {reply[:200]}"
        assert parsed.get("error", {}).get("code") == -32602, f"depth {depth}: expected -32602, got {reply[:200]}"
    finally:
        kill(p, stderr_path)


def test_response_frame_without_method_is_not_answered(tmp_path: Path) -> None:
    """A JSON-RPC response frame (has ``id`` but no ``method``) must NOT be
    answered with -32602 by the frame-recovery path."""
    p, recv, d, stderr_path = start_server(tmp_path, agent="deep")
    try:
        assert handshake(p, recv) is True
        frame = {"jsonrpc": "2.0", "id": 3, "result": {"foo": "bar"}}
        p.stdin.write(json.dumps(frame) + "\n")
        p.stdin.flush()
        # The server forwards the response normally; it must not emit -32602.
        reply = recv(10)
        if reply is not None:
            parsed = json.loads(reply)
            assert parsed.get("error", {}).get("code") != -32602, f"response frame wrongly answered: {reply[:200]}"
    finally:
        kill(p, stderr_path)
