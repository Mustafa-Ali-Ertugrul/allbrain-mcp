"""Session state, locking, closing transactions, git time limit and replay connection safety."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp import Client
from git.exc import GitCommandError

import allbrain
from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.server.app import create_mcp_server
from allbrain.server.context import BrainContext
from allbrain.server.lifecycle_session import (
    ensure_session_started,
    finalize_active_session,
    record_git_changes,
)
from allbrain.server.resources import _git_fingerprint
from allbrain.server.tools.events import save_events_impl
from allbrain.server.tools.sessions import close_session_impl
from allbrain.storage import BrainRepository, create_engine_for_path
from tests._helpers import make_context
from tests._server_process_helpers import init_git_repo


def test_git_recording_and_write_tool_do_not_deadlock(tmp_path: Path) -> None:
    script = """
import subprocess, sys, threading, time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
src_root = sys.argv[1]
tmp = Path(sys.argv[2])
from allbrain.server.context import BrainContext
from allbrain.server.lifecycle_session import ensure_session_started, record_git_changes
from allbrain.storage.database import create_engine_for_path, init_db, open_write_session
from allbrain.storage.repository import BrainRepository

engine = create_engine_for_path(tmp / "allbrain.db")
init_db(engine)
repo = BrainRepository(engine)
project = tmp / "project"
project.mkdir()
subprocess.run(["git", "init", "-q", str(project)], check=True)
context = BrainContext(repository=repo, project_path=str(project.resolve()), agent_name="codex")
session = ensure_session_started(context)
(project / "new.py").write_text("x = 1\\n", encoding="utf-8")
inside = threading.Event()
appending = threading.Event()
done = []
original_append = repo.append_event

def append(**kwargs):
    appending.set()
    return original_append(**kwargs)

repo.append_event = append

def tool():
    with open_write_session(engine):
        inside.set()
        appending.wait(10)
        time.sleep(0.3)
        done.append(("tool", context.agent_name))

def recorder():
    inside.wait(5)
    record_git_changes(context, session)
    done.append(("git", None))

