from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from contextvars import ContextVar
from time import perf_counter
from typing import Any

from fastmcp.server.context import Context as FastMCPContext
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult as FastMCPToolResult
from uuid6 import uuid7

from allbrain.events import EventType
from allbrain.models.schemas import ToolResult
from allbrain.security import rate_limit as _rate_limit
from allbrain.security import sanitize_payload
from allbrain.security.input_guard import sanitize_input_value
from allbrain.security.quarantine import mark_quarantined, scan_prompt_injection
from allbrain.security.rate_limit import RateLimitError, check_tool_rate
from allbrain.security.redaction import sanitize_text, sanitize_valerr_msg
from allbrain.server.call_context import tool_call_id
from allbrain.server.context import BrainContext
from allbrain.server.lifecycle_session import ensure_session_started, record_git_changes

logger = logging.getLogger(__name__)

_ORIG_CHECK_TOOL_RATE = check_tool_rate
_SELF_RATE_LIMITED_TOOLS = frozenset(
    {
        "save_event",
        "save_events",
        "list_events",
        "get_event",
        "review_quarantined",
        "promote_event",
        "create_task",
        "assign_task",
        "update_task",
        "delete_task",
        "claim_task",
        "renew_task_lease",
        "complete_task",
        "fail_task",
    }
)

_READ_ONLY_TOOLS = frozenset(
    {
        "list_events",
        "get_event",
        "retrieve_memory",
        "get_context_pack",
        "query_knowledge_graph",
        "get_task_graph",
        "get_file_history",
        "git_info",
        "resume_project",
        "resume_with_intent",
        "list_locks",
        "read_inbox",
        "list_approvals",
        "review_quarantined",
        "summarize_sessions",
        "compare_agents",
        "get_observability_dashboard",
        "get_system_metrics",
        "get_reliability_status",
        "workflow_info",
        "ui_view",
        "orchestrate_project",
        "preview_claimable_tasks",
    }
)


def _audit_read_tools_enabled() -> bool:
    return os.environ.get("ALLBRAIN_AUDIT_READ_TOOLS", "0").strip().lower() in {"1", "true", "yes", "on"}


def _should_audit_start(tool_name: str, tool_args: dict[str, Any]) -> bool:
    if tool_name == "save_events":
        return False
    if tool_name not in _READ_ONLY_TOOLS:
        return True
    if _audit_read_tools_enabled():
        return True
    return bool(scan_prompt_injection(tool_args))


def _should_audit_outcome(
    tool_name: str,
    *,
    audited_start: bool,
    ok: bool,
    error: str | None,
) -> bool:
    if audited_start or tool_name not in _READ_ONLY_TOOLS:
        return True
    if _audit_read_tools_enabled():
        return True
    return bool(not ok and error and scan_prompt_injection(error))


_MAX_TRACE_LABEL_LEN = 128
_TRACE_LABEL_KEYS = ("run_id", "subagent_id", "parent_run_id")
_TRACE_LABEL_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")


_trace_labels: ContextVar[dict[str, str] | None] = ContextVar("allbrain_trace_labels", default=None)


def _extract_trace_labels(meta: Any) -> dict[str, str]:
    if isinstance(meta, Mapping):
        mapping = meta
    elif meta is not None and hasattr(meta, "model_dump"):
        try:
            mapping = meta.model_dump(exclude_none=True)
        except Exception:
            return {}
    else:
        return {}
    if not isinstance(mapping, Mapping):
        return {}
    labels: dict[str, str] = {}
    for key in _TRACE_LABEL_KEYS:
        value = mapping.get(key)
        if not isinstance(value, str) or not value:
            continue
        if len(value) > _MAX_TRACE_LABEL_LEN:
            continue
        if any(ch not in _TRACE_LABEL_SAFE for ch in value):
            continue
        labels[key] = value
    return labels


