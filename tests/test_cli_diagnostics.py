"""Read-only CLI diagnostics and hook guards (WP2a).

Diagnostic commands and lifecycle hooks must never migrate, back up or create
a database as a side effect. Every database here lives under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from sqlalchemy import create_engine
from typer.testing import CliRunner

import allbrain.storage.database as database_module
from allbrain.cli import main as cli_main
from allbrain.storage import BrainRepository, create_engine_for_path, db_inspect, init_db
from allbrain.storage.db_inspect import inspect_database
from tests.test_db_inspect import (
    _CANARY_SECRET,
    _build_drifted_0011,
    _build_empty_file,
    _build_empty_version_with_tables,
    _build_healthy_0013,
    _build_legacy_unversioned,
    _build_newer_than_code,
    _build_tampered_head,
)
from tests.test_init_db_preflight import _HEAD, _build_broken_0013, _database_at

runner = CliRunner(env={"COLUMNS": "80", "TERM": "dumb"})

Builder = Callable[[Path], None]


def _build_garbage(db_path: Path) -> None:
    db_path.write_bytes(b"this is not a sqlite database" * 200)


def _build_foreign(db_path: Path) -> None:
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("CREATE TABLE notes (body TEXT)")
        connection.commit()


NOT_READY: dict[str, Builder] = {
    "pending": _build_healthy_0013,
    "broken_chain": _build_broken_0013,
    "newer_than_code": _build_newer_than_code,
    "unversioned": _build_legacy_unversioned,
    "blocked": _build_drifted_0011,
    "blocked-empty-version": _build_empty_version_with_tables,
    "blocked-foreign-file": _build_foreign,
    "unreadable": _build_garbage,
}
not_ready = pytest.mark.parametrize("case", sorted(NOT_READY))


@pytest.fixture(autouse=True)
def _no_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _build(case: str, tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    db_path = directory / "brain.db"
    NOT_READY[case](db_path)
    # The builders leave an init-lock only when they went through init_db.
    return db_path


def _files(db_path: Path) -> dict[str, bytes]:
    return {entry.name: entry.read_bytes() for entry in sorted(db_path.parent.iterdir())}


def _seed_head(db_path: Path, project: Path) -> str:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        session = repo.create_session(project, "agent")
        event = repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="task_started",
            source="agent",
            payload={"task": "seed"},
            agent_id="agent",
        )
        return str(event.id)
    finally:
        repo.close()


def _tables(db_path: Path) -> set[str]:
    with closing(sqlite3.connect(db_path)) as connection:
        return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _revision(db_path: Path) -> str:
    with closing(sqlite3.connect(db_path)) as connection:
        return str(connection.execute("SELECT version_num FROM alembic_version").fetchone()[0])


def _invoke(*args: str | Path, payload: dict[str, Any] | None = None) -> Any:
    return runner.invoke(
        cli_main.app,
        [str(arg) for arg in args],
        input=json.dumps(payload) if payload is not None else None,
    )


def _forbid_init_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_engine: Any) -> None:
        raise AssertionError("init_db must not run")

    monkeypatch.setattr(cli_main, "init_db", fail)


# --- status / doctor -------------------------------------------------------


@not_ready
@pytest.mark.parametrize("command", ["status", "doctor"])
def test_diagnostics_report_not_ready_database_without_touching_it(
    command: str, case: str, tmp_path: Path, project: Path
) -> None:
    db_path = _build(case, tmp_path)
    before = _files(db_path)

    as_json = _invoke(command, "--db-path", db_path, "--project", project, "--json")
    as_text = _invoke(command, "--db-path", db_path, "--project", project)

    assert _files(db_path) == before
    assert as_json.exit_code == 1, as_json.output
    data = json.loads(as_json.output)
    assert data["state"] == case.split("-")[0]
    assert data["head"] == _HEAD
    assert set(data) >= {"revision", "problems", "hint", "protected"}
    assert data["hint"]
    assert as_text.exit_code == 1, as_text.output
    assert data["state"] in as_text.output
    assert data["hint"] in as_text.output
    for problem in data["problems"]:
        assert problem in as_text.output
    assert _CANARY_SECRET not in as_json.output + as_text.output


def test_status_on_missing_database_keeps_output_and_creates_nothing(tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "data" / "brain.db"

    result = _invoke("status", "--db-path", db_path, "--project", project, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "project": str(project),
        "database": str(db_path),
        "exists": False,
        "events": 0,
        "sessions": 0,
        "backups": [],
    }
    assert not db_path.parent.exists()


@pytest.mark.parametrize("command", ["status", "doctor", "events"])
def test_inaccessible_database_is_not_reported_as_missing(
    command: str, tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "brain.db"
    real_exists = Path.exists

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self == db_path:
            raise PermissionError("access denied")
        return real_exists(self, *args, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)

    result = _invoke(command, "--db-path", db_path, "--project", project)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "unreadable" in result.output
    assert "PermissionError" in result.output
    assert "not found" not in result.output


def test_doctor_json_on_missing_database_is_json(tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "data" / "brain.db"

    result = _invoke("doctor", "--db-path", db_path, "--project", project, "--json")

    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["exists"] is False
    assert data["ok"] is False
    assert not db_path.parent.exists()


def test_status_on_healthy_database_keeps_output_without_init_db(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "brain.db"
    _seed_head(db_path, project)
    _forbid_init_db(monkeypatch)

    result = _invoke("status", "--db-path", db_path, "--project", project, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "project": str(project),
        "database": str(db_path),
        "exists": True,
        "events": 1,
        "sessions": 1,
        "total_events": 1,
        "total_sessions": 1,
        "backups": [],
    }


def test_doctor_on_healthy_database_text_and_json(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "brain.db"
    _seed_head(db_path, project)
    _forbid_init_db(monkeypatch)

    text = _invoke("doctor", "--db-path", db_path, "--project", project, "--verify-integrity")
    as_json = _invoke("doctor", "--db-path", db_path, "--project", project, "--verify-integrity", "--json")

    assert text.exit_code == 0, text.output
    assert text.output.startswith("PASS  DB file:  brain.db")
    assert "All checks passed." in text.output
    assert as_json.exit_code == 0, as_json.output
    data = json.loads(as_json.output)
    assert (data["state"], data["ok"], data["revision"]) == ("ok", True, _HEAD)
    assert "PASS  Events:    1 total" in data["checks"]
    assert (
        "PASS  Integrity: 1 events, hash chain verified; row_mismatches=0, unhashed_events=0, unsealed_events=0"
        in data["checks"]
    )


def test_doctor_verify_integrity_on_tampered_head_reports_problems_and_checks(tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "brain.db"
    _build_tampered_head(db_path)

    unverified = _invoke("doctor", "--db-path", db_path, "--project", project)
    text = _invoke("doctor", "--db-path", db_path, "--project", project, "--verify-integrity")
    as_json = _invoke("doctor", "--db-path", db_path, "--project", project, "--verify-integrity", "--json")

    assert unverified.exit_code == 0, unverified.output
    assert text.exit_code == 1
    assert "broken_chain" in text.output
    assert "PASS  Events:    2 total" in text.output
    assert "All checks passed." not in text.output
    data = json.loads(as_json.output)
    assert as_json.exit_code == 1
    assert (data["state"], data["ok"]) == ("broken_chain", False)
    assert data["problems"]
    assert "PASS  Events:    2 total" in data["checks"]
    assert _CANARY_SECRET not in text.output + as_json.output


def _doctor_subprocess(db_path: Path, cwd: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "ALLBRAIN_DATABASE_URL"}
    env.update(HOME=str(cwd), USERPROFILE=str(cwd), APPDATA=str(cwd))
    return subprocess.run(
        [sys.executable, "-m", "allbrain.cli.main", "doctor", "--db-path", str(db_path), "--json", *extra],
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
        timeout=60,
    )


@not_ready
def test_command_named_in_hints_prints_json_on_stdout(case: str, tmp_path: Path, project: Path) -> None:
    """The hints send users to exactly ``allbrain doctor --db-path <path> --json``."""
    db_path = _build(case, tmp_path)
    before = _files(db_path)

    result = _doctor_subprocess(db_path, project)

    assert result.returncode == 1, result.stderr
    data = json.loads(result.stdout)
    assert (data["state"], data["ok"], data["checks"]) == (case.split("-")[0], False, [])
    assert "Traceback" not in result.stderr
    assert _files(db_path) == before


def test_command_named_in_hints_on_database_at_head(tmp_path: Path, project: Path) -> None:
    """A chain tampered at head only shows up with ``--verify-integrity``, which leaves the file untouched."""
    db_path = tmp_path / "data" / "brain.db"
    db_path.parent.mkdir()
    _build_tampered_head(db_path)
    plain = _doctor_subprocess(db_path, project)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")  # a normal engine would switch this back to WAL
    before = _files(db_path)

    verified = _doctor_subprocess(db_path, project, "--verify-integrity")

    assert plain.returncode == 0, plain.stderr
    assert json.loads(plain.stdout)["ok"] is True
    assert verified.returncode == 1, verified.stderr
    data = json.loads(verified.stdout)
    assert (data["state"], data["ok"]) == ("broken_chain", False)
    assert data["problems"]
    assert _CANARY_SECRET not in verified.stdout + verified.stderr
    assert _files(db_path) == before


def test_doctor_on_live_database_never_reports_a_false_failure(tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "brain.db"
    _seed_head(db_path, project)
    engine = create_engine_for_path(db_path)
    repo = BrainRepository(engine)
    stop = threading.Event()

    def write() -> int:
        session = repo.create_session(project, "writer")
        count = 0
        while not stop.is_set():
            repo.append_event(
                project_path=project,
                session_id=session.id or 0,
                type="task_updated",
                source="agent",
                payload={"step": count},
                agent_id="writer",
            )
            count += 1
        return count

    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(write)
        try:
            results = [
                _invoke("doctor", "--db-path", db_path, "--project", project, "--verify-integrity") for _ in range(4)
            ]
        finally:
            stop.set()
        assert writer.result(30) > 0
    repo.close()

    assert [result.exit_code for result in results] == [0] * 4, [result.output for result in results]


def _build_undecodable_head(db_path: Path, project: Path) -> None:
    """At head, with stored text that is not UTF-8: the driver's own error would quote it."""
    _seed_head(db_path, project)
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "UPDATE event SET payload_json = CAST(? AS TEXT)", (b'{"secret": "' + _CANARY_SECRET.encode() + b'\xff"}',)
        )
        connection.commit()


