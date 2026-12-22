"""Input sanitization for the MCP boundary.

Applied at the BaseInputModel level in schemas.py so all MCP tools are
protected without importing the heavy agents/ dependency tree.

Patterns are shared from ``allbrain.security._prompt_rules``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from typing import Any

from allbrain.security._prompt_rules import (
    DIRECTIVE_INJECTION_PATTERNS,
    PROMPT_INJECTION_PATTERNS,
)

_MASK = "[REDACTED]"
_DEPTH_LIMIT_MASK = "[REDACTED_DEPTH_LIMIT]"
_BACKTICK_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
_MULTI_SLASH_RE = re.compile(r"/+")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _get_max_input_guard_depth() -> int:
    """Read max input guard depth from env, default 32.

    Supports ``ALLBRAIN_INPUT_GUARD_MAX_DEPTH`` and
    ``ALLBRAIN_MAX_INPUT_GUARD_DEPTH``. Bounds-checked to [1, 256] to prevent
    misconfiguration DoS.
    """
    raw = (
        os.environ.get("ALLBRAIN_INPUT_GUARD_MAX_DEPTH", "").strip()
        or os.environ.get("ALLBRAIN_MAX_INPUT_GUARD_DEPTH", "").strip()
    )
    if not raw:
        return 32
    try:
        val = int(raw)
    except ValueError:
        return 32
    return max(1, min(256, val))


_MAX_INPUT_GUARD_DEPTH = _get_max_input_guard_depth()


def _apply_patterns(text: str, patterns: Sequence[re.Pattern[str]]) -> str:
    cleaned = text
    for pattern in patterns:
        cleaned = pattern.sub(_MASK, cleaned)
    return cleaned


def _has_directive_injection(text: str) -> bool:
    return any(pattern.search(text) for pattern in DIRECTIVE_INJECTION_PATTERNS)


def sanitize_user_text(text: str) -> str:
    """Remove suspicious patterns from user-supplied text.

    Preserves the original for non-string types.
    Applied to all str fields in BaseInputModel subclasses.
    Backtick-quoted technical code spans (e.g. `` `DROP TABLE` ``, `` `rm -rf /` ``,
    `` `<script>` ``) are preserved when no prompt-injection directive is present
    anywhere in the text.
    """
    if not isinstance(text, str):
        return text
    if _has_directive_injection(text) or "`" not in text:
        return _apply_patterns(text, PROMPT_INJECTION_PATTERNS)
    parts: list[str] = []
    last = 0
    for match in _BACKTICK_SPAN_RE.finditer(text):
        if match.start() > last:
            parts.append(_apply_patterns(text[last : match.start()], PROMPT_INJECTION_PATTERNS))
        parts.append(match.group(0))
        last = match.end()
    if last < len(text):
        parts.append(_apply_patterns(text[last:], PROMPT_INJECTION_PATTERNS))
    return "".join(parts)


def _sanitize_guard_value(value: Any, *, depth: int, max_depth: int) -> Any:
    if depth >= max_depth:
        return _DEPTH_LIMIT_MASK
    if isinstance(value, str):
        return sanitize_user_text(value)
    if isinstance(value, dict):
        return {key: _sanitize_guard_value(item, depth=depth + 1, max_depth=max_depth) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_guard_value(item, depth=depth + 1, max_depth=max_depth) for item in value]
    return value


def sanitize_input_value(value: Any) -> Any:
    """Recursively sanitize str, dict, and nested list values (depth-limited, fail-closed)."""
    max_depth = _get_max_input_guard_depth()
    return _sanitize_guard_value(value, depth=0, max_depth=max_depth)


def sanitize_payload_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively sanitize string values in a dict payload (depth-limited, fail-closed).

    Depth is bounded dynamically by ``ALLBRAIN_INPUT_GUARD_MAX_DEPTH`` /
    ``ALLBRAIN_MAX_INPUT_GUARD_DEPTH`` (default 32). At or beyond the boundary,
    values are replaced with ``[REDACTED_DEPTH_LIMIT]``.
    """
    max_depth = _get_max_input_guard_depth()
    return {key: _sanitize_guard_value(value, depth=1, max_depth=max_depth) for key, value in payload.items()}


def _sanitize_payload_fields_impl(payload: dict[str, Any], *, depth: int, max_depth: int | None = None) -> Any:
    resolved_depth = _get_max_input_guard_depth() if max_depth is None else max_depth
    return _sanitize_guard_value(payload, depth=depth, max_depth=resolved_depth)


def validate_relative_project_path(path: str) -> str:
    """Validate and normalize a project-relative path or glob lock pattern (fail-closed)."""
    from allbrain.models.schemas import UserInputError

    if not isinstance(path, str) or "\x00" in path:
        raise UserInputError("path must be a valid non-empty relative path without null bytes")
    stripped = path.strip()
    if not stripped:
        raise UserInputError("path must be non-empty")
    cleaned = stripped.replace("\\", "/")
    cleaned = _MULTI_SLASH_RE.sub("/", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned not in {"*", "."}:
        cleaned = cleaned.rstrip("/")
    if not cleaned:
        raise UserInputError("path must be non-empty")
    if cleaned.startswith("/") or _WINDOWS_DRIVE_RE.match(cleaned) or cleaned == "~" or cleaned.startswith("~/"):
        raise UserInputError("path must be relative to the project root")
    if ".." in cleaned.split("/"):
        raise UserInputError("path must not contain '..' traversal segments")
    return cleaned