def _is_rate_limit_error(exc: BaseException) -> bool:
    return isinstance(exc, (RateLimitError, _rate_limit.RateLimitError))


def _rate_limit_response(context: MiddlewareContext[Any], exc: BaseException) -> Any:
    payload = ToolResult(
        ok=False,
        error=sanitize_text(str(exc)),
        error_code="rate_limited",
    ).model_dump(mode="json")
    if isinstance(context.fastmcp_context, FastMCPContext):
        return FastMCPToolResult(structured_content=payload, is_error=True)
    return payload


def _enforce_rate_limit(context: MiddlewareContext[Any], tool_name: str) -> Any | None:
    if tool_name in _SELF_RATE_LIMITED_TOOLS:
        return None
    check_fn = check_tool_rate if check_tool_rate is not _ORIG_CHECK_TOOL_RATE else _rate_limit.check_tool_rate
    try:
        check_fn(tool_name)
    except Exception as exc:
        if _is_rate_limit_error(exc):
            return _rate_limit_response(context, exc)
        raise
    return None


def _build_tool_call_audit_payload(
    *,
    call_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
    server_instance_id: str,
) -> dict[str, Any]:
    if tool_name == "save_event":
        audit_args: dict[str, Any] = {k: v for k, v in tool_args.items() if k != "payload"}
        raw_payload = tool_args.get("payload")
        if isinstance(raw_payload, dict):
            audit_args["payload_keys"] = sorted(str(k) for k in raw_payload)
    else:
        audit_args = dict(tool_args)
    injection_hits = scan_prompt_injection(audit_args)
    sanitized_args = sanitize_input_value(sanitize_payload(audit_args))
    payload: dict[str, Any] = {
        "call_id": call_id,
        "tool_name": tool_name,
        "tool_args": sanitized_args,
        "status": "started",
        "server_instance_id": server_instance_id,
    }
    if injection_hits:
        return mark_quarantined(payload)
    return payload


