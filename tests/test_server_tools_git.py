"""Tests for allbrain.server.tools.git — error branches + register_tools."""

from datetime import UTC, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from git import Repo
from git.exc import GitCommandError
from pydantic import BaseModel, ValidationError

from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.models.schemas import ToolResult, UserInputError
from allbrain.server.context import BrainContext
from allbrain.server.tools.git import (
    get_git_context_impl,
    get_git_status_impl,
    get_recent_changes_impl,
    get_work_summary_impl,
    register_tools,
)
from tests._helpers import make_context


def _validation_error():
    """Build a real ValidationError instance for testing."""

    class _Dummy(BaseModel):
        x: int

    try:
        _Dummy(x="not_an_int")
    except ValidationError as exc:
        return exc


@pytest.fixture
def mock_context():
    ctx = MagicMock(spec=BrainContext)
    ctx.project_path = "/tmp/test-repo"
    ctx.agent_name = "test-agent"
    return ctx


class TestGetGitContextImpl:
    def test_validation_error(self, mock_context):
        with patch(
            "allbrain.server.tools.git.GitContextInput.model_validate",
            side_effect=_validation_error(),
        ):
            result = get_git_context_impl(mock_context)
        assert result.ok is False
        assert result.error is not None

    def test_user_input_error(self, mock_context):
        with patch(
            "allbrain.server.tools.git.GitContextInput.model_validate",
            side_effect=UserInputError("bad input"),
        ):
            result = get_git_context_impl(mock_context)
        assert result.ok is False
        assert result.error == "bad input"

    def test_unexpected_error(self, mock_context):
        with patch(
            "allbrain.server.tools.git.GitBrain",
            side_effect=Exception("boom"),
        ):
            result = get_git_context_impl(mock_context)
        assert result.ok is False
        assert result.error == "Internal server error"


class TestGetGitStatusImpl:
    def test_validation_error(self, mock_context):
        with patch(
            "allbrain.server.tools.git.GitContextInput.model_validate",
            side_effect=_validation_error(),
        ):
            result = get_git_status_impl(mock_context)
        assert result.ok is False
        assert result.error is not None


class TestGetRecentChangesImpl:
    def test_validation_error(self, mock_context):
        with patch(
            "allbrain.server.tools.git.RecentChangesInput.model_validate",
            side_effect=_validation_error(),
        ):
            result = get_recent_changes_impl(mock_context)
        assert result.ok is False
        assert result.error is not None


class TestGetWorkSummaryImpl:
    def test_validation_error(self, mock_context):
        result = get_work_summary_impl(
            mock_context,
            since=datetime(2026, 7, 5, tzinfo=UTC),
            until=datetime(2026, 7, 4, tzinfo=UTC),
        )
        assert result.ok is False
        assert "since must be earlier" in result.error


