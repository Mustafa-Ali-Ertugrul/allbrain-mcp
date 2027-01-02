from __future__ import annotations

import json
import os
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm, Prompt

from allbrain import __version__
from allbrain.cli import _diagnostics as diagnostics
from allbrain.cli import _hooks as hooks
from allbrain.config import canonicalize_project_path, default_db_path, find_project_root
from allbrain.security.redaction import sanitize_payload, sanitize_text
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


def _open_checked_engine(
    check: diagnostics.DatabaseCheck,
    db_path: Path | None,
    database_url: str | None,
    *,
    wait_seconds: float | None = None,
) -> Any:
    """Open a database that passed ``check_database``, initialising it only when it is not at head yet."""
    if wait_seconds is None:
        engine = resolve_engine(db_path=db_path, database_url=database_url)
    else:
        engine = resolve_engine(db_path=db_path, database_url=database_url, wait_seconds=wait_seconds)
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
        console.print(f"[green][OK] Event saved[/green] [dim](id: {escape(sanitize_text(str(event.id)))})[/dim]")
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
        console.print(
            f"[red]Invalid tool profile: {escape(repr(tool_profile))}. "
            f"Choose from {escape(str(sorted(valid_profiles)))}[/red]"
        )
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
                console.log(f"AllBrain MCP started (sandbox) for {escape(sanitize_text(str(project_path)))}")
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
            console.log(f"AllBrain MCP started for {escape(sanitize_text(str(project_path)))}")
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
        console.print(f"[red]Database not found: {escape(sanitize_text(str(check.target)))}[/red]")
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
            console.print(f"No project found for {escape(sanitize_text(str(project_path)))}")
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
    console.print_json(data=sanitize_payload({"mode": "apply" if apply else "dry-run", **report}))
    if not apply:
        engine.dispose()
        return
    backup = backup_sqlite(resolved_db)
    result = repairer.apply(sources)
    console.print_json(data=sanitize_payload({"backup": str(backup), **result}))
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
    console.log(escape(sanitize_text(f"Verifying AllBrain at {project_path} (db: {resolved_db})")))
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
            console.print(f"          {escape(sanitize_text(item.name))}")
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
                data=sanitize_payload(
                    {
                        "project": str(project_path),
                        "database": str(check.target),
                        "exists": False,
                        "events": 0,
                        "sessions": 0,
                        "backups": [],
                    }
                )
            )
            return
        console.print(f"Project:  {escape(sanitize_text(str(project_path)))}")
        console.print(f"Database: {escape(sanitize_text(str(check.target)))}")
        console.print("Exists:   False")
        return
    if check.refusal is not None:
        diagnostics.print_status_report(
            console,
            check.refusal,
            project=sanitize_text(str(project_path)),
            backups=backups,
            json_output=json_output,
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
            data=sanitize_payload(
                {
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
        )
        return

    console.print(f"Project:  {escape(sanitize_text(str(project_path)))}")
    console.print(f"Database: {escape(sanitize_text(db_label))}")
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

    from allbrain.security.redaction import sanitize_payload, sanitize_text

    if json_output:
        console.print_json(data=sanitize_payload([r.model_dump(mode="json") for r in rows]))
        return

    if not rows:
        console.print("[yellow]No events found.[/yellow]")
        return

    for ev in rows:
        when = escape(sanitize_text(str(ev.created_at)[:19] if ev.created_at else "-"))
        event_type = escape(f"{sanitize_text(str(ev.type)):<24}")
        agent = escape(sanitize_text(str(ev.agent_id))) if ev.agent_id else "-"
        event_id = escape(sanitize_text(str(ev.id))[:8])
        console.print(f"[dim]{when}[/dim]  [bold]{event_type}[/bold]  agent={agent}  id={event_id}")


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
        console.print(f"  pid={proc['pid']} {escape(sanitize_text(str(proc.get('cmdline', '')))[:120])}")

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
        console.print(f"[red]Database not found: {escape(sanitize_text(str(resolved_db)))}[/red]")
        raise typer.Exit(code=1)

    if output and output.exists() and output.samefile(resolved_db):
        console.print("[red]--output is the live database; choose another file.[/red]")
        raise typer.Exit(code=1)
    dest = backup_sqlite(resolved_db)
    if output:
        import shutil

        shutil.copy2(str(dest), str(output))
        dest = output
    console.print(f"Backup saved: {escape(sanitize_text(str(dest)))}")


def _doctor_clients(*, project: Path, json_output: bool, db_path: Path | None = None) -> None:
    from allbrain.ops import build_clients_report, format_clients_report

    report = sanitize_payload(build_clients_report(project, db_path=db_path))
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
            console.print(f"[red]FAIL  Integrity: {escape(sanitize_text(str(result)))}[/red]")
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
        console.print(f"PASS  DB file:  {escape(sanitize_text(db_file.name))} ({size / 1024:.1f} KB)")
    else:
        console.print(f"PASS  Database: {escape(sanitize_text(engine.url.render_as_string(hide_password=True)))}")

    try:
        with engine.connect():
            console.print("PASS  Connection: ok")
    except Exception as exc:
        console.print(f"[red]FAIL  Connection: {escape(sanitize_text(str(exc)))}[/red]")
        health = False

    tables = sa_inspect(engine).get_table_names()
    console.print(f"PASS  Tables:    {escape(sanitize_text(', '.join(t for t in tables if not t.startswith('_'))))}")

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
        console.print(f"[red]FAIL  Database not found: {escape(sanitize_text(str(check.target)))}[/red]")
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
            console.print(f"[red]FAIL  Migrations: {escape(sanitize_text(buf.getvalue().strip()))}[/red]")
            return False
        except Exception as exc:
            console.print(f"[yellow]INFO  Migration check: {escape(sanitize_text(str(exc)))}[/yellow]")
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
        console.print_json(data=sanitize_payload(result))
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
        console.print(f"Shared DB: {escape(sanitize_text(str(shared_db)))}")

    procs = list_allbrain_processes()
    console.print(f"Found {len(procs)} AllBrain MCP process(es)")
    for proc in procs:
        console.print(f"  pid={proc['pid']} {escape(sanitize_text(str(proc['cmdline']))[:140])}")

    if dry_run:
        console.print("[yellow]Dry-run: not killing processes or rewriting configs.[/yellow]")
        return

    killed = kill_allbrain_processes()
    ok = sum(1 for item in killed if item.get("killed"))
    console.print(f"Terminated {ok}/{len(killed)} process(es)")

    if reinstall:
        from allbrain.install import CLIENTS, install_client, package_repo_root

        repo = package_repo_root()
        console.print(f"Refreshing client configs under {escape(sanitize_text(str(project_path)))}")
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
            console.print(
                f"[red]Unknown client(s): {escape(sanitize_text(', '.join(unknown)))}. "
                f"Choose from {escape(sanitize_text(', '.join(CLIENTS)))}[/red]"
            )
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
                console.print(f"  Would delete {label}: {escape(sanitize_text(str(path)))}")
            else:
                path.unlink()
                console.print(f"  Deleted {label}: {escape(sanitize_text(str(path)))}")
        data_dir = db.parent
        if data_dir.exists() and not list(data_dir.iterdir()):
            if dry_run:
                console.print(f"  Would remove empty directory: {escape(sanitize_text(str(data_dir)))}")
            else:
                data_dir.rmdir()
                console.print(f"  Removed empty directory: {escape(sanitize_text(str(data_dir)))}")
    except OSError as exc:
        console.print(
            f"[red]Could not delete database files: {escape(sanitize_text(str(exc)))}. "
            "Close running AllBrain processes (allbrain processes --kill) and retry.[/red]"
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
        "Note: uninstall targeted the git root "
        f"({sanitize_text(str(project_root))}) and left existing subfolder config(s) untouched:",
        style="yellow",
        markup=False,
        soft_wrap=True,
    )
    for name, path in found:
        console.print(f"  - {name}: {sanitize_text(str(path))}", markup=False, soft_wrap=True)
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
        console.print(f"  Database to delete: {escape(sanitize_text(str(resolved_db)))}")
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
    failed: list[str] = []
    for name in selected:
        print(f"  [{name}]")
        from allbrain.install import uninstall_client

        try:
            uninstall_client(name, project_root, dry_run)
        except (Exception, SystemExit) as exc:
            detail = exc.code if isinstance(exc, SystemExit) and exc.code else exc
            reason = " ".join(str(detail).split()) or type(exc).__name__
            typer.echo(f"  Failed {name}: {sanitize_text(reason)}", err=True)
            failed.append(name)

    if os.path.normcase(os.path.realpath(raw_project)) != os.path.normcase(os.path.realpath(project_root)):
        _warn_legacy_subfolder_configs(selected, raw_project, project_root)

    if delete_data:
        _delete_database_files(db_path, dry_run)

    if failed:
        console.print(f"[red]Uninstall failed for: {', '.join(failed)}[/red]")
        raise typer.Exit(code=1)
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
        message = f"{escape(sanitize_text(str(exc)))}. Run export in the project folder or pass --project."
        console.print(f"[red]{message}[/red]")
        raise typer.Exit(code=1) from exc
    finally:
        engine.dispose()
    console.print_json(data=sanitize_payload(result))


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
        console.print(f"[red]Input file not found: {escape(sanitize_text(str(input_path)))}[/red]")
        raise typer.Exit(code=1)

    try:
        records = load_validated_jsonl_records(input_path)
    except UserInputError as exc:
        console.print(f"[red]Cannot import {escape(sanitize_text(f'{input_path}: {exc}'))}[/red]")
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
                "input": sanitize_text(str(input_path)),
                "target_project_path": sanitize_text(canonicalize_project_path(find_project_root(project))),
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
                        console.print(f"[red]Backup failed; import aborted: {escape(sanitize_text(str(exc)))}[/red]")
                        raise typer.Exit(code=1) from exc
        init_db(engine)
        result = import_project_jsonl(engine, input_path, project_path, records=records)
    finally:
        engine.dispose()
    if backup_path:
        result = {"backup": str(backup_path), **result}
    console.print_json(data=sanitize_payload(result))


def _plain_hook_result(
    event: str,
    repo: Any,
    project_path: str,
    agent: str,
    target_file: str | None,
    payload: dict[str, Any],
    base_dir: Path,
    hook_base_dir: Path | None,
) -> tuple[dict[str, Any], int]:
    if event == "session-start":
        return hooks.hook_session_start(repo, project_path, agent), 0
    if event == "pre-edit":
        return hooks.hook_pre_edit(repo, project_path, agent, target_file, hook_base_dir)
    if event == "post-tool":
        return hooks.hook_post_tool(repo, project_path, agent, target_file, payload, base_dir=base_dir), 0
    return hooks.hook_stop(repo, project_path, agent), 0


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

    with hooks.quiet_library_logging():
        payload = hooks.parse_hook_payload(json_input)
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
        target_file = hooks.extract_hook_file(file, payload)
        deadline = time.monotonic() + hooks.HOOK_DATABASE_WAIT_SECONDS

        def remaining_wait() -> float:
            return max(0.0, deadline - time.monotonic())

        if claude and normalized in {"session-start", "pre-edit", "post-tool", "stop", "session-end"}:

            def open_engine(may_create: bool) -> Any:
                check = diagnostics.check_database(
                    db_path, _effective_database_url(database_url), may_create=may_create, wait_seconds=remaining_wait()
                )
                if check.refusal is not None:
                    return None
                return _open_checked_engine(check, db_path, database_url, wait_seconds=remaining_wait())

            hooks.run_claude_hook(normalized, project, agent, payload, open_engine, target_file, hook_cwd)
            return

        neutral_project: str | Path = project
        try:
            project_path = canonicalize_project_path(project)
            neutral_project = project_path
            check = diagnostics.check_database(
                db_path, _effective_database_url(database_url), may_create=True, wait_seconds=remaining_wait()
            )
            if check.refusal is not None:
                reason = check.refusal.hint or f"database unavailable ({check.refusal.state})"
                hooks.emit_hook_warning(normalized, f"database unavailable ({check.refusal.state})")
                body = hooks.neutral_answer(
                    normalized, reason, project=neutral_project, agent=agent, target_file=target_file
                )
                typer.echo(json.dumps(body, default=str))
                return
            engine = _open_checked_engine(check, db_path, database_url, wait_seconds=remaining_wait())
            try:
                repo = BrainRepository(engine, owns_engine=False)
                result, exit_code = _plain_hook_result(
                    normalized, repo, project_path, agent, target_file, payload, hook_cwd, hook_base_dir
                )
            finally:
                engine.dispose()
        except Exception as exc:
            reason = hooks.failure_reason(exc)
            hooks.emit_hook_warning(normalized, reason)
            body = hooks.neutral_answer(
                normalized, reason, project=neutral_project, agent=agent, target_file=target_file
            )
            typer.echo(json.dumps(body, default=str))
            return

        typer.echo(json.dumps(sanitize_payload(result), default=str))
        if exit_code:
            raise typer.Exit(code=exit_code)


if __name__ == "__main__":
    app()
