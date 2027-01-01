"""The server event loop stays responsive while database/git work runs, and shuts down cleanly.

Covers the middleware hops, heartbeat and lifespan finalization behaviour.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest
from fastmcp import Client
from fastmcp.server.middleware import MiddlewareContext

from allbrain.server.app import create_mcp_server
from allbrain.server.lifecycle import _heartbeat_loop, create_lifespan
from allbrain.server.lifecycle_middleware import AllBrainMiddleware
from tests._helpers import make_context
from tests._server_process_helpers import DbLock, max_gap, ticker


def test_event_loop_is_not_blocked_by_a_locked_database(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, central_audit_enabled=True)
        server = create_mcp_server(context)
        async with Client(server) as client:
            await client.call_tool("list_events", {"limit": 1})
            ticks: list[float] = []
            ready = asyncio.Event()
            stop = asyncio.Event()
            ticker_task = asyncio.create_task(ticker(stop, ticks, ready))
            await ready.wait()
            lock = DbLock(str(context.repository.engine.url.database))
            lock.start()
            assert lock.held.wait(5)
            started = time.perf_counter()
            call_task = asyncio.create_task(client.call_tool("list_events", {"limit": 1}, raise_on_error=False))
            ticks_at_start = len(ticks)
            deadline = started + 2.0
            while not call_task.done() and time.perf_counter() < deadline:
                if len(ticks) - ticks_at_start >= 5:
                    break
                await asyncio.sleep(0.01)
            lock.release.set()
            result = await call_task
            finished = time.perf_counter()
            lock.join()
            stop.set()
            await ticker_task
        assert result.data is not None and result.data["ok"] is True
        gap = max_gap([started, *[t for t in ticks if started <= t <= finished], finished])
        assert gap < 0.8, f"event loop was blocked for {gap * 1000:.0f} ms by a DB write"

    asyncio.run(run())


def test_heartbeat_does_not_block_the_event_loop(tmp_path: Path) -> None:
    async def run() -> float:
        context = make_context(tmp_path, central_audit_enabled=True)
        holder_ready = threading.Event()
        holder_done = threading.Event()

        def hold_lock() -> None:
            with context._session_lock:
                holder_ready.set()
                time.sleep(0.8)
            holder_done.set()

        thread = threading.Thread(target=hold_lock)
        thread.start()
        assert holder_ready.wait(5)
        ticks: list[float] = []
        ready = asyncio.Event()
        stop = asyncio.Event()
        ticker_task = asyncio.create_task(ticker(stop, ticks, ready))
        await ready.wait()
        with patch("allbrain.server.lifecycle.HEARTBEAT_INTERVAL_SECONDS", 0.01):
            heartbeat = asyncio.create_task(_heartbeat_loop(context))
            await asyncio.sleep(0.9)
            assert holder_done.wait(5)
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
        thread.join(5)
        stop.set()
        await ticker_task
        return max_gap(ticks)

    gap = asyncio.run(run())
    assert gap < 0.4, f"heartbeat loop froze the event loop for {gap * 1000:.0f} ms"


def test_shutdown_with_locked_database_keeps_event_loop_responsive(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, central_audit_enabled=True)
        server = create_mcp_server(context)
        ticks: list[float] = []
        ready = asyncio.Event()
        stop = asyncio.Event()
        ticker_task = asyncio.create_task(ticker(stop, ticks, ready))
        await ready.wait()
        async with Client(server) as client:
            await client.call_tool("list_events", {"limit": 1})
            lock = DbLock(str(context.repository.engine.url.database))
            lock.start()
            assert lock.held.wait(5)
            started = time.perf_counter()
            base_ticks = len(ticks)

            async def releaser() -> None:
                while len(ticks) - base_ticks < 5 and not stop.is_set():
                    await asyncio.sleep(0.01)
                lock.release.set()

            releaser_task = asyncio.create_task(releaser())
        finished = time.perf_counter()
        lock.release.set()
        await releaser_task
        lock.join()
        stop.set()
        await ticker_task
        gap = max_gap([started, *[t for t in ticks if started <= t <= finished], finished])
        sessions = context.repository.list_sessions(project_path=context.project_path)
        summaries = [
            event
            for event in context.repository.list_session_events(sessions[0].id or 0)
            if event.type == "session_summary"
        ]
        assert gap < 0.8, f"shutdown blocked the event loop for {gap * 1000:.0f} ms"
        assert sessions[0].status == "closed"
        assert len(summaries) == 1

    asyncio.run(run())


def test_lifespan_ending_in_cancelled_scope_closes_session_with_one_summary(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        session = context.active_session
        assert session is not None and session.id is not None
        lifespan = create_lifespan(context)
        entered = anyio.Event()

        async def run_lifespan() -> None:
            async with lifespan(None):
                entered.set()
                await anyio.sleep(30)

        with anyio.fail_after(15):
            async with anyio.create_task_group() as tg:
                tg.start_soon(run_lifespan)
                await entered.wait()
                tg.cancel_scope.cancel()

        sessions = context.repository.list_sessions(project_path=context.project_path)
        events = context.repository.list_session_events(session.id)
        summaries = [event for event in events if event.type == "session_summary"]
        assert sessions[0].status == "closed"
        assert sessions[0].close_reason == "cancelled"
        assert len(summaries) == 1
        assert summaries[0].payload["status"] == "closed"
        assert summaries[0].payload["close_reason"] == "cancelled"

    asyncio.run(run())


def test_lifespan_body_error_is_reraised_and_closes_session_as_failed(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        session = context.active_session
        assert session is not None and session.id is not None
        lifespan = create_lifespan(context)

        async def run_lifespan() -> None:
            async with lifespan(None):
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await run_lifespan()

        sessions = context.repository.list_sessions(project_path=context.project_path)
        summaries = [
            event for event in context.repository.list_session_events(session.id) if event.type == "session_summary"
        ]
        assert sessions[0].status == "failed"
        assert sessions[0].close_reason == "server_error"
        assert len(summaries) == 1
        assert summaries[0].payload["status"] == "failed"
        assert summaries[0].payload["close_reason"] == "server_error"

    asyncio.run(run())


def test_shutdown_timeout_is_45_seconds() -> None:
    import allbrain.server.lifecycle as lifecycle_module

    assert lifecycle_module.SHUTDOWN_TIMEOUT_SECONDS == 45


def test_shutdown_timeout_logs_error_and_returns_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import allbrain.server.lifecycle as lifecycle_module

    caplog.set_level(logging.ERROR, logger="allbrain.server.lifecycle")

    async def run() -> float:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        lifespan = create_lifespan(context)

        def slow_finalize(*args, **kwargs):
            time.sleep(1.0)
            return None

        monkeypatch.setattr(lifecycle_module, "SHUTDOWN_TIMEOUT_SECONDS", 0.15, raising=False)
        monkeypatch.setattr(lifecycle_module, "finalize_active_session", slow_finalize)
        started = time.perf_counter()
        async with lifespan(None):
            pass
        return time.perf_counter() - started

    elapsed = asyncio.run(run())
    assert elapsed < 0.8, f"shutdown waited {elapsed:.2f}s for a hung finalizer"
    assert any("did not finish" in record.getMessage() for record in caplog.records)


def test_rate_limited_tool_answer_skips_the_second_hop(tmp_path: Path) -> None:
    import allbrain.server.lifecycle_middleware as middleware_module
    from allbrain.security.rate_limit import RateLimitError

    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        server = create_mcp_server(context)
        git_calls: list[int] = []
        original = middleware_module.record_git_changes

        def spy_record_git_changes(*args, **kwargs):
            git_calls.append(1)
            return original(*args, **kwargs)

        def always_rate_limited(tool_name: str) -> None:
            raise RateLimitError(f"Rate limit exceeded for '{tool_name}'")

        with (
            patch("allbrain.server.tools.events.check_tool_rate", side_effect=always_rate_limited),
            patch("allbrain.server.lifecycle_middleware.record_git_changes", side_effect=spy_record_git_changes),
        ):
            async with Client(server) as client:
                result = await client.call_tool(
                    "save_event",
                    {"type": "file_modified", "payload": {"file": "flood.py"}},
                    raise_on_error=False,
                )
        payload = result.structured_content or result.data
        assert payload["ok"] is False
        assert payload["error_code"] == "rate_limited"
        assert git_calls == []
        outcomes = context.repository.list_events(project_path=context.project_path, type="tool_call_outcome", limit=50)
        assert outcomes == []

    asyncio.run(run())


def test_forty_parallel_tool_calls_finish(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        server = create_mcp_server(context)
        async with Client(server) as client:
            await client.call_tool("list_events", {"limit": 1})
            with anyio.fail_after(60):
                results = await asyncio.gather(
                    *[client.call_tool("list_events", {"limit": 1}, raise_on_error=False) for _ in range(40)]
                )
        assert all(result.data is not None and result.data["ok"] is True for result in results)

    asyncio.run(run())


def test_cancelled_call_still_writes_its_outcome_row(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, central_audit_enabled=True)
        middleware = AllBrainMiddleware(context)
        message = SimpleNamespace(
            params=SimpleNamespace(
                name="save_event",
                arguments={"type": "file_modified", "payload": {"file": "x.py", "note": "cancelled"}},
            )
        )
        mw_context = MiddlewareContext(message=message)
        tool_started = anyio.Event()
        caught: dict[str, str] = {}

        async def call_next(_context: object) -> object:
            tool_started.set()
            await anyio.sleep(30)
            return {}

        async def runner() -> None:
            try:
                await middleware.on_call_tool(mw_context, call_next)
            except BaseException as exc:  # noqa: BLE001 - the test observes cancellation
                caught["type"] = type(exc).__name__

        async with anyio.create_task_group() as tg:
            tg.start_soon(runner)
            with anyio.fail_after(10):
                await tool_started.wait()
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()

        rows = context.repository.list_events(project_path=context.project_path, type="tool_call_outcome", limit=100)
        assert caught.get("type") == "CancelledError"
        assert len(rows) == 1
        assert rows[0].payload["tool_name"] == "save_event"
        assert rows[0].payload["error_type"] == "CancelledError"
        assert rows[0].payload.get("call_id")

    asyncio.run(run())


def test_parallel_tool_calls_keep_chain_and_stream_positions(tmp_path: Path) -> None:
    async def run() -> None:
        context = make_context(tmp_path, central_audit_enabled=True)
        server = create_mcp_server(context)
        async with Client(server) as client:
            results = await asyncio.gather(
                *[
                    client.call_tool(
                        "save_event",
                        {"type": "file_modified", "payload": {"file": f"file_{index}.py", "index": index}},
                        raise_on_error=False,
                    )
                    for index in range(10)
                ]
            )
        assert all(result.data is not None and result.data["ok"] is True for result in results)
        audit = context.repository.verify_integrity(context.project_path)
        assert audit["ok"] is True, audit
        events = context.repository.list_events(project_path=context.project_path, limit=1000)
        positions = sorted(event.stream_position for event in events)
        assert len(positions) == len(set(positions))
        assert positions == list(range(positions[0], positions[0] + len(positions)))

    asyncio.run(run())


def test_audit_write_failure_is_logged_once_counted_and_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="allbrain.server.lifecycle_middleware")

    async def run() -> dict:
        context = make_context(tmp_path, central_audit_enabled=True)
        with context.repository.engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TRIGGER block_audit BEFORE INSERT ON event "
                "WHEN NEW.type = 'tool_call_outcome' "
                "BEGIN SELECT RAISE(ABORT, 'audit blocked'); END"
            )
        server = create_mcp_server(context)
        async with Client(server) as client:
            for index in range(5):
                result = await client.call_tool(
                    "save_event",
                    {"type": "file_modified", "payload": {"file": f"file_{index}.py", "note": f"n{index}"}},
                    raise_on_error=False,
                )
                assert result.data is not None and result.data["ok"] is True
            status = await client.call_tool("get_reliability_status", {"limit": 200}, raise_on_error=False)
        return {
            "counts": context.failure_counts(),
            "status": status.data,
        }

    outcome = asyncio.run(run())
    records = [
        record
        for record in caplog.records
        if record.name == "allbrain.server.lifecycle_middleware"
        and record.levelno >= logging.WARNING
        and "tool_call_outcome" in record.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno >= logging.ERROR
    assert outcome["counts"].get("tool_call_outcome") == 5
    assert outcome["status"]["data"]["middleware_failure_counts"]["tool_call_outcome"] == 5  # type: ignore[index]


def test_git_and_touch_failures_log_at_warning_and_are_counted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import allbrain.server.lifecycle_middleware as middleware_module

    caplog.set_level(logging.WARNING, logger="allbrain.server.lifecycle_middleware")

    async def run() -> dict[str, int]:
        context = make_context(tmp_path, active=True, central_audit_enabled=True)
        server = create_mcp_server(context)
        with (
            patch.object(middleware_module, "record_git_changes", side_effect=RuntimeError("git broke")),
            patch.object(context.repository, "touch_session", side_effect=RuntimeError("touch broke")),
        ):
            async with Client(server) as client:
                result = await client.call_tool(
                    "save_event",
                    {"type": "file_modified", "payload": {"file": "x.py"}},
                    raise_on_error=False,
                )
        assert result.data is not None and result.data["ok"] is True
        return context.failure_counts()

    counts = asyncio.run(run())
    assert counts.get("record_git_changes") == 1
    assert counts.get("touch_session") == 1
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "allbrain.server.lifecycle_middleware" and record.levelno == logging.WARNING
    ]
    assert any("record_git_changes" in message for message in messages)
    assert any("touch_session" in message for message in messages)
