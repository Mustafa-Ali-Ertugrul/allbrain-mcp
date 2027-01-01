from __future__ import annotations

import importlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from pathlib import Path
from urllib.parse import quote

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError
from alembic.util.exc import CommandError
from sqlalchemy import event, inspect
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.pool import QueuePool
from sqlmodel import Session, create_engine

from allbrain.config import default_db_path
from allbrain.storage.merge_preflight import run_merge_preflight

# Serializes SQLite write transactions within a single OS process. SQLite only
# permits one writer at a time; when an MCP server handles tool calls on a
# thread pool, multiple concurrent writers in the same process contend on the
# shared engine. Holding this lock for the whole transaction bounds the
# in-process writer count to one (cross-process contention is still resolved by
# SQLite's lock + PRAGMA busy_timeout), which keeps "database is locked" from
# surfacing under multi-agent load.
_SQLITE_WRITE_LOCK = threading.RLock()
# PostgreSQL has no single writer, but the callers rely on one: they read the held
# leases, the active path locks or the last event hash and then write. The database
# lock below orders processes; this one keeps waiting threads from using up the pool.
_POSTGRES_WRITE_LOCK = threading.RLock()
_POSTGRES_WRITE_LOCK_KEY = int.from_bytes(b"allbrain", "big")


def _lock_with_deadline(attempt: Callable[[], None], deadline: float) -> None:
    while True:
        try:
            attempt()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _acquire_init_lock(fd: int, wait_seconds: float | None) -> Callable[[], None]:
    deadline = None if wait_seconds is None else time.monotonic() + max(0.0, wait_seconds)
    if os.name == "nt":
        import msvcrt

        if deadline is None:
            # LK_LOCK retries for ~10 s per call; keep its 60 s fallback when no deadline was given.
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    if deadline is None:
                        deadline = time.monotonic() + 60
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        else:
            _lock_with_deadline(lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1), deadline)

        def _unlock() -> None:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

        return _unlock

    import fcntl

    if deadline is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    else:
        _lock_with_deadline(lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB), deadline)

    def _unlock() -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)

    return _unlock


