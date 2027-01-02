"""Install AllBrain into the major MCP-capable coding clients.

The installer is deliberately dependency-free and merges JSON configuration
instead of replacing unrelated servers.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from allbrain.config import find_project_root
from allbrain.security.redaction import sanitize_text

CLIENTS = (
    "codex",
    "claude",
    "claude-desktop",
    "opencode",
    "gemini",
    "antigravity",
    "vscode",
    "cursor",
    "windsurf",
    "zed",
    "kiro",
)

_PROJECT_LOCAL_CLIENTS = frozenset({"codex", "claude", "opencode", "gemini", "vscode", "cursor", "kiro"})
MCP_JSON_BACKUP_SUFFIX = ".bak"
MCP_JSON_HASH_REL = Path(".allbrain") / "mcp.json.sha256"


def _shown(value: object) -> str:
    return sanitize_text(str(value))


def package_repo_root() -> Path:
    """Return the AllBrain git/package repo root (directory with pyproject.toml)."""
    start = Path(__file__).resolve()
    for parent in start.parents:
        if (parent / "pyproject.toml").is_file() and (
            (parent / "src" / "allbrain").is_dir() or (parent / "allbrain").is_dir()
        ):
            return parent
    # Fallback: install/ -> allbrain/ -> src|site-packages parent guess
    return start.parents[2]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Configure AllBrain for MCP coding clients")
    parser.add_argument("clients", nargs="*", choices=CLIENTS, help="clients to configure (default: all)")
    parser.add_argument("--all", action="store_true", help="configure every supported client")
    for client in CLIENTS:
        parser.add_argument(f"--{client}", action="store_true", dest=f"select_{client.replace('-', '_')}")
    parser.add_argument("--project", type=Path, help="project exposed to AllBrain (default: repository root)")
    parser.add_argument("--isolate", action="store_true", help="use a separate database for each client")
    parser.add_argument(
        "--db-path", type=Path, help="shared database for every selected client (default: ~/.allbrain/allbrain.db)"
    )
    parser.add_argument("--dry-run", action="store_true", help="show destinations without writing files")
    parser.add_argument("--verify", action="store_true", help="perform an MCP handshake after writing configs")
    parser.add_argument(
        "--portable",
        action="store_true",
        help="use relative paths in client configs (for repos shared across machines)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="skip interactive confirmation when merging over an existing config",
    )
    parser.add_argument(
        "--tool-profile",
        type=str,
        default=None,
        help="optional AllBrain MCP tool profile passed to `allbrain start`",
    )
    parser.add_argument(
        "--hooks",
        action="store_true",
        help="install IDE lifecycle hooks for supported clients (claude, cursor, codex)",
    )
    return parser.parse_args(argv)


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError, UnicodeError) as exc:
        raise SystemExit(_shown(f"Cannot safely merge invalid JSON at {path}: {exc}")) from exc
    if not isinstance(value, dict):
        raise SystemExit(_shown(f"Expected a JSON object at {path}"))
    return value


def server_tables(config: dict[str, Any], container: str) -> list[dict[str, Any]]:
    """Tables of *config* that can hold server entries, preferred one first.

    OpenCode moved its entries from ``mcp`` to ``mcp.servers`` and still accepts the old place.
    """
    servers = config.get(container)
    if not isinstance(servers, dict):
        return []
    nested = servers.get("servers") if container == "mcp" else None
    if not isinstance(nested, dict):
        return [servers]
    # An old-style entry that is itself named "servers" has these fields; in the new table they would be entries.
    old_entry = any(not isinstance(nested.get(key, {}), dict) for key in ("type", "command", "url", "enabled"))
    return [servers] if old_entry else [nested, servers]


def config_sha256(value: dict[str, Any] | str | bytes) -> str:
    """Return hex sha256 of canonical JSON or raw bytes for integrity tracking."""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _drop_link(path: Path) -> Path:
    """Remove a link where a side file goes: a repository could ship one that points at a private file.

    Hard links count too: writing through one changes the other name's content. So do Windows
    junctions: a copy to one lands in the folder it points at.
    """
    if path.is_symlink() or path.is_junction() or (path.is_file() and path.stat().st_nlink > 1):
        path.unlink()
    return path


def backup_config_file(path: Path, dry_run: bool) -> Path | None:
    """Copy *path* to ``path.bak`` when it exists. Returns backup path or None."""
    if not path.exists():
        return None
    backup = path.with_name(path.name + MCP_JSON_BACKUP_SUFFIX)
    if dry_run:
        print(_shown(f"  Would backup {path} -> {backup}"))
    else:
        shutil.copy2(path, _drop_link(backup))
        print(_shown(f"  Backed up {path} -> {backup}"))
    return backup


def confirm_config_update(path: Path, *, force: bool) -> bool:
    """Ask before overwriting an existing config unless *force* is set."""
    if force or not path.exists():
        return True
    if not sys.stdin.isatty():
        print(
            _shown(f"  Existing config at {path} will be merged (non-interactive; use --force to silence)."),
            file=sys.stderr,
        )
        return True
    try:
        answer = input(_shown(f"  Existing config will be updated; continue? [{path}] [Y/n]: ")).strip().lower()
    except EOFError:
        return True
    return answer in ("", "y", "yes")


def write_mcp_json_hash(project: Path, config: dict[str, Any], dry_run: bool) -> Path:
    """Persist sha256 of the merged ``.mcp.json`` under ``.allbrain/mcp.json.sha256``."""
    hash_path = project / MCP_JSON_HASH_REL
    digest = config_sha256(config)
    print(_shown(f"  {'Would write' if dry_run else 'Wrote'} integrity hash {hash_path}"))
    if not dry_run:
        hash_path.parent.mkdir(parents=True, exist_ok=True)
        _drop_link(hash_path).write_text(digest + "\n", encoding="utf-8")
    return hash_path


def _remove_temporary(path: Path) -> None:
    """Remove a staging file even when it inherited a read-only mode from its target."""
    try:
        path.unlink(missing_ok=True)
        return
    except OSError:
        pass
    with suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    with suppress(OSError):
        path.unlink(missing_ok=True)


def write_config_text(path: Path, text: str) -> None:
    """Replace a client config in one step, keeping its BOM, line endings and permissions.

    A crash half way through leaves the old file. Only when Windows refuses to replace a file
    that a client holds open is it written in place; callers keep a ``.bak`` for that case.
    """
    target = Path(os.path.realpath(path))  # a symlinked config stays a symlink
    temporary = target.with_name(f"{target.name}.allbrain-{os.getpid()}.tmp")
    try:
        existed = target.exists()
        old = target.read_bytes() if existed else b""
        if b"\r\n" in old:
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        data = (b"\xef\xbb\xbf" if old.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")
        _drop_link(temporary).write_bytes(data)
        if target.exists():
            shutil.copymode(target, temporary)
        try:
            os.replace(temporary, target)
        except PermissionError:  # Windows: a client holds the file open and forbids renaming over it
            try:
                target.write_bytes(data)
            except OSError:
                with suppress(OSError):
                    if existed:
                        target.write_bytes(old)
                    else:
                        target.unlink(missing_ok=True)
                raise
    except OSError as exc:
        raise SystemExit(_shown(f"Cannot safely write config at {path}: {exc}")) from exc
    finally:
        _remove_temporary(temporary)


def write_json(path: Path, value: dict[str, Any], dry_run: bool) -> None:
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    print(_shown(f"  {'Would update' if dry_run else 'Updated'} {path}"))


def merge_server(
    path: Path,
    container: str,
    server: dict[str, Any],
    dry_run: bool,
    *,
    force: bool = False,
    project: Path | None = None,
) -> None:
    """Merge the AllBrain server entry into a client JSON config.

    Existing files are never silently replaced: a ``.bak`` backup is written,
    unrelated servers are preserved, and interactive confirmation is requested
    unless ``force`` is True.
    """
    existed = path.exists()
    config = load_json(path)
    servers = config.setdefault(container, {})
    if not isinstance(servers, dict):
        raise SystemExit(_shown(f"Expected '{container}' to be an object in {path}"))
    if existed and not confirm_config_update(path, force=force):
        print(_shown(f"  Skipped {path}"))
        return

    if existed:
        backup_config_file(path, dry_run)

    # Preserve other server keys; only upsert allbrain, and leave no second entry in the old place.
    preferred, *others = server_tables(config, container)
    if others:  # OpenCode's new table has no "enabled", and its timeout is one value per phase
        server = {key: value for key, value in server.items() if key != "enabled"}
        server["timeout"] = dict.fromkeys(("startup", "catalog", "execution"), server["timeout"])
    preferred["allbrain"] = server
    for table in others:
        table.pop("allbrain", None)
    write_json(path, config, dry_run)

    # Track integrity for Claude Code project-root .mcp.json only.
    if path.name == ".mcp.json":
        root = project if project is not None else path.parent
        write_mcp_json_hash(root, config, dry_run)


def home_config(*parts: str) -> Path:
    return Path.home().joinpath(*parts)


def _is_pipx_or_wheel_install() -> bool:
    """True if running from an installed package (site-packages), not source repo."""
    pkg_dir = Path(__file__).resolve().parent.parent  # allbrain/install -> allbrain/
    # site-packages ise 'src/allbrain' yolundan değil
    return "site-packages" in str(pkg_dir) or not (pkg_dir.parent.parent / "pyproject.toml").exists()


def allbrain_server(
    repo: Path,
    project: Path,
    agent: str,
    db_path: Path,
    portable: bool = False,
    tool_profile: str | None = None,
) -> dict[str, Any]:
    extra_args = ["--tool-profile", tool_profile] if tool_profile else []
    if _is_pipx_or_wheel_install():
        # uvx — paket adından çek, depo yoluna bağımlı değil
        return {
            "command": "uvx",
            "args": [
                "--from",
                "allbrain-agent-runtime",
                "allbrain",
                "start",
                "--project",
                str(project),
                "--agent",
                agent,
                "--db-path",
                str(db_path),
                *extra_args,
            ],
            "cwd": str(project),
            "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        }
    if portable:
        try:
            db_str = str(db_path.relative_to(project.resolve()))
        except ValueError:
            db_str = str(db_path)
        return {
            "command": "uv",
            "args": [
                "run",
                "--project",
                ".",
                "allbrain",
                "start",
                "--project",
                ".",
                "--agent",
                agent,
                "--db-path",
                db_str,
                *extra_args,
            ],
            "cwd": ".",
            "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        }
    return {
        "command": "uv",
        "args": [
            "run",
            "--project",
            str(repo),
            "allbrain",
            "start",
            "--project",
            str(project),
            "--agent",
            agent,
            "--db-path",
            str(db_path),
            *extra_args,
        ],
        "cwd": str(project),
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    }


def db_for(agent: str, isolate: bool, *, create: bool = True) -> Path:
    root = Path.home() / ".allbrain"
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root / (f"{agent}.db" if isolate else "allbrain.db")


def _drop_codex_allbrain_tables(text: str) -> str:
    """Remove the ``[mcp_servers.allbrain*]`` tables; comments above the next table belong to that table."""
    retained: list[str] = []
    notes: list[str] = []
    removing = False
    for line in text.splitlines(keepends=True):
        header = re.fullmatch(r"\s*(\[.*\])\s*(?:#.*)?", line.rstrip("\r\n"))
        if header:
            try:
                table = tomllib.loads(header.group(1))
            except tomllib.TOMLDecodeError:
                table = None
            if table is not None:
                servers = table.get("mcp_servers")
                removing = isinstance(servers, dict) and "allbrain" in servers
        if not removing:
            retained.extend(notes)
            notes = []
            retained.append(line)
        elif line.strip().startswith("#") or (notes and not line.strip()):
            notes.append(line)
        elif line.strip():
            notes = []
    retained.extend(notes)
    return "".join(retained)


def _validate_codex_update(original_data: dict[str, Any], updated_data: dict[str, Any], path: Path) -> None:
    for document in (original_data, updated_data):
        servers = document.get("mcp_servers")
        if isinstance(servers, dict):
            servers.pop("allbrain", None)
            if not servers:
                document.pop("mcp_servers")
    if original_data != updated_data:
        raise SystemExit(_shown(f"Cannot safely update TOML at {path}: unrelated configuration would change"))


def install_codex(
    repo: Path,
    project: Path,
    isolate: bool,
    dry_run: bool,
    *,
    force: bool = False,
    db_path: Path | None = None,
    portable: bool = False,
    tool_profile: str | None = None,
) -> None:
    path = project / ".codex" / "config.toml"
    existed = path.exists()
    if existed:
        try:
            old = path.read_text(encoding="utf-8-sig")
            original_data = tomllib.loads(old)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise SystemExit(_shown(f"Cannot safely update invalid TOML at {path}: {exc}")) from exc
    else:
        old = ""
        original_data = {}

    server = allbrain_server(
        repo,
        project,
        "codex",
        db_path or db_for("codex", isolate, create=not dry_run),
        portable=portable,
        tool_profile=tool_profile,
    )
    args = ",\n    ".join(json.dumps(item) for item in server["args"])
    env = server["env"]
    block = (
        "[mcp_servers.allbrain]\n"
        f"command = {json.dumps(server['command'])}\n"
        f"args = [\n    {args},\n]\n"
        f"cwd = {json.dumps(server['cwd'])}\n"
        "startup_timeout_sec = 60\ntool_timeout_sec = 120\nenabled = true\nrequired = false\n\n"
        "[mcp_servers.allbrain.env]\n"
        f"PYTHONUTF8 = {json.dumps(env['PYTHONUTF8'])}\n"
        f"PYTHONIOENCODING = {json.dumps(env['PYTHONIOENCODING'])}\n"
    )
    updated = _drop_codex_allbrain_tables(old).rstrip()
    updated = f"{updated}\n\n{block}" if updated else block
    try:
        updated_data = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(_shown(f"Cannot safely update TOML at {path}: {exc}")) from exc
    _validate_codex_update(original_data, updated_data, path)

    if existed and not confirm_config_update(path, force=force):
        print(_shown(f"  Skipped {path}"))
        return
    if existed:
        backup_config_file(path, dry_run)

    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config_text(path, updated)
    print(_shown(f"  {'Would update' if dry_run else 'Updated'} {path}"))


def client_agent(name: str) -> str:
    """Agent name written into a client's server entry."""
    return "claude-code" if name == "claude" else name


