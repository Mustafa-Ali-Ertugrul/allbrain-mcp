from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _installer_module():
    script = Path(__file__).parents[1] / "scripts" / "install_mcp_clients.py"
    spec = importlib.util.spec_from_file_location("install_mcp_clients", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_legacy_entrypoint_forwards_to_package_installer(monkeypatch, tmp_path: Path) -> None:
    installer = _installer_module()
    commands = []
    monkeypatch.setattr(installer.shutil, "which", lambda command: command)
    monkeypatch.setattr(
        installer.sys, "argv", ["install_mcp_clients.py", "claude", "--db-path", str(tmp_path / "x.db")]
    )
    monkeypatch.setattr(
        installer.subprocess, "run", lambda command, **kwargs: commands.append(command) or SimpleNamespace(returncode=0)
    )

    with pytest.raises(SystemExit) as result:
        installer.main()

    assert result.value.code == 0
    assert "from allbrain.install import main; main()" in commands[0]
    assert commands[0][-3:] == ["claude", "--db-path", str(tmp_path / "x.db")]


def test_legacy_verify_uses_package_probe(monkeypatch, tmp_path: Path) -> None:
    installer = _installer_module()
    commands = []
    monkeypatch.setattr(installer, "db_for", lambda *args: tmp_path / "x.db")
    monkeypatch.setattr(
        installer.subprocess, "run", lambda command, **kwargs: commands.append(command) or SimpleNamespace(returncode=0)
    )

    installer.verify(tmp_path, tmp_path)

    assert commands[0][-3:-1] == ["-m", "allbrain.install.probe"]
    assert json.loads(commands[0][-1])["args"][-1] == str(tmp_path / "x.db")


def test_portable_server_has_no_machine_specific_paths(tmp_path: Path) -> None:
    installer = _installer_module()

    server = installer.allbrain_server(tmp_path, tmp_path, "codex", Path(".allbrain.db"), portable=True)

    assert server["cwd"] == "."
    assert server["args"] == [
        "run",
        "--project",
        ".",
        "allbrain",
        "start",
        "--project",
        ".",
        "--agent",
        "codex",
        "--db-path",
        ".allbrain.db",
    ]
    assert str(Path.home()) not in repr(server)


def test_global_server_uses_resolved_paths(tmp_path: Path) -> None:
    installer = _installer_module()
    database = tmp_path / "shared.db"

    server = installer.allbrain_server(tmp_path, tmp_path, "zed", database)

    assert server["cwd"] == str(tmp_path)
    assert server["args"][2] == str(tmp_path)
    assert server["args"][6] == str(tmp_path)
    assert server["args"][-1] == str(database)