class AllBrainMiddleware(Middleware):
    """Create useful sessions lazily and audit every actual MCP tool call."""

    def __init__(self, brain: BrainContext):
        self.brain = brain

    async def on_initialize(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        name, version = _client_info(context.message)
        self.brain.set_client_info(name, version)
        return await call_next(context)

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        tool_name, tool_args = _tool_request(context.message)
        limited = _enforce_rate_limit(context, tool_name)
        if limited is not None:
            return limited
        session = ensure_session_started(self.brain)
        call_id = str(uuid7())
        started = perf_counter()
        trace_labels = _extract_trace_labels(_call_request_meta(context))
        label_token = _trace_labels.set(trace_labels) if trace_labels else None
        audited_start = _should_audit_start(tool_name, tool_args)
        if tool_name in _READ_ONLY_TOOLS and audited_start:
            # Read-only tools still write their forensic started row when the
            # arguments trigger prompt-injection detection; write tools never
            # write a started row (the single combined outcome row suffices).
            audited_start = _maybe_record_start(
                self.brain,
                session,
                call_id=call_id,
                tool_name=tool_name,
                tool_args=tool_args,
            )
        call_token = tool_call_id.set(call_id)
        try:
            result = await call_next(context)
        except BaseException as exc:
            _maybe_record_outcome(
                self.brain,
                session,
                call_id=call_id,
                tool_name=tool_name,
                audited_start=audited_start,
                ok=False,
                duration_ms=int((perf_counter() - started) * 1000),
                error_type=type(exc).__name__,
                error=None if tool_name == "save_events" else str(exc),
                trace_labels=trace_labels,
                tool_args=tool_args,
            )
            if _is_rate_limit_error(exc):
                return _rate_limit_response(context, exc)
            raise
        finally:
            tool_call_id.reset(call_token)
            if label_token is not None:
                _trace_labels.reset(label_token)
        ok, error = _result_outcome(result)
        _maybe_record_outcome(
            self.brain,
            session,
            call_id=call_id,
            tool_name=tool_name,
            audited_start=audited_start,
            ok=ok,
            duration_ms=int((perf_counter() - started) * 1000),
            error_type=None if ok else "tool_error",
            error=None if tool_name == "save_events" else error,
            trace_labels=trace_labels,
            tool_args=tool_args,
        )
        _post_call_maintenance(self.brain, session, tool_name=tool_name)
        if not ok:
            _flag_mcp_error(result)
        # Auto-snapshot is owned by write-tool paths (maybe_auto_snapshot after
        # append_event), not middleware — avoids double checks on every call.
        return result


def _maybe_record_start(
    brain: BrainContext,
    session: Any,
    *,
    call_id: str,
    tool_name: str,
    tool_args: dict[str, Any],
) -> bool:
    if not _should_audit_start(tool_name, tool_args):
        return False
    try:
        brain.repository.append_event(
            project_path=brain.project_path,
            session_id=session.id or 0,
            type=EventType.TOOL_CALL.value,
            source="allbrain",
            payload=_build_tool_call_audit_payload(
                call_id=call_id,
                tool_name=tool_name,
                tool_args=tool_args,
                server_instance_id=brain.server_instance_id,
            ),
        )
        return True
    except Exception:
        logger.debug("audit write failed (tool_call_started)", exc_info=True)
        return False


def _maybe_record_outcome(
    brain: BrainContext,
    session: Any,
    *,
    call_id: str,
    tool_name: str,
    audited_start: bool,
    ok: bool,
    duration_ms: int,
    error_type: str | None,
    error: str | None,
    trace_labels: dict[str, str] | None = None,
    tool_args: dict[str, Any] | None = None,
) -> None:
    should_audit = _should_audit_outcome(tool_name, audited_start=audited_start, ok=ok, error=error)
    force_trace = bool(trace_labels) and tool_name in _READ_ONLY_TOOLS and not audited_start
    if not should_audit and not force_trace:
        return
    try:
        _record_outcome(
            brain,
            session,
            call_id=call_id,
            tool_name=tool_name,
            ok=ok,
            duration_ms=duration_ms,
            error_type=error_type,
            error=error,
            trace_labels=trace_labels,
            # Write tools that lost their separate start row keep their args in
            # the combined row. save_events was never start-audited (its impl
            # audits transactionally), so its outcome shape stays unchanged.
            tool_args=tool_args if (audited_start and tool_name not in _READ_ONLY_TOOLS) else None,
        )
    except Exception:
        logger.debug("audit write failed (tool_call_outcome)", exc_info=True)


def _record_trace_outcome(
    context: BrainContext,
    session: Any,
    *,
    call_id: str,
    tool_name: str,
    ok: bool,
    duration_ms: int,
    trace_labels: dict[str, str],
) -> None:
    payload: dict[str, Any] = {
        "call_id": call_id,
        "tool_name": tool_name,
        "ok": bool(ok),
        "duration_ms": max(0, int(duration_ms)),
        "trace_labels": dict(trace_labels),
    }
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id or 0,
        type=EventType.TOOL_CALL_OUTCOME.value,
        source="allbrain",
        payload=payload,
    )


def _post_call_maintenance(brain: BrainContext, session: Any, *, tool_name: str) -> None:
    if tool_name not in _READ_ONLY_TOOLS:
        try:
            record_git_changes(brain, session, confidence="medium")
        except Exception:
            logger.debug("audit write failed (record_git_changes)", exc_info=True)
    try:
        brain.repository.touch_session(session.id or 0)
    except Exception:
        logger.debug("audit write failed (touch_session)", exc_info=True)


