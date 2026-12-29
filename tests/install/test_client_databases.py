from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

import allbrain.install as installer
from allbrain.cli.main import app
from allbrain.ops import clients


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))


def write_entry(path: Path, entry: dict, container: str = "mcpServers") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({container: {"allbrain": entry}}), encoding="utf-8")


def test_database_usage_includes_server_default(tmp_path: Path) -> None:
    write_entry(tmp_path / ".mcp.json", {"command": "allbrain", "args": ["start"]})

    groups = clients.database_usage(tmp_path)

    assert len(groups) == 1
    assert groups[0]["key"] == clients.database_key(Path.home() / ".allbrain" / "allbrain.db")
    assert groups[0]["clients"] == ["claude"]


def test_equals_options_preserve_database_and_project(tmp_path: Path) -> None:
    database = tmp_path / "shared.db"
    parsed = clients._extract_from_args(
        ["start", f"--db-path={database}", f"--project={tmp_path}", "--agent=claude-code"]
    )

    assert parsed == {"db_path": str(database), "project": str(tmp_path), "agent": "claude-code"}
    write_entry(tmp_path / ".mcp.json", {"command": "allbrain", "args": ["start", f"--db-path={database}"]})
    assert installer.resolve_shared_database(tmp_path, None) == database


def test_restart_refuses_different_equals_databases_before_process_lookup(monkeypatch, tmp_path: Path) -> None:
    import allbrain.ops

    for config, filename in [(tmp_path / ".mcp.json", "a.db"), (tmp_path / ".gemini" / "settings.json", "b.db")]:
        write_entry(config, {"command": "allbrain", "args": ["start", f"--db-path={tmp_path / filename}"]})

    def forbidden(*args, **kwargs):
        raise AssertionError("process lookup must not run for split databases")

    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", forbidden)
    result = CliRunner().invoke(app, ["restart", "--all", "--project", str(tmp_path)])

    assert result.exit_code != 0
    assert "Clients use different databases" in str(result.exception)


def test_database_usage_resolves_relative_database_from_cwd(tmp_path: Path) -> None:
    cwd = tmp_path / "workspace"
    write_entry(
        tmp_path / ".mcp.json",
        {"command": "allbrain", "args": ["start", "--db-path", "memory.db"], "cwd": str(cwd)},
    )

    assert clients.database_usage(tmp_path)[0]["key"] == clients.database_key(cwd / "memory.db")


def test_codex_toml_decodes_unicode_paths(tmp_path: Path) -> None:
    database = tmp_path / "Masaüstü" / "shared.db"
    installer.install_codex(tmp_path, tmp_path, False, False, force=True, db_path=database)

    report = clients.inspect_client("codex", tmp_path)

    assert report["db_path"] == str(database)
    assert clients.database_usage(tmp_path)[0]["key"] == clients.database_key(database)


@pytest.mark.parametrize("text", ['model = "gpt-5"\n', '[mcp_servers.other]\ncommand = "other"\n'])
def test_codex_without_allbrain_does_not_create_database_group(tmp_path: Path, text: str) -> None:
    database = tmp_path / "shared.db"
    config = Path.home() / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text(text, encoding="utf-8")
    write_entry(tmp_path / ".mcp.json", {"command": "allbrain", "args": ["start", "--db-path", str(database)]})

    assert clients.inspect_client("codex", tmp_path)["status"] == "missing"
    groups = clients.database_usage(tmp_path)
    assert len(groups) == 1
    assert groups[0]["clients"] == ["claude"]
    assert installer.resolve_shared_database(tmp_path, None) == database


def test_codex_invalid_toml_reports_error_without_database_group(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('[mcp_servers.allbrain\ncommand = "old"\n', encoding="utf-8")

    report = clients.inspect_client("codex", tmp_path)

    assert report["status"] == "missing"
    assert report["locations"][0].get("error")
    assert clients.database_usage(tmp_path) == []


@pytest.mark.parametrize(
    "header", ['[mcp_servers."allbrain"]', "[mcp_servers.'allbrain']", '[ "mcp_servers" . "allbrain" ] # server']
)
def test_codex_quoted_header_preserves_database_and_valid_toml(tmp_path: Path, header: str) -> None:
    database = tmp_path / "shared.db"
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = (
        f'{header}\ncommand = "allbrain"\nargs = ["start", "--db-path", {json.dumps(str(database))}]\n'
        '[mcp_servers."allbrain".env]\nOLD = "value"\n'
        '[mcp_servers.other]\ncommand = "keep"\n'
    )
    config.write_text(original, encoding="utf-8")

    assert installer.resolve_shared_database(tmp_path, None) == database
    installer.install_codex(tmp_path, tmp_path, False, False, force=True, db_path=database)

    servers = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]
    assert set(servers) == {"allbrain", "other"}
    assert servers["other"]["command"] == "keep"
    assert clients.inspect_client("codex", tmp_path)["db_path"] == str(database)