class TestRegisterTools:
    def test_git_info_returns_context(self, mock_context):
        with patch("allbrain.server.tools.git.get_git_context_impl") as mock_fn:
            mock_fn.return_value = ToolResult(ok=True, data={"branch": "main"})
            mcp = MagicMock()
            register_tools(mcp, mock_context)
            registered_fn = mcp.tool.call_args[0][0]
            result = registered_fn(info_type="context")
        assert result["ok"] is True
        assert result["data"]["context"] == {"branch": "main"}
        mock_fn.assert_called_once_with(mock_context)

    def test_git_info_returns_status(self, mock_context):
        with patch("allbrain.server.tools.git.get_git_status_impl") as mock_fn:
            mock_fn.return_value = ToolResult(ok=True, data={"staged": [], "modified": []})
            mcp = MagicMock()
            register_tools(mcp, mock_context)
            registered_fn = mcp.tool.call_args[0][0]
            result = registered_fn(info_type="status")
        assert result["ok"] is True
        assert result["data"]["status"] == {"staged": [], "modified": []}
        mock_fn.assert_called_once_with(mock_context)

    def test_git_info_returns_changes(self, mock_context):
        with patch("allbrain.server.tools.git.get_recent_changes_impl") as mock_fn:
            mock_fn.return_value = ToolResult(ok=True, data=[{"hash": "abc123", "message": "fix"}])
            mcp = MagicMock()
            register_tools(mcp, mock_context)
            registered_fn = mcp.tool.call_args[0][0]
            result = registered_fn(info_type="changes", limit=5)
        assert result["ok"] is True
        assert result["data"]["changes"] == [{"hash": "abc123", "message": "fix"}]
        mock_fn.assert_called_once_with(mock_context, limit=5)

    def test_git_info_all(self, mock_context):
        with (
            patch("allbrain.server.tools.git.get_git_context_impl") as mock_ctx,
            patch("allbrain.server.tools.git.get_git_status_impl") as mock_st,
            patch("allbrain.server.tools.git.get_recent_changes_impl") as mock_ch,
        ):
            mock_ctx.return_value = ToolResult(ok=True, data={"branch": "main"})
            mock_st.return_value = ToolResult(ok=True, data={"staged": []})
            mock_ch.return_value = ToolResult(ok=True, data=[{"hash": "abc"}])
            mcp = MagicMock()
            register_tools(mcp, mock_context)
            registered_fn = mcp.tool.call_args[0][0]
            result = registered_fn(info_type="all", limit=5)
        assert result["ok"] is True
        assert result["data"]["context"] == {"branch": "main"}
        assert result["data"]["status"] == {"staged": []}
        assert result["data"]["changes"] == [{"hash": "abc"}]
        mock_ctx.assert_called_once_with(mock_context)
        mock_st.assert_called_once_with(mock_context)
        mock_ch.assert_called_once_with(mock_context, limit=5)

    def test_git_info_work_summary(self, mock_context):
        with patch("allbrain.server.tools.git.get_work_summary_impl") as mock_fn:
            mock_fn.return_value = ToolResult(ok=True, data={"commit_count": 3})
            mcp = MagicMock()
            register_tools(mcp, mock_context)
            registered_fn = mcp.tool.call_args[0][0]
            result = registered_fn(info_type="work_summary", limit=50)
        assert result["ok"] is True
        assert result["data"]["work_summary"] == {"commit_count": 3}
        mock_fn.assert_called_once_with(mock_context, limit=50, since=None, until=None)


def _commit_file(repo: Repo, project_path: Path, name: str, content: str, message: str) -> None:
    path = project_path / name
    path.write_text(content, encoding="utf-8")
    repo.index.add([name])
    repo.index.commit(message)


def _init_repo(project_path: Path) -> Repo:
    repo = Repo.init(project_path)
    repo.config_writer().set_value("user", "name", "Tester").set_value("user", "email", "tester@example.com").release()
    _commit_file(repo, project_path, "tracked.txt", "one\n", "base work")
    return repo


def _stash_untracked_change(
    repo: Repo,
    project_path: Path,
    *,
    tracked_content: str = "two\n",
    untracked_content: str = "stash-only\n",
    message: str = "probe stash",
) -> None:
    tracked = project_path / "tracked.txt"
    tracked.write_text(tracked_content, encoding="utf-8")
    repo.index.add(["tracked.txt"])
    (project_path / "untracked.txt").write_text(untracked_content, encoding="utf-8")
    repo.git.stash("push", "--include-untracked", "-m", message)


