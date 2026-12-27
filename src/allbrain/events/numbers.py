"""Reading numbers from stored event payloads."""

from __future__ import annotations

import math
from typing import Any


def finite_number(value: Any, default: float = 0.0) -> float:
    """Return a stored value as a finite float, or ``default`` when it is not a number.

    Payloads are free-form and the event log is append-only, so one wrong value
    would otherwise break every projection that reads it, permanently.
    """
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default
