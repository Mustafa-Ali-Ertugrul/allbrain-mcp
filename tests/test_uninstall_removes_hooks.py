"""Uninstall removes AllBrain hooks and hook templates without touching anything else."""

from __future__ import annotations

import json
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


def _settings(project: Path) -> dict[str, Any]:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))


def _write_settings(project: Path, data: dict[str, Any]) -> Path:
    path = project / ".claude" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _allbrain_commands(project: Path) -> list[str]:
    text = (
        (project / ".claude" / "settings.json").read_text(encoding="utf-8")
        if (project / ".claude" / "settings.json").exists()
        else ""
    )
    return [line for line in text.splitlines() if "allbrain hook " in line]


def test_install_hooks_then_uninstall_restores_earlier_settings_with_foreign_hooks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    foreign_bash = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-pretool"}]}
    shared_foreign = {
        "matcher": "Edit",
        "hooks": [
            {"type": "command", "command": "python scripts/guard.py"},
            {"type": "command", "command": "echo second-guard"},
        ],
    }
    foreign_start = {"hooks": [{"type": "command", "command": "echo keep-session"}]}
    earlier = {
        "permissions": {"allow": ["Bash(ls)"]},
        "theme": "dark",
        "hooks": {
            "PreToolUse": [foreign_bash, shared_foreign],
            "SessionStart": [foreign_start],
        },
    }
    settings_path = _write_settings(project, earlier)
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    assert _allbrain_commands(project)

    removed = installer.uninstall_client("claude", project, dry_run=False)

    assert removed is True
    assert _settings(project) == earlier
    assert settings_path.with_name("settings.json.bak").exists()
    output = capsys.readouterr().out
    assert "Removed AllBrain hooks" in output
    assert "SessionStart" in output and "SessionEnd" in output
    assert str(settings_path) in output


