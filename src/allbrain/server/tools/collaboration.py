"""Domain module: multi-agent collaboration tools (locks, messaging, event waits, approvals)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import ConfigDict, Field

from allbrain.models.schemas import BaseInputModel, ToolResult, UserInputError
from allbrain.security.rate_limit import check_tool_rate
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import audit_tool_call, bind_session_id
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.storage.collab_repository import APPROVAL_ADVISORY_NOTE

logger = logging.getLogger(__name__)


class ClaimPathsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    paths: list[str] = Field(min_length=1, max_length=100)
    task_id: str | None = Field(default=None, min_length=1, max_length=255)
    reason: str | None = Field(default=None, max_length=1000)
    ttl_seconds: int = Field(default=300, ge=1, le=86400)


class ReleasePathsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    paths: list[str] | None = Field(default=None, max_length=100)
    lock_ids: list[str] | None = Field(default=None, max_length=100)


class ListLocksInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path_prefix: str | None = Field(default=None, max_length=512)


class SendMessageInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    to_agent: str = Field(min_length=1, max_length=255)
    body: str = Field(min_length=1, max_length=50_000)
    subject: str | None = Field(default=None, max_length=500)
    channel: str = Field(default="direct", min_length=1, max_length=100)
    thread_id: str | None = Field(default=None, min_length=1, max_length=255)
    task_id: str | None = Field(default=None, min_length=1, max_length=255)
    requires_ack: bool = False


class ReadInboxInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    unread_only: bool = False
    channel: str | None = Field(default=None, min_length=1, max_length=100)
    thread_id: str | None = Field(default=None, min_length=1, max_length=255)
    limit: int = Field(default=50, ge=1, le=500)
    mark_read: bool = False


class AckMessageInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: str = Field(min_length=1, max_length=255)


class WaitForEventsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    since_position: int | None = Field(default=None, ge=0)
    types: list[str] | None = Field(default=None, max_length=100)
    task_id: str | None = Field(default=None, min_length=1, max_length=255)
    timeout_seconds: float | int = Field(default=5.0, ge=0.0, le=30.0)


class RequestApprovalInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1, max_length=255)
    summary: str = Field(min_length=1, max_length=5000)
    task_id: str | None = Field(default=None, min_length=1, max_length=255)
    details: dict[str, Any] | None = None


class ResolveApprovalInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    approval_id: str = Field(min_length=1, max_length=255)
    decision: Literal["approved", "rejected"]
    comment: str | None = Field(default=None, max_length=5000)


class ListApprovalsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["pending", "approved", "rejected"] | None = "pending"
    limit: int = Field(default=50, ge=1, le=500)


@handle_tool_errors
def claim_paths_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Acquire advisory locks on file or directory path patterns for the active agent."""
    check_tool_rate("claim_paths")
    data = ClaimPathsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    result = context.repository.collab.claim_paths(
        context.project_path,
        paths=data.paths,
        owner_agent=context.agent_name,
        task_id=data.task_id,
        reason=data.reason,
        ttl_seconds=data.ttl_seconds,
    )
    audit_tool_call(
        context,
        tool_name="claim_paths",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def release_paths_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Release active path locks held by the current agent."""
    check_tool_rate("release_paths")
    data = ReleasePathsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    result = context.repository.collab.release_paths(
        context.project_path,
        owner_agent=context.agent_name,
        paths=data.paths,
        lock_ids=data.lock_ids,
    )
    audit_tool_call(
        context,
        tool_name="release_paths",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def list_locks_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """List currently active path locks for the bound project."""
    check_tool_rate("list_locks")
    data = ListLocksInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    locks = context.repository.collab.list_active_locks(
        context.project_path,
        path_prefix=data.path_prefix,
    )
    audit_tool_call(
        context,
        tool_name="list_locks",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data={"locks": locks, "count": len(locks)})


@handle_tool_errors
def send_message_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Send a direct or broadcast message to another agent inbox."""
    check_tool_rate("send_message")
    data = SendMessageInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    message = context.repository.collab.send_message(
        context.project_path,
        from_agent=context.agent_name,
        to_agent=data.to_agent,
        body=data.body,
        subject=data.subject,
        channel=data.channel,
        thread_id=data.thread_id,
        task_id=data.task_id,
        requires_ack=data.requires_ack,
    )
    audit_tool_call(
        context,
        tool_name="send_message",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=message)


@handle_tool_errors
def read_inbox_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Read messages addressed to the current agent or broadcast to '*'."""
    check_tool_rate("read_inbox")
    data = ReadInboxInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    messages = context.repository.collab.read_inbox(
        context.project_path,
        agent_id=context.agent_name,
        unread_only=data.unread_only,
        channel=data.channel,
        thread_id=data.thread_id,
        limit=data.limit,
        mark_read=data.mark_read,
    )
    audit_tool_call(
        context,
        tool_name="read_inbox",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data={"messages": messages, "count": len(messages)})


@handle_tool_errors
def ack_message_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Acknowledge receipt of an inbox message for the active agent."""
    check_tool_rate("ack_message")
    data = AckMessageInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    acked = context.repository.collab.ack_message(
        context.project_path,
        message_id=data.message_id,
        agent_id=context.agent_name,
    )
    if acked is None:
        raise UserInputError(f"message '{data.message_id}' not found for agent '{context.agent_name}'")
    audit_tool_call(
        context,
        tool_name="ack_message",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=acked)


@handle_tool_errors
def wait_for_events_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Wait up to timeout_seconds for visible project events after since_position."""
    check_tool_rate("wait_for_events")
    data = WaitForEventsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    result = context.repository.collab.wait_for_events(
        context.project_path,
        since_position=data.since_position,
        types=data.types,
        task_id=data.task_id,
        timeout_seconds=float(data.timeout_seconds),
        sanitize=False,
    )
    audit_tool_call(
        context,
        tool_name="wait_for_events",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


@handle_tool_errors
def request_approval_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Create an advisory pending human approval checkpoint for a sensitive action."""
    check_tool_rate("request_approval")
    data = RequestApprovalInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    approval = context.repository.collab.create_approval(
        context.project_path,
        requested_by=context.agent_name,
        action=data.action,
        summary=data.summary,
        task_id=data.task_id,
        details=data.details,
    )
    audit_tool_call(
        context,
        tool_name="request_approval",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=approval)


@handle_tool_errors
def resolve_approval_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Resolve an advisory pending approval checkpoint."""
    check_tool_rate("resolve_approval")
    data = ResolveApprovalInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    resolved = context.repository.collab.resolve_approval(
        context.project_path,
        approval_id=data.approval_id,
        decision=data.decision,
        decided_by=context.agent_name,
        comment=data.comment,
    )
    if resolved is None:
        raise UserInputError(f"approval '{data.approval_id}' not found")
    audit_tool_call(
        context,
        tool_name="resolve_approval",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=resolved)


@handle_tool_errors
def list_approvals_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """List advisory approval checkpoints for the bound project."""
    check_tool_rate("list_approvals")
    data = ListApprovalsInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    approvals = context.repository.collab.list_approvals(
        context.project_path,
        status=data.status,
        limit=data.limit,
    )
    audit_tool_call(
        context,
        tool_name="list_approvals",
        tool_args=data.model_dump(mode="json"),
        session_id=bound_session_id,
    )
    return ToolResult(
        ok=True,
        data={
            "approvals": approvals,
            "count": len(approvals),
            "enforced": False,
            "note": APPROVAL_ADVISORY_NOTE,
        },
    )


def _register_lock_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def claim_paths(
        paths: list[str],
        task_id: str | None = None,
        reason: str | None = None,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        """Claim advisory locks on files or path globs to prevent concurrent edit conflicts."""
        return claim_paths_impl(
            context,
            paths=paths,
            task_id=task_id,
            reason=reason,
            ttl_seconds=ttl_seconds,
        ).model_dump(mode="json")

    @mcp.tool
    def release_paths(
        paths: list[str] | None = None,
        lock_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Release advisory path locks owned by the current agent.

        ``skipped`` lists every requested path or lock id that was not released, with a reason:
        ``not_found_or_expired``, ``held_by_other_agent`` (plus ``held_by``) or ``does_not_match_both``.
        """
        return release_paths_impl(context, paths=paths, lock_ids=lock_ids).model_dump(mode="json")

    @mcp.tool
    def list_locks(path_prefix: str | None = None) -> dict[str, Any]:
        """List active advisory path locks for the current project."""
        return list_locks_impl(context, path_prefix=path_prefix).model_dump(mode="json")


def _register_messaging_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def send_message(
        to_agent: str,
        body: str,
        subject: str | None = None,
        channel: str = "direct",
        thread_id: str | None = None,
        task_id: str | None = None,
        requires_ack: bool = False,
    ) -> dict[str, Any]:
        """Send a message to a peer agent inbox (or '*' to broadcast)."""
        return send_message_impl(
            context,
            to_agent=to_agent,
            body=body,
            subject=subject,
            channel=channel,
            thread_id=thread_id,
            task_id=task_id,
            requires_ack=requires_ack,
        ).model_dump(mode="json")

    @mcp.tool
    def read_inbox(
        unread_only: bool = False,
        channel: str | None = None,
        thread_id: str | None = None,
        limit: int = 50,
        mark_read: bool = False,
    ) -> dict[str, Any]:
        """Read messages sent to the current agent or broadcast channel."""
        return read_inbox_impl(
            context,
            unread_only=unread_only,
            channel=channel,
            thread_id=thread_id,
            limit=limit,
            mark_read=mark_read,
        ).model_dump(mode="json")

    @mcp.tool
    def ack_message(message_id: str) -> dict[str, Any]:
        """Acknowledge receipt of an inbox message."""
        return ack_message_impl(context, message_id=message_id).model_dump(mode="json")

    @mcp.tool
    def wait_for_events(
        since_position: int | None = None,
        types: list[str] | None = None,
        task_id: str | None = None,
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Wait for new visible project events after since_position up to timeout_seconds."""
        return wait_for_events_impl(
            context,
            since_position=since_position,
            types=types,
            task_id=task_id,
            timeout_seconds=timeout_seconds,
        ).model_dump(mode="json")


def _register_approval_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def request_approval(
        action: str,
        summary: str,
        task_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create an advisory approval checkpoint before executing a sensitive action.

        A human can decide it in the dashboard; any agent other than the requester can
        also decide it through ``resolve_approval``, so it does not prove a human agreed
        and its decision is not enforced by AllBrain.
        """
        return request_approval_impl(
            context,
            action=action,
            summary=summary,
            task_id=task_id,
            details=details,
        ).model_dump(mode="json")

    @mcp.tool
    def resolve_approval(
        approval_id: str,
        decision: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """Approve or reject an advisory approval checkpoint another agent requested."""
        return resolve_approval_impl(
            context,
            approval_id=approval_id,
            decision=decision,
            comment=comment,
        ).model_dump(mode="json")

    @mcp.tool
    def list_approvals(
        status: str | None = "pending",
        limit: int = 50,
    ) -> dict[str, Any]:
        """List advisory approval checkpoints filtered by status. Decisions are not enforced."""
        return list_approvals_impl(context, status=status, limit=limit).model_dump(mode="json")


def register_tools(mcp, context: BrainContext) -> None:
    """Register all multi-agent collaboration MCP tools."""
    _register_lock_tools(mcp, context)
    _register_messaging_tools(mcp, context)
    _register_approval_tools(mcp, context)
