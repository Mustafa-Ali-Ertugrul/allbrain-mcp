"""Domain module: git."""

from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.models.schemas import (
    GitContextInput,
    RecentChangesInput,
    ToolResult,
    UserInputError,
    WorkSummaryInput,
)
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


@handle_tool_errors
def get_work_summary_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = WorkSummaryInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    with GitBrain(context.project_path) as brain:
        summary = brain.get_work_summary(
            since=data.since,
            until=data.until,
            limit=data.limit,
        )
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
            until: Optional exclusive ISO timestamp for "work_summary".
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
