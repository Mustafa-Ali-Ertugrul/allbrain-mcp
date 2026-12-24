from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from allbrain.server import create_mcp_server
from allbrain.server.tools import (
    CODING_TOOL_NAMES,
    COLLABORATION_TOOL_NAMES,
    CORE_TOOL_NAMES,
    MEMORY_TOOL_NAMES,
    MINIMAL_TOOL_NAMES,
    REASONING_TOOL_NAMES,
    RESEARCH_TOOL_NAMES,
)
from tests._helpers import make_context


@pytest.mark.anyio
async def test_core_tool_profile_is_exact_and_unique(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="core")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert set(names) == CORE_TOOL_NAMES
        assert len(names) == len(CORE_TOOL_NAMES) == 11
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_full_tool_profile_has_no_duplicate_pipeline_tool(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="full")
        names = [tool.name for tool in await server.list_tools()]
        assert len(names) == len(set(names))
        assert names.count("run_decision_pipeline") == 1
        assert names.count("save_events") == 1
        assert CORE_TOOL_NAMES.issubset(names)
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_minimal_tool_profile_is_exact_and_unique(tmp_path) -> None:
    """Minimal profili: tam olarak 3 tool kaydedilmeli."""
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="minimal")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert len(names) == len(set(names)), "Mükerrer araç kaydı var"
        assert set(names) == MINIMAL_TOOL_NAMES
        assert len(names) == len(MINIMAL_TOOL_NAMES) == 3
        assert names.count("save_event") == 1
        assert names.count("list_events") == 1
        assert names.count("resume_project") == 1
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_coding_tool_profile_registers_queue_lifecycle(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="coding")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert "preview_claimable_tasks" in names
        assert "renew_task_lease" in names
        assert "fail_task" in names
        assert set(names) == CODING_TOOL_NAMES
        assert len(names) == len(CODING_TOOL_NAMES) == 29
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_coding_profile_includes_resume_project_and_ack_message(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="coding")
        names = {tool.name for tool in await server.list_tools()}
        assert {"resume_project", "ack_message"} <= names
        assert len(names) == 29
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_research_tool_profile_is_exact_and_unique(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="research")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert set(names) == RESEARCH_TOOL_NAMES
        assert len(names) == len(RESEARCH_TOOL_NAMES)
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_memory_tool_profile_is_exact_and_unique(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="memory")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert set(names) == MEMORY_TOOL_NAMES
        assert len(names) == len(MEMORY_TOOL_NAMES) == 8
        assert len(names) == len(set(names))
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_collaboration_tool_profile_is_exact_and_unique(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="collaboration")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert set(names) == COLLABORATION_TOOL_NAMES
        assert len(names) == len(COLLABORATION_TOOL_NAMES) == 13
        assert len(names) == len(set(names))
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_reasoning_tool_profile_is_exact_and_unique(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="reasoning")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert set(names) == REASONING_TOOL_NAMES
        assert len(names) == len(REASONING_TOOL_NAMES) == 17
        assert len(names) == len(set(names))
    finally:
        context.repository.close()


@pytest.mark.anyio
async def test_full_tool_profile_registers_74_unique_tools(tmp_path) -> None:
    context = make_context(tmp_path)
    try:
        server = create_mcp_server(context, tool_profile="full")
        tools = await server.list_tools()
        names = [tool.name for tool in tools]
        assert len(names) == len(set(names)) == 74
        assert CORE_TOOL_NAMES.issubset(names)
        assert CODING_TOOL_NAMES.issubset(names)
        assert RESEARCH_TOOL_NAMES.issubset(names)
    finally:
        context.repository.close()


def test_core_module_map_covers_exactly_the_core_tools() -> None:
    """Every core tool must name the module that defines it, or it is never imported."""
    from allbrain.server.tools import CORE_TOOL_MODULES

    assert set(CORE_TOOL_MODULES) == CORE_TOOL_NAMES


def test_core_profile_registers_same_names_as_full_import(tmp_path) -> None:
    """Restricted core import must register the same names as the full import path, filtered to core."""
    from allbrain.server.tools import register_all_tools

    class _Recorder:
        def __init__(self) -> None:
            self.names: list[str] = []

        def tool(self, function=None, **kwargs):
            def register(candidate):
                self.names.append(str(kwargs.get("name") or candidate.__name__))
                return candidate

            return register if function is None else register(function)

        def __getattr__(self, name):
            return lambda *args, **kwargs: lambda fn: fn

    context = make_context(tmp_path)
    try:
        full = _Recorder()
        register_all_tools(full, context, tool_profile="full")
        core = _Recorder()
        assert register_all_tools(core, context, tool_profile="core") == CORE_TOOL_NAMES
        assert sorted(core.names) == sorted(set(full.names) & CORE_TOOL_NAMES)
    finally:
        context.repository.close()


def test_core_profile_skips_non_core_tool_modules(tmp_path) -> None:
    """Fresh interpreter: core must not import modules that define no core tool."""
    code = (
        "import sys\n"
        "from unittest.mock import MagicMock\n"
        "from allbrain.server.tools import register_all_tools\n"
        "register_all_tools(MagicMock(), MagicMock(), tool_profile='core')\n"
        "loaded = sys.modules\n"
        "print('allbrain.server.tools.conflicts' in loaded, 'allbrain.server.tools.observability' in loaded)\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120)
    assert result.stdout.split() == ["False", "False"], result.stdout


def test_core_profile_fails_loudly_when_a_core_module_is_unmapped(tmp_path, monkeypatch) -> None:
    """A core tool without a module mapping must fail startup, not be silently dropped."""
    import allbrain.server.tools as tools_pkg
    from allbrain.server.tools import register_all_tools

    partial = {k: v for k, v in tools_pkg.CORE_TOOL_MODULES.items() if k != "git_info"}
    monkeypatch.setattr(tools_pkg, "CORE_TOOL_MODULES", partial)
    context = make_context(tmp_path)
    try:
        with pytest.raises(RuntimeError, match="incomplete.*git_info"):
            register_all_tools(MagicMock(), context, tool_profile="core")
    finally:
        context.repository.close()


def test_core_profile_stdio_tools_list_returns_11_tools(tmp_path) -> None:
    """Start the real stdio server with core and check tools/list over the wire."""
    from tests.test_server_start_smoke import _INITIALIZE_REQUEST, _make_head_db

    db = tmp_path / "core.db"
    _make_head_db(db)
    project = tmp_path / "project"
    project.mkdir()
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"), PYTHONIOENCODING="utf-8")
    env.pop("ALLBRAIN_DATABASE_URL", None)
    stderr = (tmp_path / "stderr.log").open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(project),
            "--agent",
            "core-test",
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
        proc.stdin.write(json.dumps(_INITIALIZE_REQUEST) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n")
        proc.stdin.flush()
        lines: queue.Queue[str | None] = queue.Queue()

        def _pump() -> None:
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=_pump, daemon=True).start()
        deadline = time.monotonic() + 60
        tools_response = None
        while tools_response is None and time.monotonic() < deadline:
            try:
                line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                break
            try:
                message = json.loads(line)
            except ValueError:
                continue  # log lines on stdout are not JSON-RPC
            if message.get("id") == 2:
                tools_response = message
        assert tools_response is not None, "no tools/list response from core server"
        names = {tool["name"] for tool in tools_response["result"]["tools"]}
        assert names == CORE_TOOL_NAMES
        assert len(names) == 11
    finally:
        proc.kill()
        proc.wait(timeout=10)
        proc.stdin.close()
        proc.stdout.close()
        stderr.close()
