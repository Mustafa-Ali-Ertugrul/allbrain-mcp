"""Domain module: git."""

from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any

from git.exc import GitCommandError

from allbrain.domains.memory.gitbrain.parser import GitBrain, git_time_budget
from allbrain.models.schemas import (
    GitContextInput,
    RecentChangesInput,
    ToolResult,
    UserInputError,
    WorkSummaryInput,
)
from allbrain.security.input_guard import validate_relative_project_path
from allbrain.security.redaction import sanitize_text
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools.decorators import handle_tool_errors

logger = logging.getLogger(__name__)

_VALID_INFO_TYPES: frozenset[str] = frozenset({"all", "context", "status", "changes", "work_summary", "diff"})


class _GitInfoBatchScope:
    """Per-call batch cache so ``git_info(info_type='all')`` uses one ``GitBrain``."""

    def __init__(self) -> None:
        self.brain: GitBrain | None = None
        self.cached_context: dict[str, Any] | None = None
        self.used: bool = False

    def _ensure_brain(self, project_path: Any) -> GitBrain:
        self.used = True
        if self.brain is None:
            self.brain = GitBrain(project_path)
        return self.brain

    def get_context(
        self,
        project_path: Any,
        *,
        include_diff: bool = False,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        brain = self._ensure_brain(project_path)
        if self.cached_context is None:
            self.cached_context = brain.build_git_context(include_diff=include_diff, paths=paths)
        return self.cached_context

    def get_recent_changes(self, project_path: Any, *, limit: int) -> list[dict[str, str]]:
        brain = self._ensure_brain(project_path)
        if self.cached_context is not None:
            cached = self.cached_context.get("recent_changes")
            if isinstance(cached, list) and (len(cached) < 10 or limit <= len(cached)):
                return list(cached[:limit])
        return brain.get_recent_changes(limit=limit)

    def close(self) -> None:
        if self.brain is not None:
            self.brain.close()


_ACTIVE_BATCH_SCOPE: ContextVar[_GitInfoBatchScope | None] = ContextVar("_ACTIVE_BATCH_SCOPE", default=None)


@contextlib.contextmanager
def _git_info_batch_scope():
    scope = _GitInfoBatchScope()
    token = _ACTIVE_BATCH_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_BATCH_SCOPE.reset(token)
        scope.close()


def _validate_info_type(info_type: str) -> str:
    normalized = info_type.strip().lower() if isinstance(info_type, str) else ""
    if normalized not in _VALID_INFO_TYPES:
        raise UserInputError(
            f"Invalid info_type {info_type!r}; expected one of: all, changes, context, diff, status, work_summary"
        )
    return normalized


@handle_tool_errors
def get_git_context_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    include_diff = kwargs.pop("include_diff", False)
    paths = kwargs.pop("paths", None)
    data = GitContextInput.model_validate(kwargs)
    scope = _ACTIVE_BATCH_SCOPE.get()
    if scope is not None:
        return ToolResult(ok=True, data=scope.get_context(context.project_path, include_diff=include_diff, paths=paths))
    bound_session_id = bind_session_id(context, None)
    project_path = context.project_path
    with GitBrain(project_path) as brain:
        git_context = brain.build_git_context(include_diff=include_diff, paths=paths)
    audit_tool_call(
        context,
        tool_name="get_git_context",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=git_context)


@handle_tool_errors
def get_git_status_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    include_diff = kwargs.pop("include_diff", False)
    paths = kwargs.pop("paths", None)
    data = GitContextInput.model_validate(kwargs)
    scope = _ACTIVE_BATCH_SCOPE.get()
    if scope is not None:
        return ToolResult(ok=True, data=scope.get_context(context.project_path, include_diff=include_diff, paths=paths))
    bound_session_id = bind_session_id(context, None)
    project_path = context.project_path
    with GitBrain(project_path) as brain:
        git_status = brain.get_status(include_diff=include_diff, paths=paths)
    audit_tool_call(
        context,
        tool_name="get_git_status",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=git_status)


@handle_tool_errors
def get_git_diff_impl(context: BrainContext, *, paths: list[str] | None = None) -> ToolResult:
    bound_session_id = bind_session_id(context, None)
    with GitBrain(context.project_path) as brain:
        diff_data = brain.get_diff(paths=paths)
    audit_tool_call(
        context,
        tool_name="get_git_diff",
        tool_args={"paths": paths},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=diff_data)


@handle_tool_errors
def get_recent_changes_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = RecentChangesInput.model_validate(kwargs)
    scope = _ACTIVE_BATCH_SCOPE.get()
    if scope is not None:
        return ToolResult(ok=True, data=scope.get_recent_changes(context.project_path, limit=data.limit))
    bound_session_id = bind_session_id(context, None)
    project_path = context.project_path
    with GitBrain(project_path) as brain:
        recent_changes = brain.get_recent_changes(limit=data.limit)
    audit_tool_call(
        context,
        tool_name="get_recent_changes",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=recent_changes)


def _commit_detail(
    sha: str,
    summary: str,
    author: str,
    committed_at: str,
    is_merge: bool,
    commit_files: list[str],
    additions: int,
    deletions: int,
) -> dict[str, Any]:
    return {
        "sha": sha,
        "summary": sanitize_text(summary),
        "author": sanitize_text(author),
        "committed_at": committed_at,
        "is_merge": is_merge,
        "additions": additions,
        "deletions": deletions,
        "files_changed": len(commit_files),
    }


def _stash_commit_shas(brain: GitBrain) -> list[str] | None:
    if brain.repo is None:
        return []
    try:
        raw = brain._safe_git("stash", "list", "--format=%H")
    except (ValueError, GitCommandError):
        return None
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _stash_commit_details(brain: GitBrain, shas: list[str]) -> list[dict[str, Any]] | None:
    if not shas:
        return []
    args = ["log", "--no-walk=unsorted", "--numstat", "--format=%x00%H%n%s%n%an%n%cI%n%P%n", *shas]
    try:
        raw = brain._safe_git(*args)
    except (ValueError, GitCommandError):
        return None
    details = [_commit_detail(*entry) for entry in brain._parse_log_numstat(raw)]
    by_sha = {detail["sha"]: detail for detail in details}
    ordered = [by_sha[sha] for sha in shas if sha in by_sha]
    if len(ordered) != len(shas):
        return None
    return ordered


def _local_branches(brain: GitBrain) -> list[str]:
    if brain.repo is None:
        return []
    try:
        raw = brain._safe_git("for-each-ref", "--format=%(refname:short)", "refs/heads")
    except (ValueError, GitCommandError):
        return []
    return sorted(line.strip() for line in raw.splitlines() if line.strip())


def _work_summary_log(
    brain: GitBrain,
    *,
    limit: int,
    since: datetime | None,
    until: datetime | None,
    exclude_stash: bool,
) -> dict[str, Any] | None:
    args = ["log"]
    if exclude_stash:
        args.append("--exclude=refs/stash*")
    args.extend(["--all", "--numstat", "--format=%x00%H%n%s%n%an%n%cI%n%P%n", "-n", str(limit + 1)])
    if since is not None:
        args.append(f"--since={since.isoformat()}")
    if until is not None:
        args.append(f"--until={until.isoformat()}")
    try:
        raw = brain._safe_git(*args)
    except (ValueError, GitCommandError):
        return None
    parsed = brain._parse_log_numstat(raw)
    truncated = len(parsed) > limit
    parsed = parsed[:limit]
    files: set[str] = set()
    additions = deletions = merges = 0
    commits: list[dict[str, Any]] = []
    for entry in parsed:
        sha, summary, author, committed_at, is_merge, commit_files, commit_additions, commit_deletions = entry
        merges += int(is_merge)
        if not is_merge:
            files.update(commit_files)
            additions += commit_additions
            deletions += commit_deletions
        commits.append(
            _commit_detail(
                sha,
                summary,
                author,
                committed_at,
                is_merge,
                commit_files,
                commit_additions,
                commit_deletions,
            )
        )
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat() if until else None,
        "commit_count": len(parsed),
        "work_commit_count": len(parsed) - merges,
        "merge_commit_count": merges,
        "additions": additions,
        "deletions": deletions,
        "files_changed": len(files),
        "files": sorted(files),
        "commits": commits,
        "truncated": truncated,
    }


