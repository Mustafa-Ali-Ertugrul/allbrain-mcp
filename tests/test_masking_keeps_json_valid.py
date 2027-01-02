"""Masking must keep stored JSON valid and match field names in text."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from allbrain.security import redaction
from allbrain.security.redaction import MASK, sanitize_payload, sanitize_text

_MIXED = "AbCdEfGhIjKlMnOpQrStUvWx"
_MIXED_DIGITS = _MIXED + "0123456789"
_OPENAI_BODY = _MIXED + "Yz0123456789AbCdEfGhIjKl"
_ALNUM = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
_UPPER = "ABCDEFGHIJKLMNOP"
_SLACK_BODY = "123456789012-abcdefghijkl"
_HEX = "0123456789abcdef0123456789abcdef"
_BEARER_BODY = "demoBearer_9k4m2x7p8q1v"
_BASIC_BODY = "dXNlcjpwYXNzMTIzNA=="
_JWT = ".".join(("eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiIxMjM0NTY3ODkwIn0", "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"))
_PRIVATE_KEY = "-----BEGIN " + "PRIVATE KEY-----" + _MIXED[:22] + "-----END " + "PRIVATE KEY-----"

_PATTERN_SECRETS: dict[str, tuple[str, str]] = {
    "anthropic": ("sk-ant-api03-" + _MIXED_DIGITS, _MIXED_DIGITS),
    "openai": ("sk-" + _OPENAI_BODY, _OPENAI_BODY),
    "openai_project": ("sk-proj-" + _MIXED, _MIXED),
    "github_pat": ("ghp_" + _ALNUM, _ALNUM),
    "github_oauth": ("gho_" + _ALNUM, _ALNUM),
    "github_user": ("ghu_" + _ALNUM, _ALNUM),
    "github_refresh": ("ghr_" + _ALNUM, _ALNUM),
    "github_server_to_server": ("ghs_" + _ALNUM, _ALNUM),
    "github_pat_fine_grained": ("github_pat_" + _ALNUM[:22], _ALNUM[:22]),
    "gitlab_pat": ("glpat-" + _ALNUM[:20], _ALNUM[:20]),
    "aws_access_key": ("AKIA" + _UPPER, "AKIA" + _UPPER),
    "slack_token": ("xox" + "b-" + _SLACK_BODY, "xox" + "b-" + _SLACK_BODY),
    "jwt": (_JWT, _JWT),
    "ssh_private_key": (_PRIVATE_KEY, _MIXED[:22]),
    "stripe": ("sk_live_" + _ALNUM[:24], "sk_live_" + _ALNUM[:24]),
    "stripe_webhook": ("whsec_" + _ALNUM[:24], "whsec_" + _ALNUM[:24]),
    "twilio": ("AC" + _HEX, _HEX),
    "google_api_key": ("AIza" + _ALNUM, _ALNUM),
    "bearer_token": ("Bearer " + _BEARER_BODY, _BEARER_BODY),
    "authorization_header": ("Authorization: Basic " + _BASIC_BODY, _BASIC_BODY),
}

_OTHER_SECRETS: dict[str, tuple[str, str]] = {
    "url_userinfo": ("https://demo_user:demo_pass@service.invalid/path", "demo_pass"),
    "query_param": ("https://service.invalid/?token=demo_query_token_8723", "demo_query_token_8723"),
    "assignment": ("dbPassword=Zx81-fake-value", "Zx81-fake-value"),
}

_PLACEMENTS: dict[str, Callable[[str], str]] = {
    "at_end": lambda secret: f"lead {secret}",
    "middle": lambda secret: f"lead {secret} tail",
    "before_newline": lambda secret: f"lead {secret}\nnext",
    "before_neighbour": lambda secret: secret,
}


def test_unquoted_assignment_in_nested_json_keeps_json_valid() -> None:
    inner = json.dumps({"note": "dbPassword=Zx81-fake-value", "other": "stays"})
    outer = json.dumps({"payload_json": inner})
    output = sanitize_text(outer)
    assert "Zx81-fake-value" not in output
    assert json.loads(output) == {"payload_json": json.dumps({"note": f"dbPassword={MASK}", "other": "stays"})}

    sanitized = sanitize_payload({"envelope": outer})
    assert "Zx81-fake-value" not in sanitized["envelope"]
    envelope = json.loads(sanitized["envelope"])
    assert json.loads(envelope["payload_json"]) == {"note": f"dbPassword={MASK}", "other": "stays"}


def test_rejected_assignment_run_keeps_backslashes_before_closing_quote() -> None:
    for payload in ("max_token=1&" * 65, "max_token=1&" * 65 + "Zx81-fake-value"):
        document = json.dumps({"payload": payload, "neighbour": "stays"})
        for depth in range(5):
            output = sanitize_text(document)
            parsed: Any = output
            for _ in range(depth + 1):
                parsed = json.loads(parsed)
            assert parsed["neighbour"] == "stays"
            assert "Zx81-fake-value" not in output
            document = json.dumps(document)


def test_access_key_id_names_mask_in_text_like_field_names() -> None:
    for name in ("accessKeyId", "awsAccessKeyId", "dbAccessKeyId", "access_key_id", "db_access_key_id"):
        output = sanitize_text(f"{name}=Zx81-fake-value")
        assert output == f"{name}={MASK}"
        assert "Zx81-fake-value" not in output
        assert sanitize_payload({name: "Zx81-fake-value"}) == {name: MASK}


def test_denylisted_names_with_leading_underscores_stay_unmasked() -> None:
    for text in (
        "--page-token=cursor_abc123456",
        "--max-token=4096",
        "page_token=cursor_abc123456",
        "max_token=4096",
    ):
        assert sanitize_text(text) == text
    payload = {"--page-token": "cursor_abc123456", "--max-token": "4096", "max_token": "4096"}
    assert sanitize_payload(payload) == payload


def test_every_text_rule_keeps_json_valid_across_nesting() -> None:
    expected_types = {secret_type for _, secret_type, _ in redaction._BUILTIN_SECRET_RULES}
    assert set(_PATTERN_SECRETS) == expected_types
    for rule, (secret, marker) in {**_PATTERN_SECRETS, **_OTHER_SECRETS}.items():
        for placement, place in _PLACEMENTS.items():
            document = json.dumps({"payload": place(secret), "neighbour": "stays"})
            for depth in range(5):
                output = sanitize_text(document)
                parsed: Any = output
                for _ in range(depth + 1):
                    parsed = json.loads(parsed)
                assert isinstance(parsed, dict), (rule, placement, depth)
                assert parsed["neighbour"] == "stays", (rule, placement, depth)
                assert marker not in output, (rule, placement, depth)
                assert marker not in json.dumps(parsed), (rule, placement, depth)
                document = json.dumps(document)
