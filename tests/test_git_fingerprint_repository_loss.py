"""A repository that disappears must not turn its baseline files into deleted events."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from allbrain.server.lifecycle_session import (
    ensure_session_started,
    finalize_active_session,
    record_git_changes,
)
from allbrain.server.tools.git import git_info_impl
from allbrain.snapshot.builder import SnapshotBuilder
from tests._helpers import make_context
from tests._server_process_helpers import init_git_repo


def _file_events(context: Any, session_id: int) -> list[Any]:
    return [
        event
        for event in context.repository.list_session_events(session_id)
        if event.type == "file_modified" and event.source == "git_observer"
    ]


def test_disappeared_project_folder_keeps_baseline_and_records_changes_when_it_returns(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    init_git_repo(project, dirty_file=True)
    (project / "dirty_before.py").write_text("before = 1\n", encoding="utf-8")
    session = ensure_session_started(context)
    assert session.id is not None
    baseline = dict(context.git_baseline or {})
    assert baseline["is_repo"] is True
    assert {"a.txt", "dirty_before.py"} <= set(baseline["files"])
    assert _file_events(context, session.id) == []

    moved = project.parent / "project-away"
    project.rename(moved)
    result = record_git_changes(context, session, confidence="medium")
    assert result["complete"] is False
    assert context.git_baseline == baseline
    assert _file_events(context, session.id) == []
    info = git_info_impl(context, info_type="all")
    assert info.ok is True
    assert isinstance(info.data, dict)
    assert info.data["context"]["is_repo"] is False

    moved.rename(project)
    (project / "after.py").write_text("after = 1\n", encoding="utf-8")
    (project / "a.txt").unlink()
    record_git_changes(context, session, confidence="medium")
    events = [(event.file_path, event.payload["change_kind"]) for event in _file_events(context, session.id)]
    assert events == [("a.txt", "deleted"), ("after.py", "added")]
    assert "after.py" in (context.git_baseline or {}).get("files", {})


def test_disappeared_git_directory_is_incomplete_and_close_writes_no_deleted_events(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    init_git_repo(project, dirty_file=True)
    session = ensure_session_started(context)
    assert session.id is not None
    baseline = dict(context.git_baseline or {})
    assert baseline["is_repo"] is True
    assert "a.txt" in baseline["files"]
    assert _file_events(context, session.id) == []

    (project / ".git").rename(tmp_path / "git-away")
    result = record_git_changes(context, session, confidence="medium")
    assert result["complete"] is False
    assert context.git_baseline == baseline
    assert _file_events(context, session.id) == []

    closed = finalize_active_session(context, status="closed", reason="test")
    assert closed is not None and closed.status == "closed"
    events = context.repository.list_session_events(session.id)
    assert _file_events(context, session.id) == []
    summary = [event for event in events if event.type == "session_summary"][0]
    assert summary.payload["git"]["complete"] is False
    snapshot_state, _meta = SnapshotBuilder().build(events)
    assert snapshot_state["git"] == baseline
