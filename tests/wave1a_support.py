"""Shared helpers for Wave 1A regression tests.

Starts a real ``allbrain start`` stdio server subprocess against the worktree
source (PYTHONPATH=<worktree>/src) so the tests exercise the same code path the
repro harnesses exercise.
"""

from __future__ import annotations

import json
import os
import pathlib
import queue
import subprocess
import sys
import threading
from typing import Any

PY = sys.executable
SRC = str(pathlib.Path(__file__).resolve().parents[1] / "src")


def start_server(tmp_path: pathlib.Path, agent: str = "wave1a", db_name: str = "v.db"):
    """Start a real stdio MCP server subprocess.

    Returns ``(process, recv_fn, project_dir, stderr_path)`` where
    ``recv_fn(timeout)`` reads one stdout line or returns None on timeout.
    The SQLite DB lives at ``project_dir / db_name``.
    """
    d = pathlib.Path(tmp_path) / "srv"
    d.mkdir(parents=True, exist_ok=True)
    db_path = d / db_name
    err_file = (d / "stderr.log").open("w", encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=SRC, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen(
        [
            PY,
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(d),
            "--agent",
            agent,
            "--db-path",
            str(db_path),
            "--tool-profile",
            "core",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=err_file,
        env=env,
        text=True,
        bufsize=1,
    )
    err_file.close()
    q: queue.Queue[str | None] = queue.Queue()

    def reader() -> None:
        try:
            for line in p.stdout:  # type: ignore[union-attr]
                q.put(line)
        except (ValueError, OSError):
            pass

    threading.Thread(target=reader, daemon=True).start()

    def recv(timeout: float = 10) -> str | None:
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    return p, recv, d, d / "stderr.log"


def handshake(p, recv, agent: str = "wave1a", timeout: float = 25) -> bool:
    p.stdin.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": agent, "version": "1"},
                },
            }
        )
        + "\n"
    )
    p.stdin.flush()
    if recv(timeout) is None:
        return False
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()
    return True


def call(p, recv, rid: int, name: str, args: dict[str, Any], timeout: float = 30) -> str | None:
    p.stdin.write(
        json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}})
        + "\n"
    )
    p.stdin.flush()
    return recv(timeout)


def kill(p, stderr_path: pathlib.Path) -> str:
    try:
        p.kill()
    except Exception:
        pass
    try:
        return stderr_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
