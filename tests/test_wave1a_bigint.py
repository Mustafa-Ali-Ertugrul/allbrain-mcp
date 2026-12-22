"""Regression test for Wave 1A defect 2: >64-bit integer returns validation_error.

``save_event`` with ``{"n": 10**40}`` (and a 400-digit literal) returned a
generic ``internal_error`` (orjson ``TypeError: Integer exceeds 64-bit range``)
instead of a structured ``validation_error``. The payload validator must reject
out-of-range integers with ``validation_error``; no 500.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.wave1a_support import call, handshake, kill, start_server


def _save_event(p, recv, rid: int, payload: dict, timeout: float = 20):
    return call(
        p,
        recv,
        rid,
        "save_event",
        {"type": "task_started", "payload": payload},
        timeout,
    )


def _error_code(reply: str | None) -> str | None:
    if reply is None:
        return None
    try:
        parsed = json.loads(reply)
    except Exception:
        return None
    if isinstance(parsed, dict):
        result = parsed.get("result")
        structured = parsed.get("structuredContent")
        if structured is None and isinstance(result, dict):
            structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured.get("error_code")
    return None


@pytest.mark.parametrize("payload", [{"n": 10**40}, {"n": int("9" * 400)}])
def test_bigint_payload_returns_validation_error(tmp_path: Path, payload: dict) -> None:
    p, recv, d, stderr_path = start_server(tmp_path, agent="bigint")
    try:
        assert handshake(p, recv) is True

        reply = _save_event(p, recv, 2, payload)
        assert reply is not None, "server did not reply to save_event"
        assert _error_code(reply) == "validation_error", reply
        assert "internal_error" not in reply, reply

        # Server keeps serving.
        assert call(p, recv, 3, "list_events", {"limit": 1}, 10) is not None
    finally:
        kill(p, stderr_path)
