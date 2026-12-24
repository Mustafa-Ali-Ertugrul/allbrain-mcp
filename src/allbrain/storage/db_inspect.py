"""Read-only SQLite database inspection predicting what ``init_db`` would do.

Opens the target database strictly read-only (never migrating, backing up,
writing, or creating ``-wal``/``-shm`` sidecars when the database is idle) and
reuses the preflight helpers in :mod:`allbrain.storage.database` so inspection
agrees with ``init_db``.
"""

from __future__ import annotations

import importlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import URL, Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

from allbrain.storage.database import (
    LIVE_MIGRATION_ENV_VAR,
    UnknownDatabaseRevisionError,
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
        return {
            "db_path": self.db_path,
            "exists": self.exists,
            "readable": self.readable,
            "revision": self.revision,
            "head": self.head,
            "state": self.state,
            "protected": self.protected,
            "protected_reason": self.protected_reason,
            "problems": list(self.problems),
            "hint": self.hint,
        }


def _script_directory() -> ScriptDirectory:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    return ScriptDirectory.from_config(config)


def _create_readonly_engine(path: Path) -> Engine:
    uri = _sqlite_readonly_uri(str(path))

    def _connect() -> sqlite3.Connection:
        return sqlite3.connect(uri, uri=True, timeout=5)

    url = URL.create("sqlite", database=str(path))
    return create_engine(url, creator=_connect, poolclass=NullPool)


def _broken_chain_hint(db_path: str) -> str:
    return (
        f"Run `allbrain doctor --db-path {db_path} --json` to inspect the conflicts "
        "and follow docs/upgrade.md for manual recovery steps."
    )


def _blocked_hint(db_path: str) -> str:
    return (
        f"Migration is blocked before backup. Run `allbrain doctor --db-path {db_path} --json` and see docs/upgrade.md."
    )


def _migration_hint(base: str, protected_reason: str | None) -> str:
    if protected_reason is None:
        return base
    return f"{base} This database is protected ({protected_reason}); set {LIVE_MIGRATION_ENV_VAR}=1 to allow migration."


def _make_report(
    *,
    db_path: str,
    exists: bool,
    readable: bool,
    revision: str | None,
    head: str,
    state: DatabaseState,
    protected_reason: str | None,
    problems: tuple[str, ...] = (),
    hint: str = "",
) -> DatabaseReport:
    return DatabaseReport(
        db_path=db_path,
        exists=exists,
        readable=readable,
        revision=revision,
        head=head,
        state=state,
        protected=protected_reason is not None,
        protected_reason=protected_reason,
        problems=problems,
        hint=hint,
    )


def _inspect_at_head(
    engine: Engine,
    *,
    db_path: str,
    current_revision: str,
    head: str,
    protected_reason: str | None,
    verify_chain: bool,
) -> DatabaseReport:
    if verify_chain:
        try:
            _run_merge_preflight(engine)
        except UnsafeMergeError as exc:
            return _make_report(
                db_path=db_path,
                exists=True,
                readable=True,
                revision=current_revision,
                head=head,
                state="broken_chain",
                protected_reason=protected_reason,
                problems=exc.problems,
                hint=_broken_chain_hint(db_path),
            )
    return _make_report(
        db_path=db_path,
        exists=True,
        readable=True,
        revision=current_revision,
        head=head,
        state="ok",
        protected_reason=protected_reason,
    )


def _inspect_pending(
    engine: Engine,
    *,
    db_path: str,
    current_revision: str,
    script_dir: ScriptDirectory,
    head: str,
    protected_reason: str | None,
) -> DatabaseReport:
    pending = _pending_revisions(script_dir, current_revision)
    try:
        _run_pre_backup_preflights(engine, current_revision, pending)
    except UnsafeMergeError as exc:
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=current_revision,
            head=head,
            state="broken_chain",
            protected_reason=protected_reason,
            problems=exc.problems,
            hint=_broken_chain_hint(db_path),
        )
    except _RECEIPT_SCHEMA_ERROR as exc:
        violations = getattr(exc, "violations", None)
        problems = tuple(str(item) for item in violations) if violations else (str(exc),)
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=current_revision,
            head=head,
            state="blocked",
            protected_reason=protected_reason,
            problems=problems,
            hint=_blocked_hint(db_path),
        )
    except ValueError as exc:
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=current_revision,
            head=head,
            state="blocked",
            protected_reason=protected_reason,
            problems=(str(exc),),
            hint=_blocked_hint(db_path),
        )

    return _make_report(
        db_path=db_path,
        exists=True,
        readable=True,
        revision=current_revision,
        head=head,
        state="pending",
        protected_reason=protected_reason,
        hint=_migration_hint(
            f"Database is at revision '{current_revision}' and will migrate to '{head}' on start.",
            protected_reason,
        ),
    )


def _inspect_versioned(
    engine: Engine,
    *,
    db_path: str,
    current_revision: str,
    script_dir: ScriptDirectory,
    head: str,
    protected_reason: str | None,
    verify_chain: bool,
) -> DatabaseReport:
    if current_revision == head:
        return _inspect_at_head(
            engine,
            db_path=db_path,
            current_revision=current_revision,
            head=head,
            protected_reason=protected_reason,
            verify_chain=verify_chain,
        )

    if not _revision_known_to_script_directory(script_dir, current_revision):
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=current_revision,
            head=head,
            state="newer_than_code",
            protected_reason=protected_reason,
            problems=(
                f"Database revision '{current_revision}' is not known to this version of AllBrain (head is '{head}').",
            ),
            hint="Upgrade AllBrain to a version that supports this revision; never downgrade the database.",
        )

    return _inspect_pending(
        engine,
        db_path=db_path,
        current_revision=current_revision,
        script_dir=script_dir,
        head=head,
        protected_reason=protected_reason,
    )


