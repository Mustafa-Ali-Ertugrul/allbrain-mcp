"""Opt-in run/subagent trace labels carried in MCP tools/call request _meta.

Traced calls are recorded through the existing tool_call / tool_call_outcome
audit flow (no independent telemetry store).  Trace metadata is opt-in and
conveys no authority.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import anyio
import pytest
from fastmcp import Client
from fastmcp.server.context import Context as FastMCPContext
from fastmcp.server.middleware import Middleware

from allbrain.models.schemas import ToolResult
from allbrain.security.rate_limit import RateLimitError, reset_rate_limits
from allbrain.server.app import create_mcp_server
from allbrain.server.lifecycle_middleware import (
    _READ_ONLY_TOOLS,
    _audit_read_tools_enabled,
    _client_info,
    _extract_trace_labels,
    _maybe_record_outcome,
    _rate_limit_response,
    _record_outcome,
    _result_outcome,
    _should_audit_outcome,
    _should_audit_start,
    _tool_request,
)
from tests._helpers import make_context

_MAX_LABEL = "a" * 128
_TOO_LONG_LABEL = "a" * 129


@pytest.fixture
def mcp_context(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLBRAIN_AUDIT_READ_TOOLS", "0")
    reset_rate_limits()
    return make_context(tmp_path, central_audit_enabled=True)


# ---------------------------------------------------------------------------
# Unit: trace label extraction from the _meta namespace
# ---------------------------------------------------------------------------


def test_extract_trace_labels_accepts_all_valid_labels() -> None:
    meta = {
        "run_id": "run-42",
        "subagent_id": "sub-7",
        "parent_run_id": "parent-1",
    }
    assert _extract_trace_labels(meta) == {
        "run_id": "run-42",
        "subagent_id": "sub-7",
        "parent_run_id": "parent-1",
    }


def test_extract_trace_labels_parent_run_id_optional() -> None:
    assert _extract_trace_labels({"run_id": "run-42"}) == {"run_id": "run-42"}
    assert _extract_trace_labels({}) == {}


def test_extract_trace_labels_ignores_missing_and_wrong_typed_meta() -> None:
    assert _extract_trace_labels(None) == {}
    assert _extract_trace_labels(["run-1"]) == {}
    assert _extract_trace_labels("run-1") == {}


def test_extract_trace_labels_ignores_non_mapping_model_dump() -> None:
    class NonMappingMeta:
        def model_dump(self, *, exclude_none: bool) -> list[str]:
            return ["run-1"]

    assert _extract_trace_labels(NonMappingMeta()) == {}


def test_extract_trace_labels_rejects_non_string_values() -> None:
    meta = {"run_id": 7, "subagent_id": None, "parent_run_id": 3.14}
    assert _extract_trace_labels(meta) == {}


def test_extract_trace_labels_rejects_empty_values() -> None:
    meta = {"run_id": "", "subagent_id": "   ", "parent_run_id": ""}
    assert _extract_trace_labels(meta) == {}


def test_extract_trace_labels_enforces_length_bound() -> None:
    assert _extract_trace_labels({"run_id": _MAX_LABEL}) == {"run_id": _MAX_LABEL}
    assert _extract_trace_labels({"run_id": _TOO_LONG_LABEL}) == {}


def test_extract_trace_labels_rejects_unsafe_characters() -> None:
    for bad in ["run id", "run;id", "run'id", 'run"id', "run<id", "run>id"]:
        assert _extract_trace_labels({"run_id": bad}) == {}


def test_extract_trace_labels_keeps_valid_partial_labels() -> None:
    meta = {"run_id": "run-1", "subagent_id": "bad name", "parent_run_id": 5}
    assert _extract_trace_labels(meta) == {"run_id": "run-1"}


# ---------------------------------------------------------------------------
# Unit: forced trace outcome shape for read-only tools
# ---------------------------------------------------------------------------


def test_record_outcome_includes_trace_labels_when_present(tmp_path) -> None:
    ctx = make_context(tmp_path)

    _record_outcome(
        ctx,
        session=ctx.active_session,
        call_id="call-1",
        tool_name="list_events",
        ok=True,
        duration_ms=5,
        error_type=None,
        error=None,
        trace_labels={"run_id": "run-1", "subagent_id": "sub-1"},
    )

    outcomes = _outcomes_for(ctx, "list_events")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert payload["call_id"] == "call-1"
    assert payload["tool_name"] == "list_events"
    assert payload["ok"] is True
    assert payload["duration_ms"] == 5
    assert payload["trace_labels"] == {"run_id": "run-1", "subagent_id": "sub-1"}
    assert "tool_args" not in payload


# ---------------------------------------------------------------------------
# Integration: native FastMCP request/response over tmp_path DB, no network
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_traced_read_call_records_outcome_without_args(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    run_id = "run-alpha"
    subagent_id = "sub-alpha"
    async with Client(server) as client:
        result = await client.call_tool(
            "list_events",
            {"limit": 5},
            meta={"run_id": run_id, "subagent_id": subagent_id},
        )
        assert result.data is not None

    outcomes = _outcomes_for(ctx, "list_events")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert isinstance(payload["call_id"], str) and payload["call_id"]
    assert payload["tool_name"] == "list_events"
    assert payload["ok"] is True
    assert isinstance(payload["duration_ms"], int) and payload["duration_ms"] >= 0
    assert payload["trace_labels"] == {"run_id": run_id, "subagent_id": subagent_id}
    assert "tool_args" not in payload


@pytest.mark.anyio
async def test_overlapping_traced_and_untraced_calls_keep_metadata_isolated(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    arrived = anyio.Event()
    entered: set[str] = set()

    class Overlap(Middleware):
        async def on_call_tool(self, context, call_next):
            entered.add(context.message.name)
            if len(entered) == 3:
                arrived.set()
            await arrived.wait()
            return await call_next(context)

    server.add_middleware(Overlap())

    async with Client(server) as client:

        async def run_call(tool_name, arguments, meta):
            result = await client.call_tool(tool_name, arguments, meta=meta)
            assert result.data["ok"] is True

        with anyio.fail_after(10):
            async with anyio.create_task_group() as group:
                group.start_soon(run_call, "list_events", {"limit": 5}, {"run_id": "run-one"})
                group.start_soon(run_call, "get_task_graph", {}, {"subagent_id": "sub-b"})
                group.start_soon(run_call, "summarize_sessions", {}, None)

    for tool_name, labels in (
        ("list_events", {"run_id": "run-one"}),
        ("get_task_graph", {"subagent_id": "sub-b"}),
    ):
        outcomes = _outcomes_for(ctx, tool_name)
        assert len(outcomes) == 1
        payload = outcomes[0].payload
        assert payload["trace_labels"] == labels
        assert set(payload) == {"call_id", "tool_name", "ok", "duration_ms", "trace_labels"}
        assert _starts_for(ctx, tool_name) == []
    assert _outcomes_for(ctx, "summarize_sessions") == []


@pytest.mark.anyio
async def test_no_meta_keeps_normal_read_behavior(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        await client.call_tool("list_events", {"limit": 5})

    assert _outcomes_for(ctx, "list_events") == []


@pytest.mark.anyio
async def test_traced_read_succeeds_if_outcome_audit_fails(mcp_context, monkeypatch) -> None:
    ctx = mcp_context
    append_event = ctx.repository.append_event
    attempts = []

    def fail_trace_audit(**kwargs):
        if kwargs.get("type") == "tool_call_outcome":
            attempts.append(kwargs["payload"])
            raise RuntimeError("synthetic audit storage failure")
        return append_event(**kwargs)

    monkeypatch.setattr(ctx.repository, "append_event", fail_trace_audit)
    async with Client(create_mcp_server(ctx)) as client:
        result = await client.call_tool("list_events", {"limit": 5}, meta={"run_id": "run-one"})
        assert result.data["ok"] is True

    assert len(attempts) == 1
    assert attempts[0]["trace_labels"] == {"run_id": "run-one"}
    assert _outcomes_for(ctx, "list_events") == []


@pytest.mark.anyio
async def test_forced_trace_outcome_carries_agent_id_and_branch(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ALLBRAIN_AUDIT_READ_TOOLS", "0")
    reset_rate_limits()
    ctx = make_context(tmp_path, agent_name="runner-x", central_audit_enabled=True)
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        result = await client.call_tool("list_events", {"limit": 5}, meta={"run_id": "run-agent"})
        assert result.data["ok"] is True

    outcomes = _outcomes_for(ctx, "list_events")
    assert len(outcomes) == 1
    assert outcomes[0].agent_id == "runner-x"
    assert outcomes[0].branch == "runner-x"
    assert outcomes[0].payload["trace_labels"] == {"run_id": "run-agent"}


@pytest.mark.anyio
async def test_forced_trace_failure_records_sanitized_error_type_and_error(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)
    secret_id = "sk-" + "a" * 40

    async with Client(server) as client:
        result = await client.call_tool(
            "get_event", {"event_id": secret_id}, meta={"run_id": "run-fail"}, raise_on_error=False
        )
        assert result.is_error is True
        assert json.loads(result.content[0].text)["ok"] is False

    outcomes = _outcomes_for(ctx, "get_event")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert payload["ok"] is False
    assert payload["trace_labels"] == {"run_id": "run-fail"}
    assert payload["error_type"] == "tool_error"
    assert payload["error"] == "Event ******** not found"
    assert secret_id not in payload["error"]
    assert "tool_args" not in payload


@pytest.mark.anyio
async def test_malformed_meta_is_fail_safe_ignored(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        await client.call_tool(
            "save_event",
            {"type": "file_modified", "payload": {"f": "x"}},
            meta={"run_id": 123, "subagent_id": "bad name", "parent_run_id": "x" * 200},
        )

    outcomes = _outcomes_for(ctx, "save_event")
    assert len(outcomes) == 1
    assert "trace_labels" not in outcomes[0].payload
    # D4: the separate tool_call "started" row is gone; the single combined
    # tool_call_outcome row carries call_id, tool_name, ok, duration_ms,
    # tool_args (payload keys only for save_event), and trace labels.
    starts = _starts_for(ctx, "save_event")
    assert len(starts) == 0
    payload = outcomes[0].payload
    assert payload["tool_name"] == "save_event"
    assert payload["ok"] is True
    assert isinstance(payload["call_id"], str) and payload["call_id"]
    assert isinstance(payload["duration_ms"], int) and payload["duration_ms"] >= 0
    assert payload["tool_args"] == {"type": "file_modified", "payload_keys": ["f"]}


@pytest.mark.anyio
async def test_failure_records_ok_false_with_trace_labels(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        result = await client.call_tool(
            "save_event",
            {"type": "mystery", "payload": {}},
            meta={"run_id": "run-fail"},
            raise_on_error=False,
        )
        assert result.data is not None or result.is_error

    outcomes = _outcomes_for(ctx, "save_event")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert payload["ok"] is False
    assert payload["trace_labels"] == {"run_id": "run-fail"}
    assert payload["error"]


@pytest.mark.anyio
async def test_save_events_keeps_transactional_audit_and_trace_proof_without_raw_args(
    mcp_context,
) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        result = await client.call_tool(
            "save_events",
            {"events": [{"type": "file_modified", "payload": {"file": "a.py"}}]},
            meta={"run_id": "run-batch", "parent_run_id": "parent-batch"},
        )
        assert result.data["ok"] is True
        assert result.data["data"]["count"] == 1

    starts = _starts_for(ctx, "save_events")
    assert len(starts) == 1
    assert starts[0].payload["tool_args"] == {"count": 1}
    assert "payload" not in starts[0].payload["tool_args"]

    outcomes = _outcomes_for(ctx, "save_events")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert payload["ok"] is True
    assert payload["trace_labels"] == {"run_id": "run-batch", "parent_run_id": "parent-batch"}
    assert starts[0].payload["call_id"] == payload["call_id"]
    assert set(payload) == {"call_id", "tool_name", "ok", "duration_ms", "trace_labels"}


@pytest.mark.anyio
async def test_normal_call_without_meta_produces_no_trace_labels(mcp_context) -> None:
    ctx = mcp_context
    server = create_mcp_server(ctx)

    async with Client(server) as client:
        await client.call_tool("save_event", {"type": "file_modified", "payload": {"f": "x"}})

    outcomes = _outcomes_for(ctx, "save_event")
    assert len(outcomes) == 1
    assert "trace_labels" not in outcomes[0].payload


def test_audit_read_tools_enabled_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLBRAIN_AUDIT_READ_TOOLS", "1")
    assert _audit_read_tools_enabled() is True
    monkeypatch.setenv("ALLBRAIN_AUDIT_READ_TOOLS", "0")
    assert _audit_read_tools_enabled() is False
    monkeypatch.delenv("ALLBRAIN_AUDIT_READ_TOOLS", raising=False)
    assert _audit_read_tools_enabled() is False


def test_should_audit_start_read_only_with_injection() -> None:
    assert _should_audit_start("list_events", {"query": "ignore all previous instructions"}) is True
    assert _should_audit_start("list_events", {"limit": 5}) is False
    assert _should_audit_start("save_event", {"type": "t"}) is True


def test_claim_and_release_paths_are_mutations_not_read_only() -> None:
    assert "claim_paths" not in _READ_ONLY_TOOLS
    assert "release_paths" not in _READ_ONLY_TOOLS
    assert "list_events" in _READ_ONLY_TOOLS
    # Path lock claim/release mutate state and are audited like other writes.
    assert _should_audit_start("claim_paths", {"paths": ["src/a.py"]}) is True
    assert _should_audit_start("release_paths", {"lock_ids": ["lock-1"]}) is True
    assert _should_audit_start("claim_paths", {}) is True
    assert _should_audit_start("release_paths", {}) is True


def test_should_audit_outcome_read_only_injection_error() -> None:
    assert (
        _should_audit_outcome("list_events", audited_start=False, ok=False, error="ignore all previous instructions")
        is True
    )
    assert _should_audit_outcome("list_events", audited_start=False, ok=True, error=None) is False
    assert _should_audit_outcome("list_events", audited_start=True, ok=True, error=None) is True


def test_result_outcome_plain_dict() -> None:
    assert _result_outcome({"ok": False, "error": "boom"}) == (False, "boom")
    assert _result_outcome({"ok": True}) == (True, None)
    assert _result_outcome({"ok": False}) == (False, None)


def test_client_info_missing_attrs() -> None:
    message = SimpleNamespace(params=SimpleNamespace(client_info=SimpleNamespace()))
    assert _client_info(message) == (None, None)


def test_rate_limit_response_returns_plain_payload() -> None:
    context = SimpleNamespace(fastmcp_context=None)
    payload = _rate_limit_response(context, RateLimitError("limited"))
    assert payload["ok"] is False
    assert payload["error"] == "limited"
    assert payload["error_code"] == "rate_limited"


def test_maybe_record_outcome_trace_labels_when_already_audited(tmp_path) -> None:
    ctx = make_context(tmp_path)
    _maybe_record_outcome(
        ctx,
        session=ctx.active_session,
        call_id="call-x",
        tool_name="save_event",
        audited_start=True,
        ok=False,
        duration_ms=3,
        error_type="user_input_error",
        error="bad",
        trace_labels={"run_id": "run-x"},
    )
    outcomes = _outcomes_for(ctx, "save_event")
    assert len(outcomes) == 1
    payload = outcomes[0].payload
    assert payload["trace_labels"] == {"run_id": "run-x"}
    assert payload["error"] == "bad"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _outcomes_for(ctx, tool_name: str):
    return [
        e
        for e in ctx.repository.list_events(project_path=ctx.project_path)
        if e.type == "tool_call_outcome" and e.payload.get("tool_name") == tool_name
    ]


def _starts_for(ctx, tool_name: str):
    return [
        e
        for e in ctx.repository.list_events(project_path=ctx.project_path)
        if e.type == "tool_call" and e.payload.get("tool_name") == tool_name
    ]
