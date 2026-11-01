import json
from types import SimpleNamespace

import pytest

from scripts.mcp_bounded_stress import unpack


def test_structured_result_is_preferred():
    assert unpack(SimpleNamespace(isError=False, structuredContent={"ok": False}, content=[])) == {"ok": False}


def test_text_result_is_parsed_not_substring_matched():
    block = SimpleNamespace(type="text", text=json.dumps({"ok": False, "error": "contains ok:true"}))
    result = unpack(SimpleNamespace(isError=False, structuredContent=None, content=[block]))
    assert result["ok"] is False


def test_protocol_error_is_not_tool_success():
    with pytest.raises(RuntimeError):
        unpack(SimpleNamespace(isError=True, content=["failed"]))
