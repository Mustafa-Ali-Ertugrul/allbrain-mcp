"""Turn a failed ``allbrain start`` / ``allbrain ui`` into one clear line.

The failure goes to stderr, to a small log beside the database and, for
``start``, to the MCP client as the JSON-RPC error that answers ``initialize``:
clients hide the stderr of a server that exits before the handshake.

Exception text can hold credentials (database URLs), SQL parameters or event
data, so it is only quoted for errors whose wording AllBrain controls.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, DBAPIError, NoSuchModuleError

from allbrain.config import PathTraversalError, allbrain_home, default_db_path
from allbrain.security.redaction import sanitize_text
from allbrain.storage.database import LIVE_MIGRATION_ENV_VAR, LiveDatabaseError, UnknownDatabaseRevisionError
from allbrain.storage.merge_preflight import UnsafeMergeError

INITIALIZE_WAIT_S = 2.0
MAX_REQUEST_BYTES = 1024 * 1024
_MAX_LOG_BYTES = 64 * 1024
_MAX_CAUSE_CHARS = 400

_CONTROL_CHARS = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_CHAIN_PROBLEM = re.compile(r"project \w+: integrity hash-chain mismatches at stream positions \[[\d, None]*\]")
_PLAIN_WINDOWS_PATH = re.compile(r"[\w.:\\/~-]+")
_REVISION = re.compile(r"is at Alembic revision '([\w.-]+)'")

_SQLITE_CAUSES = {
    sqlite3.SQLITE_BUSY: "the SQLite database is locked by another process",
    sqlite3.SQLITE_CANTOPEN: "the SQLite database file cannot be opened",
    sqlite3.SQLITE_CORRUPT: "the SQLite database file is damaged",
    sqlite3.SQLITE_FULL: "the disk is full",
    sqlite3.SQLITE_IOERR: "disk I/O error on the SQLite database",
    sqlite3.SQLITE_NOTADB: "the file is not an SQLite database",
    sqlite3.SQLITE_READONLY: "the SQLite database is read-only",
}


def _unexpected_cause(exc: BaseException) -> str:
    """Name the error type and code location, never its text."""
    name = type(exc).__name__
    trace = exc.__traceback__
    if trace is None:
        return name
    while trace.tb_next is not None:
        trace = trace.tb_next
    return f"{name} at {Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"


def _unsafe_merge_cause(exc: UnsafeMergeError) -> str:
    # Other problems quote agent-chosen batch keys, so only chain problems are repeated.
    chains = [problem for problem in exc.problems if _CHAIN_PROBLEM.fullmatch(problem)]
    detail = f": {'; '.join(chains)}" if chains else ""
    return f"stored history failed the pre-upgrade integrity check, {len(exc.problems)} problem(s){detail}"


def _revision_cause(exc: UnknownDatabaseRevisionError) -> str:
    match = _REVISION.search(str(exc))
    if match is None:
        return "the database records several revisions in alembic_version"
    return f"the database is at revision {match[1]} from a newer AllBrain; upgrade AllBrain, not the database"


def _generic_cause(exc: Exception) -> str:
    message = str(exc)
    if isinstance(exc, ValueError) and message.endswith("refusing to migrate"):
        return message  # migration 0013 project key checks
    if isinstance(exc, RuntimeError) and ("no alembic_version row" in message or "Unversioned" in message):
        return "the database has tables but no recorded schema revision"
    if type(exc).__name__ == "ReceiptSchemaError":  # migration 0012 carries its own copy of the class
        return "the message receipt table does not have the expected structure"
    return _unexpected_cause(exc)


def _configured_url(database_url: str | None) -> str:
    return (database_url or "").strip() or os.environ.get("ALLBRAIN_DATABASE_URL", "").strip()


def _is_invalid_url(url_text: str) -> bool:
    """Check the URL itself: its errors are plain ValueErrors that other code raises too."""
    if not url_text:
        return False
    try:
        url = make_url(url_text)
        url.get_dialect()().create_connect_args(url)
    except (ArgumentError, ValueError):
        return True
    except Exception:
        return False  # some other problem; reporting the original error must not fail
    return False


def _database_cause(exc: Exception, url_text: str) -> str | None:
    """Describe a database URL, SQLite or database server error; None for anything else."""
    if isinstance(exc, NoSuchModuleError):
        return "the database type in the URL is not supported"
    if isinstance(exc, ArgumentError | ValueError) and _is_invalid_url(url_text):
        return "the database URL is not valid"
    original = exc.orig if isinstance(exc, DBAPIError) else exc
    if isinstance(original, sqlite3.Error):
        code = getattr(original, "sqlite_errorcode", 0) & 0xFF
        return _SQLITE_CAUSES.get(code) or f"SQLite error, {_unexpected_cause(exc)}"
    if not isinstance(exc, DBAPIError):
        return None
    if exc.statement is None:  # SQLAlchemy had no statement yet: connecting failed
        return "the database server refused or failed the connection"
    return f"the database server reported an error, {type(exc).__name__}"


def _cause(exc: Exception, url_text: str) -> str:
    if isinstance(exc, PathTraversalError):
        return f"add the project folder to ALLBRAIN_ALLOWED_PROJECT_ROOTS: {exc}"
    if isinstance(exc, UnsafeMergeError):
        return _unsafe_merge_cause(exc)
    if isinstance(exc, LiveDatabaseError):
        return f"this live or developer database needs {LIVE_MIGRATION_ENV_VAR}=1 before it is upgraded"
    if isinstance(exc, UnknownDatabaseRevisionError):
        return _revision_cause(exc)
    database_cause = _database_cause(exc, url_text)
    if database_cause is not None:
        return database_cause
    if isinstance(exc, ImportError) and exc.name:
        return f"the Python package {exc.name} cannot be imported"
    if isinstance(exc, OSError) and exc.strerror:
        return f"{type(exc).__name__}: {exc.strerror}"
    return _generic_cause(exc)


def _database_file(db_path: str | Path | None, database_url: str | None) -> Path | None:
    """Return the SQLite file in use, or None for a server or in-memory database."""
    url_text = _configured_url(database_url)
    try:
        if not url_text:
            return Path(db_path or default_db_path()).expanduser().resolve()
        if _is_invalid_url(url_text):
            return None  # sqlite://user:pw@host/x parses, but x is not a file in use
        url = make_url(url_text)
        if url.get_backend_name() != "sqlite" or not url.database or url.database.startswith((":", "file:")):
            return None
        return Path(url.database).resolve()
    except (ArgumentError, ValueError, OSError, RuntimeError):
        return None


def _shell_quote(path: str) -> str:
    """Quote *path* for pasting into the platform's shells."""
    if os.name != "nt":
        return shlex.quote(path)
    # A Windows path cannot contain a double quote.
    return path if _PLAIN_WINDOWS_PATH.fullmatch(path) else f'"{path}"'


