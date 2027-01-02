"""A hook close writes its summary and closes the session in the same transaction as other closers."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from allbrain.cli._hooks import _close_hook_session
from allbrain.server.lifecycle_session import ensure_session_started, finalize_active_session, record_git_changes
from allbrain.server.tools.sessions import close_session_impl
from tests._helpers import make_context


@pytest.mark.parametrize("opponent", ["close", "finalize"])
def test_hook_close_racing_another_closer_writes_one_summary(tmp_path: Path, opponent: str) -> None:
    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    repo = context.repository
    session = ensure_session_started(context)
    assert session.id is not None
    record_git_changes(context, session, confidence="medium")
    original = repo.list_session_events
    hook_thread_id: list[int | None] = [None]
    hook_read = threading.Event()
    opponent_done = threading.Event()

    def synced(session_id: int):
        events = original(session_id)
        if hook_thread_id[0] is not None and threading.get_ident() == hook_thread_id[0]:
            hook_read.set()
            assert opponent_done.wait(10)
        return events

    repo.list_session_events = synced
    hook_result: list[bool] = []
    errors: list[BaseException] = []

    def hook_close() -> None:
        hook_thread_id[0] = threading.get_ident()
        try:
            hook_result.append(
                _close_hook_session(repo, context.project_path, context.agent_name, session, "hook_stop", {})
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=hook_close, daemon=True)
    thread.start()
    try:
        assert hook_read.wait(10)
        if opponent == "close":
            result = close_session_impl(context, session_id=session.id, reason="manual")
            assert result.ok
        else:
            closed = finalize_active_session(context, status="closed", reason="stdio_eof")
            assert closed is not None and closed.status == "closed"
        opponent_done.set()
        thread.join(20)
        assert not thread.is_alive()
        assert not errors
        summaries = [event for event in original(session.id) if event.type == "session_summary"]
        assert len(summaries) == 1
        assert hook_result == [False]
    finally:
        opponent_done.set()
        repo.list_session_events = original


def test_hook_close_still_closes_when_summary_cannot_be_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain.models.session_summary as session_summary

    context = make_context(tmp_path, active=True, central_audit_enabled=True)
    repo = context.repository
    session = context.active_session
    assert session is not None and session.id is not None

    def fail(*args, **kwargs):
        raise RuntimeError("summary failed")

    monkeypatch.setattr(session_summary, "build_session_summary", fail)
    wrote = _close_hook_session(repo, context.project_path, context.agent_name, session, "hook_stop", {})
    assert wrote is False
    closed = repo.list_sessions(project_path=context.project_path, status="closed")
    assert [row.id for row in closed] == [session.id]
    assert [event for event in repo.list_session_events(session.id) if event.type == "session_summary"] == []
