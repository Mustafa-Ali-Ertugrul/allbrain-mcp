"""Default and preservation behavior for client install tool profiles."""

from __future__ import annotations

import json
import os
import sys
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

import allbrain.install as installer
from allbrain.cli.main import app
from allbrain.install import allbrain_server, probe


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))


def _claude_entry(project: Path) -> dict:
    data = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    return data["mcpServers"]["allbrain"]


def _codex_args(project: Path) -> list[str]:
    data = tomllib.loads((project / ".codex" / "config.toml").read_text(encoding="utf-8"))
    return [str(part) for part in data["mcp_servers"]["allbrain"]["args"]]


def _opencode_command(project: Path) -> list[str]:
    data = json.loads((project / ".opencode" / "opencode.json").read_text(encoding="utf-8"))
    return [str(part) for part in data["mcp"]["allbrain"]["command"]]


def _profile_in(args: list[str]) -> str | None:
    for index, token in enumerate(args):
        if token == "--tool-profile" and index + 1 < len(args):
            return args[index + 1]
        if token.startswith("--tool-profile="):
            return token.partition("=")[2]
    return None


def _seed_claude(project: Path, args: list[str], *, extra_server: bool = True) -> None:
    servers: dict[str, dict] = {"allbrain": {"command": "uv", "args": args, "cwd": str(project)}}
    if extra_server:
        servers["other"] = {"command": "echo", "args": ["keep"]}
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2) + "\n", encoding="utf-8")


def test_allbrain_server_omits_profile_when_none(tmp_path: Path) -> None:
    default = allbrain_server(tmp_path, tmp_path, "claude-code", tmp_path / "db.sqlite")
    assert "--tool-profile" not in default["args"]

    explicit = allbrain_server(tmp_path, tmp_path, "claude-code", tmp_path / "db.sqlite", tool_profile="coding")
    assert _profile_in(explicit["args"]) == "coding"


def test_fresh_install_writes_coding_profile(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"

    installer.main(["claude", "codex", "opencode", "--project", str(project), "--db-path", str(database), "--force"])

    assert _profile_in(_claude_entry(project)["args"]) == "coding"
    assert _profile_in(_codex_args(project)) == "coding"
    assert _profile_in(_opencode_command(project)) == "coding"


def test_reinstall_preserves_explicit_profile(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    _seed_claude(
        project,
        ["run", "allbrain", "start", "--project", str(project), "--tool-profile", "full"],
    )
    codex = project / ".codex" / "config.toml"
    codex.parent.mkdir(parents=True)
    codex.write_text(
        '[mcp_servers.allbrain]\ncommand = "uv"\n'
        'args = ["run", "allbrain", "start", "--project", ".", "--tool-profile", "minimal"]\n',
        encoding="utf-8",
    )

    installer.main(["claude", "codex", "--project", str(project), "--db-path", str(database), "--force"])

    assert _profile_in(_claude_entry(project)["args"]) == "full"
    assert _profile_in(_codex_args(project)) == "minimal"


def test_reinstall_preserves_legacy_unprofiled_config(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])

    installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])

    output = capsys.readouterr().out
    args = _claude_entry(project)["args"]
    assert _profile_in(args) is None
    assert "--tool-profile" not in args
    assert "Preserving existing profile (full)" in output
    assert "--tool-profile coding" in output
    data = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"]["command"] == "echo"


def test_restart_reinstall_preserves_legacy_unprofiled_config(monkeypatch, tmp_path: Path) -> None:
    import allbrain.ops

    project = tmp_path / "project"
    project.mkdir()
    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])
    monkeypatch.setattr(allbrain.ops, "list_allbrain_processes", lambda: [])
    monkeypatch.setattr(allbrain.ops, "kill_allbrain_processes", lambda: [])

    result = CliRunner().invoke(app, ["restart", "--all", "--project", str(project)])

    assert result.exit_code == 0, result.output
    args = _claude_entry(project)["args"]
    assert _profile_in(args) is None
    assert "--tool-profile" not in args
    output = result.output or result.stderr or ""
    assert "Preserving existing profile (full)" in output


