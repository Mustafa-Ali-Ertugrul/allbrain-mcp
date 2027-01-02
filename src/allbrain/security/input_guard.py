"""Input sanitization for the MCP boundary.

Applied at the BaseInputModel level in schemas.py so all MCP tools are
protected without importing the heavy agents/ dependency tree.

Patterns are shared from ``allbrain.security._prompt_rules``.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterable, Sequence
from typing import Any

from allbrain.security._prompt_rules import (
    DIRECTIVE_INJECTION_PATTERNS,
    PROMPT_INJECTION_PATTERNS,
)
from allbrain.security.redaction import unique_keys

_MASK = "[REDACTED]"
_DEPTH_LIMIT_MASK = "[REDACTED_DEPTH_LIMIT]"
_BACKTICK_SPAN_RE = re.compile(r"```[\s\S]*?```|`[^`\n]+`")
_MULTI_SLASH_RE = re.compile(r"/+")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


# Characters a reader does not see, and foreign letters that look like Latin ones.
_INVISIBLE_CATEGORIES = {"Cf", "Mn", "Me"}  # format characters and marks drawn over a letter
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_SPACE_CONTROL_RE = re.compile(r"[\x0b\x0c\x1c-\x1f\x85]")
_INVISIBLE_LETTERS = "\u115f\u1160"
_BLANKS = str.maketrans("\u2800\u3164\uffa0", "   ")  # symbols and letters that are drawn as a space
_WORD_START_PALOCHKA_RE = re.compile(r"(?<!\w)\u04c0")  # reads as I there and as l inside a word
_LOOKALIKES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0458\u0455\u04bb\u0501\u051b\u051d\u0131\u0261"
    "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0425\u0406\u0405\u0408"
    "\u03b1\u03b9\u03bd\u03bf\u03c1\u03c5\u0391\u0392\u0395\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5"
    "\u04cf\u04c0",
    "aeopcyxijshdqwigABEKMHOPCTXISJaivopuABEIKMNOPTYll",
)


def _visible_after_ascii(text: str, origins: Sequence[int]) -> tuple[str, list[int]]:
    # Both replacements are one character to one character, so mapped indexes align with origins.
    mapped = _WORD_START_PALOCHKA_RE.sub("I", text.translate(_BLANKS))
    pieces: list[tuple[str, int]] = []
    for index, char in enumerate(mapped):
        origin = origins[index]
        for piece in unicodedata.normalize("NFKD", char):
            pieces.append((piece, origin))
    ordered: list[tuple[str, int]] = []
    pending: list[tuple[str, int]] = []
    for piece, origin in pieces:
        if unicodedata.combining(piece) == 0:
            if pending:
                pending.sort(key=lambda item: unicodedata.combining(item[0]))
                ordered.extend(pending)
                pending = []
            ordered.append((piece, origin))
        else:
            pending.append((piece, origin))
    if pending:
        pending.sort(key=lambda item: unicodedata.combining(item[0]))
        ordered.extend(pending)
    shown: list[str] = []
    shown_origins: list[int] = []
    for piece, origin in ordered:
        if piece in _INVISIBLE_LETTERS or unicodedata.category(piece) in _INVISIBLE_CATEGORIES:
            continue
        shown.append(piece)
        shown_origins.append(origin)
    final: list[str] = []
    final_origins: list[int] = []
    for char, origin in zip(shown, shown_origins, strict=True):
        for piece in char.translate(_LOOKALIKES):
            final.append(piece)
            final_origins.append(origin)
    return "".join(final), final_origins


def visible_text(text: str) -> str:
    """Return *text* the way a reader sees it: no hidden characters, plain Latin letters."""
    text = _CONTROL_RE.sub("", text)
    if text.isascii():
        return text
    text = _WORD_START_PALOCHKA_RE.sub("I", text.translate(_BLANKS))
    shown = (
        char
        for char in unicodedata.normalize("NFKD", text)
        if char not in _INVISIBLE_LETTERS and unicodedata.category(char) not in _INVISIBLE_CATEGORIES
    )
    return "".join(shown).translate(_LOOKALIKES)


def visible_readings(text: str) -> list[str]:
    """Readings a reader may see: controls deleted, and whitespace controls as a space."""
    readings = [visible_text(text)]
    if _SPACE_CONTROL_RE.search(text):
        spaced = visible_text(_SPACE_CONTROL_RE.sub(" ", text))
        if spaced not in readings:
            readings.append(spaced)
    return readings


def _visible_with_origins(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    origins: list[int] = []
    for index, char in enumerate(text):
        if not _CONTROL_RE.match(char):
            chars.append(char)
            origins.append(index)
    joined = "".join(chars)
    if joined.isascii():
        return joined, origins
    return _visible_after_ascii(joined, origins)


def _visible_readings_with_origins(text: str) -> list[tuple[str, list[int]]]:
    readings = [_visible_with_origins(text)]
    if _SPACE_CONTROL_RE.search(text):
        spaced = _visible_with_origins(_SPACE_CONTROL_RE.sub(" ", text))
        if spaced[0] != readings[0][0]:
            readings.append(spaced)
    return readings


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
    cleaned = _mask_injection(text)
    if visible_text(cleaned) == cleaned:
        return cleaned
    # Something may be hidden with invisible or look-alike letters. Change only the parts that hide it.
    cleaned = "".join(
        _mask_hidden(part, DIRECTIVE_INJECTION_PATTERNS if is_code else PROMPT_INJECTION_PATTERNS)
        for is_code, part in _split_backtick_spans(cleaned)
    )
    return _mask_hidden(cleaned, DIRECTIVE_INJECTION_PATTERNS)  # one that runs across several parts


def _hidden_pattern_segments(reading: str) -> list[tuple[int, int]]:
    if _has_directive_injection(reading) or "`" not in reading:
        return [(0, len(reading))]
    segments: list[tuple[int, int]] = []
    last = 0
    for match in _BACKTICK_SPAN_RE.finditer(reading):
        if match.start() > last:
            segments.append((last, match.start()))
        last = match.end()
    if last < len(reading):
        segments.append((last, len(reading)))
    return segments


def _hidden_match_spans(reading: str, origins: list[int]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for start, end in _hidden_pattern_segments(reading):
        chars = list(reading[start:end])
        sources: list[int | None] = list(origins[start:end])
        joined = reading[start:end]
        for pattern in PROMPT_INJECTION_PATTERNS:
            matches = list(pattern.finditer(joined))
            if not matches:
                continue
            next_chars: list[str] = []
            next_sources: list[int | None] = []
            last = 0
            for match in matches:
                next_chars.extend(chars[last : match.start()])
                next_sources.extend(sources[last : match.start()])
                covered = [origin for origin in sources[match.start() : match.end()] if origin is not None]
                if covered:
                    spans.append((min(covered), max(covered) + 1))
                next_chars.extend(_MASK)
                next_sources.extend([None] * len(_MASK))
                last = match.end()
            next_chars.extend(chars[last:])
            next_sources.extend(sources[last:])
            chars, sources = next_chars, next_sources
            joined = "".join(chars)
    return spans


def _mask_hidden(text: str, patterns: Iterable[re.Pattern[str]]) -> str:
    pattern_list = list(patterns)
    readings = visible_readings(text)
    if not any(
        reading != text and any(p.search(reading) and not p.search(text) for p in pattern_list) for reading in readings
    ):
        return text
    spans: list[tuple[int, int]] = []
    for reading, origins in _visible_readings_with_origins(text):
        if reading != text and any(p.search(reading) and not p.search(text) for p in pattern_list):
            spans.extend(_hidden_match_spans(reading, origins))
    if not spans:
        return text
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    pieces: list[str] = []
    last = 0
    for start, end in merged:
        pieces.append(text[last:start])
        pieces.append(_MASK)
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _split_backtick_spans(text: str) -> list[tuple[bool, str]]:
    parts: list[tuple[bool, str]] = []
    last = 0
    for match in _BACKTICK_SPAN_RE.finditer(text):
        if match.start() > last:
            parts.append((False, text[last : match.start()]))
        parts.append((True, match.group(0)))
        last = match.end()
    if last < len(text):
        parts.append((False, text[last:]))
    return parts or [(False, text)]


def _mask_injection(text: str) -> str:
    if _has_directive_injection(text) or "`" not in text:
        return _apply_patterns(text, PROMPT_INJECTION_PATTERNS)
    return "".join(
        part if is_code else _apply_patterns(part, PROMPT_INJECTION_PATTERNS)
        for is_code, part in _split_backtick_spans(text)
    )


def _sanitize_dict_keys(value: dict[Any, Any]) -> dict[Any, Any]:
    sanitized: dict[Any, Any] = {}
    free_key = unique_keys(sanitized)
    for key, item in value.items():
        sanitized[free_key(sanitize_user_text(key) if isinstance(key, str) else key)] = item
    return sanitized


def _sanitize_guard_value(value: Any, *, depth: int, max_depth: int) -> Any:
    if depth >= max_depth:
        return _DEPTH_LIMIT_MASK
    if isinstance(value, str):
        return sanitize_user_text(value)
    if isinstance(value, dict):
        cleaned = _sanitize_dict_keys(value)
        return {key: _sanitize_guard_value(item, depth=depth + 1, max_depth=max_depth) for key, item in cleaned.items()}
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
    return _sanitize_guard_value(payload, depth=0, max_depth=max_depth)


def _sanitize_payload_fields_impl(payload: dict[str, Any], *, depth: int, max_depth: int | None = None) -> Any:
    resolved_depth = _get_max_input_guard_depth() if max_depth is None else max_depth
    return _sanitize_guard_value(payload, depth=depth, max_depth=resolved_depth)


_MAX_PATH_LENGTH = 4096


def _trim_windows_segment(segment: str) -> str:
    """Drop the dots and spaces Windows ignores at the end of a name; "src/..." opens "src"."""
    trimmed = segment.rstrip(" .")
    if trimmed or not segment:
        return trimmed
    return ".." if segment.rstrip(" ") == ".." else "."


def validate_relative_project_path(path: str) -> str:
    """Validate and normalize a project-relative path or glob lock pattern (fail-closed)."""
    from allbrain.models.schemas import UserInputError

    if not isinstance(path, str) or "\x00" in path:
        raise UserInputError("path must be a valid non-empty relative path without null bytes")
    if len(path) > _MAX_PATH_LENGTH:
        raise UserInputError(f"path must be at most {_MAX_PATH_LENGTH} characters")
    stripped = path.strip()
    if not stripped:
        raise UserInputError("path must be non-empty")
    cleaned = stripped.replace("\\", "/")
    cleaned = _MULTI_SLASH_RE.sub("/", cleaned)
    if os.name == "nt":  # "src./a.py" and "src/a.py " open "src/a.py"; two locks must not differ by that
        cleaned = "/".join(_trim_windows_segment(segment) for segment in cleaned.split("/"))
    if cleaned != ".":  # "src/./a.py" is "src/a.py"; a leading "/" stays and is refused below
        cleaned = "/".join(segment for segment in cleaned.split("/") if segment != ".")
    if cleaned not in {"*", "."}:
        cleaned = cleaned.rstrip("/")
    if not cleaned:
        raise UserInputError("path must be non-empty")
    if cleaned.startswith("/") or _WINDOWS_DRIVE_RE.match(cleaned) or cleaned == "~" or cleaned.startswith("~/"):
        raise UserInputError("path must be relative to the project root")
    if ".." in cleaned.split("/"):
        raise UserInputError("path must not contain '..' traversal segments")
    return cleaned