@contextmanager
def _serialize_db_init(db_path: str | Path | None = None, *, wait_seconds: float | None = None) -> Iterator[None]:
    """Cross-process file lock serializing schema init on fresh SQLite DBs.

    Multiple MCP servers started at once against a brand-new SQLite database all
    see a missing/empty ``alembic_version`` table and race to stamp+upgrade it.
    Holding a cross-process lock around the check-and-upgrade makes exactly one
    process perform the migration while the others wait and then find a
    completely initialized DB.

    The lock is skipped for in-memory databases (``:memory:``), for targets that
    are not real file-backed SQLite databases, and when no path is given -- none
    of those can race across processes, so locking would only create spurious
    lock files (or fail, e.g. ``:memory:.init-lock`` on Windows).
    """
    db_str = str(db_path) if db_path else ""
    # Skip locking for non-file-backed SQLite targets: in-memory (``:memory:``),
    # empty path, or ``file:`` URI forms (e.g. ``file:memdb1?mode=memory``).
    # Those cannot race across processes, so locking would only create spurious
    # lock files (or fail, e.g. ``:memory:.init-lock`` on Windows).
    if not db_str or db_str == ":memory:" or db_str.startswith("file:"):
        yield
        return
    path = Path(db_path)
    lock_path = path.with_suffix(path.suffix + ".init-lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        unlock = _acquire_init_lock(fd, wait_seconds)
        try:
            yield
        finally:
            unlock()
    finally:
        with suppress(OSError):
            os.close(fd)
        # The zero-byte lock file is intentionally left in place: unlinking it
        # after unlocking can hand a different inode to a later process while an
        # older process still believes it holds the init lock (POSIX inode race).


def _apply_sqlite_pragmas(dbapi_conn, busy_timeout_ms: int) -> None:
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA wal_autocheckpoint=1000")
        # App baseline: foreign-key enforcement is OFF (the SQLite default this
        # codebase has always run with). Pin it explicitly so a connection that
        # previously ran a table-rebuild migration can never leak FK=ON (or any
        # other pragma drift) into unrelated later work on the pooled connection.
        cursor.execute("PRAGMA foreign_keys=OFF")
    finally:
        cursor.close()


def _set_sqlite_pragmas(dbapi_conn, _connection_record) -> None:
    _apply_sqlite_pragmas(dbapi_conn, 30000)


def _wait_deadline(engine: Engine) -> float | None:
    return getattr(engine, "_allbrain_wait_deadline", None)


def _remaining_wait(engine: Engine) -> float | None:
    deadline = _wait_deadline(engine)
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _remaining_timeout_ms(engine: Engine) -> int:
    remaining = _remaining_wait(engine)
    return 30000 if remaining is None else int(remaining * 1000)


def _listen_sqlite_wait(engine: Engine) -> None:
    """Bound every wait of this engine by its shared deadline, not per statement."""

    def on_connect(dbapi_connection, _connection_record) -> None:
        _apply_sqlite_pragmas(dbapi_connection, _remaining_timeout_ms(engine))

    def before_execute(connection, _cursor, _statement, _parameters, _context, _executemany) -> None:
        raw = connection.connection.driver_connection
        cursor = raw.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={_remaining_timeout_ms(engine)}")
        finally:
            cursor.close()

    event.listen(engine, "connect", on_connect)
    event.listen(engine, "before_cursor_execute", before_execute)


def _reset_sqlite_connection(dbapi_conn, _connection_record, _reset_state) -> None:
    """Restore the SQLite baseline pragmas when a connection returns to the pool.

    ``PRAGMA foreign_keys`` changes made inside a migration transaction are
    no-ops while a transaction is open, so the 0013 table rebuild relies on
    this reset to guarantee the pooled connection always starts its next
    checkout at the app baseline (foreign_keys=OFF) regardless of what the
    migration attempted mid-transaction.
    """
    with suppress(Exception):
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=OFF")
        finally:
            cursor.close()


def create_engine_for_url(database_url: str, *, wait_seconds: float | None = None) -> Engine:
    """Create a pooled engine, applying SQLite-only connection policy locally."""
    url = make_url(database_url)
    # Errors are logged with their traceback; without hide_parameters that would print the stored text.
    kwargs: dict[str, object] = {"poolclass": QueuePool, "pool_pre_ping": True, "hide_parameters": True}
    if url.get_backend_name() == "sqlite":
        # SQLite serializes writers via BEGIN IMMEDIATE, but a slightly larger
        # pool (with overflow) lets concurrent readers (list_events, resume,
        # resource handlers) avoid contending for the two hard-coded
        # connections the old config allowed. busy_timeout still bounds waits.
        timeout = 30 if wait_seconds is None else max(0.0, wait_seconds)
        kwargs.update(
            {
                "pool_size": 5,
                "max_overflow": 3,
                "connect_args": {"check_same_thread": False, "timeout": timeout},
            }
        )
    else:
        kwargs.update({"pool_size": 5, "max_overflow": 10})
    if url.get_backend_name() == "postgresql":
        # The timestamp columns have no time zone and are read back as UTC, but PostgreSQL
        # stores aware values in the zone of the connection. connect_args replaces options
        # from the URL and the PGOPTIONS variable, so keep the URL options (which win over
        # PGOPTIONS as in libpq), else PGOPTIONS; the last -c wins.
        url_options = url.query.get("options")
        if url_options is not None:
            options = [url_options] if isinstance(url_options, str) else list(url_options)
            options = [option.strip() for option in options if option.strip()]
        else:
            pgoptions = os.environ.get("PGOPTIONS", "").strip()
            options = [pgoptions] if pgoptions else []
        kwargs["connect_args"] = {"options": " ".join([*options, "-c timezone=UTC"])}
    engine = create_engine(database_url, **kwargs)
    if wait_seconds is not None:
        engine._allbrain_wait_deadline = time.monotonic() + max(0.0, wait_seconds)
    if url.get_backend_name() == "sqlite":
        if wait_seconds is None:
            event.listen(engine, "connect", _set_sqlite_pragmas)
        else:
            _listen_sqlite_wait(engine)
        event.listen(engine, "reset", _reset_sqlite_connection)
    return engine


def create_engine_for_path(db_path: str | Path, *, wait_seconds: float | None = None) -> Engine:
    """Backward-compatible SQLite engine factory.

    Security: creates the parent directory with mode 0o700 and the DB file
    with mode 0o600 to prevent other local users/processes from reading
    event payloads (which may contain redacted-but-sensitive data).

    On Windows, ``os.chmod`` has limited effect (no fine-grained ACL
    control via Python's chmod). The 0o600/0o700 calls are best-effort
    and primarily effective on Unix.     Windows users should rely on NTFS
    ACLs configured at the directory level for full isolation.
    """
    path = Path(db_path).expanduser()
    # Create parent dir with restrictive permissions (0o700 on Unix)
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError, PermissionError):
        os.chmod(path.parent, 0o700)

    # Ensure DB file exists with 0o600 before engine connects.
    # SQLite creates WAL/SHM sidecar files automatically; the umask
    # during engine creation ensures they inherit restrictive perms.
    is_new = not path.exists()
    if is_new:
        path.touch()
    with suppress(OSError, PermissionError):
        os.chmod(path, 0o600)

    # Set restrictive umask for engine creation so WAL/SHM files inherit 0o600
    prev_umask = os.umask(0o077)
    try:
        if wait_seconds is None:
            engine = create_engine_for_url(f"sqlite:///{path}")
        else:
            engine = create_engine_for_url(f"sqlite:///{path}", wait_seconds=wait_seconds)
    finally:
        os.umask(prev_umask)

    # Re-assert 0o600 on the DB file after engine creation (WAL may have changed it)
    if is_new:
        with suppress(OSError, PermissionError):
            os.chmod(path, 0o600)

    return engine