def test_explicit_tool_profile_overrides_existing(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    _seed_claude(
        project,
        ["run", "allbrain", "start", "--project", str(project), "--tool-profile", "full"],
    )

    installer.main(
        ["claude", "--project", str(project), "--db-path", str(database), "--tool-profile", "coding", "--force"]
    )
    assert _profile_in(_claude_entry(project)["args"]) == "coding"

    _seed_claude(
        project,
        ["run", "allbrain", "start", "--project", str(project), "--tool-profile", "minimal"],
    )
    installer.main(
        ["claude", "--project", str(project), "--db-path", str(database), "--tool-profile", "full", "--force"]
    )
    assert _profile_in(_claude_entry(project)["args"]) == "full"

    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])
    installer.main(
        ["claude", "--project", str(project), "--db-path", str(database), "--tool-profile", "coding", "--force"]
    )
    assert _profile_in(_claude_entry(project)["args"]) == "coding"


def test_install_verify_probes_resolved_profile(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    captured: list[dict] = []

    def fake_verify(repo, project, **kwargs) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(installer, "verify", fake_verify)

    installer.main(["claude", "--project", str(project), "--db-path", str(database), "--verify", "--force"])
    assert captured[-1]["tool_profile"] == "coding"

    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])
    installer.main(["claude", "--project", str(project), "--db-path", str(database), "--verify", "--force"])
    assert captured[-1]["tool_profile"] is None

    _seed_claude(
        project,
        ["run", "allbrain", "start", "--project", str(project), "--tool-profile", "full"],
    )
    installer.main(["claude", "--project", str(project), "--db-path", str(database), "--verify", "--force"])
    assert captured[-1]["tool_profile"] == "full"

    installer.main(
        [
            "claude",
            "--project",
            str(project),
            "--db-path",
            str(database),
            "--tool-profile",
            "minimal",
            "--verify",
            "--force",
        ]
    )
    assert captured[-1]["tool_profile"] == "minimal"


def test_isolated_install_verify_matches_each_client(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    captured: list[dict] = []

    def fake_verify(repo, project, **kwargs) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(installer, "verify", fake_verify)

    installer.main(["claude", "gemini", "--project", str(project), "--isolate", "--verify", "--force"])

    assert [entry["tool_profile"] for entry in captured] == ["coding", "coding"]


def test_shared_db_verify_probes_each_distinct_resolved_profile(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    captured: list[dict] = []

    def fake_verify(repo, project, **kwargs) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(installer, "verify", fake_verify)

    # All fresh clients share one profile -> one probe for the shared DB.
    installer.main(
        ["claude", "codex", "gemini", "--project", str(project), "--db-path", str(database), "--verify", "--force"]
    )
    assert [entry["tool_profile"] for entry in captured] == ["coding"]

    # Mixed profiles on one shared DB -> every distinct written profile is probed once.
    captured.clear()
    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])
    (project / ".codex" / "config.toml").unlink()
    (project / ".gemini" / "settings.json").unlink()
    installer.main(
        ["claude", "codex", "gemini", "--project", str(project), "--db-path", str(database), "--verify", "--force"]
    )
    assert [entry["tool_profile"] for entry in captured] == [None, "coding"]
    assert all(entry["db_path"] == database.resolve() for entry in captured)


