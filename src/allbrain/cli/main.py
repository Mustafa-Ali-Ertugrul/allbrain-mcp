from __future__ import annotations

import json
import os
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm, Prompt

from allbrain import __version__
from allbrain.cli import _diagnostics as diagnostics
from allbrain.config import canonicalize_project_path, default_db_path, find_project_root
from allbrain.server.context import BrainContext
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage.database import open_session, resolve_engine
from allbrain.storage.project_repository import resolve_project_by_key

app = typer.Typer(no_args_is_help=True)
console = Console(stderr=True)


# The MCP server stack (fastmcp, mcp) costs seconds to import; only `start` needs it. These thin
# wrappers keep the names importable (and monkeypatchable in tests) without loading it eagerly.
def create_mcp_server(*args: Any, **kwargs: Any) -> Any:
    from allbrain.server.app import create_mcp_server as _create_mcp_server

    return _create_mcp_server(*args, **kwargs)


def reconcile_stale_sessions(*args: Any, **kwargs: Any) -> list[Any]:
    from allbrain.server.lifecycle import reconcile_stale_sessions as _reconcile

    return _reconcile(*args, **kwargs)


def _resolve_db(db_path: Path | None) -> Path:
    return (db_path or default_db_path()).expanduser().resolve()


def _effective_database_url(database_url: str | None) -> str | None:
    raw = (database_url or "").strip() or os.environ.get("ALLBRAIN_DATABASE_URL", "").strip()
    return raw or None


def _open_checked_engine(check: diagnostics.DatabaseCheck, db_path: Path | None, database_url: str | None) -> Any:
    """Open a database that passed ``check_database``, initialising it only when it is not at head yet."""
    engine = resolve_engine(db_path=db_path, database_url=database_url)
    try:
        if check.needs_init:
            init_db(engine)
    except BaseException:
        engine.dispose()
        raise
    return engine


def _open_repository(db_path: Path) -> BrainRepository:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    return BrainRepository(engine)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"allbrain {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Show version and exit."),
    ] = False,
) -> None:
    """AllBrain MCP command line interface."""


@app.command()
def install(
    clients: Annotated[list[str] | None, typer.Argument(help="Clients to configure (default: all)")] = None,
    all_clients: Annotated[bool, typer.Option("--all", help="Configure every supported client")] = False,
    codex: Annotated[bool, typer.Option("--codex", help="Configure Codex")] = False,
    claude: Annotated[bool, typer.Option("--claude", help="Configure Claude Code")] = False,
    claude_desktop: Annotated[bool, typer.Option("--claude-desktop", help="Configure Claude Desktop")] = False,
    opencode: Annotated[bool, typer.Option("--opencode", help="Configure OpenCode")] = False,
    gemini: Annotated[bool, typer.Option("--gemini", help="Configure Gemini CLI")] = False,
    antigravity: Annotated[bool, typer.Option("--antigravity", help="Configure Antigravity")] = False,
    vscode: Annotated[bool, typer.Option("--vscode", help="Configure VS Code")] = False,
    cursor: Annotated[bool, typer.Option("--cursor", help="Configure Cursor")] = False,
    windsurf: Annotated[bool, typer.Option("--windsurf", help="Configure Windsurf")] = False,
    zed: Annotated[bool, typer.Option("--zed", help="Configure Zed")] = False,
    kiro: Annotated[bool, typer.Option("--kiro", help="Configure Kiro")] = False,
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root to bind.")] = Path("."),
    isolate: Annotated[bool, typer.Option("--isolate", help="Use separate DB per client")] = False,
    db_path: Annotated[
        Path | None,
        typer.Option("--db-path", help="Shared SQLite DB for every selected client (default: ~/.allbrain/allbrain.db)"),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show changes without writing")] = False,
    verify: Annotated[bool, typer.Option("--verify", help="Run MCP handshake after config")] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Skip confirmation when merging over existing MCP configs"),
    ] = False,
    portable: Annotated[
        bool,
        typer.Option("--portable", help="Use relative paths in client configs (for repos shared across machines)."),
    ] = False,
    tool_profile: Annotated[
        str | None,
        typer.Option("--tool-profile", help="Optional AllBrain MCP tool profile for installed client configs."),
    ] = None,
    hooks: Annotated[
        bool,
        typer.Option("--hooks", help="Install IDE lifecycle hooks for supported clients (claude, cursor, codex)."),
    ] = False,
) -> None:
    """Configure MCP clients to connect to AllBrain.

    Supported clients: codex, claude, claude-desktop, opencode, gemini,
    antigravity, vscode, cursor, windsurf, zed, kiro.
    """
    from allbrain.install import main as installer_main

    flags_map = _client_flags_map(
        codex,
        claude,
        claude_desktop,
        opencode,
        gemini,
        antigravity,
        vscode,
        cursor,
        windsurf,
        zed,
        kiro,
    )
    selected_flags = [name.removeprefix("--") for name, on in flags_map.items() if on]
    project_root = find_project_root(project).resolve()
    args = ["--project", str(project_root)]
    optional_flags = (
        ("--isolate", isolate),
        ("--dry-run", dry_run),
        ("--verify", verify),
        ("--force", force),
        ("--portable", portable),
        ("--hooks", hooks),
        ("--all", all_clients),
    )
    for flag, enabled in optional_flags:
        if enabled:
            args.append(flag)
    if db_path is not None:
        args.extend(["--db-path", str(db_path)])
    if tool_profile is not None:
        args.extend(["--tool-profile", tool_profile])
    args.extend(selected_flags)
    if clients:
        args.extend(clients)
    installer_main(args)


def _pick_clients(
    flag_params: dict[str, str],
    flags_map: dict[str, bool],
) -> list[str]:
    """Interactive or flag-based client selection."""
    from allbrain.install import CLIENTS

    selected_flags = [name.removeprefix("--") for name, on in flags_map.items() if on]
    want_all = Confirm.ask("Configure AllBrain for [bold]all[/bold] supported MCP clients?", default=False)
    if not want_all and not selected_flags:
        console.print("\nSupported clients:")
        for i, name in enumerate(CLIENTS, 1):
            console.print(f"  {i:>2}. {name}")
        choices = Prompt.ask(
            "Enter numbers separated by commas (e.g. 1,3,5), or 'all'",
            default="1",
        )
        if choices.strip().lower() == "all":
            return list(CLIENTS)
        indices = [int(c.strip()) for c in choices.split(",") if c.strip().isdigit()]
        return [list(CLIENTS)[i - 1] for i in indices if 1 <= i <= len(list(CLIENTS))]
    if selected_flags:
        return selected_flags
    return list(CLIENTS)


def _save_demo_event(project: Path = Path("."), db_path: Path | None = None) -> None:
    """Prompt user and append a demo event via BrainRepository.append_event."""
    from allbrain.events.schemas import normalize_event_type_name

    resolved_db = (db_path or default_db_path()).expanduser().resolve()
    engine = create_engine_for_path(resolved_db)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        project_path = find_project_root(project).resolve()
        session = repo.create_session(project_path, "cli-onboard")
        task_type = Prompt.ask("Event type", default="task_started")
        task_desc = Prompt.ask("Description", default="Set up AllBrain MCP")
        try:
            event_type = normalize_event_type_name(task_type)
        except ValueError:
            event_type = "task_started"
        event = repo.append_event(
            project_path=project_path,
            session_id=session.id or 0,
            type=event_type,
            source="cli-onboard",
            payload={"description": task_desc, "source": "cli-onboard"},
            agent_id="cli-onboard",
        )
        console.print(f"[green][OK] Event saved[/green] [dim](id: {event.id})[/dim]")
        console.print("  Restart your MCP client and call [bold]list_events()[/bold] to see it.")
    finally:
        engine.dispose()


@app.command()
def onboard(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    codex: Annotated[bool, typer.Option("--codex", help="Configure Codex")] = False,
    claude: Annotated[bool, typer.Option("--claude", help="Configure Claude Code")] = False,
    claude_desktop: Annotated[bool, typer.Option("--claude-desktop", help="Configure Claude Desktop")] = False,
    opencode: Annotated[bool, typer.Option("--opencode", help="Configure OpenCode")] = False,
    gemini: Annotated[bool, typer.Option("--gemini", help="Configure Gemini CLI")] = False,
    antigravity: Annotated[bool, typer.Option("--antigravity", help="Configure Antigravity")] = False,
    vscode: Annotated[bool, typer.Option("--vscode", help="Configure VS Code")] = False,
    cursor: Annotated[bool, typer.Option("--cursor", help="Configure Cursor")] = False,
    windsurf: Annotated[bool, typer.Option("--windsurf", help="Configure Windsurf")] = False,
    zed: Annotated[bool, typer.Option("--zed", help="Configure Zed")] = False,
    kiro: Annotated[bool, typer.Option("--kiro", help="Configure Kiro")] = False,
) -> None:
    """Interactive onboarding wizard - configure, verify, and run your first event."""
    from allbrain.install import main as installer_main
    from allbrain.install import package_repo_root
    from allbrain.install import verify as _verify

    console.print("[bold]AllBrain MCP - Guided Setup[/bold]\n")
    console.print("This wizard will:\n")
    console.print("  1. Pick which MCP client(s) to configure")
    console.print("  2. Install AllBrain for those clients")
    console.print("  3. Run a connectivity check")
    console.print("  4. Save your first event\n")

    # Step 1: pick clients
    flags_map = _client_flags_map(
        codex,
        claude,
        claude_desktop,
        opencode,
        gemini,
        antigravity,
        vscode,
        cursor,
        windsurf,
        zed,
        kiro,
    )
    selected = _pick_clients({}, flags_map)
    if not selected:
        console.print("[yellow]No clients selected. Nothing to do.[/yellow]")
        raise typer.Exit()
    console.print(f"\nSelected: {', '.join(selected)}\n")

    # Step 2: install
    console.print("[bold]Step 2/4 - Installing AllBrain...[/bold]")
    project_root = find_project_root(project).resolve()
    install_args = ["--project", str(project_root)]
    if db_path:
        install_args += ["--db-path", str(db_path)]
    install_args += selected
    installer_main(install_args)
    console.print()

    # Step 3: verify
    console.print("[bold]Step 3/4 - Verifying connectivity...[/bold]")
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        prog.add_task("Running product-level verification...", total=None)
        _verify(package_repo_root(), project_root, db_path=(db_path or None))
    console.print("[green][OK] Verification passed[/green]\n")

    # Step 4: first event
    console.print("[bold]Step 4/4 - Save your first event[/bold]")
    if Confirm.ask("Save a demo event to confirm shared memory is working?", default=True):
        _save_demo_event(project_root, db_path)

    console.print("\n[bold green][OK] AllBrain MCP is ready![/bold green]")
    console.print("  Next: open your MCP client and start using the tools.")
    console.print("  Quick reference: [bold]save_event()[/bold], [bold]list_events()[/bold],")
    console.print("                         [bold]resume_project()[/bold]")
    console.print("  Docs: https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp")