def test_uninstall_removes_old_commands_and_keeps_shared_matcher_group(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    guard = {"type": "command", "command": "python scripts/my_user_guard.py"}
    foreign_bash = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep"}]}
    old_shared = {
        "matcher": "Edit",
        "hooks": [{"type": "command", "command": "allbrain hook pre-edit --db-path /old.db"}, guard],
    }
    old = {
        "hooks": {
            "SessionStart": [
                {"hooks": [{"type": "command", "command": "allbrain hook session-start --db-path /old.db"}]}
            ],
            "PreToolUse": [foreign_bash, old_shared],
            "PostToolUse": [
                {
                    "matcher": "Edit|Write|MultiEdit|Bash",
                    "hooks": [{"type": "command", "command": "allbrain hook post-tool --db-path /old.db"}],
                }
            ],
            "Stop": [{"hooks": [{"type": "command", "command": "allbrain hook stop"}]}],
            "SessionEnd": [{"hooks": [{"type": "command", "command": "echo keep-end"}]}],
        }
    }
    _write_settings(project, old)

    assert installer.uninstall_hooks("claude", project) is True

    hooks = _settings(project)["hooks"]
    assert hooks == {
        "PreToolUse": [foreign_bash, {"matcher": "Edit", "hooks": [guard]}],
        "SessionEnd": [{"hooks": [{"type": "command", "command": "echo keep-end"}]}],
    }
    assert "/old.db" not in _settings(project).__str__()


def test_uninstall_twice_and_only_allbrain_templates_are_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    installer.install_hooks("cursor", project, db_path=tmp_path / "hooks.db")
    installer.install_hooks("codex", project, db_path=tmp_path / "hooks.db")
    data_dir = project / ".allbrain"
    (data_dir / "memories").mkdir(parents=True, exist_ok=True)
    (data_dir / "allbrain.db").write_bytes(b"keep database")
    (data_dir / "memories" / "note.md").write_text("keep memory", encoding="utf-8")
    foreign_template = {"client": "codex", "note": "my own", "hooks": {"stop": "allbrain hook stop"}}
    foreign_path = data_dir / "hooks" / "foreign-hooks.json"
    foreign_path.write_text(json.dumps(foreign_template), encoding="utf-8")
    cursor_template = data_dir / "hooks" / "cursor-hooks.json"
    codex_template = data_dir / "hooks" / "codex-hooks.json"

    assert installer.uninstall_client("claude", project, dry_run=False) is True
    after_first = _settings(project)
    assert installer.uninstall_client("claude", project, dry_run=False) is False
    assert _settings(project) == after_first
    assert installer.uninstall_client("cursor", project, dry_run=False) is True
    assert not cursor_template.exists()
    assert cursor_template.with_name("cursor-hooks.json.bak").exists()
    assert codex_template.exists()
    assert installer.uninstall_client("cursor", project, dry_run=False) is False
    assert installer.uninstall_client("codex", project, dry_run=False) is True
    assert not codex_template.exists()
    assert codex_template.with_name("codex-hooks.json.bak").exists()
    assert installer.uninstall_client("codex", project, dry_run=False) is False
    assert foreign_path.exists()
    assert json.loads(foreign_path.read_text(encoding="utf-8")) == foreign_template
    assert (data_dir / "allbrain.db").read_bytes() == b"keep database"
    assert (data_dir / "memories" / "note.md").read_text(encoding="utf-8") == "keep memory"
    output = capsys.readouterr().out
    assert "Skipped" in output
    assert "cursor-hooks.json" in output
    assert "codex-hooks.json" in output


def test_uninstall_of_one_client_leaves_other_clients_hooks_alone(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    installer.install_hooks("cursor", project, db_path=tmp_path / "hooks.db")
    installer.install_hooks("codex", project, db_path=tmp_path / "hooks.db")
    cursor_template = project / ".allbrain" / "hooks" / "cursor-hooks.json"
    codex_template = project / ".allbrain" / "hooks" / "codex-hooks.json"
    cursor_before = cursor_template.read_text(encoding="utf-8")
    codex_before = codex_template.read_text(encoding="utf-8")
    mcp = project / ".mcp.json"
    mcp.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "uv"}, "foreign": {"command": "other"}}}),
        encoding="utf-8",
    )

    result = runner.invoke(cli_main.app, ["uninstall", "claude", "--project", str(project)])

    assert result.exit_code == 0, result.output
    assert not _allbrain_commands(project)
    assert cursor_template.read_text(encoding="utf-8") == cursor_before
    assert codex_template.read_text(encoding="utf-8") == codex_before
    assert json.loads(mcp.read_text(encoding="utf-8")) == {"mcpServers": {"foreign": {"command": "other"}}}
    assert "Removed AllBrain hooks" in result.output
    assert ".claude" in result.output

    second = runner.invoke(cli_main.app, ["uninstall", "cursor", "--project", str(project)])
    assert second.exit_code == 0, second.output
    assert not cursor_template.exists()
    assert codex_template.exists()
    assert json.loads(mcp.read_text(encoding="utf-8")) == {"mcpServers": {"foreign": {"command": "other"}}}


def test_uninstall_keeps_a_foreign_file_with_a_template_name(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    path = project / ".allbrain" / "hooks" / "codex-hooks.json"
    path.parent.mkdir(parents=True)
    foreign = {"client": "codex", "note": "my own", "hooks": {"stop": "allbrain hook stop"}}
    path.write_text(json.dumps(foreign), encoding="utf-8")

    assert installer.uninstall_hooks("codex", project) is False

    assert json.loads(path.read_text(encoding="utf-8")) == foreign


def test_uninstall_hook_dry_run_changes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    installer.install_hooks("claude", project, db_path=tmp_path / "hooks.db", force=True)
    installer.install_hooks("codex", project, db_path=tmp_path / "hooks.db")
    settings_path = project / ".claude" / "settings.json"
    settings_before = settings_path.read_text(encoding="utf-8")
    template = project / ".allbrain" / "hooks" / "codex-hooks.json"
    template_before = template.read_text(encoding="utf-8")
    settings_bak = settings_path.with_name("settings.json.bak")
    settings_bak.unlink(missing_ok=True)

    assert installer.uninstall_hooks("claude", project, dry_run=True) is True
    assert installer.uninstall_hooks("codex", project, dry_run=True) is True

    assert settings_path.read_text(encoding="utf-8") == settings_before
    assert template.read_text(encoding="utf-8") == template_before
    assert not settings_bak.exists()
    output = capsys.readouterr().out
    assert "Would remove" in output
