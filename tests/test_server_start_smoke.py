"""Smoke/regression tests: the MCP server must start against an up-to-date DB.

Regression guarded: commit 0c340b0 made ``init_db`` refuse the live database
even when it was already at the Alembic head, so ``allbrain start`` died and
every MCP client lost AllBrain. Fixed in f9aa8e6 (``_sqlite_at_head`` skip).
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

import pytest

import allbrain.storage.database as database_module

# The session autouse fixture in conftest.py wraps init_db, resolve_engine and
# create_engine_for_path after collection. Capture the real functions here.
_ORIGINAL_INIT_DB = database_module.init_db
_ORIGINAL_RESOLVE_ENGINE = database_module.resolve_engine
_ORIGINAL_CREATE_ENGINE_FOR_PATH = database_module.create_engine_for_path

_PY = sys.executable
_SRC = str(Path(__file__).resolve().parents[1] / "src")
_STARTUP_TIMEOUT_S = 60

_INITIALIZE_REQUEST = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "smoke", "version": "0"},
    },
}


def _make_head_db(db_path: Path) -> None:
    """Create a SQLite DB migrated to the Alembic head."""
    engine = _ORIGINAL_CREATE_ENGINE_FOR_PATH(db_path)
    try:
        _ORIGINAL_INIT_DB(engine)
    finally:
        engine.dispose()


def _read_initialize_response(proc: subprocess.Popen, timeout: float) -> dict | None:
    """Return the initialize response (id 1 with result.serverInfo), or None on timeout/EOF."""
    lines: queue.Queue[str | None] = queue.Queue()
    stdout = proc.stdout
    assert stdout is not None

    def _pump() -> None:
        for line in stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=_pump, daemon=True).start()
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            return None
        if line is None:
            return None
        try:
            message = json.loads(line)
        except ValueError:
            continue  # log lines or banners on stdout are not JSON-RPC
        if isinstance(message, dict) and message.get("id") == 1 and "serverInfo" in (message.get("result") or {}):
            return message


def test_server_start_answers_initialize_on_up_to_date_db(tmp_path: Path) -> None:
    db = tmp_path / "smoke.db"
    _make_head_db(db)
    project = tmp_path / "project"
    project.mkdir()
    env = dict(os.environ, PYTHONPATH=_SRC, PYTHONIOENCODING="utf-8")
    env.pop("ALLBRAIN_DATABASE_URL", None)  # would override --db-path
    stderr_path = tmp_path / "stderr.log"

    with stderr_path.open("w", encoding="utf-8") as stderr:
        proc = subprocess.Popen(
            [
                _PY,
                "-m",
                "allbrain.cli.main",
                "start",
                "--project",
                str(project),
                "--agent",
                "smoke",
                "--db-path",
                str(db),
                "--tool-profile",
                "core",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=env,
            text=True,
            encoding="utf-8",
        )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(json.dumps(_INITIALIZE_REQUEST) + "\n")
            proc.stdin.flush()
        except BrokenPipeError:
            pass  # server died early; the response check below reports it
        response = _read_initialize_response(proc, timeout=_STARTUP_TIMEOUT_S)
        assert response is not None, (
            f"server did not answer initialize within {_STARTUP_TIMEOUT_S}s "
            f"(exit={proc.poll()}). stderr tail:\n"
            f"{stderr_path.read_text(encoding='utf-8')[-2000:]}"
        )
        assert response["result"]["serverInfo"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        if proc.stdin is not None:
            proc.stdin.close()
        if proc.stdout is not None:
            proc.stdout.close()


def test_start_init_path_accepts_protected_db_already_at_head(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Same startup DB calls as ``run_mcp_server`` against a protected, up-to-date DB.

    Fails on 0c340b0: the protected-path check there refused any protected DB.
    """
    monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db = tmp_path / "live-like.allbrain.db"
    _make_head_db(db)
    monkeypatch.setattr(database_module, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(
        database_module,
        "_REPO_ROOT_NORMALIZED",
        database_module._normalize_db_path(tmp_path),
    )
    # conftest's guarded wrappers would reject the protected path before the
    # real guard runs, so restore the unwrapped factory for this call chain.
    monkeypatch.setattr(database_module, "create_engine_for_path", _ORIGINAL_CREATE_ENGINE_FOR_PATH)

    # run_mcp_server does: engine = resolve_engine(db_path=...); init_db(engine)
    engine = _ORIGINAL_RESOLVE_ENGINE(db_path=db)
    try:
        _ORIGINAL_INIT_DB(engine)
    finally:
        engine.dispose()
