from __future__ import annotations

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
        assert len(names) == len(CODING_TOOL_NAMES) == 27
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
