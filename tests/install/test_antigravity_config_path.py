from __future__ import annotations

import json
from pathlib import Path

import pytest

import allbrain.install as installer
from allbrain.ops import clients


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    return home


def test_client_config_locations_antigravity_lists_active_and_legacy(isolated_home: Path, tmp_path: Path) -> None:
    locations = clients.client_config_locations("antigravity", tmp_path)
    assert locations == [
        (isolated_home / ".gemini" / "config" / "mcp_config.json", "mcpServers"),
        (isolated_home / ".gemini" / "antigravity" / "mcp_config.json", "mcpServers"),
    ]


def test_install_client_antigravity_writes_new_gemini_config_path(isolated_home: Path, tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    db_path = tmp_path / "test.db"

    installer.install_client(
        "antigravity",
        tmp_path,
        project,
        isolate=False,
        dry_run=False,
        force=True,
        db_path=db_path,
    )

    active = isolated_home / ".gemini" / "config" / "mcp_config.json"
    legacy = isolated_home / ".gemini" / "antigravity" / "mcp_config.json"
    assert active.is_file()
    assert not legacy.exists()

    data = json.loads(active.read_text(encoding="utf-8"))
    assert "allbrain" in data["mcpServers"]
    assert "--agent" in data["mcpServers"]["allbrain"]["args"]


def test_uninstall_client_antigravity_cleans_active_and_legacy(isolated_home: Path, tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    active = isolated_home / ".gemini" / "config" / "mcp_config.json"
    legacy = isolated_home / ".gemini" / "antigravity" / "mcp_config.json"

    for path in (active, legacy):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "allbrain": {"command": "uv", "args": ["run", "allbrain", "start"]},
                        "other": {"command": "other", "args": []},
                    }
                }
            ),
            encoding="utf-8",
        )

    removed = installer.uninstall_client("antigravity", project, dry_run=False, force=True)
    assert removed is True

    active_data = json.loads(active.read_text(encoding="utf-8"))
    legacy_data = json.loads(legacy.read_text(encoding="utf-8"))
    assert "allbrain" not in active_data["mcpServers"]
    assert "other" in active_data["mcpServers"]
    assert "allbrain" not in legacy_data["mcpServers"]
    assert "other" in legacy_data["mcpServers"]


def test_uninstall_client_antigravity_cleans_legacy_only(isolated_home: Path, tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    legacy = isolated_home / ".gemini" / "antigravity" / "mcp_config.json"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "uv", "args": []}}}),
        encoding="utf-8",
    )

    removed = installer.uninstall_client("antigravity", project, dry_run=False, force=True)
    assert removed is True
    legacy_data = json.loads(legacy.read_text(encoding="utf-8"))
    assert "mcpServers" not in legacy_data


def test_uninstall_client_antigravity_returns_false_when_nothing_present(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    assert installer.uninstall_client("antigravity", project, dry_run=False, force=True) is False