threads = [threading.Thread(target=f, daemon=True) for f in (tool, recorder)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(6)
if any(thread.is_alive() for thread in threads):
    raise SystemExit("deadlock between git recording and a writer")
assert len(done) == 2, done
repo.close()
"""
    src_root = Path(allbrain.__file__).resolve().parent.parent
    completed = subprocess.run(
        [sys.executable, "-c", script, str(src_root), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_record_git_changes_reads_events_without_holding_session_lock(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    init_git_repo(Path(context.project_path), dirty_file=True)
    session = ensure_session_started(context)
    real_lock = context._session_lock
    depth = {"value": 0}

    class TrackingLock:
        def __enter__(self):
            depth["value"] += 1
            real_lock.__enter__()
            return self

        def __exit__(self, *exc):
            real_lock.__exit__(*exc)
            depth["value"] -= 1
            return False

        def __getattr__(self, name):
            return getattr(real_lock, name)

    context._session_lock = TrackingLock()
    observed: list[bool] = []
    original_list = context.repository.list_session_events

    def spy_list(session_id: int):
        observed.append(depth["value"] > 0)
        return original_list(session_id)

    context.repository.list_session_events = spy_list
    record_git_changes(context, session, confidence="medium")
    assert observed == [False], "list_session_events ran while _session_lock was held"


def test_two_threads_create_only_one_session(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False)
    assert context.active_session is None
    original_create = context._repository.create_session
    counter_lock = threading.Lock()
    entered = {"count": 0}
    both_entered = threading.Event()

    def counting_create(*args, **kwargs):
        with counter_lock:
            entered["count"] += 1
            if entered["count"] >= 2:
                both_entered.set()
        both_entered.wait(1.0)
        return original_create(*args, **kwargs)

    context._repository.create_session = counting_create
    barrier = threading.Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def worker() -> None:
        barrier.wait(5)
        try:
            results.append(context.ensure_active_session())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert not [thread for thread in threads if thread.is_alive()]
    assert not errors
    assert len(results) == 2
    assert getattr(results[0], "id", None) == getattr(results[1], "id", None)
    sessions = context.repository.list_sessions(project_path=context.project_path)
    assert len(sessions) == 1
    assert entered["count"] == 1


def test_parallel_session_start_is_single_flight(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True)
    init_git_repo(Path(context.project_path), dirty_file=True)
    original_append = context.repository.append_event
    second_past_start = threading.Event()

    def delayed_append(**kwargs):
        if kwargs.get("type") == "session_started":
            second_past_start.wait(0.8)
        return original_append(**kwargs)

    context.repository.append_event = delayed_append
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait(5)
        try:
            session = ensure_session_started(context)
            if index == 1:
                second_past_start.set()
            record_git_changes(context, session, confidence="medium")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not [thread for thread in threads if thread.is_alive()]
    assert not errors
    started = context.repository.list_events(project_path=context.project_path, type="session_started", limit=100)
    modified = context.repository.list_events(project_path=context.project_path, type="file_modified", limit=100)
    assert len(started) == 1
    assert modified == [], "a dirty file before the baseline must not become file_modified"


def test_new_session_after_close_gets_own_started_event_baseline_and_keys(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=False, central_audit_enabled=True)
        init_git_repo(Path(context.project_path))
        server = create_mcp_server(context)
        async with Client(server) as client:
            first = await client.call_tool(
                "save_event", {"type": "file_modified", "payload": {"file": "a.py", "note": "s1"}}
            )
            assert first.data is not None and first.data["ok"] is True
            first_session_id = context.active_session_id
            assert first_session_id is not None

            closed = await client.call_tool("close_session", {"session_id": first_session_id, "reason": "done"})
            assert closed.data is not None and closed.data["ok"] is True

            Path(context.project_path, "between_sessions.py").write_text("x = 1\n", encoding="utf-8")
            second = await client.call_tool(
                "save_event", {"type": "file_modified", "payload": {"file": "b.py", "note": "s2"}}
            )
            assert second.data is not None and second.data["ok"] is True
            second_session_id = context.active_session_id
            assert second_session_id is not None and second_session_id != first_session_id

            Path(context.project_path, "after_start.py").write_text("y = 2\n", encoding="utf-8")
            third = await client.call_tool(
                "save_event", {"type": "file_modified", "payload": {"file": "c.py", "note": "s2b"}}
            )
            assert third.data is not None and third.data["ok"] is True

            second_events = context.repository.list_session_events(second_session_id)
            first_events = context.repository.list_session_events(first_session_id)
            started = [event for event in second_events if event.type == "session_started"]
            second_git_files = [
                event.file_path
                for event in second_events
                if event.type == "file_modified" and event.source == "git_observer"
            ]
            first_git_files = [
                event.file_path
                for event in first_events
                if event.type == "file_modified" and event.source == "git_observer"
            ]
            assert len(started) == 1
            assert "between_sessions.py" in started[0].payload["git"]["files"]
            assert "after_start.py" not in started[0].payload["git"]["files"]
            assert "after_start.py" in second_git_files
            assert "between_sessions.py" not in first_git_files
            assert "after_start.py" not in first_git_files
            assert context.git_baseline is not None

    asyncio.run(run())


def test_stale_git_recorder_cannot_touch_the_next_session(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    init_git_repo(Path(context.project_path))
    first = ensure_session_started(context)
    context.repository.close_session(first.id, status="closed", reason="manual")
    context.active_session = None
    second = ensure_session_started(context)
    assert second.id != first.id
    Path(context.project_path, "second_work.py").write_text("work = 2\n", encoding="utf-8")
    record_git_changes(context, first, confidence="medium")
    record_git_changes(context, second, confidence="medium")
    first_git = [
        event.file_path for event in context.repository.list_session_events(first.id) if event.source == "git_observer"
    ]
    second_git = [
        event.file_path for event in context.repository.list_session_events(second.id) if event.source == "git_observer"
    ]
    assert first_git == []
    assert second_git == ["second_work.py"]


def test_fingerprint_resource_does_not_write_the_git_baseline(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    init_git_repo(Path(context.project_path))
    result = _git_fingerprint(context)
    assert result["ok"] is True
    assert result["fingerprint"] is not None
    assert context.git_baseline is None
    session = ensure_session_started(context)
    started = [event for event in context.repository.list_session_events(session.id) if event.type == "session_started"]
    assert len(started) == 1


def test_ensure_active_session_replaces_a_terminal_session(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    old = context.active_session
    assert old is not None and old.id is not None
    closed = context.repository.close_session(old.id, status="closed", reason="external")
    assert closed is not None
    context.active_session = closed
    fresh = context.ensure_active_session()
    assert fresh.id != closed.id
    assert context.active_session is not None and context.active_session.id == fresh.id
    assert context.git_baseline is None


def test_two_engines_closing_one_session_write_one_summary(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    second_engine = create_engine_for_path(tmp_path / "allbrain.db")
    second_repo = BrainRepository(second_engine)
    second_context = BrainContext(
        repository=second_repo,
        project_path=context.project_path,
        agent_name="other",
        central_audit_enabled=True,
    )
    barrier = threading.Barrier(2)
    restores: list[tuple[BrainRepository, object]] = []
    for repo in (context.repository, second_repo):
        original = repo.list_session_events

        def synced(session_id: int, _original=original):
            events = _original(session_id)
            barrier.wait(10)
            return events

        repo.list_session_events = synced
        restores.append((repo, original))
    results: list[object] = []
    errors: list[BaseException] = []

    def closer(ctx) -> None:
        try:
            results.append(close_session_impl(ctx, session_id=session.id, reason="race"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=closer, args=(context,), daemon=True),
        threading.Thread(target=closer, args=(second_context,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    for repo, original in restores:
        repo.list_session_events = original
    try:
        assert not [thread for thread in threads if thread.is_alive()]
        assert not errors
        assert all(result.ok for result in results)
        summaries = [
            event for event in context.repository.list_session_events(session.id) if event.type == "session_summary"
        ]
        assert len(summaries) == 1
    finally:
        second_repo.close()
        context.repository.close()


def test_finalize_and_close_race_write_one_summary(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = ensure_session_started(context)
    record_git_changes(context, session, confidence="medium")
    barrier = threading.Barrier(2)
    original = context.repository.list_session_events

    def synced(session_id: int):
        events = original(session_id)
        barrier.wait(10)
        return events

    context.repository.list_session_events = synced
    errors: list[BaseException] = []

    def run_finalize() -> None:
        try:
            finalize_active_session(context, status="closed", reason="stdio_eof")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def run_close() -> None:
        try:
            close_session_impl(context, session_id=session.id, reason="manual")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run_finalize, daemon=True), threading.Thread(target=run_close, daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    context.repository.list_session_events = original
    assert not [thread for thread in threads if thread.is_alive()]
    assert not errors
    summaries = [event for event in original(session.id) if event.type == "session_summary"]
    assert len(summaries) == 1


def test_finalize_closes_session_even_when_summary_cannot_be_built(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR, logger="allbrain.server.lifecycle_session")
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    context.repository.append_event(
        project_path=context.project_path,
        session_id=session.id,
        type="goal_set",
        source="test",
        payload={"goal": "keep working"},
    )
    with patch("allbrain.server.lifecycle_session.build_session_summary", side_effect=RuntimeError("no summary")):
        closed = finalize_active_session(context)
    assert closed is not None
    assert closed.status == "closed"
    events = context.repository.list_session_events(session.id)
    assert not any(event.type == "session_summary" for event in events)
    assert any("could not be built" in record.getMessage() for record in caplog.records)


def test_close_session_closes_session_even_when_summary_cannot_be_built(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR, logger="allbrain.server.tools.sessions")
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    with patch("allbrain.server.tools.sessions.build_session_summary", side_effect=RuntimeError("no summary")):
        result = close_session_impl(context, session_id=session.id, reason="done")
    assert result.ok
    assert result.data["status"] == "closed"
    assert result.data["summary_created"] is False
    sessions = context.repository.list_sessions(project_path=context.project_path)
    assert sessions[0].status == "closed"
    assert any("could not be built" in record.getMessage() for record in caplog.records)


def test_keyed_batch_replay_reuses_the_write_transaction_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    events = [{"type": "file_modified", "payload": {"file": "x.py"}}]
    first = save_events_impl(context, events=events, batch_key="replay-key")
    assert first.ok and first.data["count"] == 1

    import allbrain.storage.event_repository as event_repository_module

    def forbidden(*args, **kwargs):
        raise AssertionError("replay opened a second database connection")

    monkeypatch.setattr(event_repository_module, "open_session", forbidden)
    second = save_events_impl(context, events=events, batch_key="replay-key")
    assert second.ok
    assert second.data["count"] == 1
    assert [event["id"] for event in second.data["events"]] == [event["id"] for event in first.data["events"]]


def test_git_hang_ends_after_the_time_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.domains.memory.gitbrain.parser as parser_module

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    if os.name == "nt":
        ping = shutil.which("ping")
        assert ping is not None
        shutil.copyfile(ping, fake_bin / "git.exe")
    else:
        script = fake_bin / "git"
        script.write_bytes(b"#!/bin/sh\nexec sleep 4\n")
        script.chmod(0o755)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    init_git_repo(repo_dir)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(parser_module, "GIT_COMMAND_TIMEOUT_SECONDS", 0.5, raising=False)
    monkeypatch.setattr(GitBrain, "_GIT_CONFIG_OVERRIDES", [])
    brain = GitBrain(repo_dir)
    try:
        brain._command_overrides = {}
        started = time.perf_counter()
        with pytest.raises(GitCommandError):
            brain._safe_git("127.0.0.1")
        elapsed = time.perf_counter() - started
    finally:
        brain.close()
    assert elapsed < 2.0, f"git command was not stopped by the time limit ({elapsed:.2f}s)"


def test_sweep_no_longer_expires_worker_leases_or_reads_heartbeats() -> None:
    import allbrain.server.constants as constants
    import allbrain.server.lifecycle as lifecycle
    from allbrain.models.entities import WorkerHeartbeatRecord

    assert not hasattr(lifecycle, "_expire_worker_leases")
    assert not hasattr(constants, "WORKER_LIVENESS_SECONDS")
    assert hasattr(constants, "LEASE_EXPIRY_GRACE_SECONDS")
    assert WorkerHeartbeatRecord.__tablename__ == "workerheartbeatrecord"
