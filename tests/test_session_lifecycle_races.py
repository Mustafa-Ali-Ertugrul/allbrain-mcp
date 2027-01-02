"""Session lifecycle races: throttled touches, detaching, git start state and empty close decisions."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp import Client
from sqlalchemy import event

from allbrain.models.entities import utc_now
from allbrain.server.app import create_mcp_server
from allbrain.server.constants import CLAUDE_HOOK_STALE_AFTER_SECONDS, STALE_AFTER_SECONDS
from allbrain.server.context import BrainContext
from allbrain.server.lifecycle import _heartbeat_loop
from allbrain.server.lifecycle_middleware import _post_call_maintenance
from allbrain.server.lifecycle_session import (
    ensure_session_started,
    reconcile_stale_sessions,
    record_git_changes,
)
from allbrain.server.tools.events import save_event_impl
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from tests._helpers import make_context
from tests._server_process_helpers import init_git_repo


def test_post_call_touch_runs_one_at_a_time(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def blocking_touch(session_id: int, *, at: object = None) -> object:
        calls.append(session_id)
        entered.set()
        assert release.wait(5)
        return session

    context.repository.touch_session = blocking_touch  # type: ignore[method-assign]
    errors: list[BaseException] = []
    second_done = threading.Event()

    def first() -> None:
        try:
            _post_call_maintenance(context, session, tool_name="list_events")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def second() -> None:
        try:
            _post_call_maintenance(context, session, tool_name="list_events")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            second_done.set()

    first_thread = threading.Thread(target=first, daemon=True)
    first_thread.start()
    assert entered.wait(5)
    second_thread = threading.Thread(target=second, daemon=True)
    second_thread.start()
    try:
        assert second_done.wait(2), "a second post-call touch waited for the running one"
        assert calls == [session.id]
    finally:
        release.set()
        first_thread.join(5)
        second_thread.join(5)
    assert not errors


def test_post_call_touch_skips_same_session_for_five_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    calls: list[int] = []

    def fake_touch(session_id: int, *, at: object = None) -> object:
        calls.append(session_id)
        return session

    context.repository.touch_session = fake_touch  # type: ignore[method-assign]
    clock = {"now": 1000.0}
    monkeypatch.setattr("allbrain.server.lifecycle_middleware.monotonic", lambda: clock["now"])

    _post_call_maintenance(context, session, tool_name="list_events")
    assert calls == [session.id]

    clock["now"] += 4.9
    _post_call_maintenance(context, session, tool_name="list_events")
    assert calls == [session.id]

    clock["now"] += 0.2
    _post_call_maintenance(context, session, tool_name="list_events")
    assert calls == [session.id, session.id]


def test_busy_session_heartbeat_is_not_reconciled_as_stale(tmp_path: Path) -> None:
    assert 5.0 < STALE_AFTER_SECONDS
    assert 5.0 < CLAUDE_HOOK_STALE_AFTER_SECONDS
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    context.repository.touch_session(session.id, at=utc_now() - timedelta(seconds=STALE_AFTER_SECONDS + 120))
    calls: list[int] = []
    original_touch = context.repository.touch_session

    def counting_touch(session_id: int, *, at: object = None) -> object:
        calls.append(session_id)
        return original_touch(session_id, at=at)

    context.repository.touch_session = counting_touch  # type: ignore[method-assign]
    for _ in range(5):
        _post_call_maintenance(context, session, tool_name="list_events")
    assert len(calls) == 1
    stored = next(s for s in context.repository.list_sessions(project_path=context.project_path) if s.id == session.id)
    assert stored.last_heartbeat_at is not None
    heartbeat = stored.last_heartbeat_at
    if heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=UTC)
    age = (utc_now() - heartbeat).total_seconds()
    assert age < STALE_AFTER_SECONDS
    assert age < CLAUDE_HOOK_STALE_AFTER_SECONDS
    other = BrainContext(repository=context.repository, project_path=context.project_path, agent_name="other")
    assert reconcile_stale_sessions(other) == []
    assert context.repository.list_sessions(project_path=context.project_path)[0].status == "active"


def test_heartbeat_touch_ignores_the_post_call_throttle(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        session = context.active_session
        assert session is not None and session.id is not None
        calls: list[int] = []
        touched_events: list[asyncio.Event] = []
        loop = asyncio.get_running_loop()

        def fake_touch(session_id: int, *, at: object = None) -> object:
            calls.append(session_id)
            if len(calls) > 1 and touched_events:
                loop.call_soon_threadsafe(touched_events[0].set)
            return session

        context.repository.touch_session = fake_touch  # type: ignore[method-assign]
        _post_call_maintenance(context, session, tool_name="list_events")
        assert calls == [session.id]
        touched = asyncio.Event()
        touched_events.append(touched)
        with patch("allbrain.server.lifecycle.HEARTBEAT_INTERVAL_SECONDS", 0.01):
            task = asyncio.create_task(_heartbeat_loop(context))
            try:
                await asyncio.wait_for(touched.wait(), timeout=5)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        assert calls == [session.id, session.id]

    asyncio.run(run())


def test_reconcile_detaches_the_session_it_closed_and_next_call_starts_a_new_one(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    first = ensure_session_started(context)
    assert first.id is not None
    context.repository.touch_session(first.id, at=utc_now() - timedelta(seconds=1200))
    reconciled = reconcile_stale_sessions(context, stale_after_seconds=600)
    assert [session.id for session in reconciled] == [first.id]
    assert context.active_session is None
    fresh = ensure_session_started(context)
    assert fresh.id != first.id
    assert fresh.status == "active"
    result = save_event_impl(context, type="file_modified", payload={"file": "after_stale.py"})
    assert result.ok
    old_events = context.repository.list_session_events(first.id)
    summary_index = next(i for i, event in enumerate(old_events) if event.type == "session_summary")
    assert [event.type for event in old_events[summary_index + 1 :]] == []
    assert any(event.type == "session_started" for event in context.repository.list_session_events(fresh.id))


def test_heartbeat_git_baseline_does_not_suppress_session_started_event(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    init_git_repo(Path(context.project_path))
    original_ensure = context.ensure_active_session
    interleaved = {"done": False}

    def ensure_with_heartbeat_baseline() -> object:
        session = original_ensure()
        if not interleaved["done"]:
            interleaved["done"] = True
            record_git_changes(context, session, confidence="low")
        return session

    with patch.object(context, "ensure_active_session", side_effect=ensure_with_heartbeat_baseline):
        session = ensure_session_started(context)
    assert session.id is not None
    assert context.git_baseline is not None
    events = context.repository.list_session_events(session.id)
    assert [event.type for event in events].count("session_started") == 1
    assert context._git_state.started is True


def test_ensure_session_started_never_returns_a_closed_session_replaced_by_another_thread(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    first = context.active_session
    assert first is not None and first.id is not None
    original_ensure = context.ensure_active_session
    swapped = {"done": False}

    def swap_after_ensure() -> object:
        session = original_ensure()
        if not swapped["done"]:
            swapped["done"] = True
            context.repository.close_session(session.id, status="closed", reason="manual")
            context.active_session = None
            second = ensure_session_started(context)
            assert second.id != session.id
        return session

    with patch.object(context, "ensure_active_session", side_effect=swap_after_ensure):
        returned = ensure_session_started(context)
    assert returned.id != first.id
    assert returned.status == "active"
    stored = {
        session.id: session.status for session in context.repository.list_sessions(project_path=context.project_path)
    }
    assert stored[returned.id] == "active"


@pytest.mark.parametrize("broken_state", ["missing_session_id", "foreign_session_id"])
def test_ensure_session_started_resyncs_git_state_and_starts_the_session(tmp_path: Path, broken_state: str) -> None:
    engine = create_engine_for_path(tmp_path / "state.db")
    init_db(engine)
    repo = BrainRepository(engine, owns_engine=True)
    project = tmp_path / "project"
    project.mkdir()
    session = repo.create_session(project, "agent-1")
    real_id = session.id
    assert real_id is not None
    if broken_state == "missing_session_id":
        session.id = None
        context = BrainContext(
            repository=repo,
            project_path=str(project),
            active_session=session,
            agent_name="agent-1",
        )
        session.id = real_id
    else:
        context = BrainContext(
            repository=repo,
            project_path=str(project),
            active_session=session,
            agent_name="agent-1",
        )
        context._git_state.session_id = real_id + 999
        context._git_state.baseline = {"files": {}}
    calls = {"count": 0}
    original_ensure = context.ensure_active_session

    def counting_ensure() -> object:
        calls["count"] += 1
        if calls["count"] > 20:
            raise RuntimeError("ensure_session_started looped")
        return original_ensure()

    try:
        with patch.object(context, "ensure_active_session", side_effect=counting_ensure):
            started = ensure_session_started(context)
        assert started.id == real_id
        assert calls["count"] <= 6
        assert context._git_state.session_id == real_id
        assert context._git_state.started is True
        events = repo.list_session_events(real_id)
        assert [event.type for event in events].count("session_started") == 1
    finally:
        repo.close()


def test_ensure_session_started_stops_when_no_active_session_can_be_obtained(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    closed = context.repository.close_session(session.id, status="closed", reason="manual")
    assert closed is not None
    context.active_session = closed
    calls = {"count": 0}

    def stuck_ensure() -> object:
        calls["count"] += 1
        return closed

    with patch.object(context, "ensure_active_session", side_effect=stuck_ensure):
        with pytest.raises(RuntimeError):
            ensure_session_started(context)
    assert calls["count"] <= 6


def test_reconcile_does_not_close_a_session_as_empty_when_an_event_arrived_before_the_transaction(
    tmp_path: Path,
) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    session = context.active_session
    assert session is not None and session.id is not None
    context.repository.touch_session(session.id, at=utc_now() - timedelta(seconds=1200))
    original_list = context.repository.list_session_events
    injected = {"done": False}

    def list_then_write_event(session_id: int) -> list[object]:
        events = original_list(session_id)
        if not injected["done"] and session_id == session.id:
            injected["done"] = True
            context.repository.append_event(
                project_path=context.project_path,
                session_id=session_id,
                type="task_created",
                source="agent",
                payload={"task_id": "t-race", "goal": "Important work"},
            )
        return events

    context.repository.list_session_events = list_then_write_event  # type: ignore[method-assign]
    try:
        reconciled = reconcile_stale_sessions(context, stale_after_seconds=600)
    finally:
        context.repository.list_session_events = original_list
    events = original_list(session.id)
    summaries = [event for event in events if event.type == "session_summary"]
    stored = next(s for s in context.repository.list_sessions(project_path=context.project_path) if s.id == session.id)
    assert stored.status == "stale"
    assert len(summaries) == 1
    assert summaries[0].payload["status"] == "stale"
    assert summaries[0].payload["event_count"] == 1
    assert [item.id for item in reconciled] == [session.id]


def test_reads_succeed_with_forty_parallel_calls_while_a_touch_waits_for_the_writer_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        engine = context.repository.engine
        engine.pool._timeout = 1.5  # type: ignore[attr-defined]
        server = create_mcp_server(context)
        external = sqlite3.connect(str(engine.url.database))
        state_lock = threading.Lock()
        state = {"checked_out": 0, "completed": 0}
        progress = threading.Event()
        threads: list[threading.Thread] = []
        listened = False
        clock = {"now": 1000.0}
        monkeypatch.setattr("allbrain.server.lifecycle_middleware.monotonic", lambda: clock["now"], raising=False)
        try:
            async with Client(server) as client:
                warm = await client.call_tool("list_events", {"limit": 1})
                assert warm.data is not None and warm.data["ok"] is True
                clock["now"] += 10.0
                session = context.active_session
                assert session is not None

                def on_checkout(*_args: object) -> None:
                    with state_lock:
                        state["checked_out"] += 1
                        if state["checked_out"] >= 8:
                            progress.set()

                def maintain() -> None:
                    _post_call_maintenance(context, session, tool_name="list_events")
                    with state_lock:
                        state["completed"] += 1
                        if state["completed"] >= 7:
                            progress.set()

                event.listen(engine, "checkout", on_checkout)
                listened = True
                external.execute("BEGIN IMMEDIATE")
                external.execute("UPDATE project SET next_event_position = next_event_position")
                try:
                    threads = [threading.Thread(target=maintain, daemon=True) for _ in range(8)]
                    for thread in threads:
                        thread.start()
                    assert await asyncio.to_thread(progress.wait, 10), "no touch started and no call completed"
                    reads = await asyncio.wait_for(
                        asyncio.gather(
                            *[client.call_tool("list_events", {"limit": 1}, raise_on_error=False) for _ in range(40)]
                        ),
                        timeout=20,
                    )
                    assert all(result.data is not None and result.data["ok"] is True for result in reads)
                finally:
                    external.rollback()
        finally:
            try:
                external.rollback()
            except Exception:
                pass
            for thread in threads:
                thread.join(10)
            if listened:
                event.remove(engine, "checkout", on_checkout)
            external.close()

    asyncio.run(run())