def _record_outcome(
    context: BrainContext,
    session: Any,
    *,
    call_id: str,
    tool_name: str,
    ok: bool,
    duration_ms: int,
    error_type: str | None,
    error: str | None,
    trace_labels: dict[str, str] | None = None,
    tool_args: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "call_id": call_id,
        "tool_name": tool_name,
        "ok": bool(ok),
        "duration_ms": max(0, int(duration_ms)),
    }
    # One combined audit row per call: the write tool's arguments (redacted like
    # the old started row) live here so nothing from the removed start row is lost.
    if tool_args is not None:
        payload["tool_args"] = _sanitize_tool_args(tool_name, tool_args)
    if trace_labels:
        payload["trace_labels"] = dict(trace_labels)
    if error_type:
        payload["error_type"] = error_type
    if error:
        injection_hits = scan_prompt_injection(error)
        safe_error = sanitize_valerr_msg(sanitize_text(error))
        if injection_hits:
            safe_error = str(sanitize_input_value(safe_error))
        payload["error"] = (safe_error[:2000] + "…") if len(safe_error) > 2000 else safe_error
        if injection_hits:
            payload = mark_quarantined(payload)
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id or 0,
        type=EventType.TOOL_CALL_OUTCOME.value,
        source="allbrain",
        payload=payload,
        agent_id=context.agent_name,
        branch=context.agent_name,
    )


def _sanitize_tool_args(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
    """Redact tool args for the combined audit row (mirrors the started-audit shape).

    save_event's raw payload body is never written to the audit log; only its
    keys are, so call correlation via call_id is preserved without leaking
    user content.
    """
    if tool_name == "save_event":
        audit_args: dict[str, Any] = {k: v for k, v in tool_args.items() if k != "payload"}
        raw_payload = tool_args.get("payload")
        if isinstance(raw_payload, dict):
            audit_args["payload_keys"] = sorted(str(k) for k in raw_payload)
    else:
        audit_args = dict(tool_args)
    injection_hits = scan_prompt_injection(audit_args)
    sanitized = sanitize_input_value(sanitize_payload(audit_args))
    if injection_hits:
        return mark_quarantined(sanitized)
    return sanitized


def _client_info(message: Any) -> tuple[str | None, str | None]:
    params = getattr(message, "params", message)
    info = getattr(params, "clientInfo", None) or getattr(params, "client_info", None)
    if info is None and isinstance(params, dict):
        info = params.get("clientInfo") or params.get("client_info")
    if isinstance(info, dict):
        return _as_text(info.get("name")), _as_text(info.get("version"))
    return _as_text(getattr(info, "name", None)), _as_text(getattr(info, "version", None))


def _tool_request(message: Any) -> tuple[str, dict[str, Any]]:
    params = getattr(message, "params", message)
    if isinstance(params, dict):
        name = params.get("name") or "unknown"
        arguments = params.get("arguments") or {}
    else:
        name = getattr(params, "name", "unknown")
        arguments = getattr(params, "arguments", None) or {}
    return str(name), dict(arguments) if isinstance(arguments, dict) else {}


def _call_request_meta(context: MiddlewareContext[Any]) -> Any:
    fastmcp_context = context.fastmcp_context
    if isinstance(fastmcp_context, FastMCPContext):
        request_context = fastmcp_context.request_context
        if request_context is not None:
            return request_context.meta
    return None


def _flag_mcp_error(result: Any) -> None:
    """Mark an ``ok=false`` tool result as MCP ``isError`` without touching its content.

    The JSON envelope stays in ``content`` byte-for-byte; only the
    ``CallToolResult.isError`` flag changes, so clients that check only
    ``isError`` see the rejection.
    """
    if isinstance(result, FastMCPToolResult):
        result.is_error = True


def _result_outcome(result: Any) -> tuple[bool, str | None]:
    if isinstance(result, dict) and "ok" in result:
        return bool(result.get("ok")), _as_text(result.get("error"))
    if bool(getattr(result, "is_error", False) or getattr(result, "isError", False)):
        return False, "MCP tool result marked as error"
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and "ok" in structured:
        return bool(structured.get("ok")), _as_text(structured.get("error"))
    return True, None


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text else None
