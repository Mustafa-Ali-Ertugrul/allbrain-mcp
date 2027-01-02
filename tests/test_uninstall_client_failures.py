"""Uninstall handles each client on its own, never lies about removal, and leaves no temp files."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import allbrain.install as installer
from allbrain.cli import main as cli_main

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "AppData" / "Roaming").mkdir(parents=True)
    (home / "AppData" / "Local").mkdir(parents=True)
    for key, value in {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    return home


def _project(tmp_path: Path, name: str = "proj") -> Path:
    project = tmp_path / name
    (project / ".git").mkdir(parents=True)
    return project


def _mcp_json(path: Path, container: str = "mcpServers") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {container: {"allbrain": {"command": "allbrain"}, "foreign": {"command": "keep"}}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _has_allbrain(path: Path) -> bool:
    return "allbrain" in path.read_text(encoding="utf-8")


def test_uninstall_continues_after_broken_settings_and_deletes_data(tmp_path: Path) -> None:
    project = _project(tmp_path, "proj with spaces")
    db_path = tmp_path / "db" / "brain.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"user database")
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    installer.install_hooks("cursor", project, db_path=tmp_path / "hooks.db", force=True)
    settings = project / ".claude" / "settings.json"
    broken = '{\n  // user comment\n  "theme": "dark"\n}\n'
    settings.write_text(broken, encoding="utf-8")
    cursor_mcp = project / ".cursor" / "mcp.json"
    vscode_mcp = project / ".vscode" / "mcp.json"
    _mcp_json(cursor_mcp)
    _mcp_json(vscode_mcp, "servers")

    result = runner.invoke(
        cli_main.app,
        ["uninstall", "--all", "--project", str(project), "--delete-data", "--yes", "--db-path", str(db_path)],
    )

    reaction = f"exit={result.exit_code}\noutput={result.output}\nstderr={result.stderr}"
    assert result.exit_code == 1, reaction
    assert settings.read_text(encoding="utf-8") == broken
    assert not _has_allbrain(cursor_mcp), reaction
    assert not _has_allbrain(vscode_mcp), reaction
    assert not (project / ".allbrain" / "hooks" / "cursor-hooks.json").exists(), reaction
    assert not db_path.exists(), reaction
    combined = result.output + result.stderr
    assert "claude" in combined and str(settings) in combined, reaction
    assert "invalid JSON" in combined, reaction
    assert "Removed AllBrain hooks" not in combined, reaction


def test_broken_mcp_json_still_removes_claude_hooks(tmp_path: Path) -> None:
    project = _project(tmp_path, "proj with spaces")
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    mcp_json = project / ".mcp.json"
    broken = "{ invalid json\n"
    mcp_json.write_text(broken, encoding="utf-8")
    settings = project / ".claude" / "settings.json"

    result = runner.invoke(cli_main.app, ["uninstall", "claude", "--project", str(project)])

    combined = result.output + result.stderr
    assert result.exit_code == 1, combined
    assert mcp_json.read_text(encoding="utf-8") == broken
    assert "allbrain hook" not in settings.read_text(encoding="utf-8")
    assert str(mcp_json) in combined
    assert "invalid JSON" in combined


def test_broken_codex_config_still_removes_hook_template(tmp_path: Path) -> None:
    project = _project(tmp_path)
    installer.install_hooks("codex", project, db_path=tmp_path / "hooks.db", force=True)
    config = project / ".codex" / "config.toml"
    broken = "[mcp_servers.allbrain\nbroken = \n"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(broken, encoding="utf-8")
    template = project / ".allbrain" / "hooks" / "codex-hooks.json"

    result = runner.invoke(cli_main.app, ["uninstall", "codex", "--project", str(project)])

    combined = result.output + result.stderr
    assert result.exit_code == 1, combined
    assert config.read_text(encoding="utf-8") == broken
    assert not template.exists()
    assert str(config) in combined
    assert "TOML" in combined


def test_readonly_mcp_json_still_removes_claude_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    mcp_json = project / ".mcp.json"
    _mcp_json(mcp_json)
    settings = project / ".claude" / "settings.json"
    real_write = installer.write_config_text

    def deny_mcp_json(path: Path, text: str) -> None:
        if path == mcp_json:
            raise PermissionError(13, "Permission denied", str(path))
        real_write(path, text)

    monkeypatch.setattr(installer, "write_config_text", deny_mcp_json)
    result = runner.invoke(cli_main.app, ["uninstall", "claude", "--project", str(project)])

    combined = result.output + result.stderr
    assert result.exit_code == 1, combined
    assert _has_allbrain(mcp_json)
    assert "allbrain hook" not in settings.read_text(encoding="utf-8")
    assert str(mcp_json) in combined
    assert "Permission" in combined or "denied" in combined


def test_uninstall_reports_each_failed_part_with_its_path(tmp_path: Path) -> None:
    project = _project(tmp_path)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    mcp_json = project / ".mcp.json"
    broken_mcp = "{ invalid json\n"
    mcp_json.write_text(broken_mcp, encoding="utf-8")
    settings = project / ".claude" / "settings.json"
    broken_settings = "{\n  // user comment\n}\n"
    settings.write_text(broken_settings, encoding="utf-8")

    result = runner.invoke(cli_main.app, ["uninstall", "claude", "--project", str(project)])

    combined = result.output + result.stderr
    assert result.exit_code == 1, combined
    assert mcp_json.read_text(encoding="utf-8") == broken_mcp
    assert settings.read_text(encoding="utf-8") == broken_settings
    assert str(mcp_json) in combined
    assert str(settings) in combined
    assert combined.count("invalid JSON") >= 2


def test_uninstall_readonly_settings_reports_failure_and_cleans_temp(tmp_path: Path) -> None:
    project = _project(tmp_path)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    installer.install_hooks("cursor", project, db_path=tmp_path / "hooks.db", force=True)
    settings = project / ".claude" / "settings.json"
    before = settings.read_text(encoding="utf-8")
    settings.with_name("settings.json.bak").unlink(missing_ok=True)
    cursor_mcp = project / ".cursor" / "mcp.json"
    _mcp_json(cursor_mcp)
    os.chmod(settings, stat.S_IREAD)
    try:
        result = runner.invoke(cli_main.app, ["uninstall", "--all", "--project", str(project)])
        combined = result.output + result.stderr
        assert list((project / ".claude").glob("*.tmp")) == []
        assert not _has_allbrain(cursor_mcp), combined
        assert not (project / ".allbrain" / "hooks" / "cursor-hooks.json").exists(), combined
        if os.name == "nt":
            assert result.exit_code == 1, combined
            assert "Removed AllBrain hooks" not in combined
            assert str(settings) in combined
            assert "Permission" in combined or "denied" in combined
            assert settings.read_text(encoding="utf-8") == before
        else:
            assert result.exit_code == 0, combined
            assert "Removed AllBrain hooks" in combined
    finally:
        for path in (project / ".claude").glob("*"):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def test_uninstall_hooks_prints_removed_only_after_successful_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    capsys.readouterr()

    def fail_write(path: Path, _text: str) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(installer, "write_config_text", fail_write)
    with pytest.raises(PermissionError):
        installer.uninstall_hooks("claude", project)
    output = capsys.readouterr().out
    assert "Removed AllBrain hooks" not in output
    assert "Updated" not in output
    assert (project / ".claude" / "settings.json").exists()


def test_uninstall_template_prints_removed_only_after_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path)
    installer.install_hooks("cursor", project, db_path=tmp_path / "hooks.db", force=True)
    capsys.readouterr()
    original_unlink = Path.unlink

    def fail_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == "cursor-hooks.json":
            raise PermissionError(13, "Permission denied", str(path))
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    with pytest.raises(PermissionError):
        installer.uninstall_hooks("cursor", project)
    assert "Removed AllBrain hook template" not in capsys.readouterr().out


def test_install_hooks_cleans_temporary_file_when_settings_are_read_only(tmp_path: Path) -> None:
    project = _project(tmp_path)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    settings = project / ".claude" / "settings.json"
    before = settings.read_text(encoding="utf-8")
    os.chmod(settings, stat.S_IREAD)
    try:
        if os.name == "nt":
            with pytest.raises(SystemExit) as exc_info:
                installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
            assert "Cannot safely write config at" in str(exc_info.value)
            assert str(settings) in str(exc_info.value)
            assert settings.read_text(encoding="utf-8") == before
        else:
            installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
        assert list((project / ".claude").glob("*.tmp")) == []
    finally:
        for path in (project / ".claude").glob("*"):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
