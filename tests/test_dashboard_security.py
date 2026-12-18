"""Security tests for the dashboard HTTP API (F3/F4 hardening).

Covers bearer-token auth, strict CORS (no ``*``), and ``limit`` validation.
The HTTP-level tests run a real ``HTTPServer`` on an ephemeral port.
"""

from __future__ import annotations

import http.client
import inspect
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from allbrain.domains.memory.ui.dashboard_server import (
    _HTML_PAGE,
    DashboardHandler,
    start_dashboard,
)
from allbrain.security.quarantine import mark_quarantined
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


class _HandlerStub:
    """Minimal stand-in exposing what DashboardHandler._authorized touches."""

    def __init__(
        self,
        path: str,
        headers: dict[str, str] | None = None,
        auth_token: str | None = "secret-token",
    ) -> None:
        self.path = path
        self.headers = headers or {}
        self.auth_token = auth_token


def _authorized(stub: _HandlerStub) -> bool:
    return DashboardHandler._authorized(stub)  # type: ignore[arg-type]


def test_authorized_accepts_bearer_header() -> None:
    stub = _HandlerStub("/api/events", {"Authorization": "Bearer secret-token"})
    assert _authorized(stub) is True


def test_authorized_rejects_query_token() -> None:
    # The query-string token fallback was removed; only Authorization: Bearer is accepted.
    assert _authorized(_HandlerStub("/api/events?token=secret-token")) is False


def test_authorized_rejects_missing_token() -> None:
    assert _authorized(_HandlerStub("/api/events")) is False


def test_authorized_rejects_wrong_token() -> None:
    stub = _HandlerStub("/api/events", {"Authorization": "Bearer wrong-token"})
    assert _authorized(stub) is False


def test_authorized_rejects_malformed_header() -> None:
    stub = _HandlerStub("/api/events", {"Authorization": "secret-token"})
    assert _authorized(stub) is False


def test_authorized_fails_closed_when_token_unset() -> None:
    stub = _HandlerStub("/api/events", auth_token=None)
    assert _authorized(stub) is False


def test_authorized_fails_closed_when_token_empty_even_with_empty_credentials() -> None:
    stub = _HandlerStub("/api/events?token=", {"Authorization": "Bearer "}, auth_token="")
    assert _authorized(stub) is False


def test_authorized_tolerates_non_ascii_garbage() -> None:
    stub = _HandlerStub("/api/events", {"Authorization": "Bearer şifre-olmayan"})
    assert _authorized(stub) is False