class TestGetWorkSummaryStashIsolation:
    def test_stash_commits_are_excluded_from_metrics(self, tmp_path):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        repo = _init_repo(project_path)
        _stash_untracked_change(repo, project_path)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["commit_count"] == 1
        assert summary["work_commit_count"] == 1
        assert summary["merge_commit_count"] == 0
        assert summary["additions"] == 1
        assert summary["deletions"] == 0
        assert summary["files"] == ["tracked.txt"]
        assert [commit["summary"] for commit in summary["commits"]] == ["base work"]
        assert summary["stash_commit_count"] == 1
        assert len(summary["stash_commits"]) == 1
        assert summary["stash_exclusion_applied"] is True
        assert summary["stash_exclusion_reason"] is None
        stash_shas = {commit["sha"] for commit in summary["stash_commits"]}
        assert {commit["sha"] for commit in summary["commits"]}.isdisjoint(stash_shas)
        assert repo.active_branch.name in summary["branches"]

    def test_multiple_stashes_report_one_commit_per_stash(self, tmp_path):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        repo = _init_repo(project_path)
        _stash_untracked_change(repo, project_path)
        _stash_untracked_change(
            repo,
            project_path,
            tracked_content="three\n",
            untracked_content="stash-only-2\n",
            message="probe stash 2",
        )

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["commit_count"] == 1
        assert [commit["summary"] for commit in summary["commits"]] == ["base work"]
        assert summary["stash_commit_count"] == 2
        assert len(summary["stash_commits"]) == 2
        stash_shas = {commit["sha"] for commit in summary["stash_commits"]}
        assert len(stash_shas) == 2
        assert {commit["sha"] for commit in summary["commits"]}.isdisjoint(stash_shas)

    def test_stash_exclusion_failure_is_reported(self, tmp_path, monkeypatch):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        _init_repo(project_path)
        _stash_untracked_change(Repo(project_path), project_path)
        monkeypatch.setattr("allbrain.server.tools.git._work_summary_log", lambda *args, **kwargs: None)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["stash_exclusion_applied"] is False
        assert summary["stash_exclusion_reason"] == "exclusion_failed"
        assert summary["stash_commit_count"] == 1
        stash_shas = {commit["sha"] for commit in summary["stash_commits"]}
        assert stash_shas
        assert {commit["sha"] for commit in summary["commits"]} & stash_shas
        assert summary["commit_count"] > 1

    def test_stash_list_failure_reports_unknown_count(self, tmp_path, monkeypatch):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        repo = _init_repo(project_path)
        _stash_untracked_change(repo, project_path)
        original_safe_git = GitBrain._safe_git

        def _failing_safe_git(self, *args):
            if args[:2] == ("stash", "list"):
                raise GitCommandError("git stash list", 1)
            return original_safe_git(self, *args)

        monkeypatch.setattr(GitBrain, "_safe_git", _failing_safe_git)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["stash_exclusion_applied"] is False
        assert summary["stash_exclusion_reason"] == "stash_list_unavailable"
        assert summary["stash_commit_count"] is None
        assert summary["stash_commits"] == []
        assert summary["commit_count"] > 1

    def test_stash_detail_failure_reports_unknown_count(self, tmp_path, monkeypatch):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        repo = _init_repo(project_path)
        _stash_untracked_change(repo, project_path)
        monkeypatch.setattr("allbrain.server.tools.git._stash_commit_details", lambda *args, **kwargs: None)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["stash_exclusion_applied"] is True
        assert summary["stash_exclusion_reason"] is None
        assert summary["stash_commit_count"] is None
        assert summary["stash_commits"] == []

    def test_clean_repo_reports_no_stash_commits(self, tmp_path):
        context = make_context(tmp_path)
        project_path = Path(context.project_path)
        repo = _init_repo(project_path)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["commit_count"] == 1
        assert summary["stash_commit_count"] == 0
        assert summary["stash_commits"] == []
        assert summary["stash_exclusion_applied"] is True
        assert summary["stash_exclusion_reason"] is None
        assert summary["branches"] == [repo.active_branch.name]

    def test_non_repo_returns_empty_summary_with_stash_fields(self, tmp_path):
        context = make_context(tmp_path)

        result = get_work_summary_impl(context, limit=50)

        assert result.ok, result.error
        summary = result.data
        assert summary["commit_count"] == 0
        assert summary["stash_commit_count"] == 0
        assert summary["stash_commits"] == []
        assert summary["stash_exclusion_applied"] is True
        assert summary["stash_exclusion_reason"] is None
        assert summary["branches"] == []