def test_install_preserves_profile_from_user_scope_and_secondary_locations(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"
    home = Path.home()

    # Claude user scope (~/.claude.json) with legacy implicit full.
    claude_user = home / ".claude.json"
    claude_user.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "uv", "args": ["run", "allbrain", "start"]}}}),
        encoding="utf-8",
    )
    # Codex user config (~/.codex/config.toml) with explicit full profile.
    codex_user = home / ".codex" / "config.toml"
    codex_user.parent.mkdir(parents=True)
    codex_user.write_text(
        '[mcp_servers.allbrain]\ncommand = "uv"\nargs = ["run", "allbrain", "start", "--tool-profile", "full"]\n',
        encoding="utf-8",
    )
    # Cursor user config (~/.cursor/mcp.json) with legacy implicit full.
    cursor_user = home / ".cursor" / "mcp.json"
    cursor_user.parent.mkdir(parents=True)
    cursor_user.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "uv", "args": ["run", "allbrain", "start"]}}}),
        encoding="utf-8",
    )
    # OpenCode user scope (~/.config/opencode/opencode.json) with explicit reasoning profile.
    opencode_user = home / ".config" / "opencode" / "opencode.json"
    opencode_user.parent.mkdir(parents=True)
    opencode_user.write_text(
        json.dumps(
            {
                "mcp": {
                    "allbrain": {
                        "type": "local",
                        "command": ["uv", "run", "allbrain", "start", "--tool-profile", "reasoning"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    # Antigravity legacy config (~/.gemini/antigravity/mcp_config.json) with implicit full.
    antigravity_legacy = home / ".gemini" / "antigravity" / "mcp_config.json"
    antigravity_legacy.parent.mkdir(parents=True)
    antigravity_legacy.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "uv", "args": ["run", "allbrain", "start"]}}}),
        encoding="utf-8",
    )

    installer.main(
        [
            "claude",
            "codex",
            "cursor",
            "opencode",
            "antigravity",
            "--project",
            str(project),
            "--db-path",
            str(database),
            "--force",
        ]
    )
    out = capsys.readouterr().out

    assert _profile_in(_claude_entry(project)["args"]) is None
    assert _profile_in(_codex_args(project)) == "full"
    cursor_args = json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["allbrain"][
        "args"
    ]
    assert _profile_in(cursor_args) is None
    assert _profile_in(_opencode_command(project)) == "reasoning"
    antigravity_args = json.loads((home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]["allbrain"]["args"]
    assert _profile_in(antigravity_args) is None
    assert str(claude_user) in out
    assert str(codex_user) in out

    # Explicit --tool-profile still overrides inherited user-scope profile.
    installer.main(
        ["claude", "--project", str(project), "--db-path", str(database), "--tool-profile", "coding", "--force"]
    )
    assert _profile_in(_claude_entry(project)["args"]) == "coding"


def test_malformed_or_unreadable_configs_fail_closed_without_loss(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"

    # Malformed JSON target: refuses, leaves original content intact and creates no backup.
    mcp_path = project / ".mcp.json"
    broken_json = '{"mcpServers": {"other": {"command": "echo"}'
    mcp_path.write_text(broken_json, encoding="utf-8")
    with pytest.raises(SystemExit):
        installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])
    assert mcp_path.read_text(encoding="utf-8") == broken_json
    assert not (project / ".mcp.json.bak").exists()

    # Invalid UTF-8 bytes in target JSON: refuses cleanly without losing bytes.
    bad_bytes = b"\xff\xfe\x00broken"
    mcp_path.write_bytes(bad_bytes)
    with pytest.raises(SystemExit):
        installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])
    assert mcp_path.read_bytes() == bad_bytes
    assert not (project / ".mcp.json.bak").exists()

    # Malformed allbrain entry inside valid JSON: refuses without overwriting.
    malformed_entry = json.dumps({"mcpServers": {"allbrain": "not-a-dict", "other": {"command": "echo"}}})
    mcp_path.write_text(malformed_entry, encoding="utf-8")
    with pytest.raises(SystemExit):
        installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])
    assert mcp_path.read_text(encoding="utf-8") == malformed_entry
    assert not (project / ".mcp.json.bak").exists()

    # Unreadable target (PermissionError): refuses without altering content.
    mcp_path.write_text(json.dumps({"mcpServers": {"allbrain": {"command": "uv", "args": []}}}), encoding="utf-8")
    real_read_text = Path.read_text

    def deny_mcp(self: Path, *args, **kwargs):
        if self == mcp_path:
            raise PermissionError("access denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_mcp)
    with pytest.raises(SystemExit):
        installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])
    monkeypatch.setattr(Path, "read_text", real_read_text)
    assert not (project / ".mcp.json.bak").exists()
    mcp_path.unlink()

    # Malformed TOML target: refuses, leaves original content intact and creates no backup.
    codex_path = project / ".codex" / "config.toml"
    codex_path.parent.mkdir(parents=True)
    broken_toml = '[mcp_servers.allbrain\ncommand = "uv"\n'
    codex_path.write_text(broken_toml, encoding="utf-8")
    with pytest.raises(SystemExit):
        installer.main(["codex", "--project", str(project), "--db-path", str(database), "--force"])
    assert codex_path.read_text(encoding="utf-8") == broken_toml
    assert not (codex_path.parent / "config.toml.bak").exists()

    # Malformed user-scope config when target does not exist: refuses to silently pick coding.
    claude_user = Path.home() / ".claude.json"
    claude_user.write_text("{broken", encoding="utf-8")
    with pytest.raises(SystemExit, match="--tool-profile"):
        installer.main(["claude", "--project", str(project), "--db-path", str(database), "--force"])
    assert not mcp_path.exists()


