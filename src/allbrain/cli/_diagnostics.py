"""Read-only database checks shared by diagnostic commands and lifecycle hooks.

Opening an engine already changes a SQLite target (it creates the file and
switches it to WAL), and ``init_db`` migrates it. Everything here therefore
runs before either of them.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

from allbrain.storage import database

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

    from allbrain.storage.db_inspect import DatabaseReport


@dataclass(frozen=True)
class DatabaseCheck:
    """What a command may do with its database.

    ``target`` and ``report`` are None when there is no local SQLite file to
    inspect (PostgreSQL, in-memory). ``refusal`` is the report of a database the
    caller must leave alone. ``needs_init`` is False only for a database
    already confirmed at head, where ``init_db`` would be a no-op.
    """

    target: Path | None
    report: DatabaseReport | None
    refusal: DatabaseReport | None
    needs_init: bool

    @property
    def missing(self) -> bool:
        """True when the inspected SQLite file is really absent, not merely inaccessible."""
        try:
            return self.target is not None and not self.target.exists()
        except OSError:
            return False


def sqlite_target(db_path: Path | None, database_url: str | None) -> Path | None:
    """Return the SQLite file ``resolve_engine`` would open, or None when there is none."""
    if not database_url:
        return Path(db_path or database.default_db_path()).expanduser()
    url = make_url(database_url)
    name = url.database
    if url.get_backend_name() != "sqlite" or not name or name == ":memory:" or name.startswith("file:"):
        return None
    return Path(name).absolute()


def check_database(
    db_path: Path | None,
    database_url: str | None,
    *,
    may_create: bool = False,
    verify_chain: bool = False,
) -> DatabaseCheck:
    """Inspect the target read-only and decide whether the caller may open it.

    Every state other than ``ok`` is refused. With *may_create*, a missing or
    still empty database is accepted too, so ``init_db`` can initialise it, and
    a database another process is initialising right now is waited for.
    """
    target = sqlite_target(db_path, database_url)
    if target is None:
        return DatabaseCheck(target=None, report=None, refusal=None, needs_init=True)

    from allbrain.storage.db_inspect import inspect_database

    def decide() -> DatabaseCheck:
        report = inspect_database(target, verify_chain=verify_chain)
        if report.state == "ok":
            return DatabaseCheck(target=target, report=report, refusal=None, needs_init=False)
        creatable = may_create and (not report.exists or (report.state == "unversioned" and _has_no_app_tables(target)))
        return DatabaseCheck(target=target, report=report, refusal=None if creatable else report, needs_init=True)

    check = decide()
    if may_create and check.refusal is not None and _wait_for_running_init(target):
        check = decide()
    return check


def _wait_for_running_init(target: Path) -> bool:
    """Wait until no ``init_db`` is running on *target*; False when none ever ran there.

    ``init_db`` creates its lock file before the first table and never removes
    it, so without that file nothing is being migrated and none is created here.
    """
    if not target.with_suffix(target.suffix + ".init-lock").exists():
        return False
    try:
        with database._serialize_db_init(target):
            return True
    except OSError:  # still locked after init_db's own timeout, or the lock file is not writable
        return False


def open_readonly_engine(target: Path) -> Engine:
    """Open *target* without creating, chmod-ing or switching it to WAL as ``resolve_engine`` does."""
    from allbrain.storage.db_inspect import _create_readonly_engine

    return _create_readonly_engine(target)


def _has_no_app_tables(target: Path) -> bool:
    """Tell an empty database (safe to initialise) from a legacy unversioned one with data.

    File size cannot: a concurrent first start leaves a WAL header page before
    its first migration.
    """
    try:
        with closing(sqlite3.connect(database._sqlite_readonly_uri(str(target)), uri=True, timeout=5)) as connection:
            row = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name <> 'alembic_version' LIMIT 1"
            ).fetchone()
    except sqlite3.Error:
        return False
    return row is None


def _read_failure(exc: DBAPIError) -> str:
    """Describe a failed read without quoting stored data.

    SQLite's own errors carry an error name and speak about the schema or file.
    The Python driver's decoding error has none and quotes the stored text.
    """
    detail = str(exc.orig) if hasattr(exc.orig, "sqlite_errorname") else "stored text is not valid UTF-8"
    return f"SQLite could not read the database: {detail}"


@contextmanager
def safe_read(console: Console, *, sqlite: bool = True) -> Iterator[None]:
    """Exit with a short message, not a traceback quoting stored data, when a SQLite read fails."""
    try:
        yield
    except DBAPIError as exc:
        if not sqlite:
            raise
        _print_line(console, _read_failure(exc), "red")
        raise typer.Exit(code=1) from None


def _print_line(console: Console, text: str, style: str | None = None) -> None:
    # Paths and problems are data: never parse them as markup or wrap them.
    console.print(text, style=style, markup=False, highlight=False, soft_wrap=True)


def print_foreign_key_warnings(engine: Engine, console: Console) -> None:
    """Report SQLite foreign-key violations without changing the doctor result."""
    if engine.dialect.name != "sqlite":
        return
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    counts: dict[str, int] = {}
    for row in rows:
        table = str(row[0])
        counts[table] = counts.get(table, 0) + 1
    for table, count in sorted(counts.items()):
        _print_line(console, f"WARNING Foreign key: {table}: {count} violation(s)", "yellow")


def print_report(console: Console, report: DatabaseReport) -> None:
    """Print why an existing database is not ready and what to do about it."""
    _print_line(console, f"State:    {report.state}", "red")
    _print_line(console, f"Revision: {report.revision or 'none'} (head: {report.head})")
    for problem in report.problems:
        _print_line(console, f"Problem:  {problem}")
    _print_line(console, f"Hint:     {report.hint}")


def print_status_report(
    console: Console, report: DatabaseReport, *, project: str, backups: list[Path], json_output: bool
) -> None:
    """Print ``status`` for a database that is not ready; counts are omitted because they were not read."""
    if json_output:
        data = {"project": project, "database": report.db_path, **report.to_dict()}
        data["backups"] = [item.name for item in backups[-5:]]
        console.print_json(data=data)
        return
    _print_line(console, f"Project:  {project}")
    _print_line(console, f"Database: {report.db_path}")
    _print_line(console, f"Exists:   {report.exists}")
    print_report(console, report)


def hook_refusal(event: str, report: DatabaseReport) -> tuple[dict[str, Any], int]:
    """Return the JSON body and exit code a plain hook ends with instead of migrating its database.

    A database that kept changing while it was read is only busy, so that call is skipped.
    """
    from allbrain.storage.db_inspect import CHANGING_HINT

    if report.hint == CHANGING_HINT:
        return {"event": event, "ok": True, "skipped": True, "reason": report.hint}, 0
    body = {
        "event": event,
        "ok": False,
        "error": "; ".join(report.problems) or f"database is not ready: {report.state}",
        "state": report.state,
        "db_path": report.db_path,
        "hint": report.hint,
    }
    return body, 1


def run_doctor(
    console: Console, check: DatabaseCheck, *, json_output: bool, run_checks: Callable[[Console], bool]
) -> bool:
    """Run the doctor database checks, returning True when the database is healthy.

    Damaged data in an at-head database does not stop the server from opening
    it, so the remaining checks still run and are reported. JSON goes to
    stdout, as the database hints send users to ``doctor --json``.
    """
    report = check.report
    can_open = check.refusal is None or check.refusal.revision == check.refusal.head

    def checks_pass(out: Console) -> bool:
        try:
            healthy = run_checks(out) if can_open else False
        except DBAPIError as exc:
            if check.target is None:
                raise
            _print_line(out, f"FAIL  Read: {_read_failure(exc)}", "red")
            healthy = False
        return healthy and check.refusal is None

    if not json_output:
        if check.refusal is not None:
            print_report(console, check.refusal)
        return checks_pass(console)

    buffer = StringIO()
    recorder = Console(file=buffer, force_terminal=False, width=100_000)
    ok = checks_pass(recorder)
    data = report.to_dict() if report is not None else {}
    typer.echo(json.dumps({**data, "ok": ok, "checks": buffer.getvalue().splitlines()}, indent=2))
    return ok
