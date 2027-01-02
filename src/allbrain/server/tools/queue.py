from __future__ import annotations

from typing import Any, Self

from pydantic import ConfigDict, Field, model_validator

from allbrain.models.schemas import (
    BaseInputModel,
    ClaimTaskInput,
    PreviewClaimableTasksInput,
    ToolResult,
    UserInputError,
)
from allbrain.security.rate_limit import check_tool_rate
from allbrain.security.redaction import sanitize_text
from allbrain.server.context import BrainContext
from allbrain.server.queueing import QueueCoordinator
from allbrain.server.tools.decorators import handle_tool_errors

_CLIENT_QUEUE_ERRORS = (
    "queue item not found",
    "invalid or expired lease",
    "lease has expired",
    "lease_ttl_seconds must be",
    "No active session is available",
    "project does not exist",
)


class _HeldLeaseInput(BaseInputModel):
    """Names a claimed queue item by its ids or, when this session holds one lease for it, by its task."""

    model_config = ConfigDict(extra="forbid", strict=True)

    queue_item_id: str | None = Field(default=None, min_length=1, max_length=255)
    lease_id: str | None = Field(default=None, min_length=1, max_length=255)
    task_id: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def check_reference(self) -> Self:
        ids = [self.queue_item_id, self.lease_id]
        if None in ids and (ids != [None, None] or self.task_id is None):
            raise UserInputError("give queue_item_id and lease_id, or task_id alone")
        return self


class RenewTaskLeaseInput(_HeldLeaseInput):
    lease_ttl_seconds: int = Field(default=120, ge=30, le=3600)


class CompleteTaskInput(_HeldLeaseInput):
    output: str = Field(max_length=100_000)
    artifacts: list[str] | None = Field(default=None, max_length=100)


class FailTaskInput(_HeldLeaseInput):
    reason: str = Field(max_length=10_000)
    requeue: bool = True


class _UnclaimedToolResult(ToolResult):
    """Answer of ``claim_task`` when nothing was claimed: ``data`` stays null and ``reason`` says why."""

    reason: dict[str, Any]


def _run(context: BrainContext, operation, **kwargs: Any) -> ToolResult:
    context.ensure_active_session()
    try:
        return ToolResult(ok=True, data=operation(**kwargs))
    except UserInputError:
        raise
    except ValueError as exc:
        msg = str(exc)
        if any(prefix in msg for prefix in _CLIENT_QUEUE_ERRORS):
            raise UserInputError(msg) from exc
        raise


@handle_tool_errors
def claim_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Claim a task from the distributed queue with validation and rate limiting."""
    check_tool_rate("claim_task")
    data = ClaimTaskInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    result = _run(
        context,
        coordinator.claim_with_reason,
        agent_id=context.agent_name,
        server_instance_id=context.server_instance_id,
        task_id=data.task_id,
        workflow_id=data.workflow_id,
        lease_ttl_seconds=data.lease_ttl_seconds,
        include_shared_pool=data.include_shared_pool,
        rescue_expired=data.rescue_expired,
        record_start=True,
    )
    claimed, reason = result.data
    return ToolResult(ok=True, data=claimed) if reason is None else _UnclaimedToolResult(ok=True, reason=reason)


@handle_tool_errors
def renew_task_lease_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Extend the lease on a claimed queue item with validation and rate limiting."""
    check_tool_rate("renew_task_lease")
    data = RenewTaskLeaseInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    return _run(
        context,
        coordinator.renew,
        queue_item_id=data.queue_item_id,
        lease_id=data.lease_id,
        task_id=data.task_id,
        server_instance_id=context.server_instance_id,
        lease_ttl_seconds=data.lease_ttl_seconds,
    )


@handle_tool_errors
def complete_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Mark a claimed queue item as completed with sanitized output/artifacts."""
    check_tool_rate("complete_task")
    data = CompleteTaskInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    return _run(
        context,
        coordinator.complete,
        queue_item_id=data.queue_item_id,
        lease_id=data.lease_id,
        task_id=data.task_id,
        server_instance_id=context.server_instance_id,
        output=sanitize_text(data.output),
        artifacts=[sanitize_text(item) for item in data.artifacts or []],
    )


@handle_tool_errors
def fail_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Mark a claimed queue item as failed with sanitized reason."""
    check_tool_rate("fail_task")
    data = FailTaskInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    return _run(
        context,
        coordinator.fail,
        queue_item_id=data.queue_item_id,
        lease_id=data.lease_id,
        task_id=data.task_id,
        server_instance_id=context.server_instance_id,
        reason=sanitize_text(data.reason),
        requeue=data.requeue,
    )


def _register_claim_task_tool(mcp, context: BrainContext) -> None:
    @mcp.tool
    def claim_task(
        task_id: str | None = None,
        workflow_id: str | None = None,
        lease_ttl_seconds: int = 120,
        include_shared_pool: bool = True,
        rescue_expired: bool = True,
    ) -> dict[str, Any]:
        """Claim a task from the distributed queue for exclusive processing.

        Use this in worker/actor patterns where multiple agents compete for tasks.
        Only one agent can successfully claim a given queue_item at a time.

        When task_id is provided the match is exact: only that task (within the
        caller's project) is considered, an expired lease on exactly that task is
        rescued when rescue_expired is true (no other task's lease is touched),
        and there is no fallback to any other task. Without task_id the legacy
        pool claim is preserved, with expired-lease recovery limited to the
        caller's project.

        Side effects: Creates TASK_STARTED/lease events in the event log.

        Args:
            task_id: Optional exact task ID to claim (no fallback when provided).
            workflow_id: Optional workflow ID to claim a task for (allows scoping).
            lease_ttl_seconds: Lease duration in seconds (default 120).
            include_shared_pool: Also consider shared-pool items with agent_id="any".
            rescue_expired: Rescue items whose lease expired from other workers; a deliberate
                requeue stays with its owner.

        Returns:
            Claim result with queue_item_id, lease_id, and task details, or None
            when no eligible task is available. In that case ``reason`` next to
            ``data`` has a ``code`` (for example leased, assigned_to_other_agent,
            waiting_for_dependencies, unknown_task) and a ``message``.
        """
        return claim_task_impl(
            context,
            task_id=task_id,
            workflow_id=workflow_id,
            lease_ttl_seconds=lease_ttl_seconds,
            include_shared_pool=include_shared_pool,
            rescue_expired=rescue_expired,
        ).model_dump(mode="json")