@handle_tool_errors
def get_work_summary_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = WorkSummaryInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    with git_time_budget(), GitBrain(context.project_path) as brain:
        stash_shas = _stash_commit_shas(brain)
        summary = None
        stash_exclusion_applied = True
        stash_exclusion_reason: str | None = None
        if stash_shas is None:
            stash_exclusion_applied = False
            stash_exclusion_reason = "stash_list_unavailable"
        elif stash_shas:
            summary = _work_summary_log(
                brain,
                limit=data.limit,
                since=data.since,
                until=data.until,
                exclude_stash=True,
            )
            if summary is None:
                stash_exclusion_applied = False
                stash_exclusion_reason = "exclusion_failed"
        if summary is None:
            summary = brain.get_work_summary(
                since=data.since,
                until=data.until,
                limit=data.limit,
            )
        if stash_shas is None:
            stash_commits: list[dict[str, Any]] = []
            stash_commit_count: int | None = None
        else:
            details = _stash_commit_details(brain, stash_shas)
            stash_commits = details if details is not None else []
            stash_commit_count = len(stash_commits) if details is not None else None
        summary["stash_commits"] = stash_commits
        summary["stash_commit_count"] = stash_commit_count
        summary["stash_exclusion_applied"] = stash_exclusion_applied
        summary["stash_exclusion_reason"] = stash_exclusion_reason
        summary["branches"] = _local_branches(brain)
    audit_tool_call(
        context,
        tool_name="get_work_summary",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=summary)