def resolve_engine(
    db_path: str | Path | None = None,
    database_url: str | None = None,
    *,
    wait_seconds: float | None = None,
) -> Engine:
    """Resolve an engine from an explicit URL, ``ALLBRAIN_DATABASE_URL``, or a SQLite path."""
    url = (database_url or "").strip() or os.environ.get("ALLBRAIN_DATABASE_URL", "").strip()
    if url:
        if wait_seconds is None:
            return create_engine_for_url(url)
        return create_engine_for_url(url, wait_seconds=wait_seconds)
    if wait_seconds is None:
        return create_engine_for_path(db_path or default_db_path())
    return create_engine_for_path(db_path or default_db_path(), wait_seconds=wait_seconds)


def _alembic_config(engine: Engine) -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    config.attributes["connection"] = engine
    return config


def _backup_legacy_sqlite(engine: Engine) -> None:
    # ``engine.url.database`` is a catalog name, not a filesystem path, on
    # non-SQLite dialects (e.g. PostgreSQL); operators take a pg_dump there.
    if engine.dialect.name != "sqlite":
        return
    database = engine.url.database
    if not database or database == ":memory:":
        return
    path = Path(database)
    if path.exists():
        from allbrain.storage.history_repair import backup_sqlite

        backup_sqlite(path)


def _revision_known_to_script_directory(script_dir: ScriptDirectory, revision_id: str) -> bool:
    """Return True if *revision_id* resolves to a migration script known to *script_dir*.

    Unknown revisions (for example a revision created by a newer code version)
    raise alembic's CommandError/ResolutionError from ``get_revision``.
    """
    try:
        script_dir.get_revision(revision_id)
    except (CommandError, ResolutionError):
        return False
    return True


LIVE_MIGRATION_ENV_VAR = "ALLBRAIN_ALLOW_LIVE_MIGRATION"
"""Opt-in override that permits ``init_db`` to migrate a protected database."""


_PRE_0013_KEY_REVISIONS = frozenset(
    {
        "0009_project_path_codec_identity",
        "0010_event_aborted_status",
        "0011_message_receipts",
        "0012_receipt_schema_validation",
    }
)
"""Revisions after the destructive 0008/0009 merges whose pending ``0013`` key check can fail."""


