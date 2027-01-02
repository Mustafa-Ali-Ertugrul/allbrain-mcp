"""Read-only SQLite database inspection predicting what ``init_db`` would do.

Opens the target database strictly read-only and reuses the preflight helpers
in :mod:`allbrain.storage.database`, so inspection agrees with ``init_db``.
Everything one inspection reports is read in a single transaction, so a batch
committed by a live writer is seen completely or not at all.

Known limits:

* ``init_db`` can still fail after its backup where its own preflight skips the
  key or receipt-schema checks (unversioned files, revision ``0001``, or
  pending project merges) or when the schema was altered by hand (dropped
  tables, columns or indexes, extra views or tables).
* While another process is running ``init_db``, a brief ``blocked`` is possible.
* A database that is in use is opened with SQLite's normal locking: it may get
  the usual ``-wal``/``-shm`` handling, and outside WAL mode a writer waits
  until the inspection has finished.
* SQLite's WAL mode does not work over a network share: a UNC path can hang
  while another process uses the same file through its local path.
"""

from __future__ import annotations

import importlib
import sqlite3
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from allbrain.storage.database import (
    LIVE_MIGRATION_ENV_VAR,
    _pending_revisions,
    _protected_db_reason,
    _read_current_revision,
    _revision_known_to_script_directory,
    _run_merge_preflight,
    _run_pre_backup_preflights,
    _sqlite_readonly_uri,
)
from allbrain.storage.merge_preflight import UnsafeMergeError

DatabaseState = Literal[
    "ok",
    "pending",
    "newer_than_code",
    "unversioned",
    "broken_chain",
    "blocked",
    "unreadable",
]

_RECEIPT_MIGRATION = importlib.import_module("allbrain.storage.migrations.versions.0012_receipt_schema_validation")
_RECEIPT_SCHEMA_ERROR: type[RuntimeError] = _RECEIPT_MIGRATION.ReceiptSchemaError

# What the preflights raise on stored values they cannot process. ``init_db`` raises the same.
_BAD_DATA_ERRORS = (TypeError, ValueError, OverflowError, RecursionError)
# How the ValueErrors written by migration 0013 start; any other ValueError text may quote row data.
_KEY_CHECK_PREFIXES = ("project ", "project.", "duplicate ")
_MAX_READ_ATTEMPTS = 3
CHANGING_HINT = "The database is changing, try again."
"""Hint of a report on a database that could not be read because it kept changing."""


