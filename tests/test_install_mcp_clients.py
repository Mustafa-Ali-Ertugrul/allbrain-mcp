"""Thin wrapper contract tests: ``install_mcp_clients.py`` must only delegate."""

import importlib.util
import inspect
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


def test_wrapper_delegates_to_package_installer(monkeypatch, tmp_path: Path) -> None:
    """The wrapper is a delegation layer: it builds a ``uv run -c 'from allbrain.install import main'`` command and
    forwards whatever it received as CLI arguments. The wrapper owns no client-install logic."""
    installer = _installer_module()
    commands = []
    monkeypatch.setattr(
        installer.sys, "argv", ["install_mcp_clients.py", "claude", "--db-path", str(tmp_path / "x.db")]
    )
    monkeypatch.setattr(
        installer.subprocess,
        "run",
        lambda command, **kwargs: commands.append(command) or SimpleNamespace(returncode=0),
    )

    with pytest.raises(SystemExit) as result:
        installer.main()

    assert result.value.code == 0
    assert any("from allbrain.install import main; main()" in cmd for cmd in commands)
    # The last CLI tokens are forwarded verbatim into the delegated call.
    assert [t for t in commands[0] if t in ("claude", "--db-path", str(tmp_path / "x.db"))][-3:] == [
        "claude",
        "--db-path",
        str(tmp_path / "x.db"),
    ]
    # The wrapper does not define any legacy client-install helpers.
    for name in (
        "db_for",
        "allbrain_server",
        "install_codex",
        "install_client",
        "merge_server",
        "load_json",
    ):
        assert not hasattr(installer, name)
    assert callable(installer.main)


def test_wrapper_exports_no_legacy_logic() -> None:
    """Assert that nothing from the superseded installer implementation leaks into the thin wrapper."""
    installer = _installer_module()
    legacy = (
        "parse_args",
        "load_json",
        "write_json",
        "merge_server",
        "home_config",
        "allbrain_server",
        "db_for",
        "install_codex",
        "install_client",
        "verify",
    )
    assert not any(hasattr(installer, name) for name in legacy)
    # The wrapper defines exactly one function and no classes of its own.
    defined = {
        name
        for name, obj in inspect.getmembers(installer)
        if (inspect.isfunction(obj) or inspect.isclass(obj)) and obj.__module__ == installer.__name__
    }
    assert defined == {"main"}