@contextmanager
def _connected(bind: Engine | Connection) -> Iterator[Connection]:
    """Yield *bind* if it is already a connection, so several checks can share its transaction."""
    if isinstance(bind, Connection):
        yield bind
        return
    with bind.connect() as connection:
        yield connection


def _run_merge_preflight(engine: Engine | Connection) -> None:
    """Fail closed before any merge mutation when hash chains/receipts conflict."""
    with _connected(engine) as connection:
        run_merge_preflight(connection)


def _pending_revisions(script_dir: ScriptDirectory, current_revision: str) -> set[str]:
    """Return every migration revision between head and *current_revision*."""
    return {revision.revision for revision in script_dir.iterate_revisions("head", current_revision)}


def _run_0012_receipt_schema_preflight(engine: Engine | Connection) -> None:
    migration = importlib.import_module("allbrain.storage.migrations.versions.0012_receipt_schema_validation")
    with _connected(engine) as connection:
        violations = migration._validate_agent_message_receipt_schema(connection)
    if violations:
        raise migration.ReceiptSchemaError(violations)


def _run_pre_0011_receipt_schema_preflight(engine: Engine | Connection) -> None:
    """Preflight 0012 drift for older DBs, ignoring indexes that 0011 creates."""
    migration = importlib.import_module("allbrain.storage.migrations.versions.0012_receipt_schema_validation")
    with _connected(engine) as connection:
        if migration._RECEIPT_TABLE not in set(inspect(connection).get_table_names()):
            return
        violations = migration._validate_agent_message_receipt_schema(connection)
    repaired_indexes = {
        f"index {name!r} is missing from {migration._RECEIPT_TABLE}" for name in migration._EXPECTED_INDEXES
    }
    remaining = [violation for violation in violations if violation not in repaired_indexes]
    if remaining:
        raise migration.ReceiptSchemaError(remaining)


def _run_0013_canonical_key_preflight(engine: Engine | Connection) -> None:
    migration = importlib.import_module("allbrain.storage.migrations.versions.0013_canonical_key")
    with _connected(engine) as connection:
        inspector = inspect(connection)
        if migration._TABLE_NAME not in set(inspector.get_table_names()):
            return
        rows = migration._read_project_rows(connection)
        migration._validate_keys(rows)
        columns = {column["name"] for column in inspector.get_columns(migration._TABLE_NAME)}
        if migration._KEY_COLUMN in columns:
            migration._validate_existing_key_schema(connection, rows)


def _pre_0009_projects_are_stable(engine: Engine | Connection) -> bool:
    """Return True when pending 0008/0009 merges would leave every project row unchanged."""
    migration9 = importlib.import_module("allbrain.storage.migrations.versions.0009_project_path_codec_identity")
    migration8 = importlib.import_module("allbrain.storage.migrations.versions.0008_project_path_identity")
    with _connected(engine) as connection:
        inspector = inspect(connection)
        if "project" not in set(inspector.get_table_names()):
            return False
        columns = {column["name"] for column in inspector.get_columns("project")}
        if "next_event_position" not in columns:
            # 0001_initial lacks this column, so 0009's grouping helper cannot
            # run; skip the pre-backup key check and let 0013 remain the backstop.
            return False
        groups = migration9._collect_project_groups(connection)
    for members in groups.values():
        if len(members) != 1:
            return False
        member = members[0]
        if member["repair"] is not None:
            return False
        if migration8._has_mojibake_markers(member["path"]):
            return False
    return True


def _run_pre_backup_preflights(engine: Engine | Connection, current_revision: str, pending_revisions: set[str]) -> None:
    """Run every read-only check for pending migrations before any backup is written."""
    if "0014_merge_preflight_guard" in pending_revisions:
        _run_merge_preflight(engine)
    if "0012_receipt_schema_validation" in pending_revisions:
        if current_revision == "0011_message_receipts":
            _run_0012_receipt_schema_preflight(engine)
        elif "0011_message_receipts" in pending_revisions:
            _run_pre_0011_receipt_schema_preflight(engine)
    if "0013_canonical_key" in pending_revisions and (
        current_revision in _PRE_0013_KEY_REVISIONS
        or ("0009_project_path_codec_identity" in pending_revisions and _pre_0009_projects_are_stable(engine))
    ):
        _run_0013_canonical_key_preflight(engine)


