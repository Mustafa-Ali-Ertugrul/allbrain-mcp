"""Tests for lifecycle exception handling.

A body exception is finalized as ``failed/server_error`` and re-raised; other
BaseExceptions (cancellation, Ctrl-C) are finalized as ``closed/cancelled`` and
also re-raised. The ``except Exception`` clause must come before the broader
``except BaseException`` clause so server errors keep their own status.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_LIFECYCLE_PY = Path(__file__).resolve().parent.parent / "src" / "allbrain" / "server" / "lifecycle.py"


def test_lifespan_handles_exception_before_base_exception() -> None:
    content = _LIFECYCLE_PY.read_text(encoding="utf-8")
    assert "except Exception" in content
    assert "except BaseException" in content
    assert content.index("except Exception") < content.index("except BaseException")


def test_lifespan_exception_type_after_yield() -> None:
    """Pin the exact exception type order used in the yield block."""
    lines = _LIFECYCLE_PY.read_text(encoding="utf-8").splitlines()

    in_lifespan = False
    found_yield = False
    for line in lines:
        stripped = line.strip()
        if "def lifespan" in stripped:
            in_lifespan = True
        if in_lifespan and stripped == 'yield {"brain_context": context}':
            found_yield = True
            continue
        if found_yield and stripped.startswith("except "):
            assert stripped == "except Exception:", f"Expected ``except Exception:``, got ``{stripped}``"
            return

    pytest.fail("Could not locate the except clause after yield in lifespan")