@app.command()
def ui(
    host: Annotated[str, typer.Option("--host", help="Bind address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", "-p", help="Listen port.")] = 8080,
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
) -> None:
    """Start the local operational dashboard (single-page web view)."""
    from allbrain.domains.memory.ui.dashboard_server import start_dashboard

    if database_url is not None:
        start_dashboard(host=host, port=port, db_path=db_path, database_url=database_url)
        return
    start_dashboard(host=host, port=port, db_path=db_path)


@app.command()
def start(
    ctx: typer.Context,
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root to bind.")] = Path("."),
    agent: Annotated[str, typer.Option("--agent", "-a", help="Agent name for the session.")] = "unknown",
    db_path: Annotated[
        Path | None,
        typer.Option("--db-path", help="SQLite DB path. Defaults to ~/.allbrain/allbrain.db."),
    ] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    tool_profile: Annotated[
        str | None,
        typer.Option(
            "--tool-profile",
            help=(
                "Tool profile: 'minimal', 'coding', 'research', 'memory', 'collaboration', 'reasoning', 'core', "
                "or 'full'."
            ),
        ),
    ] = None,
    sandbox: Annotated[
        bool,
        typer.Option(
            "--sandbox",
            help="Run in isolated sandbox mode: temporary SQLite with normal schema and a labeled seed.",
        ),
    ] = False,
) -> None:
    """Start AllBrain MCP server (stdio)."""
    valid_profiles = {"minimal", "coding", "research", "memory", "collaboration", "reasoning", "core", "full"}
    if tool_profile is not None and tool_profile not in valid_profiles:
        console.print(f"[red]Invalid tool profile: {tool_profile!r}. Choose from {sorted(valid_profiles)}[/red]")
        raise typer.Exit(code=2)
    if sandbox:
        db_path_source = ctx.get_parameter_source("db_path")
        url_source = ctx.get_parameter_source("database_url")
        if db_path_source is not None and db_path_source.name == "COMMANDLINE":
            console.print("[red]--sandbox cannot be combined with --db-path.[/red]")
            raise typer.Exit(code=2)
        if url_source is not None and url_source.name == "COMMANDLINE":
            console.print("[red]--sandbox cannot be combined with --database-url.[/red]")
            raise typer.Exit(code=2)
        # Env-provided / dotenv DB is ignored: sandbox never opens a live connection.
        db_path = None
        database_url = None
    if sandbox:
        run_mcp_server(
            project=project,
            agent=agent,
            db_path=db_path,
            tool_profile=tool_profile or "full",
            database_url=database_url,
            sandbox=True,
        )
    else:
        run_mcp_server(
            project=project,
            agent=agent,
            db_path=db_path,
            tool_profile=tool_profile or "full",
            database_url=database_url,
        )


def run_mcp_server(
    project: Path,
    agent: str,
    db_path: Path | None,
    tool_profile: str = "full",
    database_url: str | None = None,
    sandbox: bool = False,
) -> None:
    from allbrain.cli._startup_errors import clean_startup_errors
    from allbrain.cli.stdio_compat import patch_stdio_newlines_for_windows

    with clean_startup_errors(db_path=db_path, database_url=database_url, emit_mcp_error=True, sandbox=sandbox):
        project_path = canonicalize_project_path(find_project_root(project))

    if sandbox:
        if db_path is not None:
            console.print("[red]--sandbox cannot be combined with --db-path.[/red]")
            raise typer.Exit(code=2)
        if database_url is not None:
            console.print("[red]--sandbox cannot be combined with --database-url.[/red]")
            raise typer.Exit(code=2)
        if os.environ.get("ALLBRAIN_DATABASE_URL", "").strip():
            console.log(
                "[yellow]INFO --sandbox ignores ALLBRAIN_DATABASE_URL; using isolated temporary SQLite.[/yellow]"
            )
        from allbrain.cli.sandbox import cleanup_sandbox, create_sandbox_engine

        with clean_startup_errors(db_path=None, database_url=None, emit_mcp_error=True, sandbox=True):
            engine, repository, sandbox_db = create_sandbox_engine(project_path)
        try:
            with clean_startup_errors(db_path=None, database_url=None, emit_mcp_error=True, sandbox=True):
                context = BrainContext(
                    repository=repository,
                    project_path=project_path,
                    active_session=None,
                    agent_name=agent,
                    central_audit_enabled=True,
                )
                reconciled = reconcile_stale_sessions(context)
                if reconciled:
                    console.log(f"Reconciled {len(reconciled)} stale AllBrain session(s)")
                console.log(f"AllBrain MCP started (sandbox) for {project_path}")
                server = create_mcp_server(context, tool_profile=tool_profile)
                patch_stdio_newlines_for_windows()
            server.run(transport="stdio", show_banner=False)
        finally:
            cleanup_sandbox(engine, repository, sandbox_db)
        return

    with clean_startup_errors(db_path=db_path, database_url=database_url, emit_mcp_error=True):
        engine = resolve_engine(db_path=db_path, database_url=database_url)
        try:
            init_db(engine)
            repository = BrainRepository(engine)
            context = BrainContext(
                repository=repository,
                project_path=project_path,
                active_session=None,
                agent_name=agent,
                central_audit_enabled=True,
            )
            reconciled = reconcile_stale_sessions(context)
            if reconciled:
                console.log(f"Reconciled {len(reconciled)} stale AllBrain session(s)")
            console.log(f"AllBrain MCP started for {project_path}")
            server = create_mcp_server(context, tool_profile=tool_profile)
            patch_stdio_newlines_for_windows()
        except Exception:
            engine.dispose()
            raise
    try:
        server.run(transport="stdio", show_banner=False)
    finally:
        repository.close()


def _require_ready_database(db_path: Path | None, database_url: str | None) -> diagnostics.DatabaseCheck:
    """Exit with the reason unless a read-only command may open the database as it is."""
    check = diagnostics.check_database(db_path, database_url)
    if check.missing:
        console.print(f"[red]Database not found: {check.target}[/red]")
        raise typer.Exit(code=1)
    if check.refusal is not None:
        diagnostics.print_report(console, check.refusal)
        raise typer.Exit(code=1)
    return check


@app.command("rebuild-snapshots")
def rebuild_snapshots(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm destructive snapshot rebuild.")] = False,
) -> None:
    """Delete project snapshots and rebuild a baseline snapshot from the event log."""
    if not yes:
        console.print("Refusing to rebuild without --yes (event log is kept; snapshot rows are deleted).")
        raise typer.Exit(code=1)

    from allbrain.server.tools._events import load_events_through_cursor
    from allbrain.snapshot import SnapshotBuilder, SnapshotEngine
    from allbrain.snapshot.constants import MAX_SNAPSHOT_EVENT_COUNT
    from allbrain.storage.snapshot_repo import SnapshotRepo

    resolved_db = _resolve_db(db_path)
    project_path = canonicalize_project_path(find_project_root(project))
    engine = create_engine_for_path(resolved_db)
    init_db(engine)
    repository = BrainRepository(engine)
    try:
        project_row = repository.get_project_by_path(project_path)
        if project_row is None or project_row.id is None:
            console.print(f"No project found for {escape(str(project_path))}")
            raise typer.Exit(code=1)
        snapshot_repo = SnapshotRepo(engine)
        deleted = snapshot_repo.delete_for_project(project_row.id)
        events = load_events_through_cursor(
            repository,
            project_path=project_path,
            batch_size=MAX_SNAPSHOT_EVENT_COUNT,
        )
        if not events:
            console.print_json(data={"deleted_snapshots": deleted, "built": False, "reason": "no_events"})
            return
        snapshot = SnapshotEngine(SnapshotBuilder(include_derived=False), snapshot_repo).build_snapshot(
            project_id=project_row.id,
            events=events,
        )
        console.print_json(
            data={
                "deleted_snapshots": deleted,
                "built": True,
                "snapshot_id": snapshot.id,
                "event_cursor": snapshot.event_cursor,
                "event_count": len(events),
            }
        )
    finally:
        engine.dispose()


@app.command("repair-history")
def repair_history(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root to repair.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="Shared SQLite database.")] = None,
    source_db: Annotated[
        list[Path] | None,
        typer.Option("--source-db", help="Agent DB to merge (repeatable). Default: .allbrain-*.db in target dir."),
    ] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Apply changes; default is dry-run.")] = False,
) -> None:
    from allbrain.storage.history_repair import HistoryRepairer, backup_sqlite

    resolved_db = (db_path or default_db_path()).expanduser().resolve()
    project_path = canonicalize_project_path(find_project_root(project))
    sources = list(source_db or sorted(resolved_db.parent.glob(".allbrain-*.db")))
    if not apply:
        _require_ready_database(resolved_db, None)
    engine = create_engine_for_path(resolved_db)
    if apply:
        init_db(engine)
    repairer = HistoryRepairer(engine, project_path=project_path, target_path=resolved_db)
    with diagnostics.safe_read(console):
        report = repairer.inspect(sources)
    console.print_json(data={"mode": "apply" if apply else "dry-run", **report})
    if not apply:
        engine.dispose()
        return
    backup = backup_sqlite(resolved_db)
    result = repairer.apply(sources)
    console.print_json(data={"backup": str(backup), **result})
    engine.dispose()


@app.command()
def verify(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    agent: Annotated[str, typer.Option("--agent", "-a", help="Agent name for the session.")] = "cli-verify",
) -> None:
    """Run product-level verification: handshake, save_event, list_events, resume_project."""
    from allbrain.install import package_repo_root
    from allbrain.install import verify as _verify

    resolved_db = _resolve_db(db_path)
    project_path = find_project_root(project).resolve()
    console.log(f"Verifying AllBrain at {project_path} (db: {resolved_db})")
    _verify(package_repo_root(), project_path, agent=agent, db_path=resolved_db)