@pytest.fixture
def live_server(tmp_path: Any) -> Any:
    """Real HTTPServer on an ephemeral port backed by a temp database."""
    engine = create_engine_for_path(tmp_path / "allbrain.db")
    init_db(engine)
    repository = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    session = repository.create_session(str(project.resolve()), "codex")
    repository.append_event(
        project_path=str(project.resolve()),
        session_id=session.id or 0,
        type="goal_set",
        source="test",
        payload={"description": "dashboard security test"},
    )
    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    DashboardHandler.repo = repository
    DashboardHandler.auth_token = "test-token"
    DashboardHandler.allowed_origins = {"http://allowed.example"}
    DashboardHandler.db_path = tmp_path / "allbrain.db"
    server = HTTPServer(("127.0.0.1", 0), DashboardHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield SimpleNamespace(
            base_url=f"http://127.0.0.1:{server.server_address[1]}",
            repository=repository,
            project_path=str(project.resolve()),
            session_id=session.id or 0,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
        engine.dispose()


class _InMemorySocket:
    """In-memory socket stand-in used when a sandbox blocks loopback TCP connect()."""

    def __init__(self, payload: bytes = b"") -> None:
        self._rfile = io.BytesIO(payload)
        self.sent = bytearray()

    def makefile(self, mode: str = "rb", buffering: int = -1) -> io.BytesIO:
        _ = (mode, buffering)
        return self._rfile

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _dispatch_in_memory(
    url: str,
    headers: dict[str, str],
    method: str,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    parsed = urllib.parse.urlsplit(url)
    target = f"{parsed.path or '/'}?{parsed.query}" if parsed.query else (parsed.path or "/")
    req_headers = dict(headers)
    if body and not any(k.lower() == "content-length" for k in req_headers):
        req_headers["Content-Length"] = str(len(body))
    lines = [f"{method} {target} HTTP/1.1", f"Host: {parsed.netloc or '127.0.0.1'}"]
    lines.extend(f"{key}: {value}" for key, value in req_headers.items())
    raw_request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
    sock = _InMemorySocket(raw_request)
    server = SimpleNamespace(server_name="127.0.0.1", server_port=80)
    DashboardHandler(sock, ("127.0.0.1", 0), server)  # type: ignore[arg-type]
    response = http.client.HTTPResponse(_InMemorySocket(bytes(sock.sent)), method=method)  # type: ignore[arg-type]
    response.begin()
    return response.status, dict(response.headers), response.read()


def _get(url: str, headers: dict[str, str] | None = None, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, PermissionError):
            return _dispatch_in_memory(url, headers or {}, method)
        raise


def _post(
    url: str,
    body: bytes,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req_headers = dict(headers or {})
    request = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, PermissionError):
            return _dispatch_in_memory(url, req_headers, "POST", body=body)
        raise


def test_api_requires_token(live_server: Any) -> None:
    status, _, _ = _get(f"{live_server.base_url}/api/overview")
    assert status == 401


def test_api_accepts_bearer_token(live_server: Any) -> None:
    status, _, body = _get(f"{live_server.base_url}/api/overview", {"Authorization": "Bearer test-token"})
    assert status == 200
    assert json.loads(body)["event_count"] == 1


def test_api_rejects_query_token(live_server: Any) -> None:
    # Query-string token fallback removed: ?token= must not authenticate.
    status, _, body = _get(f"{live_server.base_url}/api/events?limit=5&token=test-token")
    assert status == 401
    assert json.loads(body)["error"] == "unauthorized"


def test_api_accepts_bearer_token_http(live_server: Any) -> None:
    status, _, body = _get(f"{live_server.base_url}/api/overview", {"Authorization": "Bearer test-token"})
    assert status == 200
    assert json.loads(body)["event_count"] == 1


def test_health_stays_open(live_server: Any) -> None:
    status, _, body = _get(f"{live_server.base_url}/health")
    assert status == 200
    assert json.loads(body) == {"status": "ok"}


def test_index_serves_html_without_token(live_server: Any) -> None:
    status, headers, body = _get(f"{live_server.base_url}/")
    assert status == 200
    assert "text/html" in headers.get("Content-Type", "")
    assert b"AllBrain Dashboard" in body


def test_no_cors_header_for_unlisted_origin(live_server: Any) -> None:
    status, headers, _ = _get(
        f"{live_server.base_url}/api/overview",
        {"Authorization": "Bearer test-token", "Origin": "http://evil.example"},
    )
    assert status == 200
    assert "Access-Control-Allow-Origin" not in headers


def test_cors_header_echoed_for_allowed_origin(live_server: Any) -> None:
    status, headers, _ = _get(
        f"{live_server.base_url}/api/overview",
        {"Authorization": "Bearer test-token", "Origin": "http://allowed.example"},
    )
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "http://allowed.example"
    assert "Origin" in headers.get("Vary", "")


def test_events_rejects_non_integer_limit(live_server: Any) -> None:
    status, _, body = _get(
        f"{live_server.base_url}/api/events?limit=abc",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 400
    assert "invalid limit" in json.loads(body)["error"]


def test_events_rejects_out_of_range_limit(live_server: Any) -> None:
    status, _, body = _get(
        f"{live_server.base_url}/api/events?limit=99999",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 400
    assert "between 1 and" in json.loads(body)["error"]


def test_events_rejects_zero_limit(live_server: Any) -> None:
    status, _, _ = _get(
        f"{live_server.base_url}/api/events?limit=0",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 400


def test_api_unknown_path_is_404(live_server: Any) -> None:
    status, _, _ = _get(
        f"{live_server.base_url}/api/nope",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 404


def test_html_page_escapes_object_payloads_and_stats() -> None:
    assert (
        "const p = esc(typeof e.payload === 'object' ? JSON.stringify(e.payload).slice(0, 120) : (e.payload ?? ''));"
        in _HTML_PAGE
    )
    assert "${esc(data.event_count)}" in _HTML_PAGE
    assert "${esc(data.node_count)}" in _HTML_PAGE


def test_cors_options_preflight_for_allowed_and_unlisted_origins(live_server: Any) -> None:
    status, headers, _ = _get(
        f"{live_server.base_url}/api/overview",
        {"Origin": "http://allowed.example", "Access-Control-Request-Method": "GET"},
        method="OPTIONS",
    )
    assert status == 204
    assert headers.get("Access-Control-Allow-Origin") == "http://allowed.example"
    assert "GET" in headers.get("Access-Control-Allow-Methods", "")
    assert "Authorization" in headers.get("Access-Control-Allow-Headers", "")
    assert "Origin" in headers.get("Vary", "")

    status_unlisted, headers_unlisted, _ = _get(
        f"{live_server.base_url}/api/overview",
        {"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"},
        method="OPTIONS",
    )
    assert status_unlisted == 204
    assert "Access-Control-Allow-Origin" not in headers_unlisted
    assert "Access-Control-Allow-Headers" not in headers_unlisted


def test_events_endpoint_excludes_quarantined_events(live_server: Any) -> None:
    live_server.repository.append_event(
        project_path=live_server.project_path,
        session_id=live_server.session_id,
        type="goal_set",
        source="test",
        payload=mark_quarantined({"description": "<script>alert('poison')</script>"}),
    )
    status, _, body = _get(
        f"{live_server.base_url}/api/events?limit=50",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 200
    payload = json.loads(body)
    assert payload["count"] == 1
    assert all("poison" not in json.dumps(ev) for ev in payload["events"])


def test_dashboard_selects_most_recent_project_over_higher_stream_position(live_server: Any, tmp_path: Path) -> None:
    # First project in fixture has 1 event (stream_position=1). Add two more so it reaches stream_position=3.
    for idx in range(2):
        live_server.repository.append_event(
            project_path=live_server.project_path,
            session_id=live_server.session_id,
            type="goal_set",
            source="test",
            payload={"description": f"older project event {idx}"},
        )

    # Create a newer project with only 1 event (stream_position=1, but newer created_at/id).
    newer_project = tmp_path / "newer_project"
    newer_project.mkdir()
    newer_session = live_server.repository.create_session(str(newer_project.resolve()), "claude")
    live_server.repository.append_event(
        project_path=str(newer_project.resolve()),
        session_id=newer_session.id or 0,
        type="goal_set",
        source="test",
        payload={"description": "latest project sentinel"},
    )

    status, _, body = _get(
        f"{live_server.base_url}/api/events?limit=50",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 200
    events = json.loads(body)["events"]
    assert len(events) == 1
    assert events[0]["payload"]["description"] == "latest project sentinel"


def test_overview_uses_sql_counts_and_custom_db_path(live_server: Any) -> None:
    status, _, body = _get(
        f"{live_server.base_url}/api/overview",
        {"Authorization": "Bearer test-token"},
    )
    assert status == 200
    data = json.loads(body)
    assert data["event_count"] == 1
    assert data["session_count"] == 1
    assert isinstance(data["db_size_mb"], float)


def test_start_dashboard_accepts_and_wires_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sig = inspect.signature(start_dashboard)
    assert list(sig.parameters) == ["host", "port", "db_path", "database_url"]
    assert sig.parameters["db_path"].default is None
    assert sig.parameters["database_url"].default is None

    custom_db = tmp_path / "custom_dashboard.db"
    captured: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, addr: tuple[str, int], handler_cls: type[DashboardHandler]) -> None:
            captured["addr"] = addr
            captured["db_path"] = handler_cls.db_path
            captured["has_repo"] = handler_cls.repo is not None

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            captured["closed"] = True

    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    monkeypatch.setattr("allbrain.domains.memory.ui.dashboard_server.HTTPServer", _FakeServer)
    try:
        start_dashboard(host="127.0.0.1", port=0, db_path=custom_db)
        assert captured["db_path"] == custom_db
        assert captured["has_repo"] is True
        assert captured["closed"] is True
        assert custom_db.exists()
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path


def test_new_get_endpoints_require_auth(live_server: Any) -> None:
    for route in ("/api/projects", "/api/tasks", "/api/locks", "/api/approvals", "/api/quarantine"):
        status, _, _ = _get(f"{live_server.base_url}{route}")
        assert status == 401, f"{route} must require auth"


def test_post_endpoints_security_guards(live_server: Any) -> None:
    # 1. Fail-closed without token
    status, _, _ = _post(
        f"{live_server.base_url}/api/locks/release",
        b'{"owner_agent": "codex"}',
        {"Content-Type": "application/json"},
    )
    assert status == 401

    # 2. Reject non-JSON Content-Type
    status, _, _ = _post(
        f"{live_server.base_url}/api/locks/release",
        b'{"owner_agent": "codex"}',
        {"Authorization": "Bearer test-token", "Content-Type": "text/plain"},
    )
    assert status == 415

    # 3. Reject >64 KB body cap
    oversized = b'{"owner_agent": "' + (b"a" * (65 * 1024)) + b'"}'
    status, _, _ = _post(
        f"{live_server.base_url}/api/locks/release",
        oversized,
        {"Authorization": "Bearer test-token", "Content-Type": "application/json"},
    )
    assert status == 413


def test_post_wrong_content_type_with_large_body_receives_clean_415(live_server: Any) -> None:
    body = b"x" * (700 * 1024)
    status, _, _ = _post(
        f"{live_server.base_url}/api/locks/release",
        body,
        {"Authorization": "Bearer test-token", "Content-Type": "text/plain"},
    )
    assert status == 415


def test_post_unknown_api_route_with_large_body_receives_clean_404(live_server: Any) -> None:
    status, _, _ = _post(
        f"{live_server.base_url}/api/does-not-exist",
        b"x" * (700 * 1024),
        {"Authorization": "Bearer test-token", "Content-Type": "application/json"},
    )
    assert status == 404


@pytest.mark.parametrize(
    ("content_length", "expect_close", "expect_remaining"),
    [
        ("10", False, b""),
        (str(2 * 1024 * 1024), True, b"0123456789"),
        ("-5", True, b"0123456789"),
        ("abc", True, b"0123456789"),
    ],
)
def test_discard_request_body_is_bounded(content_length: str, expect_close: bool, expect_remaining: bytes) -> None:
    handler = DashboardHandler.__new__(DashboardHandler)
    handler.headers = {"Content-Length": content_length}  # type: ignore[assignment]
    handler.rfile = io.BytesIO(b"0123456789")
    handler.close_connection = False
    handler._discard_request_body()
    assert handler.close_connection is expect_close
    assert handler.rfile.read() == expect_remaining


def test_cors_options_includes_post_and_content_type(live_server: Any) -> None:
    status, headers, _ = _get(
        f"{live_server.base_url}/api/locks/release",
        {"Origin": "http://allowed.example", "Access-Control-Request-Method": "POST"},
        method="OPTIONS",
    )
    assert status == 204
    assert "POST" in headers.get("Access-Control-Allow-Methods", "")
    assert "Content-Type" in headers.get("Access-Control-Allow-Headers", "")


def test_post_quarantine_promote_rejects_cross_project_event(live_server: Any, tmp_path: Path) -> None:
    other_project = tmp_path / "other_project"
    other_project.mkdir()
    other_session = live_server.repository.create_session(str(other_project.resolve()), "other-agent")
    other_ev = live_server.repository.append_event(
        project_path=str(other_project.resolve()),
        session_id=other_session.id or 0,
        type="goal_set",
        source="test",
        payload=mark_quarantined({"description": "cross project poison"}),
    )

    query = urllib.parse.urlencode({"project": live_server.project_path})
    status, _, _ = _post(
        f"{live_server.base_url}/api/quarantine/promote?{query}",
        json.dumps({"event_id": other_ev.id}).encode("utf-8"),
        {"Authorization": "Bearer test-token", "Content-Type": "application/json"},
    )
    assert status == 404
