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
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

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
    return parser.parse_args(argv)


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError) as exc:
        raise SystemExit(f"Cannot safely merge invalid JSON at {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise SystemExit(f"Expected a JSON object at {path}")
    return value


def config_sha256(value: dict[str, Any] | str | bytes) -> str:
    """Return hex sha256 of canonical JSON or raw bytes for integrity tracking."""
    if isinstance(value, bytes):
        raw = value
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    else:
        raw = (json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def backup_config_file(path: Path, dry_run: bool) -> Path | None:
    """Copy *path* to ``path.bak`` when it exists. Returns backup path or None."""
    if not path.exists():
        return None
    backup = path.with_name(path.name + MCP_JSON_BACKUP_SUFFIX)
    print(f"  {'Would backup' if dry_run else 'Backed up'} {path} -> {backup}")
    if not dry_run:
        shutil.copy2(path, backup)
    return backup


def confirm_config_update(path: Path, *, force: bool) -> bool:
    """Ask before overwriting an existing config unless *force* is set."""
    if force or not path.exists():
        return True
    if not sys.stdin.isatty():
        print(
            f"  Existing config at {path} will be merged (non-interactive; use --force to silence).",
            file=sys.stderr,
        )
        return True
    try:
        answer = input(f"  Mevcut config güncellendi, devam edilsin mi? [{path}] [Y/n]: ").strip().lower()
    except EOFError:
        return True
    return answer in ("", "y", "yes", "e", "evet")


def write_mcp_json_hash(project: Path, config: dict[str, Any], dry_run: bool) -> Path:
    """Persist sha256 of the merged ``.mcp.json`` under ``.allbrain/mcp.json.sha256``."""
    hash_path = project / MCP_JSON_HASH_REL
    digest = config_sha256(config)
    print(f"  {'Would write' if dry_run else 'Wrote'} integrity hash {hash_path}")
    if not dry_run:
        hash_path.parent.mkdir(parents=True, exist_ok=True)
        hash_path.write_text(digest + "\n", encoding="utf-8")
    return hash_path


def write_json(path: Path, value: dict[str, Any], dry_run: bool) -> None:
    print(f"  {'Would update' if dry_run else 'Updated'} {path}")
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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
    if existed and not confirm_config_update(path, force=force):
        print(f"  Skipped {path}")
        return

    if existed:
        backup_config_file(path, dry_run)

    config = load_json(path)
    servers = config.setdefault(container, {})
    if not isinstance(servers, dict):
        raise SystemExit(f"Expected '{container}' to be an object in {path}")
    # Preserve other server keys; only upsert allbrain.
    servers["allbrain"] = server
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


def allbrain_server(repo: Path, project: Path, agent: str, db_path: Path, portable: bool = False) -> dict[str, Any]:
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
        ],
        "cwd": str(project),
        "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    }


def db_for(agent: str, isolate: bool) -> Path:
    root = Path.home() / ".allbrain"
    root.mkdir(parents=True, exist_ok=True)
    return root / (f"{agent}.db" if isolate else "allbrain.db")


def install_codex(
    repo: Path,
    project: Path,
    isolate: bool,
    dry_run: bool,
    *,
    force: bool = False,
    db_path: Path | None = None,
    portable: bool = False,
) -> None:
    path = project / ".codex" / "config.toml"
    server = allbrain_server(repo, project, "codex", db_path or db_for("codex", isolate), portable=portable)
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
    old = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    try:
        original_data = tomllib.loads(old)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"Cannot safely update invalid TOML at {path}: {exc}") from exc
    retained: list[str] = []
    removing = False
    for line in old.splitlines(keepends=True):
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
            retained.append(line)
    updated = "".join(retained).rstrip()
    updated = f"{updated}\n\n{block}" if updated else block
    try:
        updated_data = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"Cannot safely update TOML at {path}: {exc}") from exc
    for document in (original_data, updated_data):
        servers = document.get("mcp_servers")
        if isinstance(servers, dict):
            servers.pop("allbrain", None)
            if not servers:
                document.pop("mcp_servers")
    if original_data != updated_data:
        raise SystemExit(f"Cannot safely update TOML at {path}: unrelated configuration would change")
    print(f"  {'Would update' if dry_run else 'Updated'} {path}")
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated, encoding="utf-8")


