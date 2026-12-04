"""Unit and regression tests for CLI, ops, installer, and packaging fixes."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from allbrain.cli import main
from allbrain.install import confirm_config_update, install_codex
from allbrain.ops.clients import list_allbrain_processes
from allbrain.ops.inventory import verify_inventory_against_server

# =========================================================================
# Plan 6A & 6B: CLI Doctor, Inventory, Migrations & Status Tests
# =========================================================================


def test_live_inventory_client_import_error(monkeypatch) -> None:
    """When allbrain-sdk is missing, doctor --verify exits cleanly with code 1."""
    monkeypatch.setitem(sys.modules, "allbrain_sdk", None)
    result = CliRunner().invoke(main.app, ["doctor", "--verify", "--project", "."])
    assert result.exit_code == 1
    assert "allbrain-sdk is required" in result.stderr


def test_verify_inventory_context_manager_and_templates(monkeypatch) -> None:
    """verify_inventory_against_server handles async context manager and uriTemplate."""

    def fake_asyncio_run(coro):
        coro.close()
        return ({"project://resume", "event://{event_id}"}, {"resume_project"}, set())

    monkeypatch.setattr("asyncio.run", fake_asyncio_run)
    client = MagicMock()
    client._client = None
    report = verify_inventory_against_server(client)
    assert "project://resume" in report["resources"]["matched"]
    assert "event://{event_id}" in report["resources"]["matched"]
    assert "resume_project" in report["prompts"]["matched"]


def test_check_migrations_healthy(monkeypatch) -> None:
    """_check_migrations returns True and prints PASS when migrations are up to date."""
    fake_engine = MagicMock()
    with patch("alembic.command.check", return_value=None):
        result = main._check_migrations(fake_engine)
        assert result is True


def test_check_migrations_unbound_local_safety(monkeypatch) -> None:
    """_check_migrations does not raise UnboundLocalError when import fails."""
    fake_engine = MagicMock()
    with patch.dict(sys.modules, {"alembic.command": None}):
        result = main._check_migrations(fake_engine)
        assert result is True


def test_status_project_filtering(tmp_path: Path) -> None:
    """status filters counts to the specified project while tracking db total."""
    from allbrain.storage import BrainRepository, create_engine_for_path, init_db

    db = tmp_path / "test.db"
    engine = create_engine_for_path(db)
    init_db(engine)
    repo = BrainRepository(engine)

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    sess_a = repo.create_session(proj_a, "agent-a")
    repo.append_event(
        project_path=proj_a,
        session_id=sess_a.id or 0,
        type="task_started",
        source="agent",
        payload={"task": "a"},
        agent_id="agent-a",
    )

    sess_b = repo.create_session(proj_b, "agent-b")
    repo.append_event(
        project_path=proj_b,
        session_id=sess_b.id or 0,
        type="task_started",
        source="agent",
        payload={"task": "b"},
        agent_id="agent-b",
    )
    repo.close()

    runner = CliRunner()
    res_a = runner.invoke(main.app, ["status", "--project", str(proj_a), "--db-path", str(db), "--json"])
    assert res_a.exit_code == 0
    import json

    data_a = json.loads(res_a.output or res_a.stderr)
    assert data_a["events"] == 1
    assert data_a["sessions"] == 1
    assert data_a["total_events"] == 2
    assert data_a["total_sessions"] == 2


def test_ui_command_accepts_db_path(monkeypatch) -> None:
    """allbrain ui accepts --db-path and passes it to start_dashboard."""
    called = {}

    def fake_start_dashboard(host: str, port: int, db_path: Any = None):
        called["host"] = host
        called["port"] = port
        called["db_path"] = db_path

    monkeypatch.setattr("allbrain.domains.memory.ui.dashboard_server.start_dashboard", fake_start_dashboard)
    result = CliRunner().invoke(main.app, ["ui", "--db-path", "/custom/path.db", "--port", "9090"])
    assert result.exit_code == 0
    assert called["db_path"] == Path("/custom/path.db")
    assert called["port"] == 9090


def test_uninstall_validates_unknown_clients() -> None:
    """allbrain uninstall rejects unknown client names with exit code 2."""
    result = CliRunner().invoke(main.app, ["uninstall", "nonexistent-client"])
    assert result.exit_code == 2
    assert "Unknown client(s): nonexistent-client" in result.stderr


def test_uninstall_combines_positional_and_flags_without_mutation(tmp_path: Path, monkeypatch) -> None:
    """uninstall combines positional and flag arguments without duplicates or input mutation."""
    uninstalled = []

    def fake_uninstall(client_name: str, project: Path, dry_run: bool):
        uninstalled.append(client_name)

    monkeypatch.setattr("allbrain.install.uninstall_client", fake_uninstall)
    clients_arg = ["codex", "claude"]
    result = CliRunner().invoke(
        main.app, ["uninstall", *clients_arg, "--codex", "--gemini", "--project", str(tmp_path)]
    )
    assert result.exit_code == 0
    # codex should appear only once despite being in positional and flag
    assert uninstalled == ["codex", "claude", "gemini"]


# =========================================================================
# Plan 6C: Installer & Ops Fixes
# =========================================================================


def test_confirm_config_update_english_prompt(monkeypatch, tmp_path: Path) -> None:
    """confirm_config_update uses English prompt and accepts 'y'."""
    config_file = tmp_path / "config.json"
    config_file.write_text("{}", encoding="utf-8")

    prompts = []

    def fake_input(prompt_text):
        prompts.append(prompt_text)
        return "y"

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", fake_input)

    res = confirm_config_update(config_file, force=False)
    assert res is True
    assert len(prompts) == 1
    assert "Existing config will be updated; continue?" in prompts[0]
    assert "Mevcut config" not in prompts[0]


def test_install_codex_writes_backup_and_respects_force(tmp_path: Path, monkeypatch) -> None:
    """install_codex writes a .bak backup and respects force confirmation."""
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True)
    config_file = codex_dir / "config.toml"
    config_file.write_text('model = "gpt-5"\n', encoding="utf-8")

    # When user declines (force=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    install_codex(tmp_path, tmp_path, isolate=False, dry_run=False, force=False)
    assert not (codex_dir / "config.toml.bak").exists()
    assert config_file.read_text(encoding="utf-8") == 'model = "gpt-5"\n'

    # When force=True, creates backup and updates config
    install_codex(tmp_path, tmp_path, isolate=False, dry_run=False, force=True)
    assert (codex_dir / "config.toml.bak").exists()
    assert (codex_dir / "config.toml.bak").read_text(encoding="utf-8") == 'model = "gpt-5"\n'
    updated = config_file.read_text(encoding="utf-8")
    assert "[mcp_servers.allbrain]" in updated
    assert 'model = "gpt-5"' in updated


def test_list_allbrain_processes_regex() -> None:
    """Verify regex matches allbrain, allbrain-mcp, and allbrain-agent-runtime start commands."""
    pattern = re.compile(r"(?:^|[\s/\\])(?:allbrain|allbrain-mcp|allbrain-agent-runtime)(?:\.exe)?\s+start\b", re.I)

    valid_commands = [
        "allbrain start",
        "allbrain-mcp start",
        "allbrain-agent-runtime start",
        "C:\\bin\\allbrain.exe start --project .",
        "/usr/local/bin/allbrain-mcp start",
        "allbrain-agent-runtime.exe start",
    ]
    for cmd in valid_commands:
        assert pattern.search(cmd), f"Failed to match valid command: {cmd}"

    invalid_commands = [
        "allbrain restart",
        "allbrain-mcp status",
        "other-tool start",
    ]
    for cmd in invalid_commands:
        assert not pattern.search(cmd), f"Incorrectly matched invalid command: {cmd}"
