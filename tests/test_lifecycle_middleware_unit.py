from __future__ import annotations

from types import SimpleNamespace

from allbrain.server.lifecycle_middleware import (
    _build_tool_call_audit_payload,
    _client_info,
    _result_outcome,
    _tool_request,
)


def test_client_info_extracts_dict_client_info() -> None:
    message = {"clientInfo": {"name": "codex", "version": "1.2.3"}}

    assert _client_info(message) == ("codex", "1.2.3")


def test_client_info_extracts_object_client_info() -> None:
    message = SimpleNamespace(params=SimpleNamespace(client_info=SimpleNamespace(name="cli", version="2.0")))

    assert _client_info(message) == ("cli", "2.0")


def test_tool_request_normalizes_non_dict_arguments() -> None:
    message = SimpleNamespace(params=SimpleNamespace(name="save_event", arguments=["not", "dict"]))

    assert _tool_request(message) == ("save_event", {})


def test_result_outcome_handles_error_flags_and_structured_content() -> None:
    assert _result_outcome(SimpleNamespace(is_error=True)) == (False, "MCP tool result marked as error")
    assert _result_outcome(SimpleNamespace(structured_content={"ok": False, "error": "bad"})) == (False, "bad")
    assert _result_outcome(SimpleNamespace(structuredContent={"ok": True})) == (True, None)
    assert _result_outcome(SimpleNamespace()) == (True, None)


_SECRET = "sk-ant-" + "a" * 36


def test_build_tool_call_audit_payload_masks_secret_in_tool_args() -> None:
    """Regression: a secret in tool audit args must be masked, never persisted raw."""
    payload = _build_tool_call_audit_payload(
        call_id="call-1",
        tool_name="get_event",
        tool_args={"event_id": _SECRET},
        server_instance_id="instance-1",
    )
    dumped = str(payload["tool_args"])
    assert _SECRET not in dumped, "raw secret must not persist in audit tool_args"
    assert payload["tool_args"] == {"event_id": "********"}


def test_build_tool_call_audit_payload_does_not_mutate_caller_args() -> None:
    tool_args = {"event_id": _SECRET}
    before = dict(tool_args)
    _build_tool_call_audit_payload(
        call_id="call-1",
        tool_name="get_event",
        tool_args=tool_args,
        server_instance_id="instance-1",
    )
    assert tool_args == before, "audit payload construction must not mutate caller args"


def test_build_tool_call_audit_payload_save_event_excludes_payload_body() -> None:
    payload = _build_tool_call_audit_payload(
        call_id="call-1",
        tool_name="save_event",
        tool_args={"type": "note", "payload": {"api_key": _SECRET}},
        server_instance_id="instance-1",
    )
    assert "payload" not in payload["tool_args"]
    assert payload["tool_args"] == {"type": "note", "payload_keys": ["api_key"]}
