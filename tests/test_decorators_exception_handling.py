"""Tests for decorator exception handling (M3 fix).

The bare ``except ValueError`` block in handle_tool_errors was removed because
it silently swallowed legitimate bugs without a traceback. The general
``except Exception`` block already handles ValueError with proper logging.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.server.tools import decorators as _mod

_DECORATORS_PY = Path(__file__).resolve().parent.parent / "src" / "allbrain" / "server" / "tools" / "decorators.py"


_handle_tool_errors = _mod.handle_tool_errors  # type: ignore[attr-defined]
_ToolResult = _mod.ToolResult  # type: ignore[attr-defined]


def test_decorators_no_bare_value_error_handler() -> None:
    """Source-level: no dedicated ``except ValueError`` block."""
    content = _DECORATORS_PY.read_text(encoding="utf-8")
    assert "except ValueError" not in content, (
        "decorators.py still contains ``except ValueError`` — "
        "it should be removed so ValueError propagates to ``except Exception``"
    )


def test_decorators_exception_handler_still_present() -> None:
    """Source-level: ``except Exception`` is still present as fallback."""
    content = _DECORATORS_PY.read_text(encoding="utf-8")
    assert "except Exception" in content


def test_decorators_handles_value_error_as_general_exception() -> None:
    """Behavioral: ValueError from a tool is caught by except Exception."""

    @_handle_tool_errors
    def _raise_value_error() -> _ToolResult:
        raise ValueError("bad value")

    result = _raise_value_error()
    assert result.ok is False
    assert result.error_code == "internal_error"
    assert result.error == "Internal server error"


def test_decorators_still_catches_validation_error() -> None:
    """Ensure ValidationError is still caught and sanitized."""
    from pydantic import BaseModel, ValidationError, field_validator

    class StrictModel(BaseModel):
        x: str

        @field_validator("x")
        @classmethod
        def check(cls, v: str) -> str:
            if v == "bad":
                raise ValueError("nope")
            return v

    @_handle_tool_errors
    def _validate() -> _ToolResult:
        StrictModel(x="bad")  # type: ignore[arg-type]
        return _ToolResult(ok=True)

    result = _validate()
    assert result.ok is False
    assert result.error_code == "validation_error"


def test_decorators_still_catches_user_input_error() -> None:
    """Ensure UserInputError is caught and returned as user_input_error."""

    @_handle_tool_errors
    def _raise_user_input() -> _ToolResult:
        raise _mod.UserInputError("bad input")  # type: ignore[attr-defined]

    result = _raise_user_input()
    assert result.ok is False
    assert result.error_code == "user_input_error"


def test_decorators_passes_success_through() -> None:
    """Successful tool calls are not intercepted."""

    @_handle_tool_errors
    def _success() -> _ToolResult:
        return _ToolResult(ok=True, data={"result": 42})

    result = _success()
    assert result.ok is True
    assert result.data == {"result": 42}