def _collect_status_counts(engine: Any, project_path: str | Path) -> tuple[int, int, int, int]:
    from sqlalchemy import func
    from sqlmodel import select as sql_select

    from allbrain.storage.repository import Event, Session

    with engine.connect() as conn:
        db_events = int(conn.execute(sql_select(func.count()).select_from(Event)).scalar_one())
        db_sessions = int(conn.execute(sql_select(func.count()).select_from(Session)).scalar_one())
        with open_session(engine) as db:
            project = resolve_project_by_key(db, str(project_path))
        proj_id = project.id if project is not None else None
        if proj_id is None:
            return 0, 0, db_events, db_sessions
        project_events = int(
            conn.execute(sql_select(func.count()).select_from(Event).where(Event.project_id == proj_id)).scalar_one()
        )
        project_sessions = int(
            conn.execute(
                sql_select(func.count()).select_from(Session).where(Session.project_id == proj_id)
            ).scalar_one()
        )
        return project_events, project_sessions, db_events, db_sessions


def _print_status_summary(
    *,
    project_events: int,
    project_sessions: int,
    db_events: int,
    db_sessions: int,
    backups: list[Path],
) -> None:
    if project_events != db_events:
        console.print(f"Events:   {project_events} (project) / {db_events} (database)")
        console.print(f"Sessions: {project_sessions} (project) / {db_sessions} (database)")
    else:
        console.print(f"Events:   {project_events}")
        console.print(f"Sessions: {project_sessions}")

    if backups:
        console.print(f"Backups:  {len(backups)}")
        for item in backups[-3:]:
            console.print(f"          {item.name}")
    else:
        console.print("Backups:  none")