def _zed_config_path() -> Path:
    if sys.platform == "darwin":
        return home_config(".config", "zed", "settings.json")
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home())) / "Zed" / "settings.json"
    return home_config(".config", "zed", "settings.json")


def _client_target(
    name: str, project: Path, server: dict[str, Any]
) -> tuple[Path, str, dict[str, Any], Path | None] | None:
    if name == "claude":
        return project / ".mcp.json", "mcpServers", server, project
    if name == "claude-desktop":
        base = Path(os.environ.get("APPDATA", home_config("Library", "Application Support")))
        return base / "Claude" / "claude_desktop_config.json", "mcpServers", server, None
    if name == "opencode":
        entry = {"type": "local", "command": [server["command"], *server["args"]], "enabled": True, "timeout": 120000}
        return project / ".opencode" / "opencode.json", "mcp", entry, None
    if name == "gemini":
        return project / ".gemini" / "settings.json", "mcpServers", server, None
    if name == "antigravity":
        return home_config(".gemini", "config", "mcp_config.json"), "mcpServers", server, None
    if name == "vscode":
        return project / ".vscode" / "mcp.json", "servers", {"type": "stdio", **server}, None
    if name == "cursor":
        return project / ".cursor" / "mcp.json", "mcpServers", server, None
    if name == "windsurf":
        return home_config(".codeium", "windsurf", "mcp_config.json"), "mcpServers", server, None
    if name == "kiro":
        return project / ".kiro" / "settings" / "mcp.json", "mcpServers", server, None
    return None