def _git_info_all(
    context: BrainContext,
    *,
    extra_kwargs: dict[str, Any],
    limit: int,
    include_diff: bool,
) -> ToolResult:
    with _git_info_batch_scope() as scope:
        ctx_result = get_git_context_impl(context, **extra_kwargs) if extra_kwargs else get_git_context_impl(context)
        if not ctx_result.ok:
            return ctx_result
        status_result = get_git_status_impl(context, **extra_kwargs) if extra_kwargs else get_git_status_impl(context)
        if not status_result.ok:
            return status_result
        changes_result = get_recent_changes_impl(context, limit=limit)
        if not changes_result.ok:
            return changes_result
        if scope.used:
            bound_session_id = bind_session_id(context, None)
            audit_tool_call(
                context,
                tool_name="git_info",
                tool_args={"info_type": "all", "limit": limit, "include_diff": include_diff},
                session_id=bound_session_id,
            )
        result: dict[str, Any] = {
            "context": ctx_result.data,
            "status": status_result.data,
            "changes": changes_result.data,
        }
        if include_diff:
            result["diff"] = ctx_result.data.get("diff", "")
    return ToolResult(ok=True, data=result)


def _git_info_single(
    context: BrainContext,
    *,
    info_type: str,
    extra_kwargs: dict[str, Any],
    paths: list[str] | None,
    limit: int,
    since: datetime | None,
    until: datetime | None,
) -> ToolResult:
    if info_type == "context":
        r = get_git_context_impl(context, **extra_kwargs) if extra_kwargs else get_git_context_impl(context)
        return ToolResult(ok=True, data={"context": r.data}) if r.ok else r
    if info_type == "status":
        r = get_git_status_impl(context, **extra_kwargs) if extra_kwargs else get_git_status_impl(context)
        return ToolResult(ok=True, data={"status": r.data}) if r.ok else r
    if info_type == "changes":
        r = get_recent_changes_impl(context, limit=limit)
        return ToolResult(ok=True, data={"changes": r.data}) if r.ok else r
    if info_type == "diff":
        r = get_git_diff_impl(context, paths=paths)
        return ToolResult(ok=True, data={"diff": r.data}) if r.ok else r
    if info_type == "work_summary":
        r = get_work_summary_impl(context, limit=limit, since=since, until=until)
        return ToolResult(ok=True, data={"work_summary": r.data}) if r.ok else r
    return ToolResult(ok=False, error=f"unknown info_type: {info_type}")


def _project_paths(context: BrainContext, paths: list[str] | None) -> list[str] | None:
    """Refuse paths outside the project; git would only answer with an empty result."""
    if paths is None:
        return None
    root = Path(context.project_path).resolve()
    checked = []
    for path in paths:
        if "\x00" not in path and Path(path).is_absolute() and Path(path).resolve().is_relative_to(root):
            path = Path(path).resolve().relative_to(root).as_posix()
        checked.append(validate_relative_project_path(path))
    return checked


@handle_tool_errors
def git_info_impl(
    context: BrainContext,
    *,
    info_type: str = "all",
    limit: int = 100,
    since: datetime | None = None,
    until: datetime | None = None,
    include_diff: bool = False,
    paths: list[str] | None = None,
) -> ToolResult:
    info_type_lower = _validate_info_type(info_type)
    paths = _project_paths(context, paths)
    extra_kwargs: dict[str, Any] = {}
    if include_diff:
        extra_kwargs["include_diff"] = include_diff
    if paths is not None:
        extra_kwargs["paths"] = paths

    if info_type_lower == "all":
        return _git_info_all(
            context,
            extra_kwargs=extra_kwargs,
            limit=limit,
            include_diff=include_diff,
        )
    return _git_info_single(
        context,
        info_type=info_type_lower,
        extra_kwargs=extra_kwargs,
        paths=paths,
        limit=limit,
        since=since,
        until=until,
    )


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def git_info(
        info_type: str = "all",
        limit: int = 100,
        since: datetime | None = None,
        until: datetime | None = None,
        include_diff: bool = False,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Retrieve git repository context, working tree status, recent changes, or diff.

        Consolidated tool replacing the previous `get_git_context`, `get_git_status`,
        and `get_recent_changes` tools. Use `info_type` to select what subset to return.

        "all" returns branch, remote, recent commits, working tree status, and staged/
        modified/untracked file lists in a single response. Use this when you need the
        full picture before making changes.

        Side effects: Read-only operation; queries git repository.

        Args:
            info_type: What git information to return:
                - "all": branch, remote, commits, and working tree status (default)
                - "context": branch name, remote URL, list of recent commits
                - "status": working tree status with staged/modified/untracked files
                - "changes": recent commits from the current branch
                - "diff": unified diff of working tree changes (staged + unstaged)
                - "work_summary": date-filtered commit/file/line summary across all branches
            limit: Max commits to return (default 100). Work summaries report
                ``truncated=true`` when more commits exist in the time window.
            since: Optional inclusive ISO timestamp for "work_summary".
            until: Optional inclusive ISO timestamp for "work_summary".
            include_diff: When true, include full diff text in "status", "context", or "all"
                (default False to prevent context-bombing).
            paths: Optional list of pathspecs to restrict the git operation to.

        Returns:
            Git information dict with keys depending on info_type. "all" returns
            branch, remote, commits, status, and changes data.
        """
        return git_info_impl(
            context,
            info_type=info_type,
            limit=limit,
            since=since,
            until=until,
            include_diff=include_diff,
            paths=paths,
        ).model_dump(mode="json")