@dataclass(frozen=True)
class DatabaseReport:
    """Read-only report describing a local SQLite database's migration state."""

    db_path: str
    exists: bool
    readable: bool
    revision: str | None
    head: str
    state: DatabaseState
    protected: bool
    protected_reason: str | None
    problems: tuple[str, ...]
    hint: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary representation of this report."""
        return {**asdict(self), "problems": list(self.problems)}


def _script_directory() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    return ScriptDirectory.from_config(config)


def _create_readonly_engine(path: Path, uri: str | None = None, *, timeout: float = 5) -> Engine:
    """Return an engine whose connections open *path* read-only, by *uri* when it was already chosen."""
    target = uri or _sqlite_readonly_uri(str(path))

    def _connect() -> sqlite3.Connection:
        return sqlite3.connect(target, uri=True, timeout=timeout)

    return create_engine(URL.create("sqlite", database=str(path)), creator=_connect, poolclass=NullPool)


def _refused(base: DatabaseReport, state: DatabaseState, *problems: str) -> DatabaseReport:
    """Return *base* as a refusal whose hint names the doctor command."""
    at_head = base.revision == base.head
    command = f'allbrain doctor --db-path "{base.db_path}"{" --verify-integrity" if at_head else ""} --json'
    prefix = "" if at_head else "AllBrain refuses to migrate this database. "
    hint = f"{prefix}Run `{command}` to inspect it and follow docs/upgrade.md for manual recovery steps."
    return replace(base, state=state, problems=problems, hint=hint)


def _migrates(base: DatabaseReport, state: DatabaseState, hint: str) -> DatabaseReport:
    """Return *base* as a database that ``init_db`` would migrate."""
    if base.protected:
        hint += (
            f" This database is protected ({base.protected_reason}); set {LIVE_MIGRATION_ENV_VAR}=1 to allow migration."
        )
    return replace(base, state=state, hint=hint)


def _bad_data(base: DatabaseReport, exc: Exception) -> DatabaseReport:
    """Report stored data that cannot be checked, naming only the exception type."""
    return _refused(base, "blocked", f"Stored data could not be checked ({type(exc).__name__}).")


def _preflight_refusal(
    connection: Connection, base: DatabaseReport, script_dir: ScriptDirectory
) -> DatabaseReport | None:
    """Run the checks ``init_db`` runs before its backup; return a report if they refuse."""
    pending = set() if base.revision is None else _pending_revisions(script_dir, base.revision)
    try:
        if base.revision is None or base.revision == base.head:
            _run_merge_preflight(connection)
        else:
            _run_pre_backup_preflights(connection, base.revision, pending)
    except UnsafeMergeError as exc:
        return _refused(base, "broken_chain", *exc.problems)
    except _RECEIPT_SCHEMA_ERROR as exc:
        return _refused(base, "blocked", *getattr(exc, "violations", ()))
    except _BAD_DATA_ERRORS as exc:
        if type(exc) is ValueError and str(exc).startswith(_KEY_CHECK_PREFIXES):
            return _refused(base, "blocked", str(exc))
        return _bad_data(base, exc)
    return None


def _inspect_unversioned(
    connection: Connection, base: DatabaseReport, script_dir: ScriptDirectory, tables: set[str]
) -> DatabaseReport:
    if not tables - {"alembic_version"}:
        return _migrates(base, "unversioned", f"Empty database will initialize to '{base.head}' on start.")
    refusal = _preflight_refusal(connection, base, script_dir)
    if refusal is not None:
        return refusal
    missing = sorted({"event", "project"} - tables)
    if missing:
        # No doctor command here: it has nothing to say about a file that is not AllBrain's.
        problem = f"Unversioned database without the AllBrain table(s) {missing}."
        return replace(
            base, state="blocked", problems=(problem,), hint="This is not an AllBrain database; check the path."
        )
    return _migrates(base, "unversioned", f"Legacy unversioned database will migrate to '{base.head}' on start.")


def _inspect_snapshot(
    connection: Connection, base: DatabaseReport, script_dir: ScriptDirectory, verify_chain: bool
) -> DatabaseReport:
    """Classify the database seen by *connection*, in the order ``init_db`` checks it."""
    tables = set(inspect(connection).get_table_names())
    try:
        revision = _read_current_revision(connection, tables)
    except RuntimeError as exc:
        return _refused(base, "blocked", str(exc))
    if revision is None:
        return _inspect_unversioned(connection, base, script_dir, tables)
    if not revision:
        return _refused(base, "blocked", "The revision in alembic_version is blank.")

    base = replace(base, revision=revision)
    if revision == base.head:
        refusal = _preflight_refusal(connection, base, script_dir) if verify_chain else None
        return refusal or replace(base, state="ok")
    if not _revision_known_to_script_directory(script_dir, revision):
        return replace(
            base,
            state="newer_than_code",
            problems=(
                f"Database revision '{revision}' is not known to this version of AllBrain (head is '{base.head}').",
            ),
            hint="Upgrade AllBrain to a version that supports this revision; never downgrade the database.",
        )
    return _preflight_refusal(connection, base, script_dir) or _migrates(
        base, "pending", f"Database is at revision '{revision}' and will migrate to '{base.head}' on start."
    )


def _read_once(
    uri: str, base: DatabaseReport, script_dir: ScriptDirectory, verify_chain: bool, *, timeout: float = 5
) -> DatabaseReport:
    """Inspect the database at *uri* over one connection and one read transaction."""
    engine = _create_readonly_engine(Path(base.db_path), uri, timeout=timeout)
    readable = replace(base, readable=True)
    try:
        with engine.connect() as connection:
            # The driver's own decoding error quotes the stored text; a UnicodeDecodeError can be reported safely.
            cast(sqlite3.Connection, connection.connection.driver_connection).text_factory = bytes.decode
            # sqlite3 opens no transaction for SELECT, so ask for the shared snapshot explicitly.
            connection.exec_driver_sql("BEGIN")
            return _inspect_snapshot(connection, readable, script_dir, verify_chain)
    except UnicodeDecodeError as exc:
        return _bad_data(readable, exc)
    except (sqlite3.Error, DBAPIError) as exc:
        cause = exc.orig if isinstance(exc, DBAPIError) else exc
        code = getattr(cause, "sqlite_errorname", type(cause).__name__)
        return replace(
            base,
            problems=(f"SQLite could not read the database ({code}).",),
            hint=(
                f"Could not read {base.db_path}: it may be locked, damaged, not a SQLite database, or waiting for "
                "recovery after an interrupted write. Check the file and its permissions."
            ),
        )
    finally:
        engine.dispose()


def _file_state(path: Path) -> list[tuple[int, int] | None]:
    """Return size and mtime of the database file and its sidecars (None when it cannot be read)."""
    state: list[tuple[int, int] | None] = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            stat = Path(f"{path}{suffix}").stat()
        except OSError:
            state.append(None)
        else:
            state.append((stat.st_size, stat.st_mtime_ns))
    return state


def _inspect_file(
    path: Path,
    base: DatabaseReport,
    script_dir: ScriptDirectory,
    verify_chain: bool,
    *,
    wait_seconds: float | None = None,
) -> DatabaseReport:
    """Inspect an existing file, reading again if it changed under an ``immutable=1`` connection."""
    target = path.resolve()
    wal = Path(f"{target}-wal")
    if target.stat().st_size == 0 and wal.exists() and wal.stat().st_size > 0:
        # SQLite deletes the -wal of an empty database, even over a read-only connection.
        return replace(
            base,
            problems=("The database file is empty, but its -wal file still holds data.",),
            hint=f"Copy {wal} to a safe place before starting AllBrain: SQLite deletes it when it opens the database.",
        )
    deadline = None if wait_seconds is None else time.monotonic() + max(0.0, wait_seconds)
    for _attempt in range(_MAX_READ_ATTEMPTS):
        timeout = 5.0 if deadline is None else max(0.0, deadline - time.monotonic())
        before = _file_state(target)
        uri = _sqlite_readonly_uri(str(target))
        report = _read_once(uri, base, script_dir, verify_chain, timeout=timeout)
        if not uri.endswith("immutable=1") or _file_state(target) == before:
            return report
        if deadline is not None and time.monotonic() >= deadline:
            return report
    return replace(
        base,
        problems=("The database changed during every attempt to read it.",),
        hint=CHANGING_HINT,
    )


def inspect_database(
    db_path: str | Path,
    *,
    verify_chain: bool = False,
    wait_seconds: float | None = None,
) -> DatabaseReport:
    """Inspect a local SQLite database strictly read-only without mutating it.

    Reports what ``init_db`` would do with *db_path* (without migrating,
    backing up, writing, or creating ``-wal``/``-shm`` sidecars when idle).
    When *verify_chain* is True, an at-head database also runs the merge
    preflight check and reports ``broken_chain`` on hash-chain or receipt
    problems. See the module docstring for the known limits.
    """
    script_dir = _script_directory()
    head = script_dir.get_current_head()
    if head is None:
        raise RuntimeError("Alembic script directory has no single head revision")
    base = DatabaseReport(str(db_path), False, False, None, head, "unreadable", False, None, (), "")
    try:
        path = Path(db_path).expanduser()
    except RuntimeError:
        problem = f"The home directory in {base.db_path} is unknown."
        return replace(base, problems=(problem,), hint="Pass an absolute path.")

    reason = _protected_db_reason(path)
    base = replace(base, db_path=str(path), protected=reason is not None, protected_reason=reason)
    try:
        if not path.exists():
            problem = f"Database file does not exist: {path}"
            return replace(base, problems=(problem,), hint=f"Nothing was created at {path}; check the path.")
        base = replace(base, exists=True)
        if not path.is_file():
            problem = f"Database path is not a regular file: {path}"
            return replace(base, problems=(problem,), hint="Pass the path of a SQLite database file.")
        return _inspect_file(path, base, script_dir, verify_chain, wait_seconds=wait_seconds)
    except OSError as exc:
        problem = f"Could not access {path} ({type(exc).__name__})."
        return replace(base, problems=(problem,), hint="Check the path and its permissions.")