def _read_current_revision(engine: Engine | Connection, tables: set[str]) -> str | None:
    """Read the single ``alembic_version`` row, refusing corrupt or empty versions."""
    if "alembic_version" not in tables:
        return None
    url = engine.engine.url if isinstance(engine, Connection) else engine.url
    rendered = url.render_as_string(hide_password=True)
    try:
        with _connected(engine) as connection:
            revision = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one_or_none()
    except MultipleResultsFound as exc:
        raise UnknownDatabaseRevisionError(
            f"Database at {rendered} has multiple rows in alembic_version; refusing to migrate."
        ) from exc
    if revision is None:
        remaining = sorted(tables - {"alembic_version"})
        if remaining:
            raise RuntimeError(
                f"Database at {rendered} has application tables {remaining} but no alembic_version row; "
                "refusing to migrate without a recorded revision."
            )
        return None
    return str(revision)


class LiveDatabaseError(RuntimeError):
    """Raised when ``init_db`` targets a live or developer database without opt-in."""


class UnknownDatabaseRevisionError(RuntimeError):
    """Raised when the database's Alembic revision is not known to the running
    code's migration script directory -- for example, when the database was
    created or upgraded by a newer version of AllBrain. ``init_db`` must
    neither back up nor upgrade such a database; the fix is to upgrade the
    code, not to downgrade the database.
    """


def _normalize_db_path(path: str | Path) -> Path:
    """Normalize a SQLite path for comparison (realpath + Windows case folding)."""
    return Path(os.path.normcase(os.path.realpath(str(Path(path).expanduser()))))


def _find_repo_root() -> Path | None:
    """Locate the AllBrain working tree from this file's location.

    Do not search upwards for ``.git``: for a package installed in a virtualenv
    that would find the user's own repository and refuse their database.
    """
    # .../src/allbrain/storage/database.py -> repository root
    path = Path(__file__).resolve()
    if len(path.parents) < 4 or path.parents[2].name != "src":
        return None
    root = path.parents[3]
    try:
        project = (root / "pyproject.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    return root if 'name = "allbrain-agent-runtime"' in project else None


_REPO_ROOT = _find_repo_root()
_REPO_ROOT_NORMALIZED = _normalize_db_path(_REPO_ROOT) if _REPO_ROOT is not None else None


def _protected_db_reason(db_path: str | Path | None) -> str | None:
    """Return a human-readable reason if *db_path* is protected, else ``None``."""
    if db_path is None:
        return None
    db_str = str(db_path)
    if not db_str or db_str == ":memory:" or db_str.startswith("file:"):
        return None
    try:
        target = _normalize_db_path(db_str)
    except (OSError, ValueError):
        return None
    if (
        _REPO_ROOT_NORMALIZED is not None
        and Path(db_str).suffix.lower() == ".db"
        and target.is_relative_to(_REPO_ROOT_NORMALIZED)
    ):
        return f"a developer database inside the repository working tree ({_REPO_ROOT})"
    return None


def _sqlite_readonly_uri(db_path: str) -> str:
    """Return a read-only SQLite URI that creates no WAL/SHM sidecars when idle."""
    # Look for sidecars beside the file that is really opened, not beside a symlink to it.
    target = Path(db_path).resolve()
    wal = Path(f"{target}-wal")
    shm = Path(f"{target}-shm")
    journal = Path(f"{target}-journal")
    try:
        # A rollback journal may be needed to undo uncommitted pages, and immutable=1 ignores it.
        active = shm.exists() or any(path.exists() and path.stat().st_size > 0 for path in (wal, journal))
    except OSError:
        active = True
    query = "mode=ro" if active else "mode=ro&immutable=1"
    # SQLite rejects a host in file: URIs, so UNC and extended-length paths need an empty authority.
    uri = f"file://{quote(target.as_posix())}" if target.drive.startswith("\\\\") else target.as_uri()
    return f"{uri}?{query}"


def _sqlite_at_head(db_path: str) -> bool:
    """Return True if the SQLite file exists and is already at the Alembic head.

    Reads through a read-only stdlib connection so the check never creates,
    migrates or writes the protected file.  Uses ``immutable=1`` when no
    active WAL exists so opening a clean WAL-mode DB does not create
    ``-wal``/``-shm`` sidecars.
    """
    if not Path(db_path).is_file():
        return False
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).with_name("migrations")))
    head = ScriptDirectory.from_config(config).get_current_head()
    try:
        with closing(sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True)) as conn:
            rows = conn.execute("SELECT version_num FROM alembic_version").fetchall()
    except sqlite3.Error:
        return False
    return [row[0] for row in rows] == [head]


