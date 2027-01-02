"""Masking must keep stored JSON valid and match field names in text."""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Callable
from typing import Any

import pytest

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


def test_safety_net_handles_deep_json_without_truncation(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    for depth in (50, 200, 400, 900, 5000):
        wrapped = "[" * depth + '{"p":"password=abc12345","q":"stays"}' + "]" * depth
        output = sanitize_text(wrapped)
        assert output.startswith("[" * depth) and output.endswith("]" * depth)
        assert "abc12345" not in output
        assert '"q":"stays"' in output

        damaged = "[" * depth + '[{"n":"password="},12345678,"x"]' + "]" * depth
        repaired = sanitize_text(damaged)
        assert repaired.startswith("[" * depth) and repaired.endswith("]" * depth)
        assert len(repaired) >= len(damaged) - 10
    assert "sanitize_depth_limit_reached" not in caplog.text


class _CountingPattern:
    def __init__(self, pattern: Any, total: list[int]) -> None:
        self._pattern = pattern
        self._total = total

    def finditer(self, text: str, pos: int = 0, *args: Any) -> Any:
        last = pos
        for match in self._pattern.finditer(text, pos, *args):
            self._total[0] += match.end() - last
            last = match.end()
            yield match
        self._total[0] += len(text) - last

    def search(self, text: str, pos: int = 0, endpos: int | None = None) -> Any:
        end = len(text) if endpos is None else endpos
        match = self._pattern.search(text, pos) if endpos is None else self._pattern.search(text, pos, endpos)
        self._total[0] += (match.end() if match is not None else end) - pos
        return match


def test_unclosed_quotes_take_linear_character_work() -> None:
    bs = "\\"
    shapes = (
        lambda n: ('password="abc123\n') * n,
        lambda n: (f'password={bs}"abc12 x" ') * n,
        lambda n: (f'password={bs * 2}"abc12 x" ') * n,
        lambda n: ("password='abc123\n") * n,
        lambda n: (f"password={bs}'abc123\n") * n,
        lambda n: (f"password={bs}'abc12 x' ") * n,
        lambda n: ("password='abc123 ") * n,
        lambda n: (f'password={bs}"abc12 x" ') * n + '"}] ',
        lambda n: (f"password={bs}'abc12 x' ") * n + '"}] ',
    )
    for make in shapes:
        for n in (100, 400, 1600):
            sample = make(n)
            total = [0]
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(
                    redaction,
                    "_QUOTE_RUN_RE",
                    {key: _CountingPattern(pattern, total) for key, pattern in redaction._QUOTE_RUN_RE.items()},
                )
                single = getattr(redaction, "_SINGLE_STOP_RE", None)
                if single is not None:
                    patch.setattr(redaction, "_SINGLE_STOP_RE", _CountingPattern(single, total))
                boundary = getattr(redaction, "_JSON_BOUNDARY_RE", None)
                if boundary is not None:
                    patch.setattr(redaction, "_JSON_BOUNDARY_RE", _CountingPattern(boundary, total))
                redaction.mask_assignments(sample)
            assert total[0] <= 4 * len(sample), (n, total[0], len(sample))


def test_numbers_under_quoted_secret_names_stay_json_values() -> None:
    for token in ("482910", "-482910", "-48.2901", "123456e7", "-123456e7", "-1.5e-4"):
        for compact in (True, False):
            separator, value_separator = (",", ":") if compact else (", ", ": ")
            document = f'{{"pin_password"{value_separator}{token}{separator}"user"{value_separator}"alice"}}'
            field_masked = sanitize_payload({"pin_password": json.loads(token)})
            assert field_masked == {"pin_password": MASK}
            for depth in range(5):
                output = sanitize_text(document)
                parsed: Any = output
                for _ in range(depth + 1):
                    parsed = json.loads(parsed)
                assert parsed == {"pin_password": MASK, "user": "alice"}, (token, compact, depth, output)
                document = json.dumps(document)
    assert sanitize_text('{"pin_password": 48.29, "user": "alice"}') == '{"pin_password": 48.29, "user": "alice"}'


def test_unclosed_single_quote_stops_at_json_boundary() -> None:
    documents = (
        '{"cmd":"psql dbPassword=\'secret123","error":"can\'t connect"}',
        '{"req":{"cmd":"psql dbPassword=\'secret123"},"error":"can\'t connect"}',
        '{"list":["psql dbPassword=\'secret123","neighbour"]}',
    )
    for document in documents:
        for depth in range(5):
            output = sanitize_text(document)
            parsed: Any = output
            for _ in range(depth + 1):
                parsed = json.loads(parsed)
            assert "secret123" not in output, (depth, output)
            assert "can't connect" in output or "neighbour" in output, (depth, output)
            assert MASK in output
            document = json.dumps(document)
    assert json.loads(sanitize_text(documents[0]))["error"] == "can't connect"
    assert json.loads(sanitize_text(documents[1]))["error"] == "can't connect"
    assert sanitize_text("password='abc\"def123'") == "password='********'"


def test_json_shape_guard_repairs_damage_and_keeps_style() -> None:
    compact = '[{"n":"password="},12345678,"x"]'
    assert sanitize_text(compact) == compact
    spaced = '[{"n": "password="}, 12345678, "x"]'
    assert sanitize_text(spaced) == spaced

    begin, end = _PRIVATE_KEY.split(_MIXED[:22])
    # Neither half is a complete key; masking across the two fields would delete one of them.
    broken = json.dumps({"a": begin + _MIXED[:8], "b": end}, separators=(",", ":"))
    repaired = sanitize_text(broken)
    assert repaired == broken
    assert list(json.loads(repaired)) == ["a", "b"]

    unicode_broken = json.dumps(
        {"name": "Şifre", "a": begin + _MIXED[:8], "b": end},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    unicode_repaired = sanitize_text(unicode_broken)
    assert "Şifre" in unicode_repaired
    assert "\\u015e" not in unicode_repaired
    assert list(json.loads(unicode_repaired)) == ["name", "a", "b"]

    inner = '[{"n":"password="},12345678,"x"]'
    outer = json.dumps({"payload": inner, "neighbour": "stays"})
    parsed_outer = json.loads(sanitize_text(outer))
    assert parsed_outer["neighbour"] == "stays"
    assert json.loads(parsed_outer["payload"]) == json.loads(inner)
    wrapped = sanitize_payload({"payload": inner})
    assert json.loads(wrapped["payload"]) == json.loads(inner)


_MARKER = "Zx81-fake-value"
_SECRET_FIELDS = ("password", "pin_password", "dbPassword", "api_key", "secret", "user_token")
_NORMAL_FIELDS = ("note", "cmd", "detail", "data")


def _normal_secret(rng: random.Random, *, allow_double_quotes: bool) -> str:
    options = [
        f"psql dbPassword={_MARKER}",
        f"psql dbPassword='{_MARKER}",
        f"psql dbPassword='{_MARKER}'",
        f"psql dbPassword={_MARKER}\\",
        f"psql dbPassword='{_MARKER}\\",
        f"psql dbPassword='{_MARKER} tail",
        f"psql dbPassword={_MARKER} tail",
        f"psql dbPassword='{_MARKER}' tail",
    ]
    if allow_double_quotes:
        options.extend(
            (
                f'psql dbPassword="{_MARKER}',
                f'psql dbPassword="{_MARKER}"',
                f'psql dbPassword="{_MARKER}\\',
                f'psql dbPassword="{_MARKER} tail',
            )
        )
    return rng.choice(options)


def _secret_field(rng: random.Random) -> Any:
    values: list[Any] = [
        _MARKER,
        f"dbPassword={_MARKER}",
        f"dbPassword='{_MARKER}",
        f'dbPassword="{_MARKER}',
        f"{_MARKER}\\",
        482910,
        -482910,
        -48.25,
        -482900.0,
        [1, "stays"],
        {"keep": "stays", "n": 2},
        48.29,
    ]
    return rng.choice(values)


def _make_generated_doc(rng: random.Random, *, allow_double_quotes: bool) -> dict[str, Any]:
    root: dict[str, Any] = {}
    keys = list(_SECRET_FIELDS) + list(_NORMAL_FIELDS)
    rng.shuffle(keys)
    for key in keys[: rng.randint(2, 5)]:
        if key in _SECRET_FIELDS:
            root[key] = _secret_field(rng)
        else:
            root[key] = (
                _normal_secret(rng, allow_double_quotes=allow_double_quotes)
                if rng.random() < 0.6
                else rng.choice(("stays", "plain text", "can't connect", 12345))
            )
    root["neighbour"] = rng.choice(("stays", {"keep": "ok"}, ["a", "b"], 7))
    return root


def _generated_shape_ok(original: Any, result: Any, *, allow_mask_string: bool = False) -> bool:
    if result == MASK and allow_mask_string:
        return True
    if isinstance(original, dict):
        return (
            isinstance(result, dict)
            and list(original) == list(result)
            and all(
                result[key] == value
                if key in ("neighbour", "keep")
                else _generated_shape_ok(value, result[key], allow_mask_string=allow_mask_string)
                for key, value in original.items()
            )
        )
    if isinstance(original, list):
        return (
            isinstance(result, list)
            and len(original) == len(result)
            and all(
                _generated_shape_ok(a, b, allow_mask_string=allow_mask_string)
                for a, b in zip(original, result, strict=True)
            )
        )
    if isinstance(original, str):
        return isinstance(result, str)
    return True


def _check_generated_documents(seed: int, count: int) -> None:
    rng = random.Random(seed)
    for index in range(count):
        depth = rng.randrange(5)
        allow_double_quotes = depth < 4
        obj = _make_generated_doc(rng, allow_double_quotes=allow_double_quotes)
        separator, value_separator = (",", ":") if rng.random() < 0.5 else (", ", ": ")
        document = json.dumps(
            obj,
            separators=(separator, value_separator),
            ensure_ascii=rng.random() < 0.5,
        )
        for _ in range(depth):
            document = json.dumps(document)

        output = sanitize_text(document)
        parsed: Any = output
        for _ in range(depth + 1):
            parsed = json.loads(parsed)
        assert _MARKER not in output, (seed, index, document, output)
        assert _MARKER not in json.dumps(parsed), (seed, index, document, output)
        assert _generated_shape_ok(obj, parsed), (seed, index, document, output)

        payload = sanitize_payload(obj)
        assert _MARKER not in json.dumps(payload), (seed, index, obj, payload)
        assert _generated_shape_ok(obj, payload, allow_mask_string=True), (seed, index, obj, payload)

        wrapped = sanitize_payload({"doc": document})["doc"]
        wrapped_parsed: Any = wrapped
        for _ in range(depth + 1):
            wrapped_parsed = json.loads(wrapped_parsed)
        assert _MARKER not in wrapped, (seed, index, document, wrapped)
        assert _generated_shape_ok(obj, wrapped_parsed), (seed, index, document, wrapped)


def test_generated_documents_keep_json_shape() -> None:
    _check_generated_documents(20270202, 300)
