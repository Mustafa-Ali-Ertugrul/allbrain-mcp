"""save_event payload cap is measured in UTF-8 bytes, and rejections set MCP isError.

Regression guarded: the cap used ``json.dumps`` with ``ensure_ascii=True``, so
Turkish letters and emoji counted as ``\\uXXXX`` escapes (about 3.5 bytes per
char) and a payload of 303 KB UTF-8 was reported as 691 KB.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from allbrain.models.schemas import SaveEventInput, max_payload_bytes, payload_utf8_size
from tests.test_server_start_smoke import _PY, _SRC, _make_head_db

_TURKISH_CHUNK = "çğıöşüÇĞİÖŞÜ "  # dense non-ASCII: 2 UTF-8 bytes per letter


def _turkish_text(chars: int) -> str:
    return (_TURKISH_CHUNK * (chars // len(_TURKISH_CHUNK) + 1))[:chars]


def test_turkish_100k_chars_accepted_with_default_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLBRAIN_MAX_PAYLOAD_BYTES", raising=False)
    payload = {"notes": _turkish_text(100_000)}
    utf8 = payload_utf8_size(payload)
    escaped = len(json.dumps(payload))
    assert utf8 < 250_000 < escaped  # the old ASCII-escaped measure would have rejected it
    obj = SaveEventInput.model_validate({"type": "file_modified", "payload": payload})
    assert obj.payload == payload


def test_260kb_utf8_payload_rejected_with_utf8_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLBRAIN_MAX_PAYLOAD_BYTES", raising=False)
    payload = {"text": "a" * 260_000}
    assert payload_utf8_size(payload) == 260_011
    with pytest.raises(ValueError, match=r"payload exceeds maximum size of 250KB \(got 260KB\)"):
        SaveEventInput.model_validate({"type": "file_modified", "payload": payload})


def test_payload_size_is_compact_utf8_dump() -> None:
    value = {"a": "ğ", "b": [1, 2]}
    assert payload_utf8_size(value) == len('{"a":"ğ","b":[1,2]}'.encode())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", 1_000), ("5000", 5_000), (str(10**9), 1_048_576), ("bogus", 250_000)],
)
def test_env_clamp_still_applies(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    monkeypatch.setenv("ALLBRAIN_MAX_PAYLOAD_BYTES", raw)
    assert max_payload_bytes() == expected


def test_env_clamp_applies_to_utf8_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLBRAIN_MAX_PAYLOAD_BYTES", "5000")
    with pytest.raises(ValueError, match=r"payload exceeds maximum size of 5KB"):
        SaveEventInput.model_validate({"type": "file_modified", "payload": {"t": _turkish_text(3_000)}})
    SaveEventInput.model_validate({"type": "file_modified", "payload": {"t": _turkish_text(1_000)}})


# ---------------------------------------------------------------------------
# Real MCP stdio: a rejected save_event is flagged isError with the same JSON body.
# ---------------------------------------------------------------------------


class _StdioClient:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.lines: queue.Queue[str | None] = queue.Queue()
        assert proc.stdout is not None

        def _pump() -> None:
            for line in proc.stdout:  # type: ignore[union-attr]
                self.lines.put(line)
            self.lines.put(None)

        threading.Thread(target=_pump, daemon=True).start()

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, req_id: int, method: str, params: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"no response to {method} within {timeout}s")
            line = self.lines.get(timeout=remaining)
            if line is None:
                raise AssertionError(f"server closed stdout before answering {method}")
            try:
                message = json.loads(line)
            except ValueError:
                continue  # log banners on stdout are not JSON-RPC
            if isinstance(message, dict) and message.get("id") == req_id:
                return message


def _start_server(tmp_path: Path) -> tuple[subprocess.Popen, _StdioClient]:
    db = tmp_path / "payload.db"
    _make_head_db(db)
    project = tmp_path / "project"
    project.mkdir()
    env = dict(os.environ, PYTHONPATH=_SRC, PYTHONIOENCODING="utf-8")
    env.pop("ALLBRAIN_DATABASE_URL", None)
    env.pop("ALLBRAIN_MAX_PAYLOAD_BYTES", None)
    proc = subprocess.Popen(
        [
            _PY,
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(project),
            "--agent",
            "payload-test",
            "--db-path",
            str(db),
            "--tool-profile",
            "core",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
        encoding="utf-8",
    )
    client = _StdioClient(proc)
    init = client.request(
        1,
        "initialize",
        {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "payload", "version": "0"}},
    )
    assert "result" in init
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return proc, client


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)
    for stream in (proc.stdin, proc.stdout):
        if stream is not None:
            stream.close()


def test_stdio_rejected_save_event_sets_is_error_with_same_json(tmp_path: Path) -> None:
    proc, client = _start_server(tmp_path)
    try:
        rejected = client.request(
            2,
            "tools/call",
            {"name": "save_event", "arguments": {"type": "file_modified", "payload": {"text": "a" * 260_000}}},
        )["result"]
        assert rejected["isError"] is True
        body = json.loads(rejected["content"][0]["text"])
        assert body["ok"] is False
        assert body["error_code"] == "validation_error"
        assert "got 260KB" in body["error"]

        accepted = client.request(
            3,
            "tools/call",
            {"name": "save_event", "arguments": {"type": "file_modified", "payload": {"text": _turkish_text(100_000)}}},
        )["result"]
        assert accepted["isError"] is False
        assert json.loads(accepted["content"][0]["text"])["ok"] is True
    finally:
        _stop(proc)