def _read_toml_location_profile(path: Path) -> tuple[bool, str | None]:
    from allbrain.ops.clients import _extract_from_args

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise SystemExit(_shown(f"Cannot safely read existing config at {path}: {exc}")) from exc
    servers = data.get("mcp_servers")
    if servers is None:
        return False, None
    if not isinstance(servers, dict):
        raise SystemExit(_shown(f"Expected 'mcp_servers' to be a table in {path}"))
    if "allbrain" not in servers:
        return False, None
    entry = servers["allbrain"]
    if not isinstance(entry, dict):
        raise SystemExit(_shown(f"Expected 'mcp_servers.allbrain' to be a table in {path}"))
    raw_args = entry.get("args", [])
    if not isinstance(raw_args, list):
        raise SystemExit(_shown(f"Expected 'mcp_servers.allbrain.args' to be a list in {path}"))
    profile = _extract_from_args(raw_args).get("tool_profile")
    if profile == "":
        raise SystemExit(_shown(f"Empty --tool-profile value in {path}; fix it or pass --tool-profile explicitly"))
    return True, profile


def _read_json_location_profile(path: Path, container: str) -> tuple[bool, str | None]:
    from allbrain.ops.clients import _parse_json_allbrain

    config = load_json(path)
    if container not in config:
        return False, None
    if not isinstance(config[container], dict):
        raise SystemExit(_shown(f"Expected '{container}' to be an object in {path}"))
    table = next((table for table in server_tables(config, container) if "allbrain" in table), None)
    if table is None:
        return False, None
    entry = table["allbrain"]
    if not isinstance(entry, dict):
        raise SystemExit(_shown(f"Expected '{container}.allbrain' to be an object in {path}"))
    raw_args = entry.get("args")
    if raw_args is not None and not isinstance(raw_args, list):
        raise SystemExit(_shown(f"Expected '{container}.allbrain.args' to be a list in {path}"))
    raw_command = entry.get("command")
    if raw_command is not None and not isinstance(raw_command, (str, list)):
        raise SystemExit(_shown(f"Expected '{container}.allbrain.command' to be a string or list in {path}"))
    profile = _parse_json_allbrain(entry).get("tool_profile")
    if profile == "":
        raise SystemExit(_shown(f"Empty --tool-profile value in {path}; fix it or pass --tool-profile explicitly"))
    return True, profile


