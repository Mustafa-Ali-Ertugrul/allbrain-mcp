"""``allbrain install --db-path`` keeps clients on one database and flags a split."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from allbrain.install import main as installer_main


@pytest.fixture
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    return home


def _db_arg(config: Path) -> str:
    args = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["allbrain"]["args"]
    return args[args.index("--db-path") + 1]


def _write_gemini(project: Path, database: Path) -> None:
    settings = project / ".gemini" / "settings.json"
    settings.parent.mkdir(parents=True)
    entry = {"command": "uv", "args": ["run", "allbrain", "start", "--db-path", str(database)]}
    settings.write_text(json.dumps({"mcpServers": {"allbrain": entry}}), encoding="utf-8")


@pytest.mark.usefixtures("isolated_home")
def test_install_db_path_overrides_shared_database(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "shared.db"

    installer_main(["claude", "gemini", "--project", str(project), "--db-path", str(database), "--force"])

    assert _db_arg(project / ".mcp.json") == str(database.resolve())
    assert _db_arg(project / ".gemini" / "settings.json") == str(database.resolve())


@pytest.mark.usefixtures("isolated_home")
def test_install_rejects_db_path_with_isolate(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="--db-path"):
        installer_main(["claude", "--project", str(tmp_path), "--db-path", str(tmp_path / "x.db"), "--isolate"])


@pytest.mark.usefixtures("isolated_home")
def test_install_warns_when_other_clients_use_another_database(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    other = tmp_path / "other.db"
    _write_gemini(project, other)

    installer_main(["claude", "--project", str(project), "--db-path", str(tmp_path / "shared.db"), "--dry-run"])

    out = capsys.readouterr().out
    assert "gemini" in out
    assert str(other.resolve()) in out
    assert "--db-path" in out


@pytest.mark.usefixtures("isolated_home")
def test_install_stays_quiet_when_clients_share_the_database(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    shared = tmp_path / "shared.db"
    _write_gemini(project, shared)

    installer_main(["claude", "--project", str(project), "--db-path", str(shared), "--dry-run"])

    assert "Warning" not in capsys.readouterr().out
