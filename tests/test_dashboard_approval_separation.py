from __future__ import annotations

import http.client
import io
import json
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import SQLAlchemyError

from allbrain.domains.memory.ui.dashboard_server import DashboardHandler
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

_DASHBOARD_TOKEN = "dash-token"


class _InMemorySocket:
    def __init__(self, payload: bytes = b"") -> None:
        self._rfile = io.BytesIO(payload)
        self.sent = bytearray()

    def makefile(self, mode: str = "rb", buffering: int = -1) -> io.BytesIO:
        _ = (mode, buffering)
        return self._rfile

    def sendall(self, data: bytes) -> None:
        self.sent.extend(data)


def _decide(
    project_path: str,
    body: dict[str, Any],
    *,
    token: str = _DASHBOARD_TOKEN,
) -> tuple[int, dict[str, Any]]:
    query = urllib.parse.urlencode({"project": project_path})
    raw_body = json.dumps(body).encode("utf-8")
    headers = {
        "Host": "127.0.0.1",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Content-Length": str(len(raw_body)),
    }
    lines = [f"POST /api/approvals/decide?{query} HTTP/1.1"]
    lines.extend(f"{key}: {value}" for key, value in headers.items())
    sock = _InMemorySocket(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + raw_body)
    server = SimpleNamespace(server_name="127.0.0.1", server_port=80)
    DashboardHandler(sock, ("127.0.0.1", 0), server)  # type: ignore[arg-type]
    response = http.client.HTTPResponse(_InMemorySocket(bytes(sock.sent)), method="POST")  # type: ignore[arg-type]
    response.begin()
    return response.status, json.loads(response.read().decode("utf-8"))


@pytest.fixture
def dashboard(tmp_path: Path) -> Any:
    engine = create_engine_for_path(tmp_path / "dashboard.db")
    init_db(engine)
    repo = BrainRepository(engine)
    project = tmp_path / "project"
    project.mkdir()
    old_repo = DashboardHandler.repo
    old_token = DashboardHandler.auth_token
    old_origins = DashboardHandler.allowed_origins
    old_db_path = DashboardHandler.db_path
    DashboardHandler.repo = repo
    DashboardHandler.auth_token = _DASHBOARD_TOKEN
    DashboardHandler.allowed_origins = set()
    DashboardHandler.db_path = tmp_path / "dashboard.db"
    try:
        yield SimpleNamespace(repo=repo, project_path=str(project.resolve()))
    finally:
        DashboardHandler.repo = old_repo
        DashboardHandler.auth_token = old_token
        DashboardHandler.allowed_origins = old_origins
        DashboardHandler.db_path = old_db_path
        repo.close()


def _create_approval(dashboard: Any, requested_by: str) -> dict[str, Any]:
    return dashboard.repo.collab.create_approval(
        dashboard.project_path,
        requested_by=requested_by,
        action="deploy",
        summary="Deploy the next release",
    )


def _record_dashboard_identity(dashboard: Any) -> str:
    approval = _create_approval(dashboard, "identity-probe")
    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved"},
    )
    assert status == 200
    return payload["approval"]["decided_by"]


def test_dashboard_rejects_legacy_self_approval_with_spoofed_decider(dashboard: Any) -> None:
    approval = _create_approval(dashboard, "dashboard")

    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved", "decided_by": "spoofed-agent"},
    )

    assert status == 409
    assert payload["error"] == (
        "approval requested by the legacy dashboard identity must be decided by an agent, not by the dashboard"
    )
    assert dashboard.repo.collab.list_approvals(dashboard.project_path)[0]["status"] == "pending"

    resolved = dashboard.repo.collab.resolve_approval(
        dashboard.project_path,
        approval_id=approval["id"],
        decision="approved",
        decided_by="agent-a",
    )
    assert resolved is not None
    assert resolved["status"] == "approved"
    assert resolved["decided_by"] == "agent-a"


def test_dashboard_rejects_token_identity_self_approval_with_spoofed_decider(dashboard: Any) -> None:
    dashboard_identity = _record_dashboard_identity(dashboard)
    approval = _create_approval(dashboard, dashboard_identity)

    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved", "decided_by": "spoofed-agent"},
    )

    assert status == 400
    assert "cannot resolve their own approval request" in payload["error"]
    assert dashboard.repo.collab.list_approvals(dashboard.project_path)[0]["status"] == "pending"


def test_dashboard_approves_other_agents_with_stable_honest_identity(dashboard: Any) -> None:
    first = _create_approval(dashboard, "agent-a")
    second = _create_approval(dashboard, "agent-b")

    first_status, first_payload = _decide(
        dashboard.project_path,
        {"approval_id": first["id"], "decision": "approved", "decided_by": "pretended-human"},
    )
    second_status, second_payload = _decide(
        dashboard.project_path,
        {"approval_id": second["id"], "decision": "approved", "decided_by": "pretended-human"},
    )

    assert first_status == 200
    assert second_status == 200
    assert first_payload["ok"] is True
    assert second_payload["ok"] is True
    first_identity = first_payload["approval"]["decided_by"]
    assert first_identity.startswith("dashboard:")
    assert first_identity == second_payload["approval"]["decided_by"]
    assert first_payload["approval"]["requested_by"] == "agent-a"
    assert second_payload["approval"]["requested_by"] == "agent-b"
    assert _DASHBOARD_TOKEN not in json.dumps(first_payload)
    assert _DASHBOARD_TOKEN not in json.dumps(second_payload)


def test_dashboard_unknown_approval_returns_not_found(dashboard: Any) -> None:
    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": "missing-approval", "decision": "approved"},
    )

    assert status == 404
    assert payload["error"] == "approval not found"


def test_dashboard_rejects_already_decided_approval(dashboard: Any) -> None:
    approval = _create_approval(dashboard, "agent-a")
    first_status, _ = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved"},
    )
    assert first_status == 200

    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "rejected"},
    )

    assert status == 400
    assert "already approved" in payload["error"]
    assert dashboard.repo.collab.list_approvals(dashboard.project_path)[0]["status"] == "approved"


def test_dashboard_identity_rotation_does_not_allow_cross_dashboard_approval(dashboard: Any) -> None:
    old_dashboard_identity = _record_dashboard_identity(dashboard)
    approval = _create_approval(dashboard, old_dashboard_identity)
    rotated_token = "rotated-dash-token"
    DashboardHandler.auth_token = rotated_token

    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved"},
        token=rotated_token,
    )

    assert status == 400
    assert "cannot resolve their own approval request" in payload["error"]
    assert dashboard.repo.collab.list_approvals(dashboard.project_path)[0]["status"] == "pending"
    assert rotated_token not in json.dumps(payload)


def test_dashboard_requester_lookup_database_error_returns_json_500(dashboard: Any, monkeypatch: Any) -> None:
    approval = _create_approval(dashboard, "agent-a")

    def fail_lookup(*args: Any, **kwargs: Any) -> bool:
        raise SQLAlchemyError("sensitive lookup failure")

    monkeypatch.setattr(DashboardHandler, "_is_legacy_dashboard_approval", fail_lookup)

    status, payload = _decide(
        dashboard.project_path,
        {"approval_id": approval["id"], "decision": "approved"},
    )

    assert status == 500
    assert payload == {"error": "approval requester lookup failed"}
    assert "sensitive lookup failure" not in json.dumps(payload)
    assert _DASHBOARD_TOKEN not in json.dumps(payload)
