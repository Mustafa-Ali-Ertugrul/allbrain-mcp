"""Fingerprint completeness, git time budgets and the session baseline they protect."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from allbrain.domains.memory.gitbrain import parser as parser_module
from allbrain.domains.memory.gitbrain.parser import _GIT_DEADLINE, GitBrain, git_time_budget
from allbrain.server.lifecycle_session import ensure_session_started, record_git_changes
from tests._helpers import make_context
from tests._server_process_helpers import init_git_repo


@contextlib.contextmanager
def _timeout_matching_git(
    monkeypatch: pytest.MonkeyPatch,
    predicate: Any,
    seconds: float,
) -> Iterator[dict[str, int]]:
    original_run = parser_module._run_git_process
    original_timeout = parser_module.GIT_COMMAND_TIMEOUT_SECONDS
    calls = {"n": 0}

    def selective_git(argv, *, cwd, env, timeout=None):
        if predicate(argv):
            calls["n"] += 1
            return original_run(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=cwd,
                env=env,
                timeout=timeout,
            )
        return original_run(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(parser_module, "_run_git_process", selective_git)
    monkeypatch.setattr(parser_module, "GIT_COMMAND_TIMEOUT_SECONDS", seconds)
    try:
        yield calls
    finally:
        monkeypatch.setattr(parser_module, "_run_git_process", original_run)
        monkeypatch.setattr(parser_module, "GIT_COMMAND_TIMEOUT_SECONDS", original_timeout)


@contextlib.contextmanager
def _hanging_git(monkeypatch: pytest.MonkeyPatch, seconds: float) -> Iterator[dict[str, int]]:
    with _timeout_matching_git(monkeypatch, lambda _argv: True, seconds) as calls:
        yield calls


def _file_events(context: Any, session_id: int) -> list[Any]:
    return [
        event
        for event in context.repository.list_session_events(session_id)
        if event.type == "file_modified" and event.source == "git_observer"
    ]


def test_record_git_changes_timeout_keeps_baseline_and_next_complete_read_records_true_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    init_git_repo(project)
    (project / "dirty_before.py").write_text("before = 1\n", encoding="utf-8")
    session = ensure_session_started(context)
    assert session.id is not None
    assert "dirty_before.py" in (context.git_baseline or {}).get("files", {})

    (project / "first.py").write_text("first = 1\n", encoding="utf-8")
    record_git_changes(context, session, confidence="medium")
    baseline_before = dict(context.git_baseline or {})
    recorded_before = set(context._git_state.recorded or set())
    events_before = _file_events(context, session.id)
    assert [(event.file_path, event.payload["change_kind"]) for event in events_before] == [("first.py", "added")]
    assert "first.py" in baseline_before["files"]

    (project / "a.txt").write_text("changed\n", encoding="utf-8")
    (project / "real_change.py").write_text("real = 1\n", encoding="utf-8")
    with _hanging_git(monkeypatch, 0.4) as calls:
        result = record_git_changes(context, session, confidence="medium")
        assert calls["n"] >= 1
    assert result["complete"] is False
    assert context.git_baseline == baseline_before
    assert set(context._git_state.recorded or set()) == recorded_before
    assert _file_events(context, session.id) == events_before
    assert context.failure_counts().get("record_git_changes") == 1

    record_git_changes(context, session, confidence="medium")
    known_ids = {event.id for event in events_before}
    new_events = _file_events(context, session.id)
    new_events = [event for event in new_events if event.id not in known_ids]
    assert {(event.file_path, event.payload["change_kind"]) for event in new_events} == {
        ("a.txt", "modified"),
        ("real_change.py", "added"),
    }


def test_session_start_timeout_writes_one_started_event_and_keeps_baseline_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    init_git_repo(project)
    (project / "a.txt").write_text("dirty before start\n", encoding="utf-8")
    (project / "preexisting.py").write_text("preexisting = 1\n", encoding="utf-8")

    with _hanging_git(monkeypatch, 0.4):
        session = ensure_session_started(context)
    assert session.id is not None
    assert context._git_state.started is True
    assert context.git_baseline is None
    started = [event for event in context.repository.list_session_events(session.id) if event.type == "session_started"]
    assert len(started) == 1
    git_part = started[0].payload["git"]
    assert git_part["complete"] is False
    assert not {"head", "branch", "files"} & set(git_part)

    ensure_session_started(context)
    started = [event for event in context.repository.list_session_events(session.id) if event.type == "session_started"]
    assert len(started) == 1

    record_git_changes(context, session, confidence="medium")
    baseline = context.git_baseline
    assert baseline is not None and baseline["complete"] is True
    assert {"a.txt", "preexisting.py"} <= set(baseline["files"])
    assert _file_events(context, session.id) == []

    (project / "after.py").write_text("after = 1\n", encoding="utf-8")
    record_git_changes(context, session, confidence="medium")
    events = _file_events(context, session.id)
    assert [(event.file_path, event.payload["change_kind"]) for event in events] == [("after.py", "added")]


def test_session_start_with_hanging_git_ends_within_its_time_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    init_git_repo(Path(context.project_path))
    budget = 0.5
    with _hanging_git(monkeypatch, budget) as calls:
        started = time.perf_counter()
        session = ensure_session_started(context)
        elapsed = time.perf_counter() - started
    assert session.id is not None
    assert calls["n"] <= 2
    assert elapsed < 3 * budget, f"session start took {elapsed:.2f}s with a {budget}s budget"


def test_nested_git_time_budgets_never_extend_the_earlier_deadline() -> None:
    assert _GIT_DEADLINE.get() is None
    with git_time_budget(5.0):
        outer = _GIT_DEADLINE.get()
        assert outer is not None
        with git_time_budget(60.0):
            assert _GIT_DEADLINE.get() == outer
        with git_time_budget(0.001):
            narrower = _GIT_DEADLINE.get()
            assert narrower is not None and narrower < outer
        assert _GIT_DEADLINE.get() == outer
        with git_time_budget():
            assert _GIT_DEADLINE.get() == outer
    assert _GIT_DEADLINE.get() is None


def test_folder_without_git_stays_a_complete_no_repository_answer(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    session = ensure_session_started(context)
    assert session.id is not None
    expected = {"is_repo": False, "head": None, "branch": None, "files": {}, "complete": True}
    assert context.git_baseline == expected
    started = [event for event in context.repository.list_session_events(session.id) if event.type == "session_started"]
    assert started[0].payload["git"] == expected
    assert record_git_changes(context, session, confidence="medium") == expected
    assert _file_events(context, session.id) == []


def test_repository_without_commits_stays_complete_and_writes_only_real_changes(tmp_path: Path) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(project), "config", "user.email", "t@example.com"], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(project), "config", "user.name", "t"], check=True, capture_output=True)
    (project / "untracked.py").write_text("x = 1\n", encoding="utf-8")

    session = ensure_session_started(context)
    assert session.id is not None
    baseline = context.git_baseline
    assert baseline is not None and baseline["complete"] is True
    assert baseline["is_repo"] is True
    assert baseline["head"] is None
    assert baseline["branch"] in ("main", "master")
    assert "untracked.py" in baseline["files"]
    started = [event for event in context.repository.list_session_events(session.id) if event.type == "session_started"]
    assert started[0].payload["git"]["complete"] is True

    record_git_changes(context, session, confidence="medium")
    assert _file_events(context, session.id) == []
    (project / "second.py").write_text("y = 2\n", encoding="utf-8")
    record_git_changes(context, session, confidence="medium")
    assert [(event.file_path, event.payload["change_kind"]) for event in _file_events(context, session.id)] == [
        ("second.py", "added")
    ]


def _git(project: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(project), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _init_clean_repo(project: Path) -> None:
    subprocess.run(["git", "init", "-q", str(project)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(project), "config", "user.email", "t@example.com"], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(project), "config", "user.name", "t"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(project), "config", "core.autocrlf", "false"], check=True, capture_output=True)
    (project / "a.txt").write_bytes(b"one\n")
    _git(project, "add", "a.txt")
    _git(project, "commit", "-q", "-m", "init")


def test_record_git_changes_timeout_in_comparison_diff_keeps_baseline_and_next_read_records_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    _init_clean_repo(project)
    session = ensure_session_started(context)
    assert session.id is not None
    before_head = _git(project, "rev-parse", "HEAD")
    (project / "a.txt").write_bytes(b"two\n")
    record_git_changes(context, session, confidence="medium")
    baseline_before = dict(context.git_baseline or {})
    events_before = _file_events(context, session.id)
    assert [(event.file_path, event.payload["change_kind"]) for event in events_before] == [("a.txt", "modified")]

    _git(project, "add", "a.txt")
    _git(project, "commit", "-q", "-m", "commit dirty file")
    after_head = _git(project, "rev-parse", "HEAD")
    assert after_head != before_head
    with _timeout_matching_git(
        monkeypatch,
        lambda argv: "diff" in argv and before_head in argv and after_head in argv,
        0.5,
    ) as calls:
        record_git_changes(context, session, confidence="medium")
    assert calls["n"] == 1
    assert context.git_baseline == baseline_before
    assert _file_events(context, session.id) == events_before
    assert context.failure_counts().get("record_git_changes") == 1

    record_git_changes(context, session, confidence="medium")
    known_ids = {event.id for event in events_before}
    new_events = [event for event in _file_events(context, session.id) if event.id not in known_ids]
    assert [(event.file_path, event.payload["change_kind"]) for event in new_events] == [("a.txt", "modified")]


def test_record_git_changes_timeout_in_comparison_ls_files_keeps_baseline_and_next_read_records_staged_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    _init_clean_repo(project)
    session = ensure_session_started(context)
    assert session.id is not None
    baseline_before = dict(context.git_baseline or {})
    assert _file_events(context, session.id) == []

    (project / "new.py").write_bytes(b"x = 1\n")
    _git(project, "add", "new.py")
    with _timeout_matching_git(monkeypatch, lambda argv: argv[-1] == "ls-files", 0.5) as calls:
        record_git_changes(context, session, confidence="medium")
    assert calls["n"] == 1
    assert context.git_baseline == baseline_before
    assert _file_events(context, session.id) == []
    assert context.failure_counts().get("record_git_changes") == 1

    record_git_changes(context, session, confidence="medium")
    assert [(event.file_path, event.payload["change_kind"]) for event in _file_events(context, session.id)] == [
        ("new.py", "modified")
    ]


def test_record_git_changes_moves_baseline_when_before_head_vanished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = make_context(tmp_path, active=False, central_audit_enabled=True)
    project = Path(context.project_path)
    _init_clean_repo(project)
    session = ensure_session_started(context)
    assert session.id is not None
    baseline = dict(context.git_baseline or {})
    context.git_baseline = {**baseline, "head": "f" * 40}
    (project / "new.py").write_bytes(b"x = 1\n")

    record_git_changes(context, session, confidence="medium")
    assert [(event.file_path, event.payload["change_kind"]) for event in _file_events(context, session.id)] == [
        ("new.py", "added")
    ]
    moved = context.git_baseline
    assert moved is not None and moved["head"] == baseline["head"]
    assert context.failure_counts().get("record_git_changes") is None


def test_changed_paths_between_returns_none_for_incomplete_fingerprints(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    init_git_repo(project)
    with GitBrain(project) as brain:
        complete = brain.build_fingerprint()
        incomplete = {**complete, "complete": False}
        assert brain.changed_paths_between(complete, incomplete) is None
        assert brain.changed_paths_between(incomplete, complete) is None
        assert brain.changed_paths_between(complete, complete) == []