@pytest.mark.parametrize(
    "args",
    [
        ["doctor", "--verify-integrity"],
        ["doctor", "--verify-integrity", "--json"],
        ["events"],
        ["events", "--json"],
        ["export"],
        ["repair-history"],
    ],
)
def test_undecodable_stored_text_is_never_printed(args: list[str], tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "brain.db"
    _build_undecodable_head(db_path, project)
    extra = ["--output", tmp_path / "out.jsonl"] if args == ["export"] else []

    result = _invoke(*args, *extra, "--db-path", db_path, "--project", project)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert _CANARY_SECRET not in result.output
    assert "could not" in result.output
    if args == ["doctor", "--verify-integrity", "--json"]:
        data = json.loads(result.stdout)
        assert (data["state"], data["ok"]) == ("blocked", False)
        assert "PASS  Events:    1 total" in data["checks"]
        assert any(line.startswith("FAIL") for line in data["checks"])


# --- events / export / repair-history --------------------------------------


@not_ready
@pytest.mark.parametrize("command", ["events", "export", "repair-history"])
def test_readonly_commands_refuse_not_ready_database(command: str, case: str, tmp_path: Path, project: Path) -> None:
    db_path = _build(case, tmp_path)
    before = _files(db_path)
    output = tmp_path / "out.jsonl"
    extra = ["--output", output] if command == "export" else []

    result = _invoke(command, "--db-path", db_path, "--project", project, *extra)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert case.split("-")[0] in result.output
    assert _files(db_path) == before
    assert not output.exists()


@pytest.mark.parametrize("command", ["events", "export", "repair-history"])
def test_readonly_commands_never_create_a_missing_database(command: str, tmp_path: Path, project: Path) -> None:
    db_path = tmp_path / "data" / "brain.db"
    extra = ["--output", tmp_path / "out.jsonl"] if command == "export" else []

    result = _invoke(command, "--db-path", db_path, "--project", project, *extra)

    assert result.exit_code == 1, result.output
    assert "not found" in result.output
    assert not db_path.parent.exists()


def test_readonly_commands_work_on_healthy_database_without_init_db(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "brain.db"
    event_id = _seed_head(db_path, project)
    _forbid_init_db(monkeypatch)
    output = tmp_path / "out.jsonl"

    listed = _invoke("events", "--db-path", db_path, "--project", project, "--json")
    exported = _invoke("export", "--db-path", db_path, "--project", project, "--output", output)
    repaired = _invoke("repair-history", "--db-path", db_path, "--project", project)

    assert [row["id"] for row in json.loads(listed.output)] == [event_id]
    assert json.loads(exported.output)["exported_events"] == 1
    assert json.loads(repaired.output)["mode"] == "dry-run"


def test_repair_history_apply_still_migrates_pending_database(tmp_path: Path, project: Path) -> None:
    db_path = _build("pending", tmp_path)

    result = _invoke("repair-history", "--db-path", db_path, "--project", project, "--apply")

    assert result.exit_code == 0, result.output
    assert _revision(db_path) == _HEAD


# --- hooks -----------------------------------------------------------------


def _transcript(tmp_path: Path) -> Path:
    path = tmp_path / "transcript.jsonl"
    entries = [
        {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"role": "user", "content": "hi"}},
        {
            "type": "assistant",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"content": [{"type": "tool_use", "name": "Read", "input": {"file_path": "a.py"}}]},
        },
    ]
    path.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    return path


