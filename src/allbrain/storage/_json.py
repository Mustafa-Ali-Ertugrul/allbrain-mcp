"""JSON text as AllBrain stores it: sorted keys, no spaces, readable Unicode.

The standard library is used on purpose. ``orjson`` was faster, but its encoder
can write past its buffer on lists an MCP client controls (PYSEC-2026-4404 and
PYSEC-2026-4406). The text is the same, so older rows stay readable.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, time
from enum import Enum
from typing import Any


def dumps(payload: Any) -> str:
    """Serialize *payload* to a canonical JSON string (sorted keys, compact)."""
    try:
        text = _ENCODER.encode(payload)
    except (TypeError, ValueError):  # keys that are not text, or NaN and infinity
        text = _ENCODER.encode(_plain(payload))
    text.encode("utf-8")  # half of a surrogate pair cannot be stored
    return text


def loads(value: str) -> Any:
    """Parse a JSON string produced by :func:`dumps`."""
    return _DECODER.decode(value)


def _scalar(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime | time):
        return value.replace(microsecond=0).isoformat()
    return value.isoformat() if isinstance(value, date) else str(value)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {_key(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return None if isinstance(value, float) and not math.isfinite(value) else value


def _key(key: Any) -> str:
    if isinstance(key, str):
        return key
    return dumps(key) if key is None or isinstance(key, bool | int | float) else str(_scalar(key))


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


_DECODER = json.JSONDecoder(parse_constant=_refuse_constant)  # json.loads would build one for every row
_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_scalar, allow_nan=False)