def _inspect_open_engine(
    engine: Engine,
    *,
    db_path: str,
    script_dir: ScriptDirectory,
    head: str,
    protected_reason: str | None,
    verify_chain: bool,
) -> DatabaseReport:
    tables = set(inspect(engine).get_table_names())
    if not tables:
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=None,
            head=head,
            state="unversioned",
            protected_reason=protected_reason,
            hint=_migration_hint(
                f"Empty database has no schema yet and will initialize to '{head}' on start.",
                protected_reason,
            ),
        )

    if "alembic_version" not in tables:
        try:
            _run_merge_preflight(engine)
        except UnsafeMergeError as exc:
            return _make_report(
                db_path=db_path,
                exists=True,
                readable=True,
                revision=None,
                head=head,
                state="broken_chain",
                protected_reason=protected_reason,
                problems=exc.problems,
                hint=_broken_chain_hint(db_path),
            )
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=None,
            head=head,
            state="unversioned",
            protected_reason=protected_reason,
            hint=_migration_hint(
                f"Legacy unversioned database will migrate to '{head}' on start.",
                protected_reason,
            ),
        )

    try:
        current_revision = _read_current_revision(engine, tables)
    except (UnknownDatabaseRevisionError, RuntimeError) as exc:
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=None,
            head=head,
            state="blocked",
            protected_reason=protected_reason,
            problems=(str(exc),),
            hint=_blocked_hint(db_path),
        )

    if current_revision is None:
        return _make_report(
            db_path=db_path,
            exists=True,
            readable=True,
            revision=None,
            head=head,
            state="unversioned",
            protected_reason=protected_reason,
            hint=_migration_hint(
                f"Database has no recorded revision and will initialize to '{head}' on start.",
                protected_reason,
            ),
        )

    return _inspect_versioned(
        engine,
        db_path=db_path,
        current_revision=current_revision,
        script_dir=script_dir,
        head=head,
        protected_reason=protected_reason,
        verify_chain=verify_chain,
    )


def _check_path_accessibility(
    path: Path,
    db_str: str,
    head: str,
    protected_reason: str | None,
) -> DatabaseReport | None:
    try:
        exists = path.exists()
    except OSError as exc:
        return _make_report(
            db_path=db_str,
            exists=False,
            readable=False,
            revision=None,
            head=head,
            state="unreadable",
            protected_reason=protected_reason,
            problems=(str(exc),),
            hint=f"Could not access {db_str}; check the path and permissions.",
        )

    if not exists:
        return _make_report(
            db_path=db_str,
            exists=False,
            readable=False,
            revision=None,
            head=head,
            state="unreadable",
            protected_reason=protected_reason,
            problems=(f"Database file does not exist: {db_str}",),
            hint=f"Database file not found at {db_str}; nothing was created.",
        )

    if path.is_dir():
        return _make_report(
            db_path=db_str,
            exists=True,
            readable=False,
            revision=None,
            head=head,
            state="unreadable",
            protected_reason=protected_reason,
            problems=(f"Database path is a directory, not a SQLite file: {db_str}",),
            hint=f"Path {db_str} is a directory; pass a SQLite database file path.",
        )

    if not path.is_file():
        return _make_report(
            db_path=db_str,
            exists=True,
            readable=False,
            revision=None,
            head=head,
            state="unreadable",
            protected_reason=protected_reason,
            problems=(f"Database path is not a regular file: {db_str}",),
            hint=f"Path {db_str} is not a regular SQLite database file.",
        )

    return None


def inspect_database(db_path: str | Path, *, verify_chain: bool = False) -> DatabaseReport:
    """Inspect a local SQLite database strictly read-only without mutating it.

    Reports what ``init_db`` would do with *db_path* (without migrating,
    backing up, writing, or creating ``-wal``/``-shm`` sidecars when idle).
    When *verify_chain* is True, an at-head database also runs the merge
    preflight check and reports ``broken_chain`` on hash-chain or receipt
    problems.
    """
    path = Path(db_path).expanduser()
    db_str = str(path)
    script_dir = _script_directory()
    head = script_dir.get_current_head()
    if head is None:
        raise RuntimeError("Alembic script directory has no single head revision")

    protected_reason = _protected_db_reason(path)
    early = _check_path_accessibility(path, db_str, head, protected_reason)
    if early is not None:
        return early

    engine = _create_readonly_engine(path)
    try:
        return _inspect_open_engine(
            engine,
            db_path=db_str,
            script_dir=script_dir,
            head=head,
            protected_reason=protected_reason,
            verify_chain=verify_chain,
        )
    except (sqlite3.Error, DBAPIError, OSError) as exc:
        detail = str(exc.orig) if isinstance(exc, DBAPIError) and exc.orig is not None else str(exc)
        return _make_report(
            db_path=db_str,
            exists=True,
            readable=False,
            revision=None,
            head=head,
            state="unreadable",
            protected_reason=protected_reason,
            problems=(detail,),
            hint=(
                f"Could not open {db_str} as a readable SQLite database; "
                "verify the file, permissions, and active writers."
            ),
        )
    finally:
        engine.dispose()
