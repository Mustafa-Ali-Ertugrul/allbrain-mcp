"""Tests for `allbrain start --sandbox` via the real Typer CLI.

Proof: isolated CLI + real temp DB, no network/live DB writes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from allbrain.cli import main
from allbrain.cli.sandbox import SANDBOX_EVENT_TYPE, SANDBOX_SOURCE


@pytest.fixture(autouse=True)
def _fake_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed sandbox start is logged in the AllBrain home; keep that off the real one."""
    home = str(tmp_path_factory.mktemp("home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)


class _FakeServer:
    """Stand-in for the stdio MCP server so tests do not block on stdio."""

    def __init__(self, repo_holder: dict, project_path: Path) -> None:
        self.repo_holder = repo_holder
        self.project_path = project_path

    def run(self, transport: str, show_banner: bool) -> None:
        repo = self.repo_holder.get("repo")
        if repo is not None:
            events = repo.list_events(project_path=self.project_path, limit=10)
            assert any(e.source == SANDBOX_SOURCE for e in events), events
            assert any(e.type == SANDBOX_EVENT_TYPE for e in events), events


def _patch_server(monkeypatch, repo_holder: dict, project_path: Path) -> None:
    server = _FakeServer(repo_holder, project_path)
    monkeypatch.setattr(main, "create_mcp_server", lambda *args, **kwargs: server)
    monkeypatch.setattr(main, "reconcile_stale_sessions", lambda context: [])


def test_start_sandbox_conflicts_with_explicit_db_path(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        main.app,
        ["start", "--sandbox", "--project", str(tmp_path), "--db-path", str(tmp_path / "brain.db")],
    )
    assert result.exit_code == 2
    assert "--sandbox" in result.output
    assert "--db-path" in result.output


def test_start_sandbox_ignores_env_database_url(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ALLBRAIN_DATABASE_URL", "postgresql://user:pass@live.example.com:5432/live")

    repo_holder: dict = {}
    _patch_server(monkeypatch, repo_holder, tmp_path)

    import allbrain.cli.sandbox as sandbox_mod

    real = sandbox_mod.create_sandbox_engine

    def fake_create(project_path: Path):
        engine, repository, db_path = real(project_path)
        repo_holder["repo"] = repository
        repo_holder["db_path"] = db_path
        repo_holder["engine"] = engine
        return engine, repository, db_path

    monkeypatch.setattr(sandbox_mod, "create_sandbox_engine", fake_create)

    result = CliRunner().invoke(main.app, ["start", "--sandbox", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert repo_holder["engine"].dialect.name == "sqlite"

    # Cleanup proof: temp DB and sidecars removed after the run.
    db_path: Path = repo_holder["db_path"]
    assert not db_path.exists(), f"sandbox db not cleaned up: {db_path}"
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()


def test_start_sandbox_success_cleans_up(monkeypatch, tmp_path: Path) -> None:
    repo_holder: dict = {}
    _patch_server(monkeypatch, repo_holder, tmp_path)

    import allbrain.cli.sandbox as sandbox_mod

    real = sandbox_mod.create_sandbox_engine

    def fake_create(project_path: Path):
        engine, repository, db_path = real(project_path)
        repo_holder["repo"] = repository
        repo_holder["db_path"] = db_path
        repo_holder["engine"] = engine
        return engine, repository, db_path

    monkeypatch.setattr(sandbox_mod, "create_sandbox_engine", fake_create)

    result = CliRunner().invoke(main.app, ["start", "--sandbox", "--project", str(tmp_path)])

    assert result.exit_code == 0, result.output

    db_path: Path = repo_holder["db_path"]
    assert not db_path.exists(), f"sandbox db not cleaned up: {db_path}"
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert not db_path.parent.exists(), f"sandbox temp dir not cleaned up: {db_path.parent}"


def _tracking_create(repo_holder: dict):
    import allbrain.cli.sandbox as sandbox_mod

    real = sandbox_mod.create_sandbox_engine

    def fake_create(project_path: Path):
        engine, repository, db_path = real(project_path)
        repo_holder["repo"] = repository
        repo_holder["db_path"] = db_path
        repo_holder["engine"] = engine
        repo_holder["pool"] = engine.pool
        return engine, repository, db_path

    return fake_create


def test_start_sandbox_mcp_construction_failure_cleans_up(monkeypatch, tmp_path: Path) -> None:
    import allbrain.cli.sandbox as sandbox_mod

    repo_holder: dict = {}
    monkeypatch.setattr(sandbox_mod, "create_sandbox_engine", _tracking_create(repo_holder))
    monkeypatch.setattr(main, "reconcile_stale_sessions", lambda context: [])

    def failing_create_mcp_server(context, tool_profile) -> None:
        raise RuntimeError("mcp construction boom")

    monkeypatch.setattr(main, "create_mcp_server", failing_create_mcp_server)

    result = CliRunner().invoke(main.app, ["start", "--sandbox", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "AllBrain startup failed (RuntimeError at" in result.stderr

    db_path: Path = repo_holder["db_path"]
    assert not db_path.exists(), f"sandbox db not cleaned up: {db_path}"
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert not db_path.parent.exists(), f"sandbox temp dir not cleaned up: {db_path.parent}"
    assert repo_holder["engine"].pool is not repo_holder["pool"]


def test_start_sandbox_reconcile_failure_cleans_up(monkeypatch, tmp_path: Path) -> None:
    import allbrain.cli.sandbox as sandbox_mod

    repo_holder: dict = {}
    monkeypatch.setattr(sandbox_mod, "create_sandbox_engine", _tracking_create(repo_holder))
    _patch_server(monkeypatch, repo_holder, tmp_path)

    def failing_reconcile(context) -> None:
        raise RuntimeError("reconcile boom")

    monkeypatch.setattr(main, "reconcile_stale_sessions", failing_reconcile)

    result = CliRunner().invoke(main.app, ["start", "--sandbox", "--project", str(tmp_path)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "AllBrain startup failed (RuntimeError at" in result.stderr

    db_path: Path = repo_holder["db_path"]
    assert not db_path.exists(), f"sandbox db not cleaned up: {db_path}"
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert not db_path.parent.exists(), f"sandbox temp dir not cleaned up: {db_path.parent}"
    assert repo_holder["engine"].pool is not repo_holder["pool"]