def _register_preview_tool(mcp, context: BrainContext) -> None:
    @mcp.tool(annotations={"readOnlyHint": True})
    def preview_claimable_tasks(
        workflow_id: str | None = None,
        include_shared_pool: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Read-only preview of claimable queue items without acquiring a lease.

        No lease is acquired, no expired-lease recovery runs, and no domain
        events are written. Items whose lease expired are still recorded as
        ``leased`` and therefore do not appear here; they become claimable only
        after a regular ``claim`` recovers them (the preview reflects committed
        state, not a post-recovery state). Eligibility and ordering are shared
        with ``claim_task`` and limited to the caller's project; queue rows
        without a proven project scope are never shown.

        Session/audit exception: like every tool, this call ensures an active
        session exists, which may create a session record — the only write it
        can cause. No queue, lease, or task events are produced.

        Args:
            workflow_id: Optional workflow ID to scope the preview.
            include_shared_pool: Also consider shared-pool items with agent_id="any".
            limit: Maximum number of items to return (default 50, max 500).

        Returns:
            ``{"items": [...], "count": n}`` with claimable task previews.
        """
        return preview_claimable_tasks_impl(
            context,
            workflow_id=workflow_id,
            include_shared_pool=include_shared_pool,
            limit=limit,
        ).model_dump(mode="json")


def register_tools(mcp, context: BrainContext) -> None:
    _register_claim_task_tool(mcp, context)
    _register_preview_tool(mcp, context)

    @mcp.tool
    def renew_task_lease(
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        lease_ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        """Extend the lease on a claimed task to prevent automatic release.

        Use this when a task is taking longer than expected. Call periodically
        during long-running operations to keep the task "claimed" by your agent.

        Side effects: Updates the lease expiry timestamp for the queue item.

        Args:
            queue_item_id: ID of the queue item to renew.
            lease_id: Current lease ID (obtained from claim_task).
            task_id: Enough on its own when this session holds one lease for the task.
            lease_ttl_seconds: Extended lease duration (default 120).

        Returns:
            Updated lease information with new expiry timestamp.
        """
        return renew_task_lease_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            task_id=task_id,
            lease_ttl_seconds=lease_ttl_seconds,
        ).model_dump(mode="json")

    @mcp.tool
    def complete_task(
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        output: str,
        artifacts: list[str] | None = None,
    ) -> dict[str, Any]:
        """Mark a claimed task as completed with output and optional artifacts.

        Use this to finalize a task after successful completion. This is the final
        step in the worker pattern: claim -> process -> complete.

        Side effects: Creates a TASK_COMPLETED event, releases the lease, and
        makes the task unavailable for other workers. Output is sanitized for safety.

        Args:
            queue_item_id: ID of the queue item to complete.
            lease_id: Current lease ID (must match the claiming agent).
            task_id: Enough on its own when this session holds one lease for the task.
            output: Task output/result string (will be sanitized for safety).
            artifacts: Optional list of artifact file paths produced by the task.

        Returns:
            The completed queue item (queue_item_id, task_id, state, attempts).
        """
        return complete_task_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            task_id=task_id,
            output=output,
            artifacts=artifacts,
        ).model_dump(mode="json")

    @mcp.tool
    def fail_task(
        *,
        queue_item_id: str | None = None,
        lease_id: str | None = None,
        task_id: str | None = None,
        reason: str,
        requeue: bool = True,
    ) -> dict[str, Any]:
        """Mark a claimed task as failed with a reason, optionally requeuing it.

        Use this when a task cannot be completed due to errors, timeouts, or
        unexpected conditions. If requeue=True, the task returns to the queue
        for its owner (or the shared pool) to retry; another agent can rescue it
        only after its lease expires. Rows requeued by a 1.2.x server have no
        owner mark and can still be taken by another agent.

        Side effects: Creates a TASK_FAILED event in the event log. If requeue=True,
        the task becomes available to its owner again. Output is sanitized for safety.

        Args:
            queue_item_id: ID of the queue item to fail.
            lease_id: Current lease ID (must match the claiming agent).
            task_id: Enough on its own when this session holds one lease for the task.
            reason: Failure reason description (will be sanitized; helpful for debugging).
            requeue: Whether to make the task available for other workers (default True).
                Set to False for permanent failure/cancellation.

        Returns:
            The queue item after the failure; ``state`` is "queued" when it was requeued.
        """
        return fail_task_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            task_id=task_id,
            reason=reason,
            requeue=requeue,
        ).model_dump(mode="json")


@handle_tool_errors
def preview_claimable_tasks_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Read-only preview of claimable queue items: no lease, no recovery."""
    data = PreviewClaimableTasksInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    return _run(
        context,
        coordinator.preview_claimable_tasks,
        agent_id=context.agent_name,
        workflow_id=data.workflow_id,
        include_shared_pool=data.include_shared_pool,
        limit=data.limit,
    )