def test_reinstall_preserves_other_servers_and_unknown_config_keys(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "brain.db"

    mcp_path = project / ".mcp.json"
    mcp_path.write_text(
        json.dumps(
            {
                "customTopLevel": {"keep": [1, 2, 3]},
                "mcpServers": {
                    "other": {"command": "node", "args": ["server.js"], "env": {"FOO": "bar"}},
                    "allbrain": {"command": "uv", "args": ["run", "allbrain", "start"]},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    codex_path = project / ".codex" / "config.toml"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text(
        'model = "gpt-5"\n'
        "[features]\n"
        "experimental_flag = true\n\n"
        "[mcp_servers.other]\n"
        'command = "other-bin"\n'
        'args = ["--flag"]\n\n'
        "[mcp_servers.allbrain]\n"
        'command = "uv"\n'
        'args = ["run", "allbrain", "start"]\n',
        encoding="utf-8",
    )

    installer.main(["claude", "codex", "--project", str(project), "--db-path", str(database), "--force"])

    mcp_data = json.loads(mcp_path.read_text(encoding="utf-8"))
    assert mcp_data["customTopLevel"] == {"keep": [1, 2, 3]}
    assert mcp_data["mcpServers"]["other"] == {"command": "node", "args": ["server.js"], "env": {"FOO": "bar"}}
    assert _profile_in(mcp_data["mcpServers"]["allbrain"]["args"]) is None

    codex_data = tomllib.loads(codex_path.read_text(encoding="utf-8"))
    assert codex_data["model"] == "gpt-5"
    assert codex_data["features"] == {"experimental_flag": True}
    assert codex_data["mcp_servers"]["other"] == {"command": "other-bin", "args": ["--flag"]}
    assert _profile_in(codex_data["mcp_servers"]["allbrain"]["args"]) is None


def test_dry_run_writes_nothing_and_shows_resolved_profile(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    project.mkdir()
    home = Path.home()

    # Fresh dry-run: writes no project files and does not create ~/.allbrain.
    installer.main(["claude", "codex", "--project", str(project), "--dry-run"])
    out = capsys.readouterr().out
    assert "Tool profile: coding" in out
    assert list(project.iterdir()) == []
    assert not (home / ".allbrain").exists()

    # Legacy unprofiled dry-run: prints preservation + resolved default and modifies nothing.
    _seed_claude(project, ["run", "allbrain", "start", "--project", str(project)])
    before = (project / ".mcp.json").read_text(encoding="utf-8")
    installer.main(["claude", "--project", str(project), "--dry-run", "--force"])
    out = capsys.readouterr().out
    assert "Preserving existing profile (full)" in out
    assert "Tool profile: full (existing default)" in out
    assert (project / ".mcp.json").read_text(encoding="utf-8") == before
    assert not (project / ".mcp.json.bak").exists()
    assert not (project / ".allbrain").exists()

    # Explicit profile dry-run: prints explicit profile and modifies nothing.
    installer.main(["claude", "--project", str(project), "--tool-profile", "minimal", "--dry-run", "--force"])
    out = capsys.readouterr().out
    assert "Tool profile: minimal" in out
    assert (project / ".mcp.json").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("profile", ["coding", "minimal"])
def test_probe_passes_against_real_profile_server(tmp_path: Path, profile: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    database = tmp_path / "coding-probe.db"
    env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PYTHONPATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"} or "ALLOWED_PROJECT_ROOTS" in key
    }
    server = {
        "command": sys.executable,
        "args": [
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(project),
            "--agent",
            "probe-coding",
            "--db-path",
            str(database),
            "--tool-profile",
            profile,
        ],
        "cwd": str(project),
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", **env},
    }

    assert probe.main([json.dumps(server)]) == 0
