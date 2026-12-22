"""Dashboard counters must be scoped to the selected project."""

from __future__ import annotations

import http.client
import io
import json
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session as DbSession
from uuid6 import uuid7

from allbrain.domains.memory.ui.dashboard_server import _HTML_PAGE, DashboardHandler
from allbrain.models.entities import QueueItemRecord
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


class _InMemorySocket:
    def __init__(self, payload: bytes = b"") -> None:
        self._rfile = io.BytesIO(payload)
        self.sent = bytearray()

    def makefile(self, mode: str = "rb", buffering: int = -1) -> io.BytesIO:
        _ = (mode, buffering)
        return self._rfile

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _dispatch(
    method: str,
    target: str,
    *,
    token: str | None = "dash-token",
) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {"Host": "127.0.0.1"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    lines = [f"{method} {target} HTTP/1.1"]
    lines.extend(f"{k}: {v}" for k, v in headers.items())
    sock = _InMemorySocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
    server = SimpleNamespace(server_name="127.0.0.1", server_port=80)
    DashboardHandler(sock, ("127.0.0.1", 0), server)  # type: ignore[arg-type]
    resp = http.client.HTTPResponse(_InMemorySocket(bytes(sock.sent)), method=method)  # type: ignore[arg-type]
    resp.begin()
    raw_resp = resp.read()
    return resp.status, json.loads(raw_resp.decode("utf-8"))


def _queue_item(project_id: int | None, key: str, state: str) -> QueueItemRecord:
    return QueueItemRecord(
        id=str(uuid7()),
        project_id=project_id,
        idempotency_key=key,
        workflow_id=f"wf-{key}",
        task_id=f"task-{key}",
        node_id="node-1",
        agent_id="agent-x",
        state=state,
        payload_json="{}",
    )


@pytest.fixture
def scoped_dashboard(tmp_path: Path) -> Any:
    db_file = tmp_path / "dash.db"
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    session_a1 = repo.create_session(proj_a, "agent-a")
    repo.create_session(proj_a, "agent-a2")
    for idx in range(3):
        repo.append_event(
            project_path=proj_a,
            session_id=session_a1.id or 0,
            type="goal_set",
            source="test",
            agent_id="agent-a",
            payload={"description": f"project a event {idx}"},
        )

    session_b1 = repo.create_session(proj_b, "agent-b")
    for idx in range(5):
        repo.append_event(
            project_path=proj_b,
            session_id=session_b1.id or 0,
            type="goal_set",
            source="test",
            agent_id="agent-b",
            payload={"description": f"project b event {idx}"},
        )

    project_a = repo.get_project_by_path(proj_a)
    project_b = repo.get_project_by_path(proj_b)
    assert project_a is not None and project_a.id is not None
    assert project_b is not None and project_b.id is not None
    with DbSession(engine) as db:
        db.add_all(
            [
                _queue_item(project_a.id, "a-queued-1", "queued"),
                _queue_item(project_a.id, "a-queued-2", "queued"),
                _queue_item(project_a.id, "a-completed-1", "completed"),
                _queue_item(project_b.id, "b-queued-1", "queued"),
                _queue_item(project_b.id, "b-failed-1", "failed"),
                _queue_item(project_b.id, "b-failed-2", "failed"),
                _queue_item(None, "legacy-queued-1", "queued"),
            ]
        )
        db.commit()

    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    DashboardHandler.repo = repo
    DashboardHandler.auth_token = "dash-token"
    DashboardHandler.allowed_origins = {"http://allowed.example"}
    DashboardHandler.db_path = db_file
    try:
        yield SimpleNamespace(
            repo=repo,
            proj_a=str(proj_a.resolve()),
            proj_b=str(proj_b.resolve()),
        )
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
        repo.close()


def test_overview_counts_only_selected_project(scoped_dashboard: Any) -> None:
    query_a = urllib.parse.urlencode({"project": scoped_dashboard.proj_a})
    status, overview_a = _dispatch("GET", f"/api/overview?{query_a}")
    assert status == 200
    assert overview_a["project"] == scoped_dashboard.proj_a
    assert overview_a["event_count"] == 3
    assert overview_a["session_count"] == 2

    query_b = urllib.parse.urlencode({"project": scoped_dashboard.proj_b})
    status, overview_b = _dispatch("GET", f"/api/overview?{query_b}")
    assert status == 200
    assert overview_b["project"] == scoped_dashboard.proj_b
    assert overview_b["event_count"] == 5
    assert overview_b["session_count"] == 1


def test_overview_unknown_project_counts_zero(scoped_dashboard: Any, tmp_path: Path) -> None:
    unknown = str((tmp_path / "unknown_project").resolve())
    query = urllib.parse.urlencode({"project": unknown})
    status, overview = _dispatch("GET", f"/api/overview?{query}")
    assert status == 200
    assert overview["event_count"] == 0
    assert overview["session_count"] == 0


def test_queue_counts_only_selected_project(scoped_dashboard: Any) -> None:
    query_a = urllib.parse.urlencode({"project": scoped_dashboard.proj_a})
    status, tasks_a = _dispatch("GET", f"/api/tasks?{query_a}")
    assert status == 200
    assert tasks_a["queue_counts"] == {"completed": 1, "queued": 2}

    query_b = urllib.parse.urlencode({"project": scoped_dashboard.proj_b})
    status, tasks_b = _dispatch("GET", f"/api/tasks?{query_b}")
    assert status == 200
    assert tasks_b["queue_counts"] == {"failed": 2, "queued": 1}


def test_overview_db_size_is_file_level(scoped_dashboard: Any) -> None:
    query_a = urllib.parse.urlencode({"project": scoped_dashboard.proj_a})
    status, overview_a = _dispatch("GET", f"/api/overview?{query_a}")
    assert status == 200
    assert isinstance(overview_a["db_size_mb"], float)
    assert overview_a["db_file_size_mb"] == overview_a["db_size_mb"]
    assert "DB file size (all projects)" in _HTML_PAGE


def test_overview_no_project_resolved_reports_zero_counts(tmp_path: Path) -> None:
    db_file = tmp_path / "empty.db"
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    DashboardHandler.repo = repo
    DashboardHandler.auth_token = "dash-token"
    DashboardHandler.allowed_origins = set()
    DashboardHandler.db_path = db_file
    try:
        status, overview = _dispatch("GET", "/api/overview")
        assert status == 200
        assert overview["project"] is None
        assert overview["event_count"] == 0
        assert overview["session_count"] == 0
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
        repo.close()
