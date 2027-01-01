"""Built-in secret pattern hints must never skip a text the pattern matches."""

from __future__ import annotations

import re
from typing import Any

import pytest

from allbrain.security import redaction

_SAMPLES: dict[str, list[str]] = {
    "anthropic": ["sk-ant-" + "a" * 24, "key=sk-ant-api03-" + "B2_" * 8, "'sk-ant-" + "x" * 30 + "'"],
    "openai": ["sk-" + "a" * 40, "sk-" + "Ab3" * 14, "x sk-" + "9" * 48 + " y"],
    "openai_project": [
        "sk-proj-" + "a" * 20,
        "sk-svcacct-" + "Z9_" * 8,
        "sk-admin-" + "q" * 30,
        "sk-or-" + "v1-" * 10,
    ],
    "github_pat": ["ghp_" + "a" * 36, "ghp_" + "Ab3" * 12, "token ghp_" + "9" * 36],
    "github_oauth": ["gho_" + "a" * 36, "gho_" + "Ab3" * 12, "x=gho_" + "9" * 36],
    "github_user": ["ghu_" + "a" * 36, "ghu_" + "Ab3" * 12, "x=ghu_" + "9" * 36],
    "github_refresh": ["ghr_" + "a" * 36, "ghr_" + "Ab3" * 12, "x=ghr_" + "9" * 36],
    "github_server_to_server": ["ghs_" + "a" * 36, "ghs_" + "Ab3" * 12, "x=ghs_" + "9" * 36],
    "github_pat_fine_grained": [
        "github_pat_" + "a" * 20,
        "github_pat_" + "Ab_" * 10,
        "x=github_pat_" + "9" * 30,
    ],
    "gitlab_pat": ["glpat-" + "a" * 20, "glpat-" + "Ab9" * 8, "x=glpat-" + "z" * 24],
    "aws_access_key": ["AKIA" + "A" * 16, "ASIA" + "B2" * 8, "x AKIA" + "9" * 16 + " y"],
    "slack_token": ["xoxb-" + "a" * 12, "xoxp-" + "9" * 20, "xoxa-" + "Ab" * 8],
    "jwt": [
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0." + "a" * 43,
        "x eyJ" + "a" * 10 + ".eyJ" + "b" * 10 + ".c" * 10 + " y",
        "eyJ0eXAiOiJKV1QifQ.eyJhIjoxfQ." + "z" * 20,
    ],
    "ssh_private_key": [
        "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----",
        "-----BEGIN PRIVATE KEY-----\nBBBB\n-----END PRIVATE KEY-----",
        "-----BEGIN EC PRIVATE KEY BLOCK-----\nCCCC\n-----END EC PRIVATE KEY BLOCK-----",
    ],
    "stripe": ["sk_live_" + "a" * 20, "sk_test_" + "Z9" * 10, "rk_live_" + "b" * 24, "rk_test_" + "C1" * 12],
    "stripe_webhook": ["whsec_" + "a" * 20, "whsec_" + "Ab3+" * 6, "x whsec_" + "9" * 24],
    "twilio": ["AC" + "a" * 32, "AC" + "0123456789abcdef" * 2, "x AC" + "F" * 32 + " y"],
    "google_api_key": ["AIza" + "A" * 35, "AIza" + "aB3_-" * 7, "x=AIza" + "9" * 35],
    "bearer_token": [
        "Authorization: Bearer hFj9s2kL8mN3pQ7r",
        "bearer " + "Ab3" * 4,
        "bearer " + "a" * 24,
    ],
    "authorization_header": [
        "Authorization: Basic dXNlcjpwYXNzMTIzNA==",
        "Authorization: Token tok_9H4k2M7p8Q5v",
        "Authorization: Api-Key invented_header_value_91",
    ],
}


@pytest.mark.parametrize("secret_type", sorted(_SAMPLES))
def test_builtin_pattern_hint_matches_every_generated_match(secret_type: str) -> None:
    rules = {rule_type: (pattern, hint) for pattern, rule_type, hint in redaction._BUILTIN_SECRET_RULES}
    pattern, hint_text = rules[secret_type]
    assert hint_text is not None
    hint = redaction._BUILTIN_SECRET_HINTS[pattern]
    samples = _SAMPLES[secret_type]
    assert len(samples) >= 2
    for sample in samples:
        variants = [sample]
        if pattern.flags & re.IGNORECASE:
            folded = sample.lower().replace("s", "\u017f").replace("k", "\u212a")
            variants.extend([sample.upper(), sample.lower(), folded])
        for text in variants:
            assert pattern.search(text) is not None, (secret_type, text)
            assert hint.search(text) is not None, (secret_type, text)


def test_long_s_and_kelvin_sign_are_masked_by_case_ignoring_patterns() -> None:
    for text in ("\u017fk-ant-" + "a" * 24, "s\u212a-ant-" + "a" * 24, "\u017fk-" + "a" * 40):
        assert redaction.MASK in redaction.sanitize_text(text)


def test_every_builtin_rule_has_generated_samples() -> None:
    assert sorted(_SAMPLES) == sorted(secret_type for _, secret_type, _ in redaction._BUILTIN_SECRET_RULES)


def test_pattern_without_hint_is_always_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    custom = re.compile(r"CUSTOM-[0-9]{4}")
    monkeypatch.setattr(redaction, "SECRET_PATTERNS", [(custom, "custom")])
    result: Any = redaction.sanitize_text("value CUSTOM-1234 tail")
    assert "CUSTOM-1234" not in result
    assert redaction.MASK in result
