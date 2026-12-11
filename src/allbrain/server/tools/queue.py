from __future__ import annotations

from typing import Any

from pydantic import ConfigDict, Field

from allbrain.events import EventType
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


class RenewTaskLeaseInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    queue_item_id: str = Field(min_length=1, max_length=255)
    lease_id: str = Field(min_length=1, max_length=255)
    lease_ttl_seconds: int = Field(default=120, ge=30, le=3600)


class CompleteTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    queue_item_id: str = Field(min_length=1, max_length=255)
    lease_id: str = Field(min_length=1, max_length=255)
    output: str = Field(max_length=100_000)
    artifacts: list[str] | None = Field(default=None, max_length=100)


class FailTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    queue_item_id: str = Field(min_length=1, max_length=255)
    lease_id: str = Field(min_length=1, max_length=255)
    reason: str = Field(max_length=10_000)
    requeue: bool = True


def _run(context: BrainContext, operation, **kwargs: Any) -> ToolResult:
    context.ensure_active_session()
    try:
        return ToolResult(ok=True, data=operation(**kwargs))
    except ValueError as exc:
        msg = str(exc)
        if any(prefix in msg for prefix in _CLIENT_QUEUE_ERRORS):
            raise UserInputError(msg) from exc
        raise


@handle_tool_errors
@handle_tool_errors
@handle_tool_errors
@handle_tool_errors
@handle_tool_errors
def claim_task_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Claim a task from the distributed queue with validation and rate limiting."""
    check_tool_rate("claim_task")
    data = ClaimTaskInput.model_validate(kwargs)
    coordinator = QueueCoordinator(context)
    result = _run(
        context,
        coordinator.claim,
        agent_id=context.agent_name,
        server_instance_id=context.server_instance_id,
        task_id=data.task_id,
        workflow_id=data.workflow_id,
        lease_ttl_seconds=data.lease_ttl_seconds,
        include_shared_pool=data.include_shared_pool,
        rescue_expired=data.rescue_expired,
    )
    claimed = result.data
    session_id = context.active_session_id
    if isinstance(claimed, dict) and session_id is not None:
        node = (claimed.get("payload") or {}).get("node") if isinstance(claimed.get("payload"), dict) else None
        goal = node.get("goal") if isinstance(node, dict) else None
        started_payload: dict[str, Any] = {
            "task_id": claimed["task_id"],
            "agent_id": context.agent_name,
            "queue_item_id": claimed["queue_item_id"],
            "lease_id": claimed["lease_id"],
        }
        if isinstance(goal, str) and goal:
            started_payload["goal"] = goal
        try:
            context.repository.append_event(
                project_path=context.project_path,
                session_id=session_id,
                type=EventType.TASK_STARTED.value,
                source="queue",
                agent_id=context.agent_name,
                task_hint=goal if isinstance(goal, str) and goal else claimed["task_id"],
                payload=started_payload,
            )
        except Exception:
            coordinator.release(
                queue_item_id=claimed["queue_item_id"],
                lease_id=claimed["lease_id"],
                server_instance_id=context.server_instance_id,
            )
            raise
    return result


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
            rescue_expired: Rescue expired/requeued items from other workers.

        Returns:
            Claim result with queue_item_id, lease_id, and task details, or None
            when no eligible task is available.
        """
        return claim_task_impl(
            context,
            task_id=task_id,
            workflow_id=workflow_id,
            lease_ttl_seconds=lease_ttl_seconds,
            include_shared_pool=include_shared_pool,
            rescue_expired=rescue_expired,
        ).model_dump(mode="json")


def register_tools(mcp, context: BrainContext) -> None:
    _register_claim_task_tool(mcp, context)

    @mcp.tool
    def renew_task_lease(queue_item_id: str, lease_id: str, lease_ttl_seconds: int = 120) -> dict[str, Any]:
        """Extend the lease on a claimed task to prevent automatic release.

        Use this when a task is taking longer than expected. Call periodically
        during long-running operations to keep the task "claimed" by your agent.

        Side effects: Updates the lease expiry timestamp for the queue item.

        Args:
            queue_item_id: ID of the queue item to renew.
            lease_id: Current lease ID (obtained from claim_task).
            lease_ttl_seconds: Extended lease duration (default 120).

        Returns:
            Updated lease information with new expiry timestamp.
        """
        return renew_task_lease_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            lease_ttl_seconds=lease_ttl_seconds,
        ).model_dump(mode="json")

    @mcp.tool
    def complete_task(
        queue_item_id: str, lease_id: str, output: str, artifacts: list[str] | None = None
    ) -> dict[str, Any]:
        """Mark a claimed task as completed with output and optional artifacts.

        Use this to finalize a task after successful completion. This is the final
        step in the worker pattern: claim -> process -> complete.

        Side effects: Creates a TASK_COMPLETED event, releases the lease, and
        makes the task unavailable for other workers. Output is sanitized for safety.

        Args:
            queue_item_id: ID of the queue item to complete.
            lease_id: Current lease ID (must match the claiming agent).
            output: Task output/result string (will be sanitized for safety).
            artifacts: Optional list of artifact file paths produced by the task.

        Returns:
            Completion confirmation with task_id, output, and artifacts list.
        """
        return complete_task_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            output=output,
            artifacts=artifacts,
        ).model_dump(mode="json")

    @mcp.tool
    def fail_task(queue_item_id: str, lease_id: str, reason: str, requeue: bool = True) -> dict[str, Any]:
        """Mark a claimed task as failed with a reason, optionally requeuing it.

        Use this when a task cannot be completed due to errors, timeouts, or
        unexpected conditions. If requeue=True, the task returns to the queue
        for another worker to attempt.

        Side effects: Creates a TASK_FAILED event in the event log. If requeue=True,
        the task becomes available for other workers. Output is sanitized for safety.

        Args:
            queue_item_id: ID of the queue item to fail.
            lease_id: Current lease ID (must match the claiming agent).
            reason: Failure reason description (will be sanitized; helpful for debugging).
            requeue: Whether to make the task available for other workers (default True).
                Set to False for permanent failure/cancellation.

        Returns:
            Failure confirmation with task_id, reason, and requeue status.
        """
        return fail_task_impl(
            context,
            queue_item_id=queue_item_id,
            lease_id=lease_id,
            reason=reason,
            requeue=requeue,
        ).model_dump(mode="json")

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
