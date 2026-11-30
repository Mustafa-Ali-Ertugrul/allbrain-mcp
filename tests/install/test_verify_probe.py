"""Regression tests for ``allbrain verify`` and its MCP probe."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from typer.testing import CliRunner

import allbrain.install as installer
from allbrain.cli.main import app
from allbrain.install import allbrain_server, probe


def _result(payload: dict[str, Any], *, is_error: bool = False) -> SimpleNamespace:
    return SimpleNamespace(is_error=is_error, data=payload, content=[])


class _FakeClient:
    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        self.responses = responses

    async def list_tools(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.responses]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> SimpleNamespace:
        return _result(self.responses[name])


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def test_envelope_ok_rejects_tool_level_failure() -> None:
    assert probe.envelope_ok(_result({"ok": False, "error": "database locked"})) == (False, "database locked")
    assert probe.envelope_ok(_result({}, is_error=True))[0] is False
    assert probe.envelope_ok(_result(_ok({}))) == (True, "ok")


def test_readback_requires_the_saved_event_id() -> None:
    saved = _result(_ok({"id": "7"}))

    assert probe.readback_ok(saved, _result(_ok({"events": [{"id": "8"}]})))[0] is False
    assert probe.readback_ok(saved, _result(_ok({"events": []})))[0] is False
    assert probe.readback_ok(saved, _result(_ok({"events": [{"id": "8"}, {"id": "7"}]})))[0] is True


def test_run_checks_fails_when_save_event_returns_ok_false() -> None:
    client = _FakeClient(
        {
            "save_event": {"ok": False, "error": "write rejected"},
            "list_events": _ok({"events": []}),
            "resume_project": _ok({}),
            "get_context_pack": _ok({}),
        }
    )

    results = {name: (ok, detail) for _, name, ok, detail in asyncio.run(probe.run_checks(client))}

    assert results["list_tools"][0] is True
    assert results["save_event"] == (False, "write rejected")
    assert results["list_events"][0] is False
    assert results["resume_project"][0] is True


def _seed_file_modified_events(database: Path, project: Path, count: int) -> None:
    from allbrain.storage import BrainRepository, create_engine_for_path, init_db

    engine = create_engine_for_path(database)
    try:
        init_db(engine)
        repository = BrainRepository(engine)
        session = repository.create_session(project, "seed")
        for index in range(count):
            repository.append_event(
                project_path=project,
                session_id=session.id or 0,
                type="file_modified",
                source="agent",
                payload={"n": index},
                agent_id="seed",
            )
    finally:
        engine.dispose()


def test_probe_reads_back_event_from_a_real_server(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    _seed_file_modified_events(tmp_path / "probe.db", project, 60)
    env = {key: value for key, value in os.environ.items() if "ALLOWED_PROJECT_ROOTS" in key}
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    server = {
        "command": sys.executable,
        "args": [
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(project),
            "--agent",
            "probe-test",
            "--db-path",
            str(tmp_path / "probe.db"),
        ],
        "cwd": str(project),
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", **env},
    }

    assert probe.main([json.dumps(server)]) == 0


def test_probe_reports_a_server_that_cannot_start(capfd) -> None:
    server = {"command": sys.executable, "args": ["-c", "raise SystemExit(3)"]}

    assert probe.main([json.dumps(server)]) == 1
    assert "probe error before any check ran" in capfd.readouterr().out


def test_probe_main_requires_one_argument(capsys) -> None:
    assert probe.main([]) == 2
    assert "usage" in capsys.readouterr().out


def test_readback_query_scopes_to_the_probe_session() -> None:
    assert probe.readback_query(_result(_ok({"id": "7", "session_id": 42}))) == {
        "type": "file_modified",
        "limit": 50,
        "session_id": 42,
    }
    assert "session_id" not in probe.readback_query(_result({"ok": False}))


def test_readback_tolerates_malformed_payloads() -> None:
    assert probe.readback_ok(_result({"ok": True, "data": ["x"]}), _result(_ok({"events": []})))[0] is False
    assert probe.readback_ok(_result(_ok({"id": "7"})), _result({"ok": True, "data": "oops"}))[0] is False


def test_verify_probes_the_configured_server_with_db_and_agent(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], check: bool) -> SimpleNamespace:
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(installer.subprocess, "run", fake_run)
    repo = tmp_path / "repo"
    project = tmp_path / "project"
    database = tmp_path / "custom.db"

    installer.verify(repo, project, agent="agent-x", db_path=database)

    command = calls[0]
    assert command[-3:-1] == ["-m", "allbrain.install.probe"]
    assert json.loads(command[-1]) == allbrain_server(repo, project, "agent-x", database)


def test_verify_raises_when_probe_fails(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(installer.subprocess, "run", lambda command, check: SimpleNamespace(returncode=1))

    try:
        installer.verify(tmp_path, tmp_path, db_path=tmp_path / "x.db")
    except SystemExit as exc:
        assert "VERIFY FAILED" in str(exc)
    else:
        raise AssertionError("verify must fail when the probe fails")


def test_cli_verify_passes_db_path_and_agent(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def fake_verify(repo: Path, project: Path, **kwargs: Any) -> None:
        captured.update(kwargs, project=project)

    monkeypatch.setattr(installer, "verify", fake_verify)
    database = tmp_path / "verify.db"

    result = CliRunner().invoke(
        app, ["verify", "--project", str(tmp_path), "--db-path", str(database), "--agent", "agent-y"]
    )

    assert result.exit_code == 0, result.output
    assert captured == {"agent": "agent-y", "db_path": database.resolve(), "project": tmp_path.resolve()}