def _existing_client_profile(name: str, project: Path) -> tuple[bool, str | None, Path | None]:
    """Return (configured, explicit tool profile, source path) across all client config locations."""
    from allbrain.ops.clients import client_config_locations, user_scope_locations

    locations = client_config_locations(name, project) + user_scope_locations(name)
    for index, (path, container) in enumerate(locations):
        try:
            exists = path.exists()
        except OSError as exc:
            raise SystemExit(_shown(f"Cannot safely read existing config at {path}: {exc}")) from exc
        if not exists:
            continue
        try:
            if name == "codex" or path.suffix == ".toml":
                configured, profile = _read_toml_location_profile(path)
            else:
                configured, profile = _read_json_location_profile(path, container)
        except SystemExit as exc:
            if index > 0:
                raise SystemExit(
                    _shown(f"{exc} (fix it or pass --tool-profile explicitly to avoid changing your profile)")
                ) from exc
            raise
        if configured:
            return True, profile, path
    return False, None, None


def _resolve_client_tool_profile(
    name: str, project: Path, requested_profile: str | None
) -> tuple[str | None, bool, Path | None]:
    """Resolve the profile to write, whether implicit-full is preserved, and any secondary source path."""
    from allbrain.ops.clients import client_config_locations

    if requested_profile is not None:
        return requested_profile, False, None
    configured, existing_profile, source_path = _existing_client_profile(name, project)
    if not configured:
        return "coding", False, None
    locations = client_config_locations(name, project)
    target_path = locations[0][0] if locations else None
    inherited_from = source_path if source_path is not None and source_path != target_path else None
    if existing_profile is not None:
        return existing_profile, False, inherited_from
    return None, True, inherited_from


def _installed_tool_profile(name: str, project: Path) -> str | None:
    configured, profile, _ = _existing_client_profile(name, project)
    if not configured:
        return "coding"
    return profile


