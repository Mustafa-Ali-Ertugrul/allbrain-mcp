"""Validation controls for JSONL import and export portability."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from allbrain.models.schemas import UserInputError

# Generous on purpose: `allbrain export` has no limit, and its file may be the
# only copy left. A 1 MiB payload (the largest accepted) can take several MiB on
# a line, because its non-ASCII text is escaped twice.
_MAX_JSONL_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
_MAX_JSONL_RECORDS = 5_000_000
_MAX_JSONL_LINE_BYTES = 16 * 1024 * 1024
_MAX_JSON_DEPTH = 64
_INT64_SIGNED_MIN = -(2**63)
_INT64_UNSIGNED_MAX = 2**64 - 1

_KNOWN_RECORD_TYPES = frozenset({"session", "event", "memory"})
_SESSION_REQUIRED_FIELDS = frozenset({"agent_name", "started_at"})
_EVENT_REQUIRED_FIELDS = frozenset({"id", "type", "created_at"})
_MEMORY_REQUIRED_FIELDS = frozenset({"id", "title", "content"})
_STRING_FIELDS = frozenset(
    {
        "agent_name",
        "agent_id",
        "source",
        "file_path",
        "task_hint",
        "branch",
        "caused_by",
        "integrity_hash",
        "close_reason",
        "status",
        "scope",
        "kind",
        "superseded_by",
    }
)
_TIMESTAMP_FIELDS = frozenset(
    {
        "started_at",
        "last_heartbeat_at",
        "ended_at",
        "created_at",
        "updated_at",
        "expires_at",
    }
)
_EVENT_STATUSES = frozenset({"active", "aborted"})
_EMBEDDED_JSON_FIELDS = frozenset({"payload_json", "meta_json", "files_json", "tags_json", "embedding_json"})
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


class JsonlValidationError(UserInputError):
    """Raised when JSONL import input fails validation."""


def _reject_constant(value: str) -> Any:
    raise ValueError("non-finite numbers are not allowed")


def _iter_bounded_lines(input_path: Path, *, max_total_bytes: int, max_line_bytes: int) -> Iterator[tuple[int, str]]:
    """Yield ``(line number, text)`` for every non-empty line without reading the whole file at once."""
    total = 0
    with input_path.open("rb") as handle:
        for lineno, raw in enumerate(iter(lambda: handle.readline(max_line_bytes + 2), b""), start=1):
            total += len(raw)
            if total > max_total_bytes:
                raise JsonlValidationError("JSONL file exceeds maximum total bytes")
            if b"\x00" in raw:
                raise JsonlValidationError("null byte is not allowed in JSONL input")
            try:
                line = raw.decode("utf-8-sig" if lineno == 1 else "utf-8").strip()
            except UnicodeDecodeError as exc:
                if len(raw) > max_line_bytes:
                    raise JsonlValidationError("JSONL line exceeds maximum bytes") from exc
                raise JsonlValidationError("JSONL input is not valid UTF-8") from exc
            if len(line.encode("utf-8")) > max_line_bytes:
                raise JsonlValidationError("JSONL line exceeds maximum bytes")
            if line:
                yield lineno, line


def _validate_text(value: str, *, allow_nul: bool = False) -> None:
    if ("\x00" in value and not allow_nul) or _SURROGATE_RE.search(value):
        raise JsonlValidationError("null byte or lone surrogate is not allowed")


def _validate_int(value: int) -> None:
    if value < _INT64_SIGNED_MIN or value > _INT64_UNSIGNED_MAX:
        raise JsonlValidationError("integer exceeds 64-bit range")


def _validate_json_value(value: Any, *, depth: int, allow_nul: bool = False) -> None:
    if depth > _MAX_JSON_DEPTH:
        raise JsonlValidationError("JSON nesting exceeds maximum depth")
    if value is None:
        return
    if isinstance(value, str):
        _validate_text(value, allow_nul=allow_nul)
    elif isinstance(value, bool):
        return
    elif isinstance(value, int):
        _validate_int(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise JsonlValidationError("non-finite float is not allowed")
    elif isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise JsonlValidationError("object key is not a string")
            _validate_text(key, allow_nul=allow_nul)
            _validate_json_value(item, depth=depth + 1, allow_nul=allow_nul)
    elif isinstance(value, list):
        for item in value:
            _validate_json_value(item, depth=depth + 1, allow_nul=allow_nul)
    else:
        raise JsonlValidationError("unsupported JSON value")


def _validate_timestamp(value: Any) -> None:
    if not isinstance(value, str) or not value:
        raise JsonlValidationError("invalid timestamp")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError as exc:
        raise JsonlValidationError("invalid timestamp") from exc


def _validate_int_field(
    row: dict[str, Any], field: str, *, minimum: int | None = None, maximum: int | None = None
) -> None:
    value = row.get(field)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise JsonlValidationError(f"invalid field type: {field}")
    _validate_int(value)
    if minimum is not None and value < minimum:
        raise JsonlValidationError(f"invalid field range: {field}")
    if maximum is not None and value > maximum:
        raise JsonlValidationError(f"invalid field range: {field}")


def _validate_score_field(row: dict[str, Any], field: str) -> None:
    value = row.get(field)
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise JsonlValidationError(f"invalid field type: {field}")
    number = float(value)
    if not math.isfinite(number) or number < 0.0 or number > 1.0:
        raise JsonlValidationError(f"invalid field range: {field}")


def _validate_optional_string(row: dict[str, Any], field: str) -> None:
    value = row.get(field)
    if value is not None and not isinstance(value, str):
        raise JsonlValidationError(f"invalid field type: {field}")


def _validate_optional_timestamp(row: dict[str, Any], field: str) -> None:
    value = row.get(field)
    if value is not None:
        _validate_timestamp(value)


def _validate_required_string(row: dict[str, Any], field: str) -> None:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise JsonlValidationError(f"missing required field: {field}")


def _validate_embedded_json(row: dict[str, Any], field: str) -> None:
    value = row.get(field)
    if value is None:
        return
    if not isinstance(value, str):
        raise JsonlValidationError(f"invalid field type: {field}")
    try:
        parsed = json.loads(value, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise JsonlValidationError(f"invalid embedded JSON field: {field}") from exc
    if field == "payload_json" and not isinstance(parsed, dict):
        raise JsonlValidationError("payload_json is not a JSON object")
    # Stored payloads may hold NUL text (escaped, so it is safe in the column);
    # refusing it would make a whole export impossible to import.
    _validate_json_value(parsed, depth=0, allow_nul=field in {"payload_json", "meta_json"})


def _validate_session_record(row: dict[str, Any]) -> None:
    for field in _SESSION_REQUIRED_FIELDS:
        _validate_required_string(row, field)
    _validate_optional_string(row, "status")
    _validate_int_field(row, "source_session_id")
    _validate_timestamp(row.get("started_at"))
    _validate_optional_timestamp(row, "last_heartbeat_at")
    _validate_optional_timestamp(row, "ended_at")


def _validate_event_record(row: dict[str, Any]) -> None:
    for field in _EVENT_REQUIRED_FIELDS:
        _validate_required_string(row, field)
    _validate_int_field(row, "payload_version", minimum=1)
    _validate_int_field(row, "importance", minimum=1, maximum=5)
    _validate_score_field(row, "impact_score")
    _validate_int_field(row, "source_session_id")
    _validate_int_field(row, "session_id")
    for field in _STRING_FIELDS:
        _validate_optional_string(row, field)
    if row.get("status") is not None and row["status"] not in _EVENT_STATUSES:
        raise JsonlValidationError("invalid field value: status")
    _validate_timestamp(row.get("created_at"))
    for field in _EMBEDDED_JSON_FIELDS & frozenset({"payload_json", "meta_json"}):
        _validate_embedded_json(row, field)


def _validate_memory_record(row: dict[str, Any]) -> None:
    for field in _MEMORY_REQUIRED_FIELDS:
        _validate_required_string(row, field)
    _validate_optional_string(row, "scope")
    _validate_optional_string(row, "kind")
    _validate_optional_string(row, "status")
    _validate_int_field(row, "importance", minimum=1, maximum=5)
    pinned = row.get("pinned")
    if pinned is not None and not isinstance(pinned, bool):
        raise JsonlValidationError("invalid field type: pinned")
    for field in _STRING_FIELDS:
        _validate_optional_string(row, field)
    _validate_optional_timestamp(row, "created_at")
    _validate_optional_timestamp(row, "updated_at")
    _validate_optional_timestamp(row, "expires_at")
    for field in _EMBEDDED_JSON_FIELDS & frozenset({"files_json", "tags_json", "embedding_json"}):
        _validate_embedded_json(row, field)


def _validate_record(row: dict[str, Any], lineno: int) -> None:
    record_type = row.get("record_type")
    if record_type is not None and not isinstance(record_type, str):
        raise JsonlValidationError("invalid record_type field")
    kind = record_type or "event"
    if kind not in _KNOWN_RECORD_TYPES:
        return

    _validate_json_value(row, depth=0)

    try:
        if kind == "session":
            _validate_session_record(row)
        elif kind == "event":
            _validate_event_record(row)
        else:
            _validate_memory_record(row)
    except JsonlValidationError:
        raise
    except Exception as exc:
        raise JsonlValidationError(f"invalid JSONL record on line {lineno}") from exc


def _parse_json_line(line: str, lineno: int) -> dict[str, Any]:
    try:
        value = json.loads(line, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise JsonlValidationError(f"invalid JSON on line {lineno}") from exc
    if not isinstance(value, dict):
        raise JsonlValidationError(f"expected JSON object on line {lineno}")
    return value


def load_validated_jsonl_records(
    input_path: Path | str,
    *,
    max_total_bytes: int = _MAX_JSONL_TOTAL_BYTES,
    max_records: int = _MAX_JSONL_RECORDS,
    max_line_bytes: int = _MAX_JSONL_LINE_BYTES,
) -> list[dict[str, Any]]:
    """Load and validate JSONL records before any database write session is opened."""
    records: list[dict[str, Any]] = []
    lines = _iter_bounded_lines(Path(input_path), max_total_bytes=max_total_bytes, max_line_bytes=max_line_bytes)
    for lineno, line in lines:
        if len(records) >= max_records:
            raise JsonlValidationError("JSONL record count exceeds maximum")
        row = _parse_json_line(line, lineno)
        _validate_record(row, lineno)
        records.append(row)
    return records