def _claude(event: str, db_path: Path, project: Path, tmp_path: Path) -> Any:
    payload = {
        "session_id": "s1",
        "cwd": str(project),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(project / "a.py")},
        "transcript_path": str(_transcript(tmp_path)),
    }
    return _invoke("hook", event, "--claude", "--db-path", db_path, payload=payload)


@not_ready
@pytest.mark.parametrize("event", ["session-start", "pre-edit", "post-tool", "stop", "session-end"])
def test_claude_hooks_fail_open_on_not_ready_database(event: str, case: str, tmp_path: Path, project: Path) -> None:
    db_path = _build(case, tmp_path)
    before = _files(db_path)

    result = _claude(event, db_path, project, tmp_path)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {}
    assert len([line for line in result.stderr.splitlines() if line.strip()]) == 1
    assert _files(db_path) == before


@not_ready
@pytest.mark.parametrize("event", ["session-start", "pre-edit", "post-tool", "stop"])
def test_plain_hooks_fail_open_on_not_ready_database(event: str, case: str, tmp_path: Path, project: Path) -> None:
    db_path = _build(case, tmp_path)
    before = _files(db_path)

    result = _invoke("hook", event, "--db-path", db_path, "--project", project, "--file", "a.py")

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    state = case.split("-")[0]
    assert data["ok"] is True
    assert data["skipped"] is True
    assert data["event"] == event
    assert "error" not in data
    assert data["reason"]
    assert state in data["reason"] or state in result.stderr
    assert len([line for line in result.stderr.splitlines() if line.strip()]) == 1
    assert _files(db_path) == before


