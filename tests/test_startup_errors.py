"""``allbrain start`` / ``allbrain ui`` must fail with one clear line, not a traceback.

An MCP client drops the stderr of a server that dies before the handshake, so a
failed ``start`` also answers ``initialize`` with a JSON-RPC error that carries
the real cause.  Every subprocess here gets a fake home and a temp database.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp import McpError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, StatementError
from typer.testing import CliRunner

import allbrain.cli.main as cli_main
from allbrain.cli import _startup_errors as startup_errors
from allbrain.config import PathTraversalError
from allbrain.events.integrity import attach_integrity_hash
from allbrain.storage import create_engine_for_path
from allbrain.storage.database import LiveDatabaseError, UnknownDatabaseRevisionError, _alembic_config
from allbrain.storage.merge_preflight import UnsafeMergeError
from allbrain.storage.receipt_schema import ReceiptSchemaError

_SRC = str(Path(__file__).resolve().parents[1] / "src")
_SECRET = "hunter2-secret"
_PAYLOAD_TEXT = "private-payload-text"
_INITIALIZE: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 7,
    "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}


@pytest.fixture(autouse=True)
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)  # a relative path must never put a file in the repository
    return home


@pytest.fixture
def broken_db(tmp_path: Path) -> Path:
    """A database at revision 0013 whose hash chain was tampered with."""
    db_path = tmp_path / "data" / "broken.db"
    engine = create_engine_for_path(db_path)
    config = _alembic_config(engine)
    command.upgrade(config, "0011_message_receipts")
    payload = attach_integrity_hash({"note": _PAYLOAD_TEXT, "step": 1}, None)
    payload["step"] = 999
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, "
                "next_event_position) VALUES (1, :path, 'p', '2026-01-01', '2026-01-01', 2)"
            ),
            {"path": str(tmp_path / "missing")},
        )
        connection.execute(
            text(
                "INSERT INTO session (id, project_id, agent_name, started_at, status) "
                "VALUES (1, 1, 't', '2026-01-01', 'active')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event (id, project_id, session_id, type, source, payload_json, payload_version, "
                "created_at, stream_position) VALUES ('e1', 1, 1, 'event_emitted', 'agent', :payload, 1, "
                "'2026-01-01', 1)"
            ),
            {"payload": json.dumps(payload)},
        )
    command.upgrade(config, "0013_canonical_key")
    engine.dispose()
    return db_path


def _start_args(db_path: Path, project: Path) -> list[str]:
    return ["-m", "allbrain.cli.main", "start", "--project", str(project), "--db-path", str(db_path)]


def _env(**extra: str) -> dict[str, str]:
    env = dict(os.environ, PYTHONPATH=_SRC, PYTHONIOENCODING="utf-8", **extra)
    if "ALLBRAIN_DATABASE_URL" not in extra:
        env.pop("ALLBRAIN_DATABASE_URL", None)
    return env


def _popen(db_path: Path, project: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, *_start_args(db_path, project)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_env(),
    )


def _finish(proc: subprocess.Popen[bytes], data: bytes | None = None) -> tuple[bytes, str]:
    try:
        out, err = proc.communicate(data, timeout=60)
    finally:
        proc.kill()
    return out, err.decode("utf-8")


def _assert_clean(output: str) -> None:
    assert "Traceback" not in output
    assert _PAYLOAD_TEXT not in output
    assert _SECRET not in output
    assert "repair" not in output.lower()


def _revision_and_events(db_path: Path) -> list[Any]:
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
        rows += connection.execute("SELECT id, payload_json FROM event").fetchall()
    connection.close()
    return rows


# --- real subprocess -----------------------------------------------------------------


def test_start_on_broken_0013_prints_clean_stderr_logs_and_exits_1_no_traceback(
    broken_db: Path, tmp_path: Path
) -> None:
    before = _revision_and_events(broken_db)
    result = subprocess.run(
        [sys.executable, *_start_args(broken_db, tmp_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        env=_env(),
        timeout=60,
    )
    stderr = result.stderr.decode("utf-8")

    assert result.returncode == 1
    assert result.stdout == b""
    assert len(stderr.splitlines()) == 1
    assert "hash-chain mismatches at stream positions [1]" in stderr
    assert str(broken_db) in stderr
    assert f"allbrain doctor --db-path {broken_db}" in stderr
    _assert_clean(stderr)
    log = Path(f"{broken_db}.startup.log").read_text(encoding="utf-8")
    assert re.match(r"\d{4}-\d\d-\d\dT\S+ AllBrain startup failed", log)
    assert stderr.strip() in log
    assert list(broken_db.parent.glob("*.bak*")) == []
    assert _revision_and_events(broken_db) == before


def test_start_on_broken_0013_replies_jsonrpc_initialize_error_to_mcp_client(broken_db: Path, tmp_path: Path) -> None:
    """The message a user sees comes through a real stdio MCP client."""
    transport = StdioTransport(
        command=sys.executable, args=_start_args(broken_db, tmp_path), env=_env(), keep_alive=False
    )

    async def connect() -> None:
        async with Client(transport):
            pytest.fail("the handshake must not succeed on a broken database")

    with pytest.raises(McpError) as caught:
        asyncio.run(asyncio.wait_for(connect(), timeout=60))

    message = str(caught.value)
    assert caught.value.error.code == -32000
    assert "hash-chain mismatches" in message
    assert str(broken_db) in message
    assert "allbrain doctor" in message
    assert "Connection closed" not in message
    _assert_clean(message)


def test_start_reply_is_the_only_stdout_and_survives_a_long_line(broken_db: Path, tmp_path: Path) -> None:
    request = {**_INITIALIZE, "params": {**_INITIALIZE["params"], "padding": "ç" * 300_000}}
    line = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
    out, err = _finish(proc := _popen(broken_db, tmp_path), b"\n" + line)

    assert proc.returncode == 1
    assert out.endswith(b"}\n") and out.count(b"\n") == 1 and b"\r" not in out
    reply = json.loads(out)
    assert reply == {"jsonrpc": "2.0", "id": 7, "error": {"code": -32000, "message": err.strip()}}


def test_start_answers_a_late_initialize(broken_db: Path, tmp_path: Path) -> None:
    proc = _popen(broken_db, tmp_path)
    assert proc.stderr is not None
    first = proc.stderr.readline()  # startup has already failed at this point
    time.sleep(0.8)
    out, _ = _finish(proc, json.dumps(_INITIALIZE).encode() + b"\n")

    assert b"AllBrain startup failed" in first
    assert json.loads(out)["error"]["code"] == -32000
    assert proc.returncode == 1


def test_start_idle_pipe_does_not_hang(broken_db: Path, tmp_path: Path) -> None:
    proc = _popen(broken_db, tmp_path)
    assert proc.stderr is not None and proc.stdout is not None
    try:
        proc.stderr.readline()
        started = time.monotonic()
        assert proc.wait(timeout=20) == 1
        assert time.monotonic() - started < startup_errors.INITIALIZE_WAIT_S + 3
        assert proc.stdout.read() == b""
        assert proc.stderr.read() == b""  # no interpreter-shutdown noise from the reader thread
    finally:
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize(
    "line",
    [
        b"not json\n",
        b"[" * 100_000 + b"\n",
        b'{"jsonrpc":"2.0","method":"initialize"}\n',
        b'{"jsonrpc":"2.0","id":null,"method":"initialize"}\n',
        b'{"jsonrpc":"2.0","id":NaN,"method":"initialize"}\n',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n',
        b"x" * (startup_errors.MAX_REQUEST_BYTES + 1),
    ],
    ids=["garbage", "deep", "no-id", "null-id", "nan-id", "other-method", "endless-line"],
)
def test_start_stays_silent_on_stdout_for_anything_but_initialize(line: bytes, broken_db: Path, tmp_path: Path) -> None:
    out, err = _finish(proc := _popen(broken_db, tmp_path), line)
    assert (proc.returncode, out) == (1, b"")
    _assert_clean(err)


def test_start_does_not_leak_database_url_credentials(tmp_path: Path) -> None:
    """The port error raised for this URL quotes a piece of the password."""
    url = f"postgresql://admin:pa@host:{_SECRET}@db.invalid/x?password={_SECRET}"
    result = subprocess.run(
        [sys.executable, "-m", "allbrain.cli.main", "start", "--project", str(tmp_path)],
        input=json.dumps(_INITIALIZE).encode() + b"\n",
        capture_output=True,
        env=_env(ALLBRAIN_DATABASE_URL=url),
        timeout=60,
    )
    everything = (result.stdout + result.stderr).decode("utf-8")
    everything += (tmp_path / "home" / ".allbrain" / "startup.log").read_text(encoding="utf-8")

    assert result.returncode == 1
    assert "database URL" in json.loads(result.stdout)["error"]["message"]
    assert "admin" not in everything
    _assert_clean(everything)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"postgresql://bob:{_SECRET}@h:notaport/x", "the database URL is not valid"),
        (f"bob:{_SECRET}@h/x", "the database URL is not valid"),
        (f"sqlite://bob:{_SECRET}@h/x", "the database URL is not valid"),
        (f"nosuch://bob:{_SECRET}@h/x", "the database type in the URL is not supported"),
    ],
    ids=["bad-port", "no-scheme", "sqlite-with-host", "unknown-type"],
)
def test_start_names_the_database_url_problem(url: str, expected: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "allbrain.cli.main", "start", "--project", str(tmp_path), "--database-url", url],
        input=json.dumps(_INITIALIZE).encode() + b"\n",
        capture_output=True,
        env=_env(),
        timeout=60,
    )
    message = json.loads(result.stdout)["error"]["message"]
    everything = result.stderr.decode("utf-8") + message
    everything += (tmp_path / "home" / ".allbrain" / "startup.log").read_text(encoding="utf-8")

    assert result.returncode == 1
    assert f"({expected})" in message
    assert "db=the configured database URL" in message
    assert "bob" not in everything
    assert list(tmp_path.glob("*.startup.log")) == []
    _assert_clean(everything)


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (None, "the database server refused or failed the connection"),
        ("SELECT 1", "the database server reported an error, OperationalError"),
    ],
    ids=["connecting", "running-a-statement"],
)
def test_database_server_errors_have_a_fixed_cause(statement: Any, expected: str) -> None:
    error = OperationalError(statement, None, Exception(f'password "{_SECRET}" rejected for user "bob"'))
    line = startup_errors.format_startup_error(error, None, database_url=f"postgresql://bob:{_SECRET}@h/x")
    assert f"({expected})" in line
    assert "bob" not in line
    _assert_clean(line)


@pytest.mark.parametrize("url", [None, "postgresql://h/x"])
def test_other_value_errors_are_not_blamed_on_the_database_url(url: str | None) -> None:
    unrelated = startup_errors.format_startup_error(ValueError(_SECRET), None, database_url=url)
    key_check = startup_errors.format_startup_error(
        ValueError("project 3 has an empty canonical key; refusing to migrate"), None, database_url=url
    )
    assert "(ValueError)" in unrelated
    assert "(project 3 has an empty canonical key; refusing to migrate)" in key_check
    _assert_clean(unrelated)


def test_ui_startup_failure_prints_clean_error_without_traceback(broken_db: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "allbrain.cli.main", "ui", "--port", "0", "--db-path", str(broken_db)],
        input=json.dumps(_INITIALIZE).encode() + b"\n",
        capture_output=True,
        env=_env(),
        timeout=60,
    )
    stderr = result.stderr.decode("utf-8")
    assert result.returncode == 1
    assert result.stdout == b""  # the dashboard is not an MCP server
    assert "hash-chain mismatches" in stderr
    assert Path(f"{broken_db}.startup.log").is_file()
    _assert_clean(stderr)


# --- cause classification ------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (LiveDatabaseError(f"x {_SECRET}"), "ALLBRAIN_ALLOW_LIVE_MIGRATION"),
        (
            UnknownDatabaseRevisionError(
                f"Database at pg://h/d?password={_SECRET} is at Alembic revision '9999_new', b"
            ),
            "9999_new",
        ),
        (UnknownDatabaseRevisionError(f"{_SECRET} has multiple rows in alembic_version"), "several revisions"),
        (PathTraversalError("Project path /x is not inside any allowed root (/y)"), "ALLBRAIN_ALLOWED_PROJECT_ROOTS"),
        (
            UnsafeMergeError([f"receipts ['1'] for agent 'a' batch_key '{_SECRET}' collide"]),
            "1 problem",
        ),
        (ReceiptSchemaError(["a", "b"]), "receipt table"),
        (ValueError("duplicate canonical key 'k' for projects 1 and 2; refusing to migrate"), "projects 1 and 2"),
        (ValueError(f"invalid literal for int(): '{_SECRET}'"), "ValueError"),
        (RuntimeError(f"Database at {_SECRET} has application tables [] but no alembic_version row; x"), "revision"),
        (sqlite3.DatabaseError(_SECRET), "SQLite"),
        (StatementError("m", "INSERT", {"payload": _PAYLOAD_TEXT}, Exception(_PAYLOAD_TEXT)), "StatementError"),
        (OperationalError("SELECT 1", {"p": _PAYLOAD_TEXT}, Exception(_SECRET)), "OperationalError"),
        (PermissionError(13, "Permission denied", "/some/file"), "Permission denied"),
        (ModuleNotFoundError("No module named 'psycopg'", name="psycopg"), "psycopg"),
        (KeyError(_SECRET), "KeyError"),
    ],
)
def test_start_reports_every_cause_cleanly(
    error: Exception, expected: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "some.db"
    disposed: list[bool] = []

    class FakeEngine:
        def dispose(self) -> None:
            disposed.append(True)

    def fail(_engine: Any) -> None:
        raise error

    monkeypatch.setattr(cli_main, "resolve_engine", lambda **_kwargs: FakeEngine())
    monkeypatch.setattr(cli_main, "init_db", fail)
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert disposed == [True]
    assert expected in result.stderr
    assert "allbrain doctor --db-path" in result.stderr
    assert len(result.stderr.splitlines()) == 1
    log = Path(f"{db_path}.startup.log").read_text(encoding="utf-8")
    _assert_clean(result.stderr + log)


@pytest.mark.parametrize("contents", [b"this is not a database, " * 100], ids=["not-a-database"])
def test_start_names_the_sqlite_problem(contents: bytes, tmp_path: Path) -> None:
    db_path = tmp_path / "junk.db"
    db_path.write_bytes(contents)
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])
    assert result.exit_code == 1
    assert "not an SQLite database" in result.stderr
    assert db_path.read_bytes() == contents


@pytest.mark.parametrize("folder", ["a&b", "a;id", "$(id)", "it's", "two words"])
def test_suggested_command_quotes_shell_characters_in_the_path(folder: str, tmp_path: Path) -> None:
    db_path = tmp_path / folder / "x.db"
    line = startup_errors.format_startup_error(KeyError(), db_path)
    command = line.partition("; next: ")[2]
    if os.name == "nt":
        assert command == f'allbrain doctor --db-path "{db_path}"'
    else:
        assert shlex.split(command) == ["allbrain", "doctor", "--db-path", str(db_path)]
        assert shlex.quote(str(db_path)) in command


# --- startup log ---------------------------------------------------------------------


def test_startup_log_is_size_capped(tmp_path: Path) -> None:
    log = tmp_path / "x.startup.log"
    for index in range(2000):
        startup_errors.append_startup_log(log, f"line {index} " + "é" * 50)
        assert log.stat().st_size <= 65536
    lines = log.read_text(encoding="utf-8").splitlines()
    assert "line 1999 " in lines[-1]
    assert len(lines) > 100
    assert all(re.match(r"\d{4}-\d\d-\d\dT\S+ line \d+ é{50}$", line) for line in lines)


def test_log_falls_back_to_home_when_database_directory_is_unusable(tmp_path: Path, fake_home: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    db_path = blocker / "sub" / "a.db"
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])
    assert result.exit_code == 1
    _assert_clean(result.stderr)
    assert str(db_path) in (fake_home / ".allbrain" / "startup.log").read_text(encoding="utf-8")


def test_log_does_not_create_a_missing_database_directory(
    tmp_path: Path, fake_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(_path: Any) -> str:
        raise PathTraversalError("Project path /x is not inside any allowed root (/y)")

    monkeypatch.setattr(cli_main, "canonicalize_project_path", refuse)
    db_path = tmp_path / "typo" / "a.db"
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])
    assert result.exit_code == 1
    assert not db_path.parent.exists()
    assert (fake_home / ".allbrain" / "startup.log").is_file()


def test_failure_is_still_reported_when_no_log_can_be_written(tmp_path: Path, fake_home: Path) -> None:
    (fake_home / ".allbrain").write_text("a file, not a directory")
    db_path = tmp_path / "file" / "a.db"
    (tmp_path / "file").write_text("x")
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])
    assert result.exit_code == 1
    assert "AllBrain startup failed" in result.stderr
    _assert_clean(result.stderr)


# --- successful start ----------------------------------------------------------------


def test_successful_start_leaves_stdin_untouched_and_writes_no_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ok.db"
    ran: list[dict[str, Any]] = []

    class FakeServer:
        def run(self, **kwargs: Any) -> None:
            ran.append(kwargs)

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("stdin belongs to the MCP server on a successful start")

    monkeypatch.setattr(cli_main, "create_mcp_server", lambda *_a, **_k: FakeServer())
    monkeypatch.setattr(startup_errors, "maybe_reply_initialize_error", forbidden)
    threads = threading.active_count()
    result = CliRunner().invoke(cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(db_path)])
    assert result.exit_code == 0, result.output
    assert ran == [{"transport": "stdio", "show_banner": False}]
    assert threading.active_count() == threads
    assert not Path(f"{db_path}.startup.log").exists()


def test_errors_raised_by_the_running_server_are_not_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeServer:
        def run(self, **_kwargs: Any) -> None:
            raise RuntimeError("boom while serving")

    monkeypatch.setattr(cli_main, "create_mcp_server", lambda *_a, **_k: FakeServer())
    result = CliRunner().invoke(
        cli_main.app, ["start", "--project", str(tmp_path), "--db-path", str(tmp_path / "ok.db")]
    )
    assert isinstance(result.exception, RuntimeError)


def test_sandbox_startup_failure_is_one_clean_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def fail(_project: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("allbrain.cli.sandbox.create_sandbox_engine", fail)
    monkeypatch.setattr(startup_errors, "maybe_reply_initialize_error", lambda _line: None)
    with pytest.raises(SystemExit) as exit_info:
        cli_main.run_mcp_server(project=tmp_path, agent="a", db_path=None, sandbox=True)
    assert exit_info.value.code == 1
    assert "temporary sandbox database" in capfd.readouterr().err


def test_sandbox_server_creation_failure_is_one_clean_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(_SECRET)

    monkeypatch.setattr(cli_main, "create_mcp_server", fail)
    monkeypatch.setattr(startup_errors, "maybe_reply_initialize_error", lambda _line: None)
    with pytest.raises(SystemExit) as exit_info:
        cli_main.run_mcp_server(project=tmp_path, agent="a", db_path=None, sandbox=True)
    assert exit_info.value.code == 1
    err = capfd.readouterr().err
    assert "temporary sandbox database" in err
    _assert_clean(err)


@pytest.mark.parametrize("port", ["taken", 99999])
def test_ui_reports_a_port_it_cannot_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], port: Any
) -> None:
    from allbrain.domains.memory.ui import dashboard_server

    monkeypatch.setattr(dashboard_server.HTTPServer, "serve_forever", lambda _self: None)
    with dashboard_server.HTTPServer(("127.0.0.1", 0), dashboard_server.DashboardHandler) as first:
        number = first.server_address[1] if port == "taken" else port
        with pytest.raises(SystemExit) as exit_info:
            dashboard_server.start_dashboard(port=number, db_path=tmp_path / "ui.db")
    assert exit_info.value.code == 1
    assert f"cannot listen on 127.0.0.1:{number}" in capfd.readouterr().err


def test_ui_on_a_busy_port_is_one_clean_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from allbrain.domains.memory.ui import dashboard_server

    def busy(*_args: Any) -> None:
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(dashboard_server, "HTTPServer", busy)
    with pytest.raises(SystemExit) as exit_info:
        dashboard_server.start_dashboard(port=8123, db_path=tmp_path / "ui.db")
    assert exit_info.value.code == 1
    captured = capfd.readouterr()
    assert "127.0.0.1:8123 (Address already in use)" in captured.err
    assert "Token" not in captured.out