def _refuse_protected_db(engine: Engine) -> None:
    """Refuse migration when the target is a live/developer DB without explicit opt-in."""
    if engine.dialect.name != "sqlite":
        return
    db_path = engine.url.database
    reason = _protected_db_reason(db_path)
    if reason is None or os.environ.get(LIVE_MIGRATION_ENV_VAR):
        return
    if db_path and _sqlite_at_head(db_path):
        # Nothing to migrate: opening an up-to-date protected DB is not an
        # implicit migration, so the live server can still start.
        return
    raise LiveDatabaseError(
        f"init_db refused to migrate SQLite database '{db_path}': it is {reason}. "
        f"This path is protected from implicit migrations. "
        f"Set {LIVE_MIGRATION_ENV_VAR}=1 to explicitly allow this migration."
    )


def init_db(engine: Engine) -> None:
    """Upgrade a new or existing database to the current Alembic revision.

    The check-and-upgrade is serialized with a cross-process file lock so that
    several servers started at once against a fresh SQLite database do not race:
    exactly one process performs the migration while the others wait and then
    find a fully initialized DB. ``scalar_one_or_none`` tolerates an empty
    ``alembic_version`` table (row not yet inserted by a concurrent process).

    Guard: refuses to migrate a ``*.db`` file inside the repository working
    tree unless ``ALLBRAIN_ALLOW_LIVE_MIGRATION`` is set, so an accidental
    test/migration run can never implicitly migrate a repository database.
    """
    _refuse_protected_db(engine)
    config = _alembic_config(engine)
    is_sqlite = engine.dialect.name == "sqlite"
    db_path = engine.url.database if is_sqlite else None
    with _serialize_db_init(db_path=db_path, wait_seconds=_remaining_wait(engine)):
        tables = set(inspect(engine).get_table_names())
        if tables and "alembic_version" not in tables:
            if not is_sqlite:
                raise RuntimeError("Unversioned non-SQLite databases require an explicit migration")
            _run_merge_preflight(engine)
            _backup_legacy_sqlite(engine)
            ensure_event_payload_version_column(engine)
            ensure_session_lifecycle_columns(engine)
            ensure_stream_position_columns(engine)
            event_columns = {column["name"] for column in inspect(engine).get_columns("event")}
            project_columns = {column["name"] for column in inspect(engine).get_columns("project")}
            if "stream_position" in event_columns and "next_event_position" in project_columns:
                command.stamp(config, "0002_stream_position")
                command.upgrade(config, "head")
                return
            command.stamp(config, "0001_initial")
            command.upgrade(config, "head")
            return
        # Read the current revision for every dialect: the unknown-revision
        # guard and the merge preflight below must fail closed on PostgreSQL
        # exactly as on SQLite, before Alembic may cross 0008/0009.
        current_revision = _read_current_revision(engine, tables)
        if current_revision is not None:
            script_dir = ScriptDirectory.from_config(config)
            head = script_dir.get_current_head()
            if current_revision == head:
                return  # Alembic would take the write lock only to find nothing to do.
            if not _revision_known_to_script_directory(script_dir, current_revision):
                raise UnknownDatabaseRevisionError(
                    f"Database at {engine.url.render_as_string(hide_password=True)} is at Alembic revision "
                    f"'{current_revision}', but this code's head migration is '{head}'. "
                    f"The running code is older than the database: upgrade AllBrain to a "
                    f"version that knows revision '{current_revision}' (or newer); do not "
                    f"downgrade the database."
                )
            pending_revisions = _pending_revisions(script_dir, current_revision)
            _run_pre_backup_preflights(engine, current_revision, pending_revisions)
            if is_sqlite:
                _backup_legacy_sqlite(engine)
        command.upgrade(config, "head")