def _build_wal_header_only(db_path: Path) -> None:
    """What a concurrent first start leaves behind before its first migration: a header, no tables."""
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
    assert db_path.stat().st_size > 0


@pytest.mark.parametrize("claude", [True, False])
@pytest.mark.parametrize("event", ["session-start", "post-tool"])
@pytest.mark.parametrize("prepare", [None, _build_empty_file, _build_wal_header_only])
def test_writing_hooks_initialise_missing_or_empty_database(
    prepare: Builder | None, event: str, claude: bool, tmp_path: Path, project: Path
) -> None:
    db_path = tmp_path / "hooks.db"
    if prepare is not None:
        prepare(db_path)

    if claude:
        result = _claude(event, db_path, project, tmp_path)
    else:
        result = _invoke("hook", event, "--db-path", db_path, "--project", project, "--file", "a.py")

    assert result.exit_code == 0, result.output
    assert _revision(db_path) == _HEAD


@pytest.mark.parametrize("claude", [True, False])
@pytest.mark.parametrize("event", ["session-start", "post-tool"])
def test_writing_hooks_wait_for_a_concurrent_first_start(
    event: str, claude: bool, tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code launches the server and SessionStart together: the hook may meet a half-migrated file."""
    db_path = tmp_path / "hooks.db"
    engine, config = _database_at(tmp_path, db_path.name, "0005_agent_ux_primitives")
    lock_held, inspected = threading.Event(), threading.Event()
    states: list[str] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        report = inspect_database(*args, **kwargs)
        states.append(report.state)
        inspected.set()
        return report

    def finish_first_start() -> None:
        with database_module._serialize_db_init(db_path):
            lock_held.set()
            assert inspected.wait(30)
            command.upgrade(config, "head")
        engine.dispose()

    monkeypatch.setattr(db_inspect, "inspect_database", spy)
    with ThreadPoolExecutor(1) as pool:
        other_process = pool.submit(finish_first_start)
        assert lock_held.wait(30)
        if claude:
            result = _claude(event, db_path, project, tmp_path)
        else:
            result = _invoke("hook", event, "--db-path", db_path, "--project", project, "--file", "a.py")
        other_process.result(30)

    assert states == ["pending", "ok"]
    assert result.exit_code == 0, result.output
    if event == "session-start":
        assert json.loads(result.stdout) != {}
    engine = create_engine_for_path(db_path)
    repo = BrainRepository(engine)
    try:
        assert len(repo.list_sessions(project_path=project)) == 1
    finally:
        repo.close()


@not_ready
def test_hook_still_fails_open_with_a_left_over_init_lock(case: str, tmp_path: Path, project: Path) -> None:
    db_path = _build(case, tmp_path)
    Path(f"{db_path}.init-lock").touch()  # init_db leaves its lock file behind on purpose
    before = _files(db_path)

    result = _invoke("hook", "session-start", "--db-path", db_path, "--project", project)

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    state = case.split("-")[0]
    assert (data["event"], data["ok"], data["skipped"]) == ("session-start", True, True)
    assert "error" not in data
    assert data["reason"]
    assert state in data["reason"] or state in result.stderr
    assert len([line for line in result.stderr.splitlines() if line.strip()]) == 1
    assert _files(db_path) == before


@pytest.mark.parametrize("event", ["session-start", "pre-edit", "post-tool", "stop"])
def test_hooks_skip_a_database_that_is_changing(
    event: str, tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "brain.db"
    _seed_head(db_path, project)
    ticks = iter(range(1000))
    monkeypatch.setattr(db_inspect, "_file_state", lambda _path: [(next(ticks), 0)])
    assert inspect_database(db_path).state == "unreadable"

    plain = _invoke("hook", event, "--db-path", db_path, "--project", project, "--file", "a.py")
    claude = _claude(event, db_path, project, tmp_path)

    assert plain.exit_code == 0, plain.output
    data = json.loads(plain.stdout)
    assert (data["event"], data["ok"], data["skipped"]) == (event, True, True)
    assert "error" not in data
    assert claude.exit_code == 0
    assert json.loads(claude.stdout) == {}


@pytest.mark.parametrize("prepare", [None, _build_empty_file])
def test_claude_stop_never_creates_or_initialises_a_database(
    prepare: Builder | None, tmp_path: Path, project: Path
) -> None:
    db_path = tmp_path / "data" / "hooks.db"
    if prepare is not None:
        db_path.parent.mkdir()
        prepare(db_path)

    result = _claude("stop", db_path, project, tmp_path)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {}
    assert db_path.exists() is (prepare is not None)
    if prepare is not None:
        assert _tables(db_path) == set()


def test_hooks_skip_init_db_on_healthy_database(tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "brain.db"
    _seed_head(db_path, project)
    _forbid_init_db(monkeypatch)

    claude = _claude("session-start", db_path, project, tmp_path)
    plain = _invoke("hook", "session-start", "--db-path", db_path, "--project", project)

    assert "hookSpecificOutput" in json.loads(claude.output)
    assert json.loads(plain.output)["ok"] is True


def test_hook_without_db_path_inspects_the_path_resolve_engine_opens(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _build("pending", tmp_path)
    before = _files(db_path)
    monkeypatch.setattr(database_module, "default_db_path", lambda: db_path)

    result = _invoke("hook", "session-start", "--project", project)

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["skipped"] is True
    assert data["reason"]
    assert "pending" in data["reason"] or "pending" in result.stderr
    assert _files(db_path) == before


# --- database URLs ---------------------------------------------------------


@pytest.mark.parametrize("args", [["status"], ["doctor"], ["export"]])
def test_sqlite_url_is_inspected_like_a_path(args: list[str], tmp_path: Path, project: Path) -> None:
    db_path = _build("pending", tmp_path)
    before = _files(db_path)
    if args == ["export"]:
        args = [*args, "--output", str(tmp_path / "out.jsonl")]

    result = _invoke(*args, "--project", project, "--database-url", f"sqlite:///{db_path.as_posix()}")

    assert result.exit_code == 1, result.output
    assert "pending" in result.output
    assert _files(db_path) == before


def test_non_sqlite_url_skips_inspection_and_keeps_init_db(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PostgreSQL targets are opened exactly as before; no local file is inspected."""
    backing = tmp_path / "backing.db"
    initialised: list[Any] = []

    def fake_resolve(db_path: Path | None = None, database_url: str | None = None, **_kwargs: Any) -> Any:
        assert database_url == "postgresql://user:hunter2@db.invalid/brain"
        return create_engine(f"sqlite:///{backing.as_posix()}")

    def spy_init(engine: Any) -> None:
        initialised.append(engine)
        init_db(engine)

    monkeypatch.setattr(cli_main, "resolve_engine", fake_resolve)
    monkeypatch.setattr(cli_main, "init_db", spy_init)
    monkeypatch.setenv("ALLBRAIN_DATABASE_URL", "postgresql://user:hunter2@db.invalid/brain")
    missing = tmp_path / "missing.db"

    results = [
        _invoke("status", "--db-path", missing, "--project", project),
        _invoke("doctor", "--db-path", missing, "--project", project, "--json"),
        _invoke("hook", "session-start", "--db-path", missing, "--project", project),
        _claude("session-start", missing, project, tmp_path),
    ]

    assert [result.exit_code for result in results] == [0, 0, 0, 0], [result.output for result in results]
    assert len(initialised) == 4
    assert json.loads(results[1].output)["ok"] is True
    assert "hunter2" not in "".join(result.output for result in results)
    assert not missing.exists()
