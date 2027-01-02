"""Shared decorators for MCP tool implementations."""

from __future__ import annotations

import asyncio
import functools
import logging
import sys
from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from allbrain.models.schemas import ToolResult, UserInputError
from allbrain.security.redaction import redact_strings, sanitize_text, sanitize_valerr_msg

try:
    from allbrain.security.rate_limit import RateLimitError
except ImportError:  # pragma: no cover - isolated stub imports in unit tests
    RateLimitError = None  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)


def _tool_error(message: str) -> Exception | None:
    """Build FastMCP's ToolError; fastmcp is imported lazily because only error paths need it."""
    try:
        from fastmcp.exceptions import ToolError
    except ImportError:  # pragma: no cover - FastMCP always present at runtime
        return None
    return ToolError(message)


def _is_rate_limit_error(exc: Exception) -> bool:
    if RateLimitError is not None and isinstance(exc, RateLimitError):
        return True
    live_mod = sys.modules.get("allbrain.security.rate_limit")
    live_cls = getattr(live_mod, "RateLimitError", None) if live_mod is not None else None
    return isinstance(live_cls, type) and isinstance(exc, live_cls)


def _client_error_result(exc: Exception) -> ToolResult | None:
    """Map known client errors to a sanitized ToolResult; None for unexpected ones."""
    if isinstance(exc, ValidationError):
        return ToolResult(
            ok=False,
            error=sanitize_valerr_msg(str(exc)),
            error_code="validation_error",
        )
    if isinstance(exc, UserInputError):
        return ToolResult(
            ok=False,
            error=sanitize_text(str(exc)),
            error_code="user_input_error",
        )
    if _is_rate_limit_error(exc):
        return ToolResult(
            ok=False,
            error=sanitize_text(str(exc)),
            error_code="rate_limited",
        )
    if _is_database_busy(exc):
        return ToolResult(
            ok=False,
            error="Database is busy: another process is writing. This call did not finish; try again shortly.",
            error_code="database_busy",
        )
    return None


def _is_database_busy(exc: Exception) -> bool:
    return type(exc).__name__ == "OperationalError" and "database is locked" in str(exc)


def cache_project_lookups(func: Callable[..., Any]) -> Callable[..., Any]:
    """Reuse project path and row lookups for the duration of one tool call."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        from allbrain.storage.project_repository import project_lookup_cache

        with project_lookup_cache():
            return func(*args, **kwargs)

    return wrapper


def handle_tool_errors(func: Callable[..., ToolResult]) -> Callable[..., ToolResult]:
    """Standardize error handling for all MCP tool implementations.

    Catches common exceptions and converts them to ToolResult with
    appropriate error messages. Sanitizes ValidationError messages
    to prevent information leakage. Credentials in the text of an answer are
    masked here, once for every tool: rows of older versions can hold them.

    Usage:
        @handle_tool_errors
        def my_tool_impl(context: BrainContext, **kwargs) -> ToolResult:
            # ... implementation ...
            return ToolResult(ok=True, data=result)

    Returns:
        Decorated function that wraps errors in ToolResult.

    Note:
        This sync variant preserves the existing ToolResult contract used
        across all 17 domain modules and their tests. For new async tools
        (see Faz 2 migration) prefer ``handle_tool_errors_mcp`` which maps
        unexpected failures onto FastMCP's ``ToolError`` so the MCP client
        receives a proper ``isError: true`` envelope.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> ToolResult:
        try:
            result = func(*args, **kwargs)
            texts = {name: value for name, value in result if name not in ("ok", "error_code")}
            return result.model_copy(update=redact_strings(texts))
        except Exception as exc:
            mapped = _client_error_result(exc)
            if mapped is not None:
                return mapped
            logger.exception("Tool failed")
            return ToolResult(ok=False, error="Internal server error", error_code="internal_error")

    return wrapper


def handle_tool_errors_mcp(func: Callable[..., Any]) -> Callable[..., Any]:
    """Async-safe MCP envelope decorator.

    Maps tool failures onto the correct MCP representation:

    * ``ValidationError`` → masked ``ToolResult`` (client-facing, no leak)
    * ``UserInputError``  → masked ``ToolResult`` (client-facing)
    * any other ``Exception`` → raises ``fastmcp.exceptions.ToolError`` so the
      MCP server emits a proper ``CallToolResult(isError=True, ...)`` envelope
      instead of silently swallowing the traceback into ``{"ok": false}``.

    Works for both ``sync`` and ``async`` tool implementations. When the
    wrapped function is a coroutine, the decorator awaits it inside the
    try/except so cancellation and exceptions are captured uniformly.
    """

    @functools.wraps(func)
    def _invoke(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            mapped = _client_error_result(exc)
            if mapped is not None:
                return mapped
            logger.exception("Tool failed: %s", getattr(func, "__name__", "?"))
            tool_error = _tool_error("Internal server error")
            if tool_error is not None:
                raise tool_error from None
            raise

    if _is_coroutine(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> ToolResult:
            try:
                return await func(*args, **kwargs)
            except Exception as exc:
                mapped = _client_error_result(exc)
                if mapped is not None:
                    return mapped
                logger.exception("Tool failed: %s", getattr(func, "__name__", "?"))
                tool_error = _tool_error("Internal server error")
                if tool_error is not None:
                    raise tool_error from None
                raise

        return async_wrapper

    return _invoke


def _is_coroutine(func: Callable[..., Any]) -> bool:
    return asyncio.iscoroutinefunction(func)