def install_client(
    name: str,
    repo: Path,
    project: Path,
    isolate: bool,
    dry_run: bool,
    *,
    force: bool = False,
    db_path: Path | None = None,
    portable: bool = False,
    tool_profile: str | None = None,
) -> None:
    resolved_profile, preserved_legacy, inherited_from = _resolve_client_tool_profile(name, project, tool_profile)
    if preserved_legacy:
        origin = f" from {_shown(inherited_from)}" if inherited_from is not None else ""
        print(f"  Preserving existing profile (full){origin}; pass --tool-profile coding to switch.")
    elif inherited_from is not None:
        print(_shown(f"  Preserving existing profile ({resolved_profile}) from {inherited_from}."))
    if dry_run:
        label = resolved_profile if resolved_profile is not None else "full (existing default)"
        print(f"  Tool profile: {label}")
    agent = client_agent(name)
    use_portable = portable and name in _PROJECT_LOCAL_CLIENTS
    server = allbrain_server(
        repo,
        project,
        agent,
        db_path or db_for(agent, isolate, create=not dry_run),
        portable=use_portable,
        tool_profile=resolved_profile,
    )

    if name == "codex":
        install_codex(
            repo,
            project,
            isolate,
            dry_run,
            force=force,
            db_path=db_path,
            portable=use_portable,
            tool_profile=resolved_profile,
        )
        return
    if name == "zed":
        entry = {"command": server["command"], "args": server["args"], "env": server["env"]}
        merge_server(_zed_config_path(), "context_servers", entry, dry_run, force=force)
        return

    target = _client_target(name, project, server)
    if target is not None:
        path, container, entry, proj_root = target
        merge_server(path, container, entry, dry_run, force=force, project=proj_root)


def _hook_command(event_name: str, db_path: Path | None, *, claude: bool = False) -> str:
    cmd = f"allbrain hook {event_name}"
    if claude:
        cmd = f"{cmd} --claude"
    if db_path is not None:
        raw = str(db_path)
        if os.name == "nt":
            raw = raw.replace("\\", "/")  # Git Bash, which runs Claude hooks, eats backslashes
            if re.search(r'["`$%\x00-\x1f]', raw):  # a shell would act on these inside the quotes below
                raise SystemExit('The database path of a hook must not contain ", `, $ or %.')
        plain = re.fullmatch(r"[\w.:/~-]+", raw) if os.name == "nt" else shlex.quote(raw) == raw
        quoted = raw if plain else f'"{raw}"' if os.name == "nt" else shlex.quote(raw)
        cmd = f"{cmd} --db-path {quoted}"
    return cmd


def _is_allbrain_hook(item: Any) -> bool:
    command = item.get("command") if isinstance(item, dict) else None
    return isinstance(command, str) and command.strip().startswith("allbrain hook ")


def _without_allbrain_hooks(entries: list[Any]) -> list[Any]:
    """Drop our own commands; a user's hook that shares an entry with one of them stays."""
    retained: list[Any] = []
    for entry in entries:
        if _is_allbrain_hook(entry):
            continue
        nested = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(nested, list) and any(map(_is_allbrain_hook, nested)):
            foreign = [item for item in nested if not _is_allbrain_hook(item)]
            if not foreign:
                continue
            entry = {**entry, "hooks": foreign}
        retained.append(entry)
    return retained


def _build_claude_hooks(db_path: Path | None) -> dict[str, dict[str, Any]]:
    matcher = "Edit|Write|MultiEdit|NotebookEdit"
    return {
        "SessionStart": {
            "hooks": [{"type": "command", "command": _hook_command("session-start", db_path, claude=True)}],
        },
        "PreToolUse": {
            "matcher": matcher,
            "hooks": [{"type": "command", "command": _hook_command("pre-edit", db_path, claude=True)}],
        },
        "PostToolUse": {
            "matcher": matcher,
            "hooks": [{"type": "command", "command": _hook_command("post-tool", db_path, claude=True)}],
        },
        "Stop": {
            "hooks": [{"type": "command", "command": _hook_command("stop", db_path, claude=True)}],
        },
        "SessionEnd": {
            "hooks": [{"type": "command", "command": _hook_command("session-end", db_path, claude=True)}],
        },
    }


def _install_claude_hooks(
    project_dir: Path,
    *,
    db_path: Path | None,
    force: bool,
    dry_run: bool,
) -> dict[str, Any]:
    path = project_dir / ".claude" / "settings.json"
    existed = path.exists()
    if existed and not confirm_config_update(path, force=force):
        print(_shown(f"  Skipped {path}"))
        return {"client": "claude", "path": str(path), "installed": False, "skipped": True}

    backup = backup_config_file(path, dry_run) if existed else None
    config = load_json(path)
    hooks_section = config.setdefault("hooks", {})
    if not isinstance(hooks_section, dict):
        raise SystemExit(_shown(f"Expected 'hooks' to be an object in {path}"))

    desired = _build_claude_hooks(db_path)
    for event_name, hook_entry in desired.items():
        existing = hooks_section.get(event_name, [])
        if not isinstance(existing, list):
            raise SystemExit(_shown(f"Expected 'hooks.{event_name}' to be a list in {path}"))
        hooks_section[event_name] = [*_without_allbrain_hooks(existing), hook_entry]

    write_json(path, config, dry_run)
    return {
        "client": "claude",
        "path": str(path),
        "backup": str(backup) if backup else None,
        "installed": True,
        "dry_run": dry_run,
        "events": list(desired.keys()),
    }