def client_agent(name: str) -> str:
    """Agent name written into a client's server entry."""
    return "claude-code" if name == "claude" else name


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
) -> None:
    agent = client_agent(name)
    # Portable (relative) paths only make sense for project-local configs;
    # global/user-scope clients keep absolute paths.
    use_portable = portable and name in _PROJECT_LOCAL_CLIENTS
    server = allbrain_server(repo, project, agent, db_path or db_for(agent, isolate), portable=use_portable)

    if name == "codex":
        install_codex(repo, project, isolate, dry_run, force=force, db_path=db_path, portable=use_portable)
    elif name == "claude":
        merge_server(project / ".mcp.json", "mcpServers", server, dry_run, force=force, project=project)
    elif name == "claude-desktop":
        base = Path(os.environ.get("APPDATA", home_config("Library", "Application Support")))
        merge_server(
            base / "Claude" / "claude_desktop_config.json",
            "mcpServers",
            server,
            dry_run,
            force=force,
        )
    elif name == "opencode":
        entry = {"type": "local", "command": [server["command"], *server["args"]], "enabled": True, "timeout": 120000}
        merge_server(project / ".opencode" / "opencode.json", "mcp", entry, dry_run, force=force)
    elif name == "gemini":
        merge_server(project / ".gemini" / "settings.json", "mcpServers", server, dry_run, force=force)
    elif name == "antigravity":
        merge_server(
            home_config(".gemini", "antigravity", "mcp_config.json"),
            "mcpServers",
            server,
            dry_run,
            force=force,
        )
    elif name == "vscode":
        entry = {"type": "stdio", **server}
        merge_server(project / ".vscode" / "mcp.json", "servers", entry, dry_run, force=force)
    elif name == "cursor":
        merge_server(project / ".cursor" / "mcp.json", "mcpServers", server, dry_run, force=force)
    elif name == "windsurf":
        merge_server(
            home_config(".codeium", "windsurf", "mcp_config.json"),
            "mcpServers",
            server,
            dry_run,
            force=force,
        )
    elif name == "zed":
        if sys.platform == "darwin":
            path = home_config(".config", "zed", "settings.json")
        elif os.name == "nt":
            path = Path(os.environ.get("APPDATA", Path.home())) / "Zed" / "settings.json"
        else:
            path = home_config(".config", "zed", "settings.json")
        entry = {"command": server["command"], "args": server["args"], "env": server["env"]}
        merge_server(path, "context_servers", entry, dry_run, force=force)
    elif name == "kiro":
        merge_server(project / ".kiro" / "settings" / "mcp.json", "mcpServers", server, dry_run, force=force)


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
) -> None:
    """Launch the same server entry clients get and run the MCP probe against it."""
    server = allbrain_server(repo, project, agent, db_path or db_for(agent, False), portable=portable)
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
    others = [group for group in database_usage(project, exclude=installing) if group["key"] != target]
    for group in others:
        print(f"  Warning: {', '.join(group['clients'])} already use a different database: {group['path']}")
    if others:
        print(f"  This install uses {database}; pass --db-path with one file to share memory across clients.")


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
        raise SystemExit(f"Clients use different databases: {listing}. Pass --db-path to choose one.")
    return Path(groups[0]["path"]) if groups else db_for("", False)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.db_path and args.isolate:
        raise SystemExit("--db-path and --isolate cannot be combined")
    repo = package_repo_root()
    project = (args.project or repo).resolve()
    # Default to portable (relative) paths when installing into the repo itself,
    # so checked-in configs stay machine-independent.
    portable = bool(getattr(args, "portable", False)) or (project == repo)
    flags = [client for client in CLIENTS if getattr(args, f"select_{client.replace('-', '_')}")]
    selected = list(dict.fromkeys([*args.clients, *flags]))
    if args.all or not selected:
        selected = list(CLIENTS)
    if shutil.which("uv") is None:
        raise SystemExit("uv was not found on PATH: https://docs.astral.sh/uv/")
    explicit_db = Path(os.path.abspath(args.db_path.expanduser())) if args.db_path else None
    if args.isolate:
        shared_db = None
    elif explicit_db is not None:
        shared_db = explicit_db
    elif project == repo:
        shared_db = (project / ".allbrain.db").resolve()
    else:
        shared_db = db_for("", False)
    print(
        f"AllBrain MCP installer\n  Server:  {repo}\n  Project: {project}\n"
        f"  Shared DB: {shared_db or False}\n  Portable: {portable}"
    )
    if shared_db is not None:
        _warn_split_databases(project, shared_db, selected)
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
        )
    if args.verify and not args.dry_run:
        if shared_db is None:
            for name in selected:
                verify(repo, project, db_path=db_for(client_agent(name), True), portable=portable)
        else:
            verify(repo, project, db_path=shared_db, portable=portable)
    print("Done. Restart open clients and approve the AllBrain server when prompted.")


