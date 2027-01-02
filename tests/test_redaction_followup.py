"""Follow-up redaction rules: non-string suffix values, nested assignments and visible readings."""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
from pathlib import Path

import pytest

from allbrain.models.entities import Event
from allbrain.models.schemas import ToolResult
from allbrain.security import redaction
from allbrain.security.redaction import MASK, sanitize_payload, sanitize_text
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.storage.database import open_session
from tests._helpers import make_context

_TIMED_CHILD = (
    "import sys, time\n"
    "from allbrain.security.redaction import sanitize_text\n"
    "text = sys.stdin.read()\n"
    "started = time.process_time()\n"
    "sanitize_text(text)\n"
    "print(time.process_time() - started)\n"
)


def _repeated(unit: str, length: int) -> str:
    return (unit * (length // len(unit) + 1))[:length]


def _timed_sanitize(text: str, timeout: float = 30.0) -> float:
    try:
        result = subprocess.run(
            [sys.executable, "-c", _TIMED_CHILD],
            input=text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"sanitize_text did not finish within {timeout}s") from exc
    return float(result.stdout.strip())


_LONG_SHAPES = {
    "password_eq": "password=your-",
    "token_eq": "token=your_",
    "nested_eq": "id:password=your-",
    "quote": 'password:"your-',
    "colon_password": "password:your_",
    "colon_token": "token:your_",
    "colon_nested": "secret:password:your_",
}


def test_credential_suffix_masks_numbers_lists_and_dicts_but_keeps_none_bool_empty() -> None:
    assert sanitize_payload({"db_password": 123456}) == {"db_password": MASK}
    assert sanitize_payload({"db_password": 1.5}) == {"db_password": MASK}
    assert sanitize_payload({"db_secret": {"value": "hunter2"}}) == {"db_secret": MASK}
    assert sanitize_payload({"user_password": ["abc123"]}) == {"user_password": MASK}
    assert sanitize_payload({"db_password": []}) == {"db_password": MASK}
    for keep in (None, False, True, ""):
        assert sanitize_payload({"db_password": keep}) == {"db_password": keep}


def test_token_suffix_masks_non_empty_containers_but_keeps_none_bool_numbers_and_empty() -> None:
    assert sanitize_payload({"input_token": ["a"]}) == {"input_token": MASK}
    assert sanitize_payload({"user_token": {"value": 1}}) == {"user_token": MASK}
    assert sanitize_payload({"input_token": []}) == {"input_token": []}
    assert sanitize_payload({"input_token": {}}) == {"input_token": {}}
    for keep in (None, False, True, 120, 1.5):
        assert sanitize_payload({"input_token": keep}) == {"input_token": keep}
    assert sanitize_payload({"max_token": "page-2"}) == {"max_token": "page-2"}
    assert sanitize_payload({"user_token": "Zx81-fake-value"}) == {"user_token": MASK}


def test_long_placeholder_shapes_finish_under_two_seconds() -> None:
    for name, unit in _LONG_SHAPES.items():
        elapsed = _timed_sanitize(_repeated(unit, 1_000_000))
        assert elapsed < 2.0, f"{name} took {elapsed:.3f}s"


def test_long_placeholder_shapes_grow_about_linearly() -> None:
    for unit in ("token:your_", "password:your_"):
        small = _repeated(unit, 250_000)
        large = _repeated(unit, 1_000_000)
        t250 = min(_timed_sanitize(small) for _ in range(3))
        t1m = min(_timed_sanitize(large) for _ in range(3))
        assert t1m < 2.0
        assert t1m <= 6.0 * t250 + 0.1, (unit, t250, t1m)


def test_secret_after_long_outer_value_is_still_masked() -> None:
    text = "password=" + "a" * 5000 + "=auth_key: Zx81-fake-value"
    output = sanitize_text(text)
    assert "Zx81-fake-value" not in output
    assert MASK in output


def test_rejected_assignment_run_masks_following_secret_after_limit() -> None:
    text = "max_token=1&" * 65 + "Zx81-fake-value"
    output = sanitize_text(text)
    assert "Zx81-fake-value" not in output
    assert MASK in output


def test_secret_pattern_plan_tracks_list_changes() -> None:
    from allbrain.security import redaction

    original_list = redaction.SECRET_PATTERNS
    original_items = list(original_list)
    old_env = os.environ.get("ALLBRAIN_SECRET_PATTERNS_JSON")
    try:
        redaction.SECRET_PATTERNS = original_list
        original_list[:] = original_items
        original_list.append((re.compile(r"APPENDED[0-9]{4}"), "appended"))
        assert "APPENDED1234" not in sanitize_text("x APPENDED1234 y")

        redaction.SECRET_PATTERNS += [(re.compile(r"IADDED[0-9]{4}"), "iadded")]
        assert "IADDED1234" not in sanitize_text("x IADDED1234 y")

        redaction.SECRET_PATTERNS[:] = [*original_items, (re.compile(r"SLICED[0-9]{4}"), "sliced")]
        assert "SLICED1234" not in sanitize_text("x SLICED1234 y")

        redaction.SECRET_PATTERNS = [(re.compile(r"REPLACED[0-9]{4}"), "replaced")]
        assert "REPLACED1234" not in sanitize_text("x REPLACED1234 y")

        redaction.SECRET_PATTERNS = original_list
        original_list[:] = original_items
        os.environ["ALLBRAIN_SECRET_PATTERNS_JSON"] = json.dumps([{"pattern": r"ENVONLY[0-9]{4}", "name": "envonly"}])
        redaction.reload_secret_patterns()
        assert "ENVONLY1234" not in sanitize_text("x ENVONLY1234 y")
        assert "GHOST[0-9]{4}" not in sanitize_text("x GHOST1234 y")
    finally:
        redaction.SECRET_PATTERNS = original_list
        original_list[:] = original_items
        if old_env is None:
            os.environ.pop("ALLBRAIN_SECRET_PATTERNS_JSON", None)
        else:
            os.environ["ALLBRAIN_SECRET_PATTERNS_JSON"] = old_env
        redaction.reload_secret_patterns()


def _generated_visible_texts(count: int) -> list[str]:
    rng = random.Random(20270202)
    special = [
        "\x00",
        "\x07",
        "\x0b",
        "\x0c",
        "\x1c",
        "\x85",
        "\u200b",
        "\u200c",
        "\u200d",
        "\ufeff",
        "\u0301",
        "\u0308",
        "\u0327",
        "\u0483",
        "\u2800",
        "\u3164",
        "\uffa0",
        "\uff21",
        "\uff41",
        "\u0430",
        "\u0435",
        "\u043e",
        "\u0440",
        "\u0441",
        "\u0443",
        "\u04cf",
        "\u04c0",
        "\u03b1",
        "\u03a9",
        "\U0001f600",
        "\U0001f642",
        " ",
        "\t",
        "\n",
        "a",
        "S",
        "k",
        "K",
        "\u302e",
        "\u302f",
        "\U0001d165",
        "\u16ff0",
        "\u16ff1",
    ]
    texts: list[str] = []
    for _ in range(count):
        size = rng.randint(1, 18)
        chars = [rng.choice(special) for _ in range(size)]
        if rng.random() < 0.35:
            chars.insert(rng.randrange(len(chars) + 1), chr(rng.randrange(0x20, 0x2FFF)))
        if rng.random() < 0.2:
            codepoint = rng.randrange(0x10000, 0x1F000)
            chars.append(chr(codepoint))
        texts.append("".join(chars))
    return texts


def test_visible_readings_with_origins_matches_visible_readings() -> None:
    from allbrain.security.input_guard import _visible_readings_with_origins, visible_readings

    texts = [*_generated_visible_texts(20_000), "a\u302e\U0001d165", "a\U0001d165\u302e"]
    for text in texts:
        expected = visible_readings(text)
        actual = _visible_readings_with_origins(text)
        assert [reading for reading, _ in actual] == expected
        assert all(len(origins) == len(reading) for reading, origins in actual)


def test_suffix_containers_are_masked_when_an_event_is_written(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    try:
        saved = context.repository.append_event(
            project_path=context.project_path,
            session_id=context.active_session.id,
            type="file_modified",
            source="agent",
            payload={
                "db_secret": {"value": "hunter2"},
                "db_password": 123456,
                "user_password": ["abc123"],
            },
        )
        with open_session(context.repository.engine) as db:
            row = db.get(Event, saved.id)
            assert row is not None
            assert "hunter2" not in row.payload_json
            assert "123456" not in row.payload_json
            assert "abc123" not in row.payload_json
    finally:
        context.repository.close()


def test_every_text_field_of_a_tool_result_is_masked() -> None:
    class _WithReason(ToolResult):
        reason: dict[str, str]

    @handle_tool_errors
    def tool() -> ToolResult:
        return _WithReason(
            ok=True,
            error="dbPassword=Zx81-fake-value",
            error_code="busy",
            reason={"assigned_to": "agent dbPassword=Zx81-fake-value"},
        )

    answer = tool()
    assert "Zx81-fake-value" not in answer.model_dump_json()
    assert (answer.ok, answer.error_code, answer.data) == (True, "busy", None)


def test_patterns_reloaded_while_the_plan_is_built_are_not_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    custom = (re.compile(r"CUSTOMB_[0-9]{8}"), "custom_b")

    class _ReloadedAfterRead(list):
        def __iter__(self):
            yield from super().__iter__()
            if custom not in self:
                self.append(custom)  # what another thread can do right after the plan has read the list

    monkeypatch.setattr(redaction, "SECRET_PATTERNS", _ReloadedAfterRead(redaction._BUILTIN_SECRET_PATTERNS))
    monkeypatch.setattr(redaction, "_PATTERN_PLAN", None)
    sanitize_text("clean")
    assert sanitize_text("leak CUSTOMB_12345678 here") == f"leak {MASK} here"


def test_token_names_in_urls_and_login_token_fields_are_always_masked() -> None:
    url = "https://api.example.com/v1?api_token={}&page=2&sort=asc"
    assert sanitize_text(url.format("tok123456")) == url.format(MASK)
    assert sanitize_text("https://api.example.com/v1?session_token=tokFake99").endswith(f"session_token={MASK}")
    names = ("my_auth_token", "user_refresh_token", "githubAccessToken", "api_token")
    assert sanitize_payload(dict.fromkeys(names, "abc12345")) == dict.fromkeys(names, MASK)
    for value in ("7766554433221100", "mysecrettokenphrase", "x1"):
        assert sanitize_payload({"otp_token": value}) == {"otp_token": MASK}
    assert sanitize_payload({"themeToken": "dark", "otp_token": ""}) == {"themeToken": "dark", "otp_token": ""}
    counters = {"max_token": 4096, "next_page_token": "abc12345", "input_token": 1200}
    assert sanitize_payload(counters) == counters