def _install_template_hooks(
    client: str,
    project_dir: Path,
    *,
    db_path: Path | None,
    dry_run: bool,
) -> dict[str, Any]:
    path = project_dir / ".allbrain" / "hooks" / f"{client}-hooks.json"
    backup = backup_config_file(path, dry_run) if path.exists() else None
    template = {
        "client": client,
        "note": (
            f"AllBrain lifecycle hook template for {client}. "
            "Wire these commands into your client's hook/rule configuration without overwriting user settings."
        ),
        "hooks": {
            "session-start": _hook_command("session-start", db_path),
            "pre-edit": _hook_command("pre-edit", db_path),
            "post-tool": _hook_command("post-tool", db_path),
            "stop": _hook_command("stop", db_path),
        },
    }
    write_json(path, template, dry_run)
    return {
        "client": client,
        "path": str(path),
        "backup": str(backup) if backup else None,
        "installed": True,
        "template": True,
        "dry_run": dry_run,
        "events": ["session-start", "pre-edit", "post-tool", "stop"],
    }


def install_hooks(
    client: str,
    project_dir: Path,
    *,
    db_path: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install IDE lifecycle hooks for supported clients.

    For Claude Code (``claude`` / ``claude-code``), merges idempotently into
    ``<project_dir>/.claude/settings.json`` with a ``.bak`` backup first.
    For ``cursor`` and ``codex``, writes a non-destructive template guide under
    ``<project_dir>/.allbrain/hooks/<client>-hooks.json``.
    """
    normalized = client.strip().lower()
    if normalized in {"claude", "claude-code"}:
        return _install_claude_hooks(project_dir, db_path=db_path, force=force, dry_run=dry_run)
    if normalized in {"cursor", "codex"}:
        return _install_template_hooks(normalized, project_dir, db_path=db_path, dry_run=dry_run)
    return {
        "client": normalized,
        "installed": False,
        "reason": f"hooks are not supported for client '{client}'",
    }


def _is_allbrain_template(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    note = data.get("note")
    hooks_map = data.get("hooks")
    if not isinstance(note, str) or not note.startswith("AllBrain lifecycle hook template for "):
        return False
    if not isinstance(hooks_map, dict) or not hooks_map:
        return False
    return all(
        isinstance(command, str) and command.strip().startswith("allbrain hook ") for command in hooks_map.values()
    )


def _uninstall_claude_hooks(project_dir: Path, *, dry_run: bool) -> bool:
    path = project_dir / ".claude" / "settings.json"
    if not path.exists():
        print(_shown(f"  Skipped claude hooks: settings not found ({path})"))
        return False
    config = load_json(path)
    hooks_section = config.get("hooks")
    if not isinstance(hooks_section, dict):
        print(_shown(f"  Skipped claude hooks: no AllBrain hooks ({path})"))
        return False
    updated: dict[str, Any] = {}
    removed_events: list[str] = []
    for event_name, entries in hooks_section.items():
        if isinstance(entries, list):
            cleaned = _without_allbrain_hooks(entries)
            if cleaned != entries:
                removed_events.append(event_name)
                if not cleaned:
                    continue
                entries = cleaned
        updated[event_name] = entries
    if not removed_events:
        print(_shown(f"  Skipped claude hooks: no AllBrain hooks ({path})"))
        return False
    backup_config_file(path, dry_run)
    if updated:
        config["hooks"] = updated
    else:
        config.pop("hooks", None)
    write_json(path, config, dry_run)
    print(
        _shown(f"  {'Would remove' if dry_run else 'Removed'} AllBrain hooks ({', '.join(removed_events)}) from {path}")
    )
    return True


def _uninstall_template_hooks(client: str, project_dir: Path, *, dry_run: bool) -> bool:
    path = project_dir / ".allbrain" / "hooks" / f"{client}-hooks.json"
    if not path.exists():
        print(_shown(f"  Skipped {client} hooks: template not found ({path})"))
        return False
    if not _is_allbrain_template(path):
        print(_shown(f"  Kept {path}: not an AllBrain hook template"))
        return False
    backup_config_file(path, dry_run)
    if not dry_run:
        path.unlink()
    print(_shown(f"  {'Would remove' if dry_run else 'Removed'} AllBrain hook template {path}"))
    return True


def uninstall_hooks(client: str, project_dir: Path, *, dry_run: bool = False) -> bool:
    """Remove only the AllBrain hook entries and templates of one client; other files stay."""
    normalized = client.strip().lower()
    if normalized in {"claude", "claude-code"}:
        return _uninstall_claude_hooks(project_dir, dry_run=dry_run)
    if normalized in {"cursor", "codex"}:
        return _uninstall_template_hooks(normalized, project_dir, dry_run=dry_run)
    print(f"  Skipped {client} hooks: hooks are not supported for client '{client}'")
    return False


def _probe_python(repo: Path) -> list[str]:
    if importlib.util.find_spec("fastmcp") is not None:
        return [sys.executable]
    return ["uv", "run", "--project", str(repo), "python"]


def verify(
    repo: Path,
    project: Path,
    *,
    agent: str = "installer-verify",
    db_path: Path | None = None,
    portable: bool = False,
    tool_profile: str | None = None,
) -> None:
    """Launch the same server entry clients get and run the MCP probe against it."""
    server = allbrain_server(
        repo,
        project,
        agent,
        db_path or db_for(agent, False),
        portable=portable,
        tool_profile=tool_profile,
    )
    command = [*_probe_python(repo), "-m", "allbrain.install.probe", json.dumps(server)]
    result = subprocess.run(command, check=False)
    if result.returncode:
        raise SystemExit("VERIFY FAILED — one or more product checks failed")


def _warn_split_databases(project: Path, database: Path, installing: list[str]) -> None:
    """Warn when clients outside this install already use a different database."""
    try:
        from allbrain.ops.clients import database_key, database_usage
    except ImportError:
        return
    target = database_key(database)
    try:
        groups = database_usage(project, exclude=installing)
    except OSError:
        return
    others = [group for group in groups if group["key"] != target]
    for group in others:
        print(_shown(f"  Warning: {', '.join(group['clients'])} already use a different database: {group['path']}"))
    if others:
        print(_shown(f"  This install uses {database}; pass --db-path with one file to share memory across clients."))


def resolve_shared_database(project: Path, db_path: Path | None) -> Path:
    """Pick the shared DB for a config refresh: the explicit one, else the one every client already uses."""
    if db_path is not None:
        return Path(os.path.abspath(db_path.expanduser()))
    try:
        from allbrain.ops.clients import database_usage
    except ImportError:
        return db_for("", False)
    groups = database_usage(project)
    if len(groups) > 1:
        listing = "; ".join(f"{group['path']} ({', '.join(group['clients'])})" for group in groups)
        raise SystemExit(_shown(f"Clients use different databases: {listing}. Pass --db-path to choose one."))
    return Path(groups[0]["path"]) if groups else db_for("", False)


def _resolve_main_db(args: argparse.Namespace, project: Path, repo: Path) -> Path | None:
    explicit_db = Path(os.path.abspath(args.db_path.expanduser())) if args.db_path else None
    if args.isolate:
        return None
    if explicit_db is not None:
        return explicit_db
    if project == repo:
        return (project / ".allbrain.db").resolve()
    return db_for("", False, create=not args.dry_run)


def _run_post_install_verify(
    repo: Path,
    project: Path,
    selected: list[str],
    shared_db: Path | None,
    portable: bool,
    tool_profile: str | None = None,
) -> None:
    if shared_db is None:
        for name in selected:
            profile = tool_profile if tool_profile is not None else _installed_tool_profile(name, project)
            verify(
                repo,
                project,
                db_path=db_for(client_agent(name), True),
                portable=portable,
                tool_profile=profile,
            )
        return
    if tool_profile is not None:
        profiles: list[str | None] = [tool_profile]
    elif selected:
        profiles = list(dict.fromkeys(_installed_tool_profile(name, project) for name in selected))
    else:
        profiles = ["coding"]
    for profile in profiles:
        verify(repo, project, db_path=shared_db, portable=portable, tool_profile=profile)


def _resolve_install_project(project_arg: Path | None, repo: Path) -> Path:
    if project_arg is None:
        return repo.resolve()
    return find_project_root(project_arg).resolve()


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.db_path and args.isolate:
        raise SystemExit("--db-path and --isolate cannot be combined")
    repo = package_repo_root()
    project = _resolve_install_project(args.project, repo)
    # Default to portable (relative) paths when installing into the repo itself,
    # so checked-in configs stay machine-independent.
    portable = bool(getattr(args, "portable", False)) or (project == repo)
    flags = [client for client in CLIENTS if getattr(args, f"select_{client.replace('-', '_')}")]
    selected = list(dict.fromkeys([*args.clients, *flags]))
    if args.all or not selected:
        selected = list(CLIENTS)
    if shutil.which("uv") is None:
        raise SystemExit("uv was not found on PATH: https://docs.astral.sh/uv/")
    shared_db = _resolve_main_db(args, project, repo)
    print(
        _shown(
            f"AllBrain MCP installer\n  Server:  {repo}\n  Project: {project}\n"
            f"  Shared DB: {shared_db or False}\n  Portable: {portable}"
        )
    )
    if shared_db is not None:
        _warn_split_databases(project, shared_db, selected)
    tool_profile = getattr(args, "tool_profile", None)
    want_hooks = bool(getattr(args, "hooks", False))
    for name in selected:
        print(f"[{name}]")
        install_client(
            name,
            repo,
            project,
            args.isolate,
            args.dry_run,
            force=args.force,
            db_path=shared_db,
            portable=portable,
            tool_profile=tool_profile,
        )
        if want_hooks and name in {"claude", "claude-code", "cursor", "codex"}:
            install_hooks(name, project, db_path=shared_db, force=args.force, dry_run=args.dry_run)
    if args.verify and not args.dry_run:
        _run_post_install_verify(repo, project, selected, shared_db, portable, tool_profile=tool_profile)
    print("Done. Restart open clients and approve the AllBrain server when prompted.")


def _strip_codex_allbrain(text: str) -> str:
    """Remove every ``[mcp_servers.allbrain*]`` table from *text*."""
    if not text.strip():
        return ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(_shown(f"Cannot safely update invalid TOML: {exc}")) from exc
    cleaned = _drop_codex_allbrain_tables(text).rstrip()
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    if cleaned.strip():
        try:
            tomllib.loads(cleaned)
        except tomllib.TOMLDecodeError as exc:
            raise SystemExit(_shown(f"Cannot safely update TOML: {exc}")) from exc
    return cleaned


def uninstall_codex(project: Path, dry_run: bool, *, force: bool = True) -> bool:
    path = project / ".codex" / "config.toml"
    if not path.exists():
        print(_shown(f"  Skipped codex: config not found ({path})"))
        return False
    old = path.read_text(encoding="utf-8-sig")
    try:
        cleaned = _strip_codex_allbrain(old)
    except SystemExit as exc:
        raise SystemExit(_shown(f"Cannot safely update TOML at {path}: {exc.code}")) from exc
    if cleaned.strip() == old.strip():
        print(_shown(f"  Skipped codex: no allbrain entry ({path})"))
        return False
    backup_config_file(path, dry_run)
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_config_text(path, cleaned)
    print(_shown(f"  {'Would remove' if dry_run else 'Removed'} allbrain from {path}"))
    return True


def remove_server(path: Path, container: str, dry_run: bool, *, force: bool = True) -> bool:
    if not path.exists():
        print(_shown(f"  Skipped: config not found ({path})"))
        return False
    config = load_json(path)
    tables = server_tables(config, container)
    if not any("allbrain" in table for table in tables):
        print(_shown(f"  Skipped: no allbrain entry ({path})"))
        return False
    backup_config_file(path, dry_run)
    for table in tables:
        table.pop("allbrain", None)
    if len(tables) > 1 and not tables[0]:
        del config[container]["servers"]
    if not config[container]:
        del config[container]
    write_json(path, config, dry_run)
    if path.name == ".mcp.json":
        write_mcp_json_hash(path.parent, config, dry_run)
    return True


def _uninstall_part(path: Path, action: Callable[[], bool], failures: list[str]) -> bool:
    try:
        return bool(action())
    except (Exception, SystemExit) as exc:
        detail = exc.code if isinstance(exc, SystemExit) and exc.code else exc
        reason = " ".join(str(detail).split()) or type(exc).__name__
        failures.append(reason if _shown(path) in reason else f"{path}: {reason}")
        return False


def _uninstall_local_client(name: str, project: Path, dry_run: bool, *, force: bool) -> bool | None:
    failures: list[str] = []
    if name == "codex":
        server_path = project / ".codex" / "config.toml"
        removed = _uninstall_part(server_path, lambda: uninstall_codex(project, dry_run, force=force), failures)
        hooks_path = project / ".allbrain" / "hooks" / "codex-hooks.json"
    elif name == "claude":
        server_path = project / ".mcp.json"
        removed = _uninstall_part(
            server_path, lambda: remove_server(server_path, "mcpServers", dry_run, force=force), failures
        )
        hooks_path = project / ".claude" / "settings.json"
    elif name == "cursor":
        server_path = project / ".cursor" / "mcp.json"
        removed = _uninstall_part(
            server_path, lambda: remove_server(server_path, "mcpServers", dry_run, force=force), failures
        )
        hooks_path = project / ".allbrain" / "hooks" / "cursor-hooks.json"
    else:
        return None
    removed = _uninstall_part(hooks_path, lambda: uninstall_hooks(name, project, dry_run=dry_run), failures) or removed
    if failures:
        raise SystemExit(_shown("; ".join(failures)))
    return bool(removed)


def uninstall_client(name: str, project: Path, dry_run: bool, *, force: bool = True) -> bool:
    local_removed = _uninstall_local_client(name, project, dry_run, force=force)
    if local_removed is not None:
        return local_removed
    if name == "claude-desktop":
        base = Path(os.environ.get("APPDATA", home_config("Library", "Application Support")))
        return remove_server(base / "Claude" / "claude_desktop_config.json", "mcpServers", dry_run, force=force)
    if name == "opencode":
        return remove_server(project / ".opencode" / "opencode.json", "mcp", dry_run, force=force)
    if name == "gemini":
        return remove_server(project / ".gemini" / "settings.json", "mcpServers", dry_run, force=force)
    if name == "antigravity":
        active = home_config(".gemini", "config", "mcp_config.json")
        legacy = home_config(".gemini", "antigravity", "mcp_config.json")
        removed_active = remove_server(active, "mcpServers", dry_run, force=force)
        removed_legacy = remove_server(legacy, "mcpServers", dry_run, force=force) if legacy.exists() else False
        return bool(removed_active or removed_legacy)
    if name == "vscode":
        return remove_server(project / ".vscode" / "mcp.json", "servers", dry_run, force=force)
    if name == "windsurf":
        return remove_server(home_config(".codeium", "windsurf", "mcp_config.json"), "mcpServers", dry_run, force=force)
    if name == "zed":
        if sys.platform == "darwin":
            path = home_config(".config", "zed", "settings.json")
        elif os.name == "nt":
            path = Path(os.environ.get("APPDATA", Path.home())) / "Zed" / "settings.json"
        else:
            path = home_config(".config", "zed", "settings.json")
        return remove_server(path, "context_servers", dry_run, force=force)
    if name == "kiro":
        return remove_server(project / ".kiro" / "settings" / "mcp.json", "mcpServers", dry_run, force=force)
    print(f"  Skipped {name}: unknown client")
    return False