def format_startup_error(
    exc: Exception, db_file: Path | None, *, database_url: str | None = None, sandbox: bool = False
) -> str:
    """Return the failure as one line that is safe to show, log and send."""
    if sandbox:
        label, command = "temporary sandbox database", "allbrain doctor"
    elif db_file is None:
        # The URL is never shown: a badly quoted password can end up in any part of it.
        label, command = "the configured database URL", "allbrain doctor --database-url <the same URL>"
    else:
        label = sanitize_text(str(db_file))
        command = f"allbrain doctor --db-path {_shell_quote(str(db_file))}"
    cause = sanitize_text(_cause(exc, _configured_url(database_url)))
    if len(cause) > _MAX_CAUSE_CHARS:
        cause = cause[:_MAX_CAUSE_CHARS] + "..."
    line = _CONTROL_CHARS.sub(" ", f"AllBrain startup failed ({cause}); db={label}; next: {command}")
    return sanitize_text(line)


def append_startup_log(log_path: Path, line: str, max_bytes: int = _MAX_LOG_BYTES) -> None:
    """Append a timestamped line, dropping the oldest half when the log is full."""
    entry = f"{datetime.now(UTC).isoformat(timespec='seconds')} {line}\n".encode("utf-8", "backslashreplace")
    with open(log_path, "a+b", opener=lambda path, flags: os.open(path, flags, 0o600)) as log:
        size = log.seek(0, os.SEEK_END)
        if size + len(entry) > max_bytes:
            log.seek(max(0, size - max_bytes // 2))
            entry = log.read().partition(b"\n")[2] + entry
            log.truncate(0)
        log.write(entry)


def _log_failure(db_file: Path | None, line: str) -> None:
    """Log beside the database, or in the AllBrain home when that is impossible."""
    if db_file is not None:
        with suppress(OSError):
            append_startup_log(Path(f"{db_file}.startup.log"), line)
            return
    with suppress(OSError, RuntimeError):
        home = allbrain_home()
        home.mkdir(mode=0o700, exist_ok=True)
        append_startup_log(home / "startup.log", line)


def _initialize_id(line: bytes) -> str | int | None:
    try:
        message: Any = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(message, dict) or message.get("method") != "initialize":
        return None
    request_id = message.get("id")
    return request_id if isinstance(request_id, str | int) and not isinstance(request_id, bool) else None


def _read_initialize_id(fd: int, found: list[str | int]) -> None:
    # os.read, not sys.stdin: a thread still blocked in a buffered read at exit holds
    # the buffer lock, and the interpreter aborts when it cannot take it.
    pending = b""
    received = 0
    with suppress(OSError):
        while received <= MAX_REQUEST_BYTES and (chunk := os.read(fd, 65536)):
            received += len(chunk)
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                request_id = _initialize_id(line)
                if request_id is not None:
                    found.append(request_id)
                    return


def maybe_reply_initialize_error(message: str, *, timeout: float = INITIALIZE_WAIT_S) -> None:
    """Answer a pending ``initialize`` request with *message*, waiting at most *timeout*."""
    # ValueError/OSError: stdin or stdout is closed or replaced by an object without a descriptor.
    with suppress(OSError, ValueError):
        if sys.stdin is None or sys.stdout is None or sys.stdin.isatty():
            return
        found: list[str | int] = []
        reader = threading.Thread(target=_read_initialize_id, args=(sys.stdin.fileno(), found), daemon=True)
        reader.start()
        reader.join(timeout)
        if found:
            reply = {"jsonrpc": "2.0", "id": found[0], "error": {"code": -32000, "message": message}}
            os.write(sys.stdout.fileno(), json.dumps(reply).encode("ascii") + b"\n")


def handle_startup_failure(
    exc: Exception,
    *,
    db_path: str | Path | None,
    database_url: str | None,
    emit_mcp_error: bool,
    sandbox: bool = False,
) -> None:
    """Report *exc* on stderr, in the startup log and, for ``start``, to the MCP client."""
    db_file = None if sandbox else _database_file(db_path, database_url)
    line = format_startup_error(exc, db_file, database_url=database_url, sandbox=sandbox)
    if sys.stderr is not None:  # print(file=None) would write to stdout
        with suppress(OSError):
            print(line, file=sys.stderr, flush=True)
    _log_failure(db_file, line)
    if emit_mcp_error:
        maybe_reply_initialize_error(line)


@contextmanager
def clean_startup_errors(
    *,
    db_path: str | Path | None,
    database_url: str | None,
    emit_mcp_error: bool,
    sandbox: bool = False,
) -> Iterator[None]:
    """Report any error raised in the block and exit with code 1."""
    try:
        yield
    except Exception as exc:
        handle_startup_failure(
            exc, db_path=db_path, database_url=database_url, emit_mcp_error=emit_mcp_error, sandbox=sandbox
        )
        raise SystemExit(1) from None