def ensure_event_payload_version_column(engine: Engine) -> None:
    """Upgrade the pre-Alembic SQLite event table when necessary."""
    if engine.dialect.name != "sqlite" or "event" not in inspect(engine).get_table_names():
        return
    columns = {column["name"] for column in inspect(engine).get_columns("event")}
    if "payload_version" not in columns:
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE event ADD COLUMN payload_version INTEGER NOT NULL DEFAULT 1")


def ensure_session_lifecycle_columns(engine: Engine) -> None:
    """Upgrade pre-Alembic SQLite session lifecycle columns."""
    if engine.dialect.name != "sqlite" or "session" not in inspect(engine).get_table_names():
        return
    columns = {
        "server_instance_id": "VARCHAR",
        "client_name": "VARCHAR",
        "client_version": "VARCHAR",
        "last_heartbeat_at": "DATETIME",
        "close_reason": "VARCHAR",
    }
    existing = {column["name"] for column in inspect(engine).get_columns("session")}
    with engine.begin() as conn:
        for name, sql_type in columns.items():
            if name not in existing:
                conn.exec_driver_sql(f"ALTER TABLE session ADD COLUMN {name} {sql_type}")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_session_server_instance_id ON session (server_instance_id)")
        conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_session_last_heartbeat_at ON session (last_heartbeat_at)")


def ensure_stream_position_columns(engine: Engine) -> None:
    """Upgrade pre-Alembic SQLite event and project tables with stream_position."""
    if engine.dialect.name != "sqlite":
        return

    # Add next_event_position to project table
    if "project" in inspect(engine).get_table_names():
        project_columns = {column["name"] for column in inspect(engine).get_columns("project")}
        if "next_event_position" not in project_columns:
            with engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE project ADD COLUMN next_event_position INTEGER NOT NULL DEFAULT 1")

    # Add stream_position to event table
    if "event" in inspect(engine).get_table_names():
        event_columns = {column["name"] for column in inspect(engine).get_columns("event")}
        if "stream_position" not in event_columns:
            with engine.begin() as conn:
                conn.exec_driver_sql("ALTER TABLE event ADD COLUMN stream_position INTEGER")
                # Backfill contiguous 1..N positions per project (ordered by event
                # id) and advance each project's counter past the backfilled range,
                # mirroring the Alembic migration so the next append cannot reuse an
                # existing position.
                project_ids = conn.exec_driver_sql(
                    "SELECT DISTINCT project_id FROM event WHERE project_id IS NOT NULL ORDER BY project_id"
                ).fetchall()
                for (project_id,) in project_ids:
                    events = conn.exec_driver_sql(
                        "SELECT id FROM event WHERE project_id = ? ORDER BY id",
                        (project_id,),
                    ).fetchall()
                    for position, (event_id,) in enumerate(events, start=1):
                        conn.exec_driver_sql(
                            "UPDATE event SET stream_position = ? WHERE id = ?",
                            (position, event_id),
                        )
                    conn.exec_driver_sql(
                        "UPDATE project SET next_event_position = ? WHERE id = ?",
                        (len(events) + 1, project_id),
                    )

                # Safety net for any parentless events (NULL project_id).
                conn.exec_driver_sql("UPDATE event SET stream_position = 0 WHERE stream_position IS NULL")

                # Enforce (project_id, stream_position) uniqueness like the migration
                # does, so duplicate positions cannot slip in on this upgrade path.
                conn.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_event_project_stream_position "
                    "ON event (project_id, stream_position)"
                )
                conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_event_stream_position ON event (stream_position)")


def open_session(engine: Engine) -> Session:
    return Session(engine)