def test_codex_refuses_unsupported_inline_config_without_writing(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = 'mcp_servers = { allbrain = { command = "old" } }\n'
    config.write_text(original, encoding="utf-8")

    with pytest.raises(SystemExit, match="TOML"):
        installer.install_codex(tmp_path, tmp_path, False, False, db_path=tmp_path / "shared.db")

    assert config.read_text(encoding="utf-8") == original


def test_codex_refuses_multiline_string_corruption_without_writing(tmp_path: Path) -> None:
    config = tmp_path / ".codex" / "config.toml"
    config.parent.mkdir()
    original = (
        'description = """\n[mcp_servers.allbrain]\nkeep this text\n'
        '[mcp_servers.other]\nkeep this too\n"""\n'
        '[mcp_servers.allbrain]\ncommand = "old"\n'
    )
    config.write_text(original, encoding="utf-8")

    with pytest.raises(SystemExit, match="TOML"):
        installer.install_codex(tmp_path, tmp_path, False, False, db_path=tmp_path / "shared.db")

    assert config.read_text(encoding="utf-8") == original


def test_database_usage_reads_user_scope_without_treating_it_as_install_target(tmp_path: Path) -> None:
    database = tmp_path / "shared.db"
    write_entry(Path.home() / ".claude.json", {"command": "allbrain", "args": ["start", "--db-path", str(database)]})
    write_entry(
        Path.home() / ".config" / "opencode" / "opencode.json",
        {"type": "local", "command": ["allbrain", "start", "--db-path", str(database)]},
        "mcp",
    )

    groups = clients.database_usage(tmp_path)

    assert len(groups) == 1
    assert set(groups[0]["clients"]) == {"claude", "opencode"}
    assert Path.home() / ".claude.json" not in [p for p, _ in clients.client_config_locations("claude", tmp_path)]


@pytest.mark.skipif(os.name != "nt", reason="Windows path comparison")
def test_database_key_casefolds_nonexistent_files(tmp_path: Path) -> None:
    assert clients.database_key(tmp_path / "NEW.db") == clients.database_key(tmp_path / "new.DB")


def test_restart_preserves_existing_shared_database(monkeypatch, tmp_path: Path) -> None:
    import allbrain.ops

    database = tmp_path / "shared.db"
    write_entry(tmp_path / ".mcp.json", {"command": "allbrain", "args": ["start", "--db-path", str(database)]})
    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", lambda: [])
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", lambda: [])
    installed = []
    verified = []
    monkeypatch.setattr(installer, "install_client", lambda *args, **kwargs: installed.append(kwargs["db_path"]))
    monkeypatch.setattr(installer, "verify", lambda *args, **kwargs: verified.append(kwargs["db_path"]))

    result = CliRunner().invoke(app, ["restart", "--all", "--project", str(tmp_path), "--verify"])

    assert result.exit_code == 0, result.output
    assert installed == [database] * len(installer.CLIENTS)
    assert verified == [database]


def test_restart_refuses_split_before_killing_servers(monkeypatch, tmp_path: Path) -> None:
    import allbrain.ops

    write_entry(tmp_path / ".mcp.json", {"command": "allbrain", "args": ["start", "--db-path", str(tmp_path / "a.db")]})
    write_entry(
        tmp_path / ".gemini" / "settings.json",
        {"command": "allbrain", "args": ["start", "--db-path", str(tmp_path / "b.db")]},
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("process lookup/kill must not run on an ambiguous DB selection")

    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", forbidden)
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", forbidden)

    result = CliRunner().invoke(app, ["restart", "--all", "--project", str(tmp_path)])

    assert result.exit_code != 0
    assert "--db-path" in str(result.exception)


def test_install_verifies_each_isolated_database(monkeypatch, tmp_path: Path) -> None:
    verified = []
    monkeypatch.setattr(installer, "verify", lambda *args, **kwargs: verified.append(kwargs["db_path"]))

    installer.main(["claude", "gemini", "--project", str(tmp_path), "--isolate", "--verify", "--force"])

    assert verified == [installer.db_for("claude-code", True), installer.db_for("gemini", True)]


def test_install_passes_explicit_database_to_probe(monkeypatch, tmp_path: Path) -> None:
    verified = []
    monkeypatch.setattr(installer, "verify", lambda *args, **kwargs: verified.append(kwargs["db_path"]))
    database = tmp_path / "chosen.db"

    installer.main(["claude", "--project", str(tmp_path), "--db-path", str(database), "--verify", "--force"])

    assert verified == [database]


def test_tracked_client_configs_use_default_database() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    tracked = (
        ("claude", repo_root / ".mcp.json", "mcpServers"),
        ("codex", repo_root / ".codex" / "config.toml", ""),
        ("opencode", repo_root / ".opencode" / "opencode.json", "mcp"),
        ("cursor", repo_root / ".cursor" / "mcp.json", "mcpServers"),
        ("gemini", repo_root / ".gemini" / "settings.json", "mcpServers"),
        ("vscode", repo_root / ".vscode" / "mcp.json", "servers"),
        ("kiro", repo_root / ".kiro" / "settings" / "mcp.json", "mcpServers"),
    )

    for client_name, path, container in tracked:
        assert path.is_file(), f"missing tracked client config: {path}"
        if path.suffix == ".toml":
            parsed = clients._parse_codex_toml(path)
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
            entries = [table["allbrain"] for table in installer.server_tables(data, container) if "allbrain" in table]
            assert len(entries) == 1, client_name
            parsed = clients._parse_json_allbrain(entries[0])
        assert parsed is not None and parsed["configured"], client_name
        assert parsed["db_path"] is None, f"{client_name} ({path.name}) must not hardcode --db-path"
        assert not any(tok == "--db-path" or tok.startswith("--db-path=") for tok in parsed["args"]), client_name

    groups = clients.database_usage(repo_root)
    assert len(groups) == 1
    assert groups[0]["key"] == clients.database_key(Path.home() / ".allbrain" / "allbrain.db")
    assert set(groups[0]["clients"]) == {name for name, _, _ in tracked}


def _new_opencode_config(project: Path, **legacy) -> Path:
    path = project / ".opencode" / "opencode.json"
    path.parent.mkdir(parents=True)
    entry = {"type": "local", "command": ["allbrain", "start", "--db-path", "own.db", "--tool-profile", "core"]}
    servers = {"allbrain": entry, "other": {"type": "remote", "url": "https://example.invalid"}}
    path.write_text(json.dumps({"mcp": {"servers": servers, **legacy}}), encoding="utf-8")
    return path


def test_an_old_opencode_entry_named_servers_is_not_the_new_table() -> None:
    old, new = {"servers": {"enabled": False}}, {"servers": {"type": {"type": "local", "command": ["x"]}}}
    assert installer.server_tables({"mcp": old}, "mcp") == [old]
    assert installer.server_tables({"mcp": new}, "mcp") == [new["servers"], new]


def test_an_odd_value_does_not_hide_the_new_opencode_table(tmp_path: Path) -> None:
    path = _new_opencode_config(tmp_path)
    config = json.loads(path.read_text(encoding="utf-8"))
    config["mcp"]["servers"]["$comment"] = "team"
    path.write_text(json.dumps(config), encoding="utf-8")
    assert clients.inspect_client("opencode", tmp_path)["status"] == "configured"
    config["mcp"]["servers"]["allbrain"] = "broken"
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(SystemExit):
        installer.main(["opencode", "--project", str(tmp_path), "--db-path", str(tmp_path / "x.db"), "--force"])
    assert json.loads(path.read_text(encoding="utf-8")) == config


def test_the_new_opencode_table_is_read(tmp_path: Path) -> None:
    _new_opencode_config(tmp_path)
    report = clients.inspect_client("opencode", tmp_path)
    assert (report["status"], report["db_path"], report["tool_profile"]) == ("configured", "own.db", "core")


def test_install_and_uninstall_use_the_new_opencode_table(tmp_path: Path) -> None:
    path = _new_opencode_config(tmp_path, allbrain={"type": "local", "command": ["stale"]}, old={"enabled": False})
    database = tmp_path / "chosen.db"

    installer.main(["opencode", "--project", str(tmp_path), "--db-path", str(database), "--force"])
    mcp = json.loads(path.read_text(encoding="utf-8"))["mcp"]
    entry = mcp["servers"]["allbrain"]
    assert str(database) in entry["command"]
    assert "core" in entry["command"]
    assert set(entry) == {"type", "command", "timeout"}
    assert set(entry["timeout"]) == {"startup", "catalog", "execution"}
    assert set(mcp) == {"servers", "old"}

    assert installer.uninstall_client("opencode", tmp_path, False)
    mcp = json.loads(path.read_text(encoding="utf-8"))["mcp"]
    assert (set(mcp), set(mcp["servers"])) == ({"servers", "old"}, {"other"})