@app.command()
def status(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Show database path, event count, session count, and backup files."""
    effective_url = _effective_database_url(database_url)
    project_path = canonicalize_project_path(find_project_root(project))
    resolved_db = _resolve_db(db_path)
    backups = [] if effective_url else sorted(resolved_db.parent.glob(f"{resolved_db.name}.bak-*"))
    check = diagnostics.check_database(resolved_db, effective_url)

    if check.missing:
        if json_output:
            console.print_json(
                data={
                    "project": str(project_path),
                    "database": str(check.target),
                    "exists": False,
                    "events": 0,
                    "sessions": 0,
                    "backups": [],
                }
            )
            return
        console.print(f"Project:  {escape(str(project_path))}")
        console.print(f"Database: {check.target}")
        console.print("Exists:   False")
        return
    if check.refusal is not None:
        diagnostics.print_status_report(
            console, check.refusal, project=str(project_path), backups=backups, json_output=json_output
        )
        raise typer.Exit(code=1)

    engine = _open_checked_engine(check, resolved_db, effective_url)
    db_label = engine.url.render_as_string(hide_password=True) if effective_url else str(resolved_db)
    try:
        with diagnostics.safe_read(console, sqlite=check.target is not None):
            project_events, project_sessions, db_events, db_sessions = _collect_status_counts(engine, project_path)
    finally:
        engine.dispose()

    if json_output:
        console.print_json(
            data={
                "project": str(project_path),
                "database": db_label,
                "exists": True,
                "events": project_events,
                "sessions": project_sessions,
                "total_events": db_events,
                "total_sessions": db_sessions,
                "backups": [b.name for b in backups[-5:]],
            }
        )
        return

    console.print(f"Project:  {escape(str(project_path))}")
    console.print(f"Database: {db_label}")
    console.print("Exists:   True")
    _print_status_summary(
        project_events=project_events,
        project_sessions=project_sessions,
        db_events=db_events,
        db_sessions=db_sessions,
        backups=backups,
    )


@app.command()
def events(
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max events to show.")] = 20,
    event_type: Annotated[str | None, typer.Option("--type", help="Filter by event type.")] = None,
    agent: Annotated[str | None, typer.Option("--agent", "-a", help="Filter by agent id.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """List the most recent events from project memory, the newest last."""
    effective_url = _effective_database_url(None)
    resolved_db = _resolve_db(db_path)
    project_path = canonicalize_project_path(find_project_root(project))

    check = _require_ready_database(resolved_db, effective_url)
    engine = _open_checked_engine(check, resolved_db, effective_url)
    repository = BrainRepository(engine)
    try:
        with diagnostics.safe_read(console):
            rows = repository.list_events(
                project_path=project_path,
                type=event_type,
                agent_id=agent,
                limit=limit,
            )
    finally:
        engine.dispose()

    if json_output:
        console.print_json(data=[r.model_dump(mode="json") for r in rows])
        return

    if not rows:
        console.print("[yellow]No events found.[/yellow]")
        return

    for ev in rows:
        when = str(ev.created_at)[:19] if ev.created_at else "-"
        console.print(f"[dim]{when}[/dim]  [bold]{ev.type:<24}[/bold]  agent={ev.agent_id or '-'}  id={str(ev.id)[:8]}")


@app.command()
def processes(
    kill: Annotated[bool, typer.Option("--kill", help="Terminate all AllBrain MCP processes.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show actions without killing.")] = False,
) -> None:
    """List (and optionally terminate) running AllBrain MCP server processes."""
    from allbrain.ops import kill_allbrain_processes, list_allbrain_processes

    procs = list_allbrain_processes()
    console.print(f"Found {len(procs)} AllBrain MCP process(es)")
    for proc in procs:
        console.print(f"  pid={proc['pid']} {str(proc.get('cmdline', ''))[:120]}")

    if not kill or dry_run:
        if dry_run:
            console.print("[yellow]Dry-run: not killing.[/yellow]")
        return

    killed = kill_allbrain_processes()
    ok = sum(1 for item in killed if item.get("killed"))
    console.print(f"Terminated {ok}/{len(killed)} process(es)")


@app.command()
def backup(
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Backup output path.")] = None,
) -> None:
    """Create a timestamped backup of the AllBrain database."""
    from allbrain.storage.history_repair import backup_sqlite

    resolved_db = _resolve_db(db_path)
    if not resolved_db.exists():
        console.print(f"[red]Database not found: {resolved_db}[/red]")
        raise typer.Exit(code=1)

    if output and output.exists() and output.samefile(resolved_db):
        console.print("[red]--output is the live database; choose another file.[/red]")
        raise typer.Exit(code=1)
    dest = backup_sqlite(resolved_db)
    if output:
        import shutil

        shutil.copy2(str(dest), str(output))
        dest = output
    console.print(f"Backup saved: {dest}")


def _doctor_clients(*, project: Path, json_output: bool, db_path: Path | None = None) -> None:
    from allbrain.ops import build_clients_report, format_clients_report

    report = build_clients_report(project, db_path=db_path)
    if json_output:
        console.print_json(data=report)
        return
    # Names and paths come from config files of the repository: no markup and no terminal control characters.
    text = "".join(char if char.isprintable() or char == "\n" else "?" for char in format_clients_report(report))
    console.print(text, markup=False, highlight=False, soft_wrap=True)


def _run_integrity_check(engine: Any, project: Path | None, enabled: bool = True, console: Console = console) -> bool:
    """Run the SQLite integrity_check plus the payload hash-chain audit."""
    from sqlalchemy import text as sqla_text

    if not enabled:
        return True
    ok = True
    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            result = conn.execute(sqla_text("PRAGMA integrity_check")).scalar()
        if result != "ok":
            console.print(f"[red]FAIL  Integrity: {result}[/red]")
            ok = False

    repository = BrainRepository(engine, owns_engine=False)
    audit = repository.verify_integrity(project)
    if audit["ok"]:
        console.print(
            f"PASS  Integrity: {audit['total_events']} events, hash chain verified; "
            f"row_mismatches=0, unhashed_events={audit['unhashed_events']}, "
            f"unsealed_events={audit['unsealed_events']}"
        )
    else:
        mismatches = ", ".join(str(pos) for pos in audit["mismatches"])
        row_mismatches = ", ".join(str(pos) for pos in audit["row_mismatches"])
        details = []
        if mismatches:
            details.append(f"hash mismatch(es) at stream position(s) {mismatches}")
        if row_mismatches:
            details.append(f"row mismatch(es) at stream position(s) {row_mismatches}")
        console.print(
            f"[red]FAIL  Integrity: {'; '.join(details)} (of {audit['total_events']} events); "
            f"row_mismatches={len(audit['row_mismatches'])}, unhashed_events={audit['unhashed_events']}, "
            f"unsealed_events={audit['unsealed_events']}[/red]"
        )
        ok = False
    return ok


def _run_doctor_db_checks(
    engine: Any,
    *,
    db_file: Path | None,
    project: Path,
    verify_integrity: bool,
    console: Console = console,
) -> bool:
    from sqlalchemy import func
    from sqlalchemy import inspect as sa_inspect
    from sqlmodel import select as sql_select

    from allbrain.storage.repository import Event, Session

    health = True
    if db_file is not None and db_file.exists():
        size = db_file.stat().st_size
        console.print(f"PASS  DB file:  {db_file.name} ({size / 1024:.1f} KB)")
    else:
        console.print(f"PASS  Database: {engine.url.render_as_string(hide_password=True)}")

    try:
        with engine.connect():
            console.print("PASS  Connection: ok")
    except Exception as exc:
        console.print(f"[red]FAIL  Connection: {exc}[/red]")
        health = False

    tables = sa_inspect(engine).get_table_names()
    console.print(f"PASS  Tables:    {', '.join(t for t in tables if not t.startswith('_'))}")

    with engine.connect() as conn:
        active_count = conn.execute(
            sql_select(func.count()).select_from(Session).where(Session.status == "active")
        ).scalar_one()
        event_count = conn.execute(sql_select(func.count()).select_from(Event)).scalar_one()
    if active_count:
        console.print(f"[yellow]INFO  Active sessions: {active_count} (may need reconciliation)[/yellow]")
    else:
        console.print("PASS  Active sessions: 0")
    console.print(f"PASS  Events:    {event_count} total")

    if not _check_migrations(engine, console):
        health = False
    health &= _run_integrity_check(engine, project, verify_integrity, console)
    return health


@app.command()
def doctor(
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root for client configs.")] = Path("."),
    clients: Annotated[
        bool,
        typer.Option("--clients", help="Inspect MCP client configs and running AllBrain processes."),
    ] = False,
    inventory: Annotated[
        bool,
        typer.Option("--inventory", help="Show registered MCP resources and prompts inventory."),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option("--verify", help="Verify the static inventory against a live MCP server."),
    ] = False,
    verify_integrity: Annotated[
        bool,
        typer.Option("--verify-integrity", help="Run database integrity check."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")] = False,
) -> None:
    """Check database health; optionally inspect multi-client MCP installs."""
    project = find_project_root(project)
    if clients:
        _doctor_clients(project=project, json_output=json_output, db_path=db_path)
        return
    if inventory or verify:
        _doctor_inventory(project=project, verify=verify, json_output=json_output)
        return

    effective_url = _effective_database_url(database_url)
    resolved_db = _resolve_db(db_path)
    check = diagnostics.check_database(resolved_db, effective_url, verify_chain=verify_integrity)
    if check.missing and not json_output:
        console.print(f"[red]FAIL  Database not found: {check.target}[/red]")
        raise typer.Exit(code=1)

    def run_checks(out: Console) -> bool:
        if check.refusal is not None and check.target is not None:
            engine = diagnostics.open_readonly_engine(check.target)  # not ready: leave the file as it is
        else:
            engine = _open_checked_engine(check, resolved_db, effective_url)
        try:
            db_file = None if effective_url else resolved_db
            healthy = _run_doctor_db_checks(
                engine, db_file=db_file, project=project, verify_integrity=verify_integrity, console=out
            )
            diagnostics.print_foreign_key_warnings(engine, out)
            return healthy
        finally:
            engine.dispose()

    if not diagnostics.run_doctor(console, check, json_output=json_output, run_checks=run_checks):
        raise typer.Exit(code=1)
    if not json_output:
        console.print("\nAll checks passed.")


def _check_migrations(engine: Any, console: Console = console) -> bool:
    old_stderr = sys.stderr
    try:
        from io import StringIO

        import alembic.command

        from allbrain.storage.database import _alembic_config

        buf = StringIO()
        sys.stderr = buf
        try:
            alembic_cfg = _alembic_config(engine)
            if isinstance(console.file, StringIO):  # recording for --json: keep alembic's own line off stdout
                alembic_cfg.stdout = buf
            alembic.command.check(alembic_cfg)
            console.print("PASS  Migrations: up to date")
            return True
        except SystemExit as exc:
            if exc.code == 0:
                console.print("PASS  Migrations: up to date")
                return True
            console.print(f"[red]FAIL  Migrations: {buf.getvalue().strip()}[/red]")
            return False
        except Exception as exc:
            console.print(f"[yellow]INFO  Migration check: {exc}[/yellow]")
            return True
        finally:
            sys.stderr = old_stderr
    except (ImportError, FileNotFoundError):
        console.print("INFO  Migrations: alembic not configured (SQLite schema managed at startup)")
        return True
    finally:
        sys.stderr = old_stderr


def _doctor_inventory(*, project: Path, verify: bool, json_output: bool) -> None:
    from allbrain.ops.inventory import (
        build_prompt_inventory,
        build_resource_inventory,
        verify_inventory_against_server,
    )

    resources = build_resource_inventory()
    prompts = build_prompt_inventory()

    if not verify:
        report = {
            "resources": [{"uri": r["uri"], "name": r["name"]} for r in resources],
            "prompts": [{"name": p["name"], "parameters": p["parameters"]} for p in prompts],
        }
        if json_output:
            console.print_json(data=report)
            return
        console.print(f"PASS  Resources: {len(resources)} registered")
        for res in resources:
            console.print(f"      - {res['uri']} ({res['name']})")
        console.print(f"PASS  Prompts:   {len(prompts)} registered")
        for prm in prompts:
            console.print(f"      - {prm['name']}({', '.join(prm['parameters'])})")
        return

    client = _live_inventory_client(project)
    result = verify_inventory_against_server(client)
    if json_output:
        console.print_json(data=result)
    else:
        console.print("Inventory verification against live MCP server:")
        console.print(f"  Resources matched: {len(result['resources']['matched'])}")
        console.print(f"  Resources missing:  {len(result['resources']['missing'])}")
        console.print(f"  Resources extra:    {len(result['resources']['extra'])}")
        console.print(f"  Prompts matched:    {len(result['prompts']['matched'])}")
        console.print(f"  Prompts missing:    {len(result['prompts']['missing'])}")
        console.print(f"  Prompts extra:      {len(result['prompts']['extra'])}")
    if not result["ok"]:
        raise typer.Exit(code=1)
    console.print("\nInventory matches server.")


def _live_inventory_client(project: Path):
    try:
        from allbrain_sdk import AllBrainClient
    except ImportError as exc:
        console.print(
            "[red]allbrain-sdk is required for live inventory verification. "
            "Install with 'pip install allbrain-sdk' or 'uv sync'.[/red]"
        )
        raise typer.Exit(code=1) from exc

    client = AllBrainClient(project=str(project), agent="cli-verify")
    return client


@app.command()
def restart(
    all_clients: Annotated[bool, typer.Option("--all", help="Kill servers and refresh all client configs.")] = False,
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root for install rewrite.")] = Path("."),
    reinstall: Annotated[bool, typer.Option("--reinstall/--no-reinstall", help="Rewrite client configs.")] = True,
    verify_after: Annotated[
        bool, typer.Option("--verify/--no-verify", help="Run MCP handshake after restart.")
    ] = False,
    db_path: Annotated[
        Path | None,
        typer.Option(
            "--db-path", help="Shared SQLite DB for rewritten configs (default: the one clients already use)."
        ),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show actions without killing/writing.")] = False,
) -> None:
    """Restart AllBrain MCP server processes (and optionally reinstall client configs)."""
    from allbrain.install import resolve_shared_database
    from allbrain.ops import kill_allbrain_processes, list_allbrain_processes

    if not all_clients:
        console.print("Specify --all to restart AllBrain MCP across clients.")
        raise typer.Exit(code=2)

    project_path = find_project_root(project).resolve()
    shared_db = resolve_shared_database(project_path, db_path) if reinstall or verify_after else None
    if shared_db is not None:
        console.print(f"Shared DB: {shared_db}")

    procs = list_allbrain_processes()
    console.print(f"Found {len(procs)} AllBrain MCP process(es)")
    for proc in procs:
        console.print(f"  pid={proc['pid']} {proc['cmdline'][:140]}")

    if dry_run:
        console.print("[yellow]Dry-run: not killing processes or rewriting configs.[/yellow]")
        return

    killed = kill_allbrain_processes()
    ok = sum(1 for item in killed if item.get("killed"))
    console.print(f"Terminated {ok}/{len(killed)} process(es)")

    if reinstall:
        from allbrain.install import CLIENTS, install_client, package_repo_root

        repo = package_repo_root()
        console.print(f"Refreshing client configs under {escape(str(project_path))}")
        for name in CLIENTS:
            console.print(f"[{name}]")
            install_client(
                name,
                repo,
                project_path,
                isolate=False,
                dry_run=False,
                db_path=shared_db,
                portable=(project_path == repo),
            )

    if verify_after:
        from allbrain.install import package_repo_root
        from allbrain.install import verify as _verify

        _verify(package_repo_root(), project_path, db_path=shared_db)

    console.print("Done. Re-open or reconnect MCP clients so they spawn a fresh AllBrain process.")


def _client_flags_map(
    codex: bool = False,
    claude: bool = False,
    claude_desktop: bool = False,
    opencode: bool = False,
    gemini: bool = False,
    antigravity: bool = False,
    vscode: bool = False,
    cursor: bool = False,
    windsurf: bool = False,
    zed: bool = False,
    kiro: bool = False,
) -> dict[str, bool]:
    return {
        "--codex": codex,
        "--claude": claude,
        "--claude-desktop": claude_desktop,
        "--opencode": opencode,
        "--gemini": gemini,
        "--antigravity": antigravity,
        "--vscode": vscode,
        "--cursor": cursor,
        "--windsurf": windsurf,
        "--zed": zed,
        "--kiro": kiro,
    }


def _select_uninstall_clients(clients: list[str] | None, all_clients: bool, flags_map: dict[str, bool]) -> list[str]:
    from allbrain.install import CLIENTS

    if clients:
        unknown = [c for c in clients if c not in CLIENTS]
        if unknown:
            console.print(f"[red]Unknown client(s): {', '.join(unknown)}. Choose from {', '.join(CLIENTS)}[/red]")
            raise typer.Exit(code=2)

    selected_flags = [name.removeprefix("--") for name, on in flags_map.items() if on]
    if all_clients or (not clients and not selected_flags):
        return list(CLIENTS)

    seen: set[str] = set()
    selected: list[str] = []
    for c in (clients or []) + selected_flags:
        if c not in seen:
            seen.add(c)
            selected.append(c)
    return selected


def _delete_database_files(db_path: Path | None, dry_run: bool) -> None:
    db = _resolve_db(db_path)
    paths = [db, *(Path(f"{db}{suffix}") for suffix in ("-wal", "-shm", ".startup.log", ".init-lock"))]
    try:
        for path in paths:
            if not path.exists():
                continue
            label = "database" if path == db else "database sidecar"
            if dry_run:
                console.print(f"  Would delete {label}: {escape(str(path))}")
            else:
                path.unlink()
                console.print(f"  Deleted {label}: {escape(str(path))}")
        data_dir = db.parent
        if data_dir.exists() and not list(data_dir.iterdir()):
            if dry_run:
                console.print(f"  Would remove empty directory: {data_dir}")
            else:
                data_dir.rmdir()
                console.print(f"  Removed empty directory: {data_dir}")
    except OSError as exc:
        console.print(
            f"[red]Could not delete database files: {exc}. Close running AllBrain processes "
            "(allbrain processes --kill) and retry.[/red]"
        )
        raise typer.Exit(code=1) from exc


def _find_legacy_subfolder_configs(selected: list[str], raw_project: Path) -> list[tuple[str, Path]]:
    """Return ``(client, path)`` for selected project-local AllBrain configs under *raw_project*."""
    from allbrain.install import _PROJECT_LOCAL_CLIENTS, load_json, server_tables
    from allbrain.ops.clients import _parse_codex_toml, client_config_locations

    found: list[tuple[str, Path]] = []
    for name in selected:
        if name not in _PROJECT_LOCAL_CLIENTS:
            continue
        locations = client_config_locations(name, raw_project)
        if not locations:
            continue
        path, container = locations[0]
        if not path.is_file():
            continue
        try:
            if name == "codex" or path.suffix == ".toml":
                configured = _parse_codex_toml(path) is not None
            else:
                configured = any("allbrain" in table for table in server_tables(load_json(path), container))
        except (OSError, UnicodeError, ValueError, SystemExit):
            configured = False
        if configured:
            found.append((name, path))
    return found


def _warn_legacy_subfolder_configs(selected: list[str], raw_project: Path, project_root: Path) -> None:
    found = _find_legacy_subfolder_configs(selected, raw_project)
    if not found:
        return
    console.print(
        f"Note: uninstall targeted the git root ({project_root}) and left existing subfolder config(s) untouched:",
        style="yellow",
        markup=False,
        soft_wrap=True,
    )
    for name, path in found:
        console.print(f"  - {name}: {path}", markup=False, soft_wrap=True)
    console.print(
        "[yellow]Remove the 'allbrain' entry from those file(s) manually if they are from "
        "an earlier subfolder install.[/yellow]"
    )


@app.command()
def uninstall(
    clients: Annotated[list[str] | None, typer.Argument(help="Clients to unconfigure (default: all)")] = None,
    all_clients: Annotated[bool, typer.Option("--all", help="Unconfigure every supported client")] = False,
    codex: Annotated[bool, typer.Option("--codex", help="Unconfigure Codex")] = False,
    claude: Annotated[bool, typer.Option("--claude", help="Unconfigure Claude Code")] = False,
    claude_desktop: Annotated[bool, typer.Option("--claude-desktop", help="Unconfigure Claude Desktop")] = False,
    opencode: Annotated[bool, typer.Option("--opencode", help="Unconfigure OpenCode")] = False,
    gemini: Annotated[bool, typer.Option("--gemini", help="Unconfigure Gemini CLI")] = False,
    antigravity: Annotated[bool, typer.Option("--antigravity", help="Unconfigure Antigravity")] = False,
    vscode: Annotated[bool, typer.Option("--vscode", help="Unconfigure VS Code")] = False,
    cursor: Annotated[bool, typer.Option("--cursor", help="Unconfigure Cursor")] = False,
    windsurf: Annotated[bool, typer.Option("--windsurf", help="Unconfigure Windsurf")] = False,
    zed: Annotated[bool, typer.Option("--zed", help="Unconfigure Zed")] = False,
    kiro: Annotated[bool, typer.Option("--kiro", help="Unconfigure Kiro")] = False,
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="Database to delete with --delete-data.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show changes without writing")] = False,
    delete_data: Annotated[bool, typer.Option("--delete-data", help="Also delete the database")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Skip deletion confirmation")] = False,
) -> None:
    """Remove AllBrain from MCP client configs.

    Reverses the install command. Removes the `allbrain` entry from each
    client's MCP configuration file. Optionally deletes the shared database.
    """
    flags_map = _client_flags_map(
        codex, claude, claude_desktop, opencode, gemini, antigravity, vscode, cursor, windsurf, zed, kiro
    )
    selected = _select_uninstall_clients(clients, all_clients, flags_map)

    if delete_data and not dry_run:
        resolved_db = _resolve_db(db_path)
        console.print(f"  Database to delete: {resolved_db}")
        if not yes:
            try:
                confirmed = typer.confirm("Delete this database?", default=False)
            except typer.Abort:
                console.print("Deletion cancelled; nothing was changed.")
                raise typer.Exit(code=1) from None
            if not confirmed:
                console.print("Deletion cancelled; nothing was changed.")
                return

    raw_project = project.expanduser().resolve()
    project_root = find_project_root(project).resolve()

    console.print("Uninstalling AllBrain from MCP clients:")
    for name in selected:
        print(f"  [{name}]")
        from allbrain.install import uninstall_client

        uninstall_client(name, project_root, dry_run)

    if os.path.normcase(os.path.realpath(raw_project)) != os.path.normcase(os.path.realpath(project_root)):
        _warn_legacy_subfolder_configs(selected, raw_project, project_root)

    if delete_data:
        _delete_database_files(db_path, dry_run)

    if not dry_run:
        console.print("Done. Restart affected clients to complete removal.")


@app.command("export")
def export_cmd(
    output: Annotated[Path, typer.Option("--output", "-o", help="Destination JSONL file path.")],
    project: Annotated[Path, typer.Option("--project", "-p", help="Project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    no_memories: Annotated[
        bool, typer.Option("--no-memories", help="Exclude structured memories from export.")
    ] = False,
) -> None:
    """Export a project's sessions, events, and optional memories to JSONL."""
    from allbrain.models.schemas import UserInputError
    from allbrain.storage.history_repair import export_project_jsonl

    project_path = canonicalize_project_path(find_project_root(project))
    check = _require_ready_database(db_path, _effective_database_url(database_url))
    engine = _open_checked_engine(check, db_path, database_url)
    try:
        with diagnostics.safe_read(console, sqlite=check.target is not None):
            result = export_project_jsonl(engine, project_path, output, include_memories=not no_memories)
    except UserInputError as exc:
        console.print(f"[red]{escape(str(exc))}. Run export in the project folder or pass --project.[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        engine.dispose()
    console.print_json(data=result)


@app.command("import")
def import_cmd(
    input_path: Annotated[Path, typer.Argument(help="Source JSONL file path.")],
    project: Annotated[Path, typer.Option("--project", "-p", help="Target project root.")] = Path("."),
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Validate and report without writing")] = False,
) -> None:
    """Import sessions, events, and memories from a JSONL export into a project."""
    from allbrain.models.schemas import UserInputError
    from allbrain.storage.history_repair import backup_sqlite, import_project_jsonl
    from allbrain.storage.jsonl_controls import load_validated_jsonl_records

    if not input_path.exists():
        console.print(f"[red]Input file not found: {escape(str(input_path))}[/red]")
        raise typer.Exit(code=1)

    try:
        records = load_validated_jsonl_records(input_path)
    except UserInputError as exc:
        console.print(f"[red]Cannot import {escape(str(input_path))}: {escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc

    if dry_run:
        counts = {"sessions": 0, "events": 0, "memories": 0, "ignored_records": 0}
        for row in records:
            record_type = str(row.get("record_type") or "event")
            if record_type == "session":
                counts["sessions"] += 1
            elif record_type == "memory":
                counts["memories"] += 1
            elif record_type == "event":
                counts["events"] += 1
            else:
                counts["ignored_records"] += 1
        console.print_json(
            data={
                "mode": "dry-run",
                "input": str(input_path),
                "target_project_path": canonicalize_project_path(find_project_root(project)),
                "would_import_sessions": counts["sessions"],
                "would_import_events": counts["events"],
                "would_import_memories": counts["memories"],
                "ignored_records": counts["ignored_records"],
                "note": (
                    "Records already present in the target are skipped during the real import "
                    "and are not reflected in these counts."
                ),
            }
        )
        return

    database_url = _effective_database_url(database_url)
    project_path = canonicalize_project_path(find_project_root(project))
    engine = resolve_engine(db_path=db_path, database_url=database_url)
    backup_path: Path | None = None
    try:
        if engine.dialect.name == "sqlite":
            database = engine.url.database
            if database:
                target_db_path = Path(database).expanduser().resolve()
                if target_db_path.is_file():
                    try:
                        backup_path = backup_sqlite(target_db_path)
                    except Exception as exc:
                        console.print(f"[red]Backup failed; import aborted: {exc}[/red]")
                        raise typer.Exit(code=1) from exc
        init_db(engine)
        result = import_project_jsonl(engine, input_path, project_path, records=records)
    finally:
        engine.dispose()
    if backup_path:
        result = {"backup": str(backup_path), **result}
    console.print_json(data=result)


def _parse_hook_payload(json_input: str | None) -> dict[str, Any]:
    raw = ""
    if json_input is not None:
        raw = json_input.strip()
    elif sys.stdin is not None and not sys.stdin.isatty():
        try:
            raw = sys.stdin.read().strip()
        except OSError:
            raw = ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_hook_file(file_arg: str | None, payload: dict[str, Any]) -> str | None:
    candidates: list[Any] = [file_arg, payload.get("file_path"), payload.get("file")]
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        candidates.extend([tool_input.get("file_path"), tool_input.get("notebook_path"), tool_input.get("path")])
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _relative_lock_candidate(absolute: Path, project_root: Path, *, resolve: bool) -> str | None:
    try:
        if resolve:
            rel = absolute.resolve().relative_to(project_root.resolve())
        else:
            lex_abs = Path(os.path.abspath(str(absolute)))
            lex_root = Path(os.path.abspath(str(project_root)))
            rel = lex_abs.relative_to(lex_root)
        return rel.as_posix()
    except (OSError, ValueError):
        return None


def _candidate_lock_paths(target_file: str, project_path: str | Path, base_dir: str | Path | None = None) -> list[str]:
    from allbrain.models.schemas import UserInputError
    from allbrain.storage.collab_repository import _normalize_lock_path

    if not target_file or not target_file.strip():
        return []
    candidates: list[str] = []
    try:
        raw = Path(target_file).expanduser()
        base = Path(base_dir).expanduser() if base_dir is not None else Path.cwd()
        absolute = raw if raw.is_absolute() else base / raw
        for resolve in (True, False):
            rel = _relative_lock_candidate(absolute, Path(project_path), resolve=resolve)
            norm_rel = _normalize_lock_path(rel) if rel is not None else ""
            if norm_rel and norm_rel not in candidates:
                candidates.append(norm_rel)
    except (OSError, ValueError, UserInputError):
        pass
    if base_dir is None:
        try:
            norm_raw = _normalize_lock_path(target_file)
            if norm_raw and norm_raw not in candidates:
                candidates.append(norm_raw)
        except UserInputError:
            pass
    return candidates


def _lock_conflicts(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Active path locks on target_file held by another agent (shared by both pre-edit modes)."""
    from allbrain.storage.collab_repository import _paths_overlap

    candidates = _candidate_lock_paths(target_file, project_path, base_dir)
    locks = repo.collab.list_active_locks(project_path)
    return [
        lock
        for lock in locks
        if lock.get("owner_agent") != agent
        and any(_paths_overlap(candidate, str(lock.get("path_pattern", ""))) for candidate in candidates)
    ]


def _get_or_create_hook_session(repo: BrainRepository, project_path: str | Path, agent: str) -> Any:
    active = [s for s in repo.list_sessions(project_path=project_path, status="active") if s.agent_name == agent]
    if active:
        return active[0]
    return repo.create_session(project_path, agent)


_CLAUDE_HOOK_CLIENT = "claude-code-hook"


def _find_claude_hook_session(repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str) -> Any:
    """Active hook session row of one Claude Code session (keyed by its session_id), or None."""
    for sess in repo.list_sessions(project_path=project_path, status="active", limit=1000):
        if sess.agent_name == agent and sess.client_name == _CLAUDE_HOOK_CLIENT and sess.client_version == claude_sid:
            return sess
    return None


def _get_or_create_claude_hook_session(
    repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str | None
) -> Any:
    """Reuse only this Claude session's row; a missing session_id always gets a fresh, unshared row."""
    if claude_sid:
        existing = _find_claude_hook_session(repo, project_path, agent, claude_sid)
        if existing is not None:
            return existing
    return repo.create_session(project_path, agent, client_name=_CLAUDE_HOOK_CLIENT, client_version=claude_sid or None)


def _hook_session_start(repo: BrainRepository, project_path: str | Path, agent: str) -> dict[str, Any]:
    session = _get_or_create_hook_session(repo, project_path, agent)
    locks = repo.collab.list_active_locks(project_path)
    recent = repo.list_visible_events(project_path=project_path, limit=10)
    return {
        "event": "session-start",
        "ok": True,
        "project": str(project_path),
        "agent": agent,
        "session_id": session.id,
        "active_locks": len(locks),
        "recent_events": len(recent),
    }


def _hook_pre_edit(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str | None,
    base_dir: str | Path | None = None,
) -> tuple[dict[str, Any], int]:
    if not target_file:
        return {
            "event": "pre-edit",
            "allowed": True,
            "conflict": False,
            "file": None,
            "agent": agent,
            "conflicts": [],
        }, 0

    conflicts = _lock_conflicts(repo, project_path, agent, target_file, base_dir)
    if conflicts:
        return {
            "event": "pre-edit",
            "allowed": False,
            "conflict": True,
            "file": target_file,
            "agent": agent,
            "conflicts": conflicts,
        }, 2
    return {
        "event": "pre-edit",
        "allowed": True,
        "conflict": False,
        "file": target_file,
        "agent": agent,
        "conflicts": [],
    }, 0


def _hook_post_tool(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str | None,
    payload: dict[str, Any],
    *,
    session: Any = None,
    event_type: str | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    from allbrain.events import EventType

    if session is None:
        session = _get_or_create_hook_session(repo, project_path, agent)
    tool_name = str(payload.get("tool_name") or payload.get("tool") or "hook")
    ok = bool(payload.get("ok", True))
    event_payload: dict[str, Any] = {"tool_name": tool_name, "ok": ok}
    stored_file = _project_relative_path(target_file, project_path, base_dir) if target_file else target_file
    if stored_file:
        event_payload["file_path"] = stored_file
    if payload.get("summary"):
        event_payload["summary"] = str(payload["summary"])[:200]
    recorded = repo.append_event(
        project_path=project_path,
        session_id=session.id or 0,
        type=event_type or EventType.TOOL_CALL_OUTCOME.value,
        source="hook",
        file_path=stored_file,
        agent_id=agent,
        payload=event_payload,
    )
    return {
        "event": "post-tool",
        "ok": True,
        "recorded": True,
        "event_id": recorded.id,
        "session_id": session.id,
        "file": target_file,
    }


def _close_hook_session(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    sess: Any,
    reason: str,
    existing_summaries: dict[int, Any],
) -> bool:
    """Close one hook session, writing its session_summary first if missing. Returns True if a summary was written."""
    from allbrain.events import EventType
    from allbrain.models.session_summary import build_session_summary

    sid = sess.id
    wrote_summary = False
    if sid not in existing_summaries:
        summary = build_session_summary(sess, repo.list_session_events(sid), status="closed", reason=reason)
        repo.append_event(
            project_path=project_path,
            session_id=sid,
            type=EventType.SESSION_SUMMARY.value,
            source="hook",
            agent_id=agent,
            payload=summary,
        )
        wrote_summary = True
    repo.close_session(sid, status="closed", reason=reason)
    return wrote_summary


def _hook_stop(repo: BrainRepository, project_path: str | Path, agent: str) -> dict[str, Any]:
    active = [s for s in repo.list_sessions(project_path=project_path, status="active") if s.agent_name == agent]
    session_ids = [s.id for s in active if s.id is not None]
    existing_summaries = repo.latest_session_summaries(session_ids) if session_ids else {}
    closed_sessions: list[int] = []
    summaries_written: list[int] = []
    for sess in active:
        if sess.id is None:
            continue
        if _close_hook_session(repo, project_path, agent, sess, "hook_stop", existing_summaries):
            summaries_written.append(sess.id)
        closed_sessions.append(sess.id)
    return {
        "event": "stop",
        "ok": True,
        "project": str(project_path),
        "agent": agent,
        "closed_sessions": closed_sessions,
        "summaries_written": summaries_written,
    }


_CLAUDE_FILE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_CLAUDE_READ_TOOLS = frozenset({"Read", "NotebookRead"})
_ALLBRAIN_SAVE_TOOL = "mcp__allbrain__save_event"
_TASK_EVENT_TYPES = frozenset({"task_started", "task_updated", "task_completed"})
_CLAUDE_TASK_CAP = 10
_CLAUDE_INVESTIGATION_MIN_TOOLS = 3
_CLAUDE_UNCOUNTED_TOOLS = frozenset({"ToolSearch"})
_CLAUDE_UNCOUNTED_PREFIX = "mcp__allbrain__"
_CLAUDE_LINE_CAP = 100
_CLAUDE_NEXT_CAP = 200
_CLAUDE_STALE_ID_CAP = 40
_CLAUDE_RULES = (
    "AllBrain task rules (record work as you go, do not rely on memory):\n"
    '- New work: save_event type "task_started", payload {"task_id": "<repo>:<slug>", "goal": "<repo>: <goal>"}.\n'
    '- After each step: save_event "task_updated" with "next_step" (what to do next) and "done".\n'
    '- Finished: save_event "task_completed" (summary, root_cause, solution, verification, open_issues, files).\n'
    '- On "devam et" or "continue": call resume_project detail "slim" and continue the same task_id.\n'
    "- Investigation/diagnosis is work: task_updated with next_step before stopping unfinished."
)
_CLAUDE_MULTI_TASK_RULE = (
    "If the user names one task, continue only that one; do not complete or change other open tasks unless asked."
)
_CLAUDE_SCOPE_PROMPT_CHARS = 120
_CLAUDE_STOP_REASON = (
    "You changed files in this turn but recorded no AllBrain task. Record it now: save_event task_started if this "
    "was new work, then task_completed (summary, root_cause, solution, verification), or task_updated with "
    "next_step if unfinished. Then stop."
)
_CLAUDE_INVESTIGATION_REASON = (
    "You used tools in this turn but recorded nothing in AllBrain. If this was work (including "
    "investigation/diagnosis) that someone may continue, record it now: task_started, then task_updated with "
    "next_step (or task_completed if finished). If it was only a quick question, just stop."
)


def _transcript_content(entry: dict[str, Any]) -> Any:
    message = entry.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _is_user_prompt(entry: dict[str, Any]) -> bool:
    """A user entry with typed text (tool results are not prompts)."""
    if entry.get("type") != "user":
        return False
    content = _transcript_content(entry)
    if isinstance(content, str):
        return True
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content)


def _prompt_text(entry: dict[str, Any]) -> str:
    content = _transcript_content(entry)
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(part for part in parts if isinstance(part, str))


def _assistant_tool_uses(entry: dict[str, Any]) -> list[dict[str, Any]]:
    content = _transcript_content(entry)
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def _is_task_record(block: dict[str, Any]) -> bool:
    tool_input = block.get("input")
    return (
        block.get("name") == _ALLBRAIN_SAVE_TOOL
        and isinstance(tool_input, dict)
        and tool_input.get("type") in _TASK_EVENT_TYPES
    )


@dataclass
class _TurnScan:
    edited: bool = False
    recorded: bool = False
    other_calls: int = 0
    prompt: str = ""  # the last plain-text user prompt of the turn
    completed: list[str] = field(default_factory=list)  # task_ids this turn saved as task_completed
    reads: list[tuple[str, datetime]] = field(default_factory=list)  # (file path, time) of each Read this turn
    edits: list[tuple[str, datetime]] = field(default_factory=list)  # (file path, time) of each file edit this turn


def _entry_time(entry: dict[str, Any]) -> datetime | None:
    raw = entry.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _tool_file_path(block: dict[str, Any]) -> str | None:
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _completed_task_id(block: dict[str, Any]) -> str | None:
    tool_input = block.get("input")
    if block.get("name") != _ALLBRAIN_SAVE_TOOL or not isinstance(tool_input, dict):
        return None
    payload = tool_input.get("payload")
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    if tool_input.get("type") != "task_completed" or not isinstance(task_id, str) or not task_id:
        return None
    return task_id


def _scan_transcript_turn(path: Path) -> _TurnScan:
    """Scan the current turn of a Claude Code transcript (edits, task records, prompt, completed tasks)."""
    scan = _TurnScan()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if _is_user_prompt(entry):
                if not entry.get("isMeta"):
                    scan.prompt = _prompt_text(entry)
                scan.edited = scan.recorded = False  # a new user prompt starts a new turn
                scan.other_calls = 0
                scan.completed = []
                scan.reads = []
                scan.edits = []
                continue
            when = _entry_time(entry)
            for block in _assistant_tool_uses(entry):
                _scan_tool_use(scan, block, when)
    return scan


def _scan_tool_use(scan: _TurnScan, block: dict[str, Any], when: datetime | None) -> None:
    name = str(block.get("name") or "")
    scan.edited = scan.edited or name in _CLAUDE_FILE_TOOLS
    scan.recorded = scan.recorded or _is_task_record(block)
    task_id = _completed_task_id(block)
    if task_id is not None and task_id not in scan.completed:
        scan.completed.append(task_id)
    if name not in _CLAUDE_FILE_TOOLS and not _is_uncounted_tool(name):
        scan.other_calls += 1
    file_path = _tool_file_path(block) if when is not None else None
    if file_path is not None and when is not None and name in _CLAUDE_READ_TOOLS:
        scan.reads.append((file_path, when))
    elif file_path is not None and when is not None and name in _CLAUDE_FILE_TOOLS:
        scan.edits.append((file_path, when))


def _is_uncounted_tool(name: str) -> bool:
    return name in _CLAUDE_UNCOUNTED_TOOLS or name.startswith(_CLAUDE_UNCOUNTED_PREFIX)


def _turn_block_reasons(scan: _TurnScan) -> list[str]:
    """Edit, no-edit and scope reasons for one scanned turn. Edit and no-edit are mutually exclusive."""
    reasons: list[str] = []
    if not scan.recorded and scan.edited:
        reasons.append(_CLAUDE_STOP_REASON)
    elif not scan.recorded and scan.other_calls >= _CLAUDE_INVESTIGATION_MIN_TOOLS:
        reasons.append(_CLAUDE_INVESTIGATION_REASON)
    scope = _scope_stop_reason(scan)  # only ever set when the turn recorded a task_completed
    if scope is not None:
        reasons.append(scope)
    return reasons


def _join_stop_reasons(reasons: list[str]) -> str:
    """One block reason: a single reason unchanged, several numbered and separated by a blank line."""
    if len(reasons) == 1:
        return reasons[0]
    return "\n\n".join(f"{number}) {reason}" for number, reason in enumerate(reasons, start=1))


def _scope_stop_reason(scan: _TurnScan) -> str | None:
    """Block once when one turn completed two or more tasks: the user may have asked for only one."""
    if len(scan.completed) < 2:
        return None
    named = scan.prompt.lower()
    if all(task_id.lower() in named for task_id in scan.completed):
        return None  # the user explicitly asked for every one of these tasks
    prompt = " ".join(scan.prompt.split())[:_CLAUDE_SCOPE_PROMPT_CHARS] or "(no text)"
    return (
        f"You completed {', '.join(scan.completed)} in this turn. The user asked: '{prompt}'. "
        "If the user did not ask for all of these, reopen the extra ones with task_updated "
        "(with next_step) and say so in your reply; if they did, just stop."
    )


def _resume_data(context: BrainContext) -> dict[str, Any]:
    from allbrain.server.tools.snapshots import resume_project_impl

    data = resume_project_impl(context, detail="full").data
    return data if isinstance(data, dict) else {}


def _one_line(text: str, limit: int) -> str:
    """Keep stored text on one visible line: line breaks and control characters could forge a rule below."""
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())[:limit]


def _next_step_line(data: dict[str, Any]) -> str | None:
    point = data.get("resume_point")
    if not isinstance(point, dict) or not (step := _one_line(point.get("next_step") or "", _CLAUDE_NEXT_CAP)):
        return None
    return _one_line(f"Continue with {point['task_id']}, next: {step}", _CLAUDE_NEXT_CAP)


def _stale_task_line(data: dict[str, Any]) -> str | None:
    stale = data.get("stale_open_tasks")
    if not stale:
        return None
    count = data["stale_open_task_count"]
    names = ", ".join(_one_line(item["task_id"], _CLAUDE_STALE_ID_CAP) for item in stale)
    more = f" (+{count - len(stale)} more)" if count > len(stale) else ""
    return f"{count} open task(s) without activity for 7+ days: {names}{more}. Ask the user before closing any of them."


def _open_task_lines(context: BrainContext, data: dict[str, Any] | None = None) -> tuple[list[str], int, list[str]]:
    """Return the newest open-task lines, the number of such tasks, and open task IDs without a usable goal."""
    data = _resume_data(context) if data is None else data
    without_goal: list[str] = []
    if "open_task_items" in data:
        without_goal = data["invalid_open_task_ids"]
        items = [
            (item["task_id"], item["goal"]) for item in data["open_task_items"] if item["task_id"] not in without_goal
        ]
    else:
        items = [("", str(label)) for label in data.get("open_tasks") or []]
    lines = []
    for task_id, label in items[-_CLAUDE_TASK_CAP:]:  # most recently active tasks come last
        text = f"- {task_id} | {label}" if task_id else f"- {label}"
        lines.append(_one_line(text, _CLAUDE_LINE_CAP))
    return lines, len(items), without_goal


def _touch_claude_hook_session(
    repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str | None
) -> None:
    """Refresh this Claude session's hook-row heartbeat so a live session is never reconciled as dead."""
    if not claude_sid:
        return
    sess = _find_claude_hook_session(repo, project_path, agent, claude_sid)
    if sess is not None and sess.id is not None:
        repo.touch_session(sess.id)


def _reconcile_project_sessions(repo: BrainRepository, project_path: Path, agent: str) -> None:
    """Close this project's expired sessions (MCP and hook rows); a failure must not break the hook."""
    from allbrain.server.lifecycle_session import reconcile_stale_sessions as _reconcile_project

    with suppress(Exception):  # hooks must never crash the user's session
        _reconcile_project(BrainContext(repository=repo, project_path=str(project_path), agent_name=agent))


def _heartbeat_claude_hook(
    project: Path, agent: str, claude_sid: str | None, db_path: Path | None, database_url: str | None
) -> None:
    """Stop-hook heartbeat: open the DB, refresh the row, close the connection; errors are ignored."""
    engine = None
    try:
        check = diagnostics.check_database(db_path, _effective_database_url(database_url))
        if check.refusal is not None:
            return
        engine = _open_checked_engine(check, db_path, database_url)
        repo = BrainRepository(engine, owns_engine=False)
        _touch_claude_hook_session(repo, canonicalize_project_path(project), agent, claude_sid)
    except Exception:  # a heartbeat failure must not affect the Stop decision
        pass
    finally:
        if engine is not None:
            engine.dispose()


def _claude_session_start(
    repo: BrainRepository, project_path: Path, agent: str, claude_sid: str | None
) -> dict[str, Any]:
    session = _get_or_create_claude_hook_session(repo, project_path, agent, claude_sid)
    _reconcile_project_sessions(repo, project_path, agent)
    context = BrainContext(repository=repo, project_path=str(project_path), active_session=session, agent_name=agent)
    try:
        data = _resume_data(context)
        lines, total, without_goal = _open_task_lines(context, data)
        next_line, stale_line = _next_step_line(data), _stale_task_line(data)
    except Exception:  # a memory read problem must not break the session
        lines, total, without_goal, next_line, stale_line = [], -1, [], None, None
    if total < 0:
        status = "AllBrain: could not read open tasks for this project."
    elif total == 0 and not without_goal:
        status = "AllBrain: no open tasks for this project."
    else:
        status = "\n".join([f"AllBrain: {total} open task(s) for {Path(str(project_path)).name}:", *lines])
        if total > len(lines):
            status += f"\n(+{total - len(lines)} more; call resume_project for the full list)"
    if stale_line:
        status += f"\n{stale_line}"
    if without_goal:
        names = ", ".join(_one_line(task_id, _CLAUDE_LINE_CAP) for task_id in without_goal[-_CLAUDE_TASK_CAP:])
        status += f"\n{len(without_goal)} open task(s) without a usable goal: {names}"[:_CLAUDE_LINE_CAP]
    if next_line:
        status += f"\n{next_line}"
    context = f"{status}\n{_CLAUDE_RULES}"
    if total >= 2:
        context += f"\n{_CLAUDE_MULTI_TASK_RULE}"
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def _claude_stop(
    payload: dict[str, Any],
    project: Path,
    db_path: Path | None,
    database_url: str | None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Stop hook: decision only. It never closes sessions; Stop fires after every turn, not at session end."""
    reasons = _stop_reasons(payload, project, db_path, database_url, base_dir)
    if reasons:
        return {"decision": "block", "reason": _join_stop_reasons(reasons)}
    return {}


def _claude_session_end(
    repo: BrainRepository, project_path: Path, agent: str, claude_sid: str | None
) -> dict[str, Any]:
    """SessionEnd hook: close only this Claude session's own hook row, with its session_summary."""
    sess = _find_claude_hook_session(repo, project_path, agent, claude_sid) if claude_sid else None
    if sess is None or sess.id is None:
        return {}
    existing = repo.latest_session_summaries([sess.id])
    _close_hook_session(repo, project_path, agent, sess, "hook_session_end", existing)
    return {}


_CLAUDE_EDIT_WINDOW = timedelta(minutes=15)
_CLAUDE_OVERLAP_FILE_CAP = 5
_CLAUDE_OVERLAP_HINT = (
    "Another agent session changed these files recently; re-read them before relying on their contents, "
    "and mention the overlap in your task record."
)


def _claude_now() -> datetime:
    return datetime.now(UTC)


def _project_relative_path(target_file: str, project_path: str | Path, base_dir: str | Path | None = None) -> str:
    root = Path(project_path)
    raw = Path(target_file)
    base = Path(base_dir) if base_dir is not None else root
    absolute = raw if raw.is_absolute() else base / raw
    try:
        return absolute.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return target_file


def _claude_post_tool(
    repo: BrainRepository,
    project_path: Path,
    agent: str,
    claude_sid: str | None,
    payload: dict[str, Any],
    target: str,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """PostToolUse: record a file_modified event on this Claude session's own hook row."""
    from allbrain.events import EventType

    session = _get_or_create_claude_hook_session(repo, project_path, agent, claude_sid)
    _hook_post_tool(
        repo,
        project_path,
        agent,
        _project_relative_path(target, project_path, base_dir),
        payload,
        session=session,
        event_type=EventType.FILE_MODIFIED.value,
    )
    return {}


def _safe_warning_path(path: str) -> str | None:
    """Project-relative, single-line path fit for model context; None when it must not be shown."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None  # control characters and newlines can forge context lines
    if path.startswith(("/", "\\")) or (len(path) >= 2 and path[1] == ":"):
        return None  # absolute or drive-letter paths
    if ".." in path.replace("\\", "/").split("/"):
        return None
    return path[:200]


def _claude_pre_edit(
    repo: BrainRepository,
    project_path: Path,
    agent: str,
    claude_sid: str | None,
    target_file: str,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """PreToolUse (edit tools): deny on another agent's path lock; else warn about recent Claude-hook edits."""
    from allbrain.events import EventType

    try:
        conflicts = _lock_conflicts(repo, project_path, agent, target_file, base_dir)
    except Exception as exc:  # fail open: a lock-check crash must not block all editing
        typer.echo(f"allbrain hook: lock check failed: {exc!r}", err=True)
        return {}
    if conflicts:
        lock = conflicts[0]
        reason = (
            f"{json.dumps(str(target_file))} is locked by {json.dumps(str(lock.get('owner_agent')))} "
            f"({json.dumps(str(lock.get('path_pattern')))}); "
            "coordinate or wait before editing."
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    own = _find_claude_hook_session(repo, project_path, agent, claude_sid) if claude_sid else None
    active_ids = {
        sess.id
        for sess in repo.list_sessions(project_path=project_path, status="active", limit=1000)
        if sess.client_name == _CLAUDE_HOOK_CLIENT
    }
    if own is not None:
        active_ids.discard(own.id)
    if not active_ids:
        return {}
    now = _claude_now()
    events = repo.list_events(
        project_path=project_path,
        type=EventType.FILE_MODIFIED.value,
        since=now - _CLAUDE_EDIT_WINDOW,
        limit=500,
    )
    latest: dict[str, datetime] = {}
    for event in events:
        if event.source != "hook" or event.session_id not in active_ids or not event.file_path:
            continue
        path = _safe_warning_path(event.file_path)
        if path is None:
            continue
        created = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
        if created > latest.get(path, created - timedelta(days=1)):
            latest[path] = created
    if not latest:
        return {}
    ranked = sorted(latest.items(), key=lambda item: item[1], reverse=True)
    lines = [f"- {json.dumps(path)} ({int((now - when).total_seconds() // 60)} min ago)" for path, when in ranked]
    shown = lines[:_CLAUDE_OVERLAP_FILE_CAP]
    if len(lines) > len(shown):
        shown.append(f"(+{len(lines) - len(shown)} more)")
    warning = _CLAUDE_OVERLAP_HINT + "\n" + "\n".join(shown)
    # Context only: no permissionDecision, so the normal permission flow is untouched.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": warning}}


_CLAUDE_STALE_FILE_CAP = 5
_CLAUDE_STALE_READ_REASON = (
    "These files were changed by another agent session after you read them in this turn: {files}. "
    "Re-read them and check that your work and your AllBrain task record still match the current contents; "
    "if they do, just stop."
)


def _latest_by_path(
    project_path: Path, items: list[tuple[str, datetime]], base_dir: str | Path | None = None
) -> dict[str, datetime]:
    """Latest timestamp per safe project-relative path."""
    latest: dict[str, datetime] = {}
    for raw, when in items:
        path = _safe_warning_path(_project_relative_path(raw, project_path, base_dir))
        if path is not None:
            latest[path] = max(when, latest.get(path, when))
    return latest


def _stale_read_files(
    repo: BrainRepository,
    project_path: Path,
    claude_sid: str | None,
    scan: _TurnScan,
    base_dir: str | Path | None = None,
) -> list[str]:
    """Files this turn read and then changed by another Claude hook session (not by this one) before now."""
    from allbrain.events import EventType

    reads = _latest_by_path(project_path, scan.reads, base_dir)
    own_edits = _latest_by_path(project_path, scan.edits, base_dir)
    # A file this session edited after reading it is its own change, not a stale read.
    watched = {path: when for path, when in reads.items() if path not in own_edits or own_edits[path] <= when}
    if not watched:
        return []
    other_ids = {
        sess.id
        for sess in repo.list_sessions(project_path=project_path, limit=1000)
        if sess.client_name == _CLAUDE_HOOK_CLIENT and sess.client_version != claude_sid
    }
    if not other_ids:
        return []
    now = _claude_now()
    events = repo.list_events(
        project_path=project_path,
        type=EventType.FILE_MODIFIED.value,
        since=min(watched.values()),
        limit=500,
    )
    changed: set[str] = set()
    for event in events:
        if event.source != "hook" or event.session_id not in other_ids or not event.file_path:
            continue
        path = _safe_warning_path(event.file_path)
        if path is None or path not in watched:
            continue
        created = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
        if watched[path] < created <= now:
            changed.add(path)
    return sorted(changed)[:_CLAUDE_STALE_FILE_CAP]


def _stale_read_stop_reason(
    scan: _TurnScan,
    payload: dict[str, Any],
    project: Path,
    db_path: Path | None,
    database_url: str | None,
    base_dir: str | Path | None = None,
) -> str | None:
    """Stop check: block once when a file read this turn changed in another session after the read. Never raises."""
    if not scan.reads:  # no DB access unless the turn read a file
        return None
    claude_sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    engine = None
    try:
        check = diagnostics.check_database(db_path, _effective_database_url(database_url))
        if check.refusal is not None:
            return None
        engine = _open_checked_engine(check, db_path, database_url)
        repo = BrainRepository(engine, owns_engine=False)
        files = _stale_read_files(repo, canonicalize_project_path(project), claude_sid, scan, base_dir)
    except Exception:  # a DB problem must not suppress the other Stop checks
        return None
    finally:
        if engine is not None:
            engine.dispose()
    if not files:
        return None
    return _CLAUDE_STALE_READ_REASON.format(files=", ".join(json.dumps(path) for path in files))


def _stop_reasons(
    payload: dict[str, Any],
    project: Path,
    db_path: Path | None,
    database_url: str | None,
    base_dir: str | Path | None = None,
) -> list[str]:
    """Every Stop reason that applies to this turn, in order: edit/no-edit/scope, then stale read. Never raises."""
    if payload.get("stop_hook_active") is True:
        return []
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript.strip():
        return []
    try:
        scan = _scan_transcript_turn(Path(transcript))
    except (OSError, ValueError):
        return []
    reasons = _turn_block_reasons(scan)
    stale = _stale_read_stop_reason(scan, payload, project, db_path, database_url, base_dir)
    if stale is not None:
        reasons.append(stale)
    return reasons


def _run_claude_hook(
    event: str,
    project: Path,
    agent: str,
    payload: dict[str, Any],
    db_path: Path | None,
    database_url: str | None,
    target_file: str | None,
    base_dir: Path | None = None,
) -> None:
    """Claude Code command hook: JSON on stdout, always exit 0; any failure allows the stop."""
    response: dict[str, Any] = {}
    claude_sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    if event == "stop":  # decision first; the heartbeat refresh after it is best-effort and cannot change it
        try:
            response = _claude_stop(payload, project, db_path, database_url, base_dir)
        except Exception:  # hooks must never crash the user's session
            response = {}
        _heartbeat_claude_hook(project, agent, claude_sid, db_path, database_url)
        typer.echo(json.dumps(response))
        return
    if event in {"pre-edit", "post-tool"} and (payload.get("tool_name") not in _CLAUDE_FILE_TOOLS or not target_file):
        typer.echo("{}")  # only edit tools on a file are coordinated; no database access
        return
    engine = None
    try:
        project_path = canonicalize_project_path(project)
        check = diagnostics.check_database(db_path, _effective_database_url(database_url), may_create=True)
        if check.refusal is not None:  # fail open; only the server or an explicit command migrates an existing database
            typer.echo("{}")
            return
        engine = _open_checked_engine(check, db_path, database_url)
        repo = BrainRepository(engine, owns_engine=False)
        if event != "session-end":
            _touch_claude_hook_session(repo, project_path, agent, claude_sid)
        if event == "session-start":
            response = _claude_session_start(repo, project_path, agent, claude_sid)
        elif event == "pre-edit":
            response = _claude_pre_edit(repo, project_path, agent, claude_sid, str(target_file), base_dir)
        elif event == "post-tool":
            response = _claude_post_tool(repo, project_path, agent, claude_sid, payload, str(target_file), base_dir)
        else:
            response = _claude_session_end(repo, project_path, agent, claude_sid)
    except Exception:  # hooks must never crash the user's session
        response = {}
    finally:
        if engine is not None:
            engine.dispose()
    typer.echo(json.dumps(response))


@app.command("hook")
def hook(
    event: Annotated[
        str,
        typer.Argument(help="Hook event: session-start, pre-edit, post-tool, stop, or session-end (--claude only)."),
    ],
    project: Annotated[
        Path | None, typer.Option("--project", "-p", help="Project root (default: cwd, or payload cwd with --claude).")
    ] = None,
    agent: Annotated[str, typer.Option("--agent", "-a", help="Agent name.")] = "claude-code",
    file: Annotated[str | None, typer.Option("--file", "-f", help="Target file path.")] = None,
    db_path: Annotated[Path | None, typer.Option("--db-path", help="SQLite DB path.")] = None,
    database_url: Annotated[
        str | None,
        typer.Option("--database-url", envvar="ALLBRAIN_DATABASE_URL", help="SQLAlchemy database URL."),
    ] = None,
    json_input: Annotated[str | None, typer.Option("--json-input", help="Hook JSON payload string.")] = None,
    claude: Annotated[
        bool,
        typer.Option("--claude", help="Claude Code hook mode: read stdin JSON, emit Claude Code hook JSON."),
    ] = False,
) -> None:
    """Handle IDE lifecycle hooks (session-start, pre-edit, post-tool, stop, session-end)."""
    normalized = event.strip().lower()
    # session-end exists only for Claude Code (--claude); other clients keep the original event set.
    known = normalized in {"session-start", "pre-edit", "post-tool", "stop"} or (claude and normalized == "session-end")
    if not known:
        typer.echo(json.dumps({"ok": False, "error": f"unknown hook event: {event}"}))
        raise typer.Exit(code=2)

    payload = _parse_hook_payload(json_input)
    if project is None:
        cwd = payload.get("cwd") if claude else None
        project = Path(cwd) if isinstance(cwd, str) and cwd.strip() else Path(".")
    hook_cwd = project
    hook_base_dir: Path | None = None
    with suppress(OSError):
        resolved_cwd = hook_cwd.expanduser().resolve(strict=False)
        project = find_project_root(hook_cwd)
        if resolved_cwd != project:
            hook_base_dir = hook_cwd
    target_file = _extract_hook_file(file, payload)
    if claude and normalized in {"session-start", "pre-edit", "post-tool", "stop", "session-end"}:
        _run_claude_hook(normalized, project, agent, payload, db_path, database_url, target_file, hook_cwd)
        return
    project_path = canonicalize_project_path(project)

    check = diagnostics.check_database(db_path, _effective_database_url(database_url), may_create=True)
    if check.refusal is not None:
        body, exit_code = diagnostics.hook_refusal(normalized, check.refusal)
        typer.echo(json.dumps(body))
        raise typer.Exit(code=exit_code)
    engine = _open_checked_engine(check, db_path, database_url)
    exit_code = 0
    try:
        repo = BrainRepository(engine, owns_engine=False)
        if normalized == "session-start":
            result = _hook_session_start(repo, project_path, agent)
        elif normalized == "pre-edit":
            result, exit_code = _hook_pre_edit(repo, project_path, agent, target_file, hook_base_dir)
        elif normalized == "post-tool":
            result = _hook_post_tool(repo, project_path, agent, target_file, payload, base_dir=hook_cwd)
        else:
            result = _hook_stop(repo, project_path, agent)
    finally:
        engine.dispose()

    typer.echo(json.dumps(result, default=str))
    if exit_code:
        raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