@contextmanager
def read_session(engine: Engine, session: Session | None = None) -> Iterator[Session]:
    """Read through the caller's transaction, or open a session for this read only."""
    with nullcontext(session) if session is not None else open_session(engine) as db:
        yield db


@contextmanager
def _set_postgres_wait_timeout(db: Session, engine: Engine) -> None:
    remaining = _remaining_wait(engine)
    if remaining is None:
        return
    ms = max(1, int(remaining * 1000))
    db.connection().exec_driver_sql(f"SET LOCAL lock_timeout = '{ms}ms'")
    db.connection().exec_driver_sql(f"SET LOCAL statement_timeout = '{ms}ms'")


@contextmanager
def open_light_write_session(engine: Engine) -> Iterator[Session]:
    """Open a write-capable session that does NOT pre-acquire the writer lock.

    Uses ``BEGIN DEFERRED`` instead of ``BEGIN IMMEDIATE``: the SQLite write
    lock is taken lazily on the first actual mutation, not at session open.
    This is intended for low-contention, single-row UPDATE operations such as
    session heartbeats (``touch_session``), where taking the exclusive lock
    up front needlessly serializes against bulk event appends.

    Cross-process contention is handled by ``PRAGMA busy_timeout=30000``; the
    in-process ``_SQLITE_WRITE_LOCK`` is NOT held here because DEFERRED
    transactions acquire the writer lock lazily and the caller typically
    mutates only a single row.
    """
    db = Session(engine, expire_on_commit=False)
    try:
        if engine.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN DEFERRED")
        elif engine.dialect.name == "postgresql":
            _set_postgres_wait_timeout(db, engine)
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def open_write_session(engine: Engine) -> Iterator[Session]:
    """Open a write transaction with ``BEGIN IMMEDIATE``.

    The in-process ``_SQLITE_WRITE_LOCK`` serializes concurrent SQLite writers
    within a single OS process (e.g. a thread pool serving MCP tool calls),
    acquired before checking out a connection or running ``BEGIN IMMEDIATE``
    and held across commit/rollback and session close. PostgreSQL gets the same
    single writer from an advisory lock that ends with the transaction; waiting
    for it fails after 30 seconds as well. Cross-process contention is handled by
    ``PRAGMA busy_timeout=30000``, which lets SQLite queue writers for up to
    30 seconds before raising ``"database is locked"``.

    A single attempt is made — no generator-level retry loop.  Retrying
    inside a ``@contextmanager`` generator is unsafe because the context
    manager calls ``generator.throw()`` when the body raises; re-yielding
    after ``throw()`` causes ``RuntimeError("generator didn't stop after
    throw()")``.  Any retry logic should be applied *outside* this context
    manager at the call site.
    """
    is_sqlite = engine.dialect.name == "sqlite"
    is_postgres = engine.dialect.name == "postgresql"
    with ExitStack() as stack:
        if is_sqlite:
            stack.enter_context(_SQLITE_WRITE_LOCK)
        elif is_postgres:
            stack.enter_context(_POSTGRES_WRITE_LOCK)
        db = Session(engine, expire_on_commit=False)
        try:
            if is_sqlite:
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            elif is_postgres:
                if _remaining_wait(engine) is None:
                    db.connection().exec_driver_sql("SET LOCAL lock_timeout = '30s'")
                else:
                    _set_postgres_wait_timeout(db, engine)
                db.connection().exec_driver_sql(f"SELECT pg_advisory_xact_lock({_POSTGRES_WRITE_LOCK_KEY})")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def checkpoint_sqlite(engine: Engine, *, mode: str = "PASSIVE") -> tuple[int, int, int] | None:
    """Run a non-blocking SQLite WAL checkpoint and return SQLite counters."""

    if engine.dialect.name != "sqlite":
        return None
    normalized = mode.upper()
    if normalized not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
        raise ValueError(f"Unsupported WAL checkpoint mode: {mode}")
    with engine.connect() as connection:
        row = connection.exec_driver_sql(f"PRAGMA wal_checkpoint({normalized})").one()
    return int(row[0]), int(row[1]), int(row[2])