def _strip_codex_allbrain(text: str) -> str:
    """Remove every ``[mcp_servers.allbrain*]`` table from *text*."""
    if not text.strip():
        return ""
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SystemExit(f"Cannot safely update invalid TOML: {exc}") from exc
    retained: list[str] = []
    removing = False
    for line in text.splitlines(keepends=True):
        header = re.fullmatch(r"\s*(\[.*\])\s*(?:#.*)?", line.rstrip("\r\n"))
        if header:
            try:
                table = tomllib.loads(header.group(1))
            except tomllib.TOMLDecodeError:
                table = None
            removing = False
            if isinstance(table, dict):
                servers = table.get("mcp_servers")
                if isinstance(servers, dict) and "allbrain" in servers:
                    removing = True
        if not removing:
            retained.append(line)
    cleaned = "".join(retained).rstrip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if cleaned and not cleaned.endswith("\n"):
        cleaned += "\n"
    if cleaned.strip():
        try:
            tomllib.loads(cleaned)
        except tomllib.TOMLDecodeError as exc:
            raise SystemExit(f"Cannot safely update TOML: {exc}") from exc
    return cleaned


def uninstall_codex(project: Path, dry_run: bool, *, force: bool = True) -> bool:
    path = project / ".codex" / "config.toml"
    if not path.exists():
        print(f"  Skipped codex: config not found ({path})")
        return False
    old = path.read_text(encoding="utf-8-sig")
    cleaned = _strip_codex_allbrain(old)
    if cleaned.strip() == old.strip():
        print(f"  Skipped codex: no allbrain entry ({path})")
        return False
    backup_config_file(path, dry_run)
    print(f"  {'Would remove' if dry_run else 'Removed'} allbrain from {path}")
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(cleaned, encoding="utf-8")
    return True


def remove_server(path: Path, container: str, dry_run: bool, *, force: bool = True) -> bool:
    if not path.exists():
        print(f"  Skipped: config not found ({path})")
        return False
    config = load_json(path)
    servers = config.get(container)
    if not isinstance(servers, dict) or "allbrain" not in servers:
        print(f"  Skipped: no allbrain entry ({path})")
        return False
    backup_config_file(path, dry_run)
    del servers["allbrain"]
    if not servers:
        config.pop(container, None)
    write_json(path, config, dry_run)
    if path.name == ".mcp.json":
        write_mcp_json_hash(path.parent, config, dry_run)
    return True


def uninstall_client(name: str, project: Path, dry_run: bool, *, force: bool = True) -> bool:
    if name == "codex":
        return uninstall_codex(project, dry_run, force=force)
    if name == "claude":
        return remove_server(project / ".mcp.json", "mcpServers", dry_run, force=force)
    if name == "claude-desktop":
        base = Path(os.environ.get("APPDATA", home_config("Library", "Application Support")))
        return remove_server(base / "Claude" / "claude_desktop_config.json", "mcpServers", dry_run, force=force)
    if name == "opencode":
        return remove_server(project / ".opencode" / "opencode.json", "mcp", dry_run, force=force)
    if name == "gemini":
        return remove_server(project / ".gemini" / "settings.json", "mcpServers", dry_run, force=force)
    if name == "antigravity":
        return remove_server(
            home_config(".gemini", "antigravity", "mcp_config.json"),
            "mcpServers",
            dry_run,
            force=force,
        )
    if name == "vscode":
        return remove_server(project / ".vscode" / "mcp.json", "servers", dry_run, force=force)
    if name == "cursor":
        return remove_server(project / ".cursor" / "mcp.json", "mcpServers", dry_run, force=force)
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
