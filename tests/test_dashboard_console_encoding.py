"""Console-encoding safety for dashboard startup (Windows cp1252).

Verifies that announcing the dashboard on a non-UTF8 stdout never raises
UnicodeEncodeError and that the URL, bearer token, and loopback warning
remain present in the output.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest

from allbrain.domains.memory.ui.dashboard_server import (
    DashboardHandler,
    _format_loopback_warning,
    _format_startup_lines,
    _print_startup,
    _safe_write,
    start_dashboard,
)
from allbrain.storage.database import init_db as real_init_db
from allbrain.storage.database import resolve_engine as real_resolve_engine


class _Utf8DeclaredButCp1252Stream:
    """Text stream that declares UTF-8 but strictly encodes cp1252 on write."""

    def __init__(self) -> None:
        self.encoding = "utf-8"
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        data = text.encode("cp1252")  # strict: raises for unrepresentable glyphs
        self.buffer.write(data)
        return len(data)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("cp1252")


class _UnknownCodecStream:
    """Stream whose ``encoding`` names a codec that does not exist.

    Accessing ``text.encode("no-such-codec")`` raises ``LookupError``; the
    guard must fall back to ASCII instead of retrying the bad codec.
    """

    def __init__(self) -> None:
        self.encoding = "no-such-codec"
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        self.buffer.write(text.encode("ascii", errors="replace"))
        return len(text)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("ascii", errors="replace")


class _NonStringEncodingStream:
    """Stream whose ``encoding`` is not a string (e.g. an int).

    ``text.encode(123)`` raises ``TypeError``; the guard must fall back to
    ASCII instead of retrying with the same invalid encoding.
    """

    def __init__(self) -> None:
        self.encoding = 123
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        self.buffer.write(text.encode("ascii", errors="replace"))
        return len(text)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("ascii", errors="replace")


class _Cp1252Stream:
    """Text-like stream whose encoding is cp1252 and encodes writes strictly.

    Mirrors a Windows console whose stdout cannot represent glyphs such as
    ``→`` (U+2192), so any helper that writes through it must degrade
    gracefully instead of raising ``UnicodeEncodeError``.
    """

    def __init__(self) -> None:
        self.encoding = "cp1252"
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        data = text.encode("cp1252")  # strict: raises for unrepresentable glyphs
        self.buffer.write(data)
        return len(data)

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("cp1252")


def test_startup_announcement_does_not_raise_on_cp1252_stdout() -> None:
    stream = _Cp1252Stream()
    token = "fixed-test-token-1234"
    # Must not raise UnicodeEncodeError even though cp1252 cannot encode arrows.
    _print_startup("127.0.0.1", 8080, token, file=stream)
    output = stream.getvalue()
    assert "http://127.0.0.1:8080/" in output
    assert token in output
    assert "Dashboard bearer token:" in output


def test_startup_announcement_replaces_arrow_with_ascii() -> None:
    stream = _Cp1252Stream()
    _print_startup("127.0.0.1", 8080, "tok", file=stream)
    output = stream.getvalue()
    assert "AllBrain Dashboard -> http://127.0.0.1:8080/" in output
    assert "→" not in output


def test_startup_lines_are_ascii_safe() -> None:
    lines = _format_startup_lines("127.0.0.1", 8080, "tok")
    for line in lines:
        line.encode("cp1252")  # must not raise


def test_safe_write_falls_back_without_raising() -> None:
    stream = _Cp1252Stream()
    # cp1252 cannot encode the arrow; _safe_write must replace, not raise.
    _safe_write("AllBrain Dashboard → http://x:1/", file=stream)
    output = stream.getvalue()
    assert "http://x:1/" in output


def test_safe_write_tolerates_declared_utf8_but_actual_cp1252_stream() -> None:
    stream = _Utf8DeclaredButCp1252Stream()
    _safe_write("AllBrain Dashboard -> http://x:1/ →", file=stream)
    output = stream.getvalue()
    assert "http://x:1/" in output
    assert "→" not in output


def test_safe_write_with_unknown_codec_encoding_falls_back_to_ascii() -> None:
    stream = _UnknownCodecStream()
    # Declared encoding does not exist; _safe_write must fall back to ASCII,
    # not raise LookupError.
    _safe_write("AllBrain Dashboard -> http://x:1/ →", file=stream)
    output = stream.getvalue()
    assert "http://x:1/" in output


def test_safe_write_with_non_string_encoding_falls_back_to_ascii() -> None:
    stream = _NonStringEncodingStream()
    # Declared encoding is not a string; _safe_write must fall back to ASCII,
    # not raise TypeError.
    _safe_write("AllBrain Dashboard -> http://x:1/ →", file=stream)
    output = stream.getvalue()
    assert "http://x:1/" in output


def test_loopback_warning_present_for_non_loopback_host() -> None:
    stream = _Cp1252Stream()
    _print_startup("0.0.0.0", 8080, "tok", file=stream)
    output = stream.getvalue()
    assert "WARNING: dashboard is bound to a non-loopback interface" in output
    assert "Keep the token confidential" in output


def test_loopback_warning_encoded_on_cp1252_without_raising() -> None:
    for line in _format_loopback_warning("0.0.0.0") or []:
        line.encode("cp1252")  # must not raise


def test_no_warning_for_loopback_host() -> None:
    stream = _Cp1252Stream()
    _print_startup("127.0.0.1", 8080, "tok", file=stream)
    output = stream.getvalue()
    assert "WARNING" not in output


def test_start_dashboard_announces_on_cp1252_stdout_without_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    monkeypatch.delenv("ALLBRAIN_ALLOW_LIVE_MIGRATION", raising=False)

    def _resolve_engine_under_tmp(db_path=None, database_url=None):
        target = Path(db_path) if db_path is not None else tmp_path / "dash.db"
        try:
            target.relative_to(tmp_path)
        except ValueError as exc:
            raise AssertionError(f"resolve_engine target outside tmp_path: {target}") from exc
        return real_resolve_engine(db_path=target, database_url=None)

    def _init_db_under_tmp(engine):
        if engine.dialect.name == "sqlite" and engine.url.database:
            try:
                Path(engine.url.database).relative_to(tmp_path)
            except ValueError as exc:
                raise AssertionError(f"init_db target outside tmp_path: {engine.url.database}") from exc
        return real_init_db(engine)

    monkeypatch.setattr(
        "allbrain.domains.memory.ui.dashboard_server.resolve_engine",
        _resolve_engine_under_tmp,
    )
    monkeypatch.setattr(
        "allbrain.domains.memory.ui.dashboard_server.init_db",
        _init_db_under_tmp,
    )

    stream = _Cp1252Stream()
    monkeypatch.setattr(sys, "stdout", stream)

    class _FakeServer:
        def __init__(self, addr: Any, handler_cls: type[DashboardHandler]) -> None:
            pass

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            pass

    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    monkeypatch.setattr("allbrain.domains.memory.ui.dashboard_server.HTTPServer", _FakeServer)
    try:
        start_dashboard(host="127.0.0.1", port=8080, db_path=tmp_path / "dash.db")
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path

    output = stream.getvalue()
    assert "http://127.0.0.1:8080/" in output
    assert "Dashboard bearer token:" in output
    assert "Shutting down..." in output
