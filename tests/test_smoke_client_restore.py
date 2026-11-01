"""The client smoke test must leave real client configs as it found them."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest


def _smoke_module():
    script = Path(__file__).parents[1] / "scripts" / "smoke_client.py"
    spec = importlib.util.spec_from_file_location("smoke_client", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_smoke_restores_global_client_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    smoke = _smoke_module()
    appdata = tmp_path / "appdata"
    config = appdata / "Claude" / "claude_desktop_config.json"
    backup = config.with_name(config.name + ".bak")
    config.parent.mkdir(parents=True)
    original = b'{"mcpServers": {"other": {"command": "x"}}}\n'
    config.write_bytes(original)
    monkeypatch.setenv("APPDATA", str(appdata))
    commands: list[list[str]] = []

    def fake_install(command: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        backup.write_bytes(original)
        config.write_text('{"mcpServers": {"allbrain": {"command": "uv"}}}', encoding="utf-8")
        return subprocess.CompletedProcess(command, 1, "", "")

    monkeypatch.setattr(smoke.subprocess, "run", fake_install)
    project = tmp_path / "project"
    project.mkdir()

    results = smoke.run_smoke_test("claude-desktop", target_project=project)

    assert results["install"] == "FAIL"
    assert config.read_bytes() == original
    assert not backup.exists()
    install_command = commands[0]
    assert install_command[install_command.index("--db-path") + 1] == str(project / "allbrain.db")


def test_snapshot_excludes_codex_user_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    smoke = _smoke_module()
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    snapshot = smoke._snapshot_client_configs("codex", tmp_path / "project")

    assert home / ".codex" / "config.toml" not in snapshot


def test_snapshot_captures_claude_hash_file(tmp_path: Path) -> None:
    smoke = _smoke_module()
    hashed = tmp_path / ".allbrain" / "mcp.json.sha256"
    hashed.parent.mkdir()
    hashed.write_bytes(b"old-hash")

    snapshot = smoke._snapshot_client_configs("claude", tmp_path)
    hashed.write_bytes(b"new-hash")
    smoke._restore_client_configs(snapshot)

    assert hashed.read_bytes() == b"old-hash"


def test_smoke_restores_config_when_install_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    smoke = _smoke_module()
    monkeypatch.setenv("APPDATA", str(tmp_path))
    config = tmp_path / "Claude" / "claude_desktop_config.json"
    config.parent.mkdir()
    config.write_bytes(b"original")

    def failing_install(*args, **kwargs):
        config.write_bytes(b"changed")
        raise RuntimeError("install interrupted")

    monkeypatch.setattr(smoke.subprocess, "run", failing_install)

    with pytest.raises(RuntimeError, match="install interrupted"):
        smoke.run_smoke_test("claude-desktop", target_project=tmp_path)

    assert config.read_bytes() == b"original"
