from __future__ import annotations

import json
import os
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.types import TextContent
from pydantic import ValidationError

from allbrain_sdk.errors import AllBrainProtocolError, AllBrainToolError
from allbrain_sdk.models import (
    AllBrainConfig,
    AssignTaskResult,
    ConflictResult,
    ContextPackResult,
    CreateTaskResult,
    DecisionPipelineResult,
    EventRecord,
    PromptDescriptor,
    PromptMessage,
    PromptResult,
    ResourceDescriptor,
    ResourceRead,
    ResourceTemplateDescriptor,
    ResumeProjectResult,
    TaskGraphResult,
    ToolEnvelope,
    ToolProfile,
)


def _template_uri(item: Any) -> Any:
    """Resource template URI across MCP naming variants (``uriTemplate`` / ``uri_template``)."""
    value = getattr(item, "uriTemplate", None)
    return value if value is not None else getattr(item, "uri_template", "")


class AllBrainClient:
    """Typed async facade over an AllBrain MCP stdio process.

    ``tool_profile`` defaults to ``"core"``, a narrow profile that
    intentionally excludes queue lifecycle tools
    (``claim_task``, ``preview_claimable_tasks``, ``renew_task_lease``,
    ``fail_task``, ...).  Use ``tool_profile="coding"`` or
    ``tool_profile="full"`` when the agent needs queue operations; the
    default ``"core"`` contract is not changed by this.
    """

    def __init__(
        self,
        *,
        project: str | Path = ".",
        agent: str,
        db_path: str | Path | None = None,
        command: str = "uv",
        server_cwd: str | Path | None = None,
        tool_profile: ToolProfile = "core",
        timeout_seconds: float = 120.0,
    ) -> None:
        self.config = AllBrainConfig(
            project=Path(project),
            agent=agent,
            db_path=Path(db_path) if db_path is not None else None,
            command=command,
            server_cwd=Path(server_cwd) if server_cwd is not None else None,
            tool_profile=tool_profile,
            timeout_seconds=timeout_seconds,
        )
        self._client: Client | None = None

    async def __aenter__(self) -> Self:
        return await self.connect()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.__aexit__(exc_type, exc_value, traceback)

    async def connect(self) -> Self:
        if self._client is not None:
            return self
        args = [
            "run",
            "allbrain",
            "start",
            "--project",
            str(self.config.project),
            "--agent",
            self.config.agent,
            "--tool-profile",
            self.config.tool_profile,
        ]
        if self.config.db_path is not None:
            args.extend(["--db-path", str(self.config.db_path)])
        # MCP hands a server only a few basic variables; without this one the setting has no effect.
        roots = os.environ.get("ALLBRAIN_ALLOWED_PROJECT_ROOTS")
        transport = StdioTransport(
            self.config.command,
            args,
            env={"ALLBRAIN_ALLOWED_PROJECT_ROOTS": roots} if roots else None,
            cwd=str(self.config.server_cwd) if self.config.server_cwd is not None else None,
        )
        client = Client(transport, timeout=self.config.timeout_seconds)
        await client.__aenter__()
        self._client = client
        return self

    async def close(self) -> None:
        await self.__aexit__(None, None, None)

    async def save_event(
        self,
        event_type: str,
        data: dict[str, Any],
        **metadata: Any,
    ) -> EventRecord:
        arguments = {"type": event_type, "payload": data}
        arguments.update({key: value for key, value in metadata.items() if value is not None})
        payload = await self._call("save_event", arguments)
        return EventRecord.model_validate(payload)

    async def list_events_page(
        self,
        *,
        session_id: int | None = None,
        event_type: str | None = None,
        agent_id: str | None = None,
        branch: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        summary: bool = False,
        include_quarantined: bool = False,
        order: str = "asc",
    ) -> dict[str, Any]:
        """Return the raw ``list_events`` page (events plus pagination metadata)."""
        arguments: dict[str, Any] = {"limit": limit}
        optional: dict[str, Any] = {
            "session_id": session_id,
            "type": event_type,
            "agent_id": agent_id,
            "branch": branch,
            "since": since,
            "until": until,
            "cursor": cursor,
        }
        arguments.update({key: value for key, value in optional.items() if value is not None})
        if summary:
            arguments["summary"] = True
        if include_quarantined:
            arguments["include_quarantined"] = True
        if order != "asc":
            arguments["order"] = order
        payload = await self._call("list_events", arguments)
        if isinstance(payload, dict):
            return payload
        return {"events": list(payload)}

    async def list_events(
        self,
        *,
        session_id: int | None = None,
        event_type: str | None = None,
        agent_id: str | None = None,
        branch: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
        summary: bool = False,
        include_quarantined: bool = False,
        order: str = "asc",
    ) -> list[EventRecord]:
        page = await self.list_events_page(
            session_id=session_id,
            event_type=event_type,
            agent_id=agent_id,
            branch=branch,
            since=since,
            until=until,
            limit=limit,
            cursor=cursor,
            summary=summary,
            include_quarantined=include_quarantined,
            order=order,
        )
        return [EventRecord.model_validate(item) for item in page.get("events", [])]

    async def save_events(self, events: list[dict[str, Any]], batch_key: str | None = None) -> dict[str, Any]:
        """Atomically append 1-100 events (each item accepts ``save_event`` fields).

        ``batch_key`` is an optional, typed, bounded, opaque idempotency key at
        batch level. When provided, the same project plus the same trusted
        agent plus the same key plus the same canonical ordered request is
        written exactly once: a retry replays the original event IDs and order
        with no duplicate writes. The same key with a different request is
        rejected and writes nothing. Omit ``batch_key`` for legacy
        non-idempotent batches; retries are not idempotent then.
        """
        arguments: dict[str, Any] = {"events": events}
        if batch_key is not None:
            arguments["batch_key"] = batch_key
        return dict(await self._call("save_events", arguments))

    async def list_quarantined_memories(self, *, scope: str = "project", limit: int = 50) -> dict[str, Any]:
        """List quarantined durable memories for security review.

        Quarantined memories are excluded from normal retrieve/context until
        explicitly promoted through ``promote_memory``.

        Args:
            scope: Memory scope to search ("project", "global", or "all").
            limit: Maximum number of quarantined memories to return (1-100).

        Returns:
            ``{"memories": [...], "count": n}`` for the reviewable set.
        """
        return dict(await self._call("list_quarantined_memories", {"scope": scope, "limit": limit}))

    async def promote_memory(self, memory_id: str) -> dict[str, Any]:
        """Promote a quarantined durable memory back to active status.

        The memory must be quarantined and in scope. Self-promotion is not
        allowed: the calling agent cannot promote a memory it created.

        Returns:
            The updated memory record.
        """
        return dict(await self._call("promote_memory", {"memory_id": memory_id}))

    async def review_quarantined(self, *, limit: int = 50) -> dict[str, Any]:
        """List events that were quarantined for prompt injection detection.

        Returns events whose payload triggered prompt injection patterns.
        These are stored but excluded from default ``list_events`` output.

        Args:
            limit: Maximum number of quarantined events to return (1-100).

        Returns:
            A list of quarantined event records with their quarantine status.
        """
        return await self._call("review_quarantined", {"limit": limit})

    async def promote_event(self, event_id: str) -> dict[str, Any]:
        """Promote a quarantined event by appending a quarantine_lifted event.

        This does NOT mutate the original event. Instead, a new
        ``quarantine_lifted`` event is appended to the event log with
        ``caused_by`` pointing to the quarantined event. After promotion, the
        event reappears in default ``list_events`` output.

        Returns:
            The created quarantine_lifted event record.
        """
        return dict(await self._call("promote_event", {"event_id": event_id}))

    async def retrieve_memory(
        self,
        query: str,
        *,
        scope: str = "project",
        kind: str | None = None,
        file_path: str | None = None,
        since: str | None = None,
        top_k: int = 5,
        limit: int = 500,
        all_projects: bool = False,
        include_embeddings: bool = False,
        include_superseded: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "query": query,
            "scope": scope,
            "top_k": top_k,
            "limit": limit,
            "all_projects": all_projects,
            "include_embeddings": include_embeddings,
            "include_superseded": include_superseded,
        }
        if kind is not None:
            arguments["kind"] = kind
        if file_path is not None:
            arguments["file_path"] = file_path
        if since is not None:
            arguments["since"] = since
        return dict(await self._call("retrieve_memory", arguments))

    async def git_info(
        self,
        *,
        info_type: str = "context",
        limit: int = 20,
        since: str | None = None,
        until: str | None = None,
        include_diff: bool = False,
        paths: list[str] | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "info_type": info_type,
            "limit": limit,
            "include_diff": include_diff,
        }
        if since is not None:
            arguments["since"] = since
        if until is not None:
            arguments["until"] = until
        if paths is not None:
            arguments["paths"] = paths
        return dict(await self._call("git_info", arguments))

    async def resume_with_intent(
        self,
        *,
        limit: int = 5000,
        include_git: bool = True,
        use_snapshot: bool = True,
        detail: str = "slim",
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "limit": limit,
            "include_git": include_git,
            "use_snapshot": use_snapshot,
            "detail": detail,
        }
        return dict(await self._call("resume_with_intent", arguments))

    async def orchestrate_project(
        self,
        *,
        limit: int = 200,
        include_git: bool = True,
        detail: str = "slim",
    ) -> dict[str, Any]:
        arguments = {"limit": limit, "include_git": include_git, "detail": detail}
        return dict(await self._call("orchestrate_project", arguments))

    async def create_snapshot(
        self,
        *,
        limit: int = 1000,
        include_derived: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        arguments = {"limit": limit, "include_derived": include_derived, "force": force}
        return dict(await self._call("create_snapshot", arguments))

    async def query_knowledge_graph(
        self,
        *,
        entity: str | None = None,
        as_of: str | None = None,
        limit: int = 500,
        full_history: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"limit": limit, "full_history": full_history}
        if entity is not None:
            arguments["entity"] = entity
        if as_of is not None:
            arguments["as_of"] = as_of
        return dict(await self._call("query_knowledge_graph", arguments))

    async def claim_task(
        self,
        *,
        task_id: str | None = None,
        workflow_id: str | None = None,
        lease_ttl_seconds: int = 120,
        include_shared_pool: bool = True,
        rescue_expired: bool = True,
    ) -> dict[str, Any] | None:
        """Claim a task; returns None when no eligible task is available.

        ``task_id`` makes the claim exact (only that task, only its own expired
        lease rescued); without it the pool claim runs.
        """
        arguments: dict[str, Any] = {
            "lease_ttl_seconds": lease_ttl_seconds,
            "include_shared_pool": include_shared_pool,
            "rescue_expired": rescue_expired,
        }
        if task_id is not None:
            arguments["task_id"] = task_id
        if workflow_id is not None:
            arguments["workflow_id"] = workflow_id
        payload = await self._call("claim_task", arguments, allow_none=True)
        return dict(payload) if payload is not None else None

    async def preview_claimable_tasks(
        self,
        *,
        workflow_id: str | None = None,
        include_shared_pool: bool = True,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Read-only preview of claimable tasks (no lease, no recovery)."""
        arguments: dict[str, Any] = {"include_shared_pool": include_shared_pool, "limit": limit}
        if workflow_id is not None:
            arguments["workflow_id"] = workflow_id
        return dict(await self._call("preview_claimable_tasks", arguments))

    async def renew_task_lease(
        self,
        queue_item_id: str,
        lease_id: str,
        *,
        lease_ttl_seconds: int = 120,
    ) -> dict[str, Any]:
        arguments = {"queue_item_id": queue_item_id, "lease_id": lease_id, "lease_ttl_seconds": lease_ttl_seconds}
        return dict(await self._call("renew_task_lease", arguments))

    async def complete_task(
        self,
        queue_item_id: str,
        lease_id: str,
        output: str,
        *,
        artifacts: list[str] | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"queue_item_id": queue_item_id, "lease_id": lease_id, "output": output}
        if artifacts is not None:
            arguments["artifacts"] = artifacts
        return dict(await self._call("complete_task", arguments))

    async def fail_task(
        self,
        queue_item_id: str,
        lease_id: str,
        reason: str,
        *,
        requeue: bool = True,
    ) -> dict[str, Any]:
        arguments = {"queue_item_id": queue_item_id, "lease_id": lease_id, "reason": reason, "requeue": requeue}
        return dict(await self._call("fail_task", arguments))

    async def close_session(self, session_id: int, *, reason: str = "manual") -> dict[str, Any]:
        return dict(await self._call("close_session", {"session_id": session_id, "reason": reason}))

    async def summarize_sessions(
        self,
        *,
        limit: int = 150,
        include_empty: bool = False,
        detail_limit: int = 20,
    ) -> dict[str, Any]:
        arguments = {"limit": limit, "include_empty": include_empty, "detail_limit": detail_limit}
        return dict(await self._call("summarize_sessions", arguments))

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Call any AllBrain MCP tool by name and return the unwrapped envelope data."""
        return await self._call(name, dict(arguments or {}))

    async def resume_project(
        self,
        *,
        limit: int = 5000,
        include_git: bool = True,
        use_snapshot: bool = True,
        detail: str | None = None,
        include_quarantined: bool = False,
    ) -> ResumeProjectResult:
        arguments: dict[str, Any] = {"limit": limit, "include_git": include_git, "use_snapshot": use_snapshot}
        if detail is not None:
            arguments["detail"] = detail
        if include_quarantined:
            arguments["include_quarantined"] = True
        payload = await self._call("resume_project", arguments)
        return ResumeProjectResult.model_validate(payload)

    async def create_task(
        self,
        goal: str,
        *,
        kind: str = "implementation",
        related_files: list[str] | None = None,
        priority: int = 3,
        task_id: str | None = None,
        agent_id: str | None = None,
        enqueue: bool = False,
    ) -> CreateTaskResult:
        arguments: dict[str, Any] = {"goal": goal, "kind": kind, "priority": priority, "enqueue": enqueue}
        if related_files is not None:
            arguments["related_files"] = related_files
        if task_id is not None:
            arguments["task_id"] = task_id
        if agent_id is not None:
            arguments["agent_id"] = agent_id
        return CreateTaskResult.model_validate(await self._call("create_task", arguments))

    async def assign_task(
        self,
        task_id: str,
        *,
        agent_id: str | None = None,
        limit: int = 5000,
    ) -> AssignTaskResult:
        arguments: dict[str, Any] = {"task_id": task_id, "limit": limit}
        if agent_id is not None:
            arguments["agent_id"] = agent_id
        return AssignTaskResult.model_validate(await self._call("assign_task", arguments))

    async def get_task_graph(self, *, limit: int = 5000) -> TaskGraphResult:
        return TaskGraphResult.model_validate(await self._call("get_task_graph", {"limit": limit}))

    async def run_decision_pipeline(
        self,
        objective: dict[str, Any],
        *,
        execute_mode: str = "event_only",
        risk_threshold: float = 0.7,
        enable_counterfactual: bool = False,
        enable_scenarios: bool = False,
        enable_foresight: bool = False,
        enable_meta_reasoning: bool = False,
        enable_uncertainty: bool = False,
        enable_information_seeking: bool = False,
        limit: int = 5000,
        simulate_before_execute: bool = False,
        counterfactual_limit: int | None = None,
        regret_threshold: float | None = None,
        scenarios_limit: int | None = None,
        scenario_recommendation_threshold: float | None = None,
        foresight_limit: int | None = None,
        max_horizon: int | None = None,
    ) -> DecisionPipelineResult:
        arguments: dict[str, Any] = {
            "objective": objective,
            "execute_mode": execute_mode,
            "risk_threshold": risk_threshold,
            "enable_counterfactual": enable_counterfactual,
            "enable_scenarios": enable_scenarios,
            "enable_foresight": enable_foresight,
            "enable_meta_reasoning": enable_meta_reasoning,
            "enable_uncertainty": enable_uncertainty,
            "enable_information_seeking": enable_information_seeking,
            "limit": limit,
        }
        if simulate_before_execute:
            arguments["simulate_before_execute"] = True
        extras: dict[str, Any] = {
            "counterfactual_limit": counterfactual_limit,
            "regret_threshold": regret_threshold,
            "scenarios_limit": scenarios_limit,
            "scenario_recommendation_threshold": scenario_recommendation_threshold,
            "foresight_limit": foresight_limit,
            "max_horizon": max_horizon,
        }
        arguments.update({key: value for key, value in extras.items() if value is not None})
        return DecisionPipelineResult.model_validate(await self._call("run_decision_pipeline", arguments))

    async def get_context_pack(
        self,
        *,
        task_id: str | None = None,
        query: str | None = None,
        window_hours: int = 24,
        limit: int = 500,
        include_git: bool = True,
        top_k: int = 5,
        event_limit: int = 30,
        session_limit: int = 20,
        session_detail_limit: int = 8,
        full_history: bool = False,
        max_tokens: int | None = None,
        exclude_audit: bool = True,
        include_global_memory: bool = True,
    ) -> ContextPackResult:
        arguments: dict[str, Any] = {
            "window_hours": window_hours,
            "limit": limit,
            "include_git": include_git,
            "top_k": top_k,
            "event_limit": event_limit,
            "session_limit": session_limit,
            "session_detail_limit": session_detail_limit,
            "exclude_audit": exclude_audit,
            "include_global_memory": include_global_memory,
        }
        if full_history:
            arguments["full_history"] = True
        if task_id is not None:
            arguments["task_id"] = task_id
        if query is not None:
            arguments["query"] = query
        if max_tokens is not None:
            arguments["max_tokens"] = max_tokens
        return ContextPackResult.model_validate(await self._call("get_context_pack", arguments))

    async def detect_conflicts(
        self,
        *,
        limit: int = 5000,
        threshold: float = 0.7,
    ) -> ConflictResult:
        return ConflictResult.model_validate(
            await self._call("detect_conflicts", {"limit": limit, "threshold": threshold})
        )

    async def remember(
        self,
        kind: str,
        title: str,
        content: str,
        *,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int = 3,
        pinned: bool = False,
        scope: str = "project",
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "kind": kind,
            "title": title,
            "content": content,
            "importance": importance,
            "pinned": pinned,
            "scope": scope,
        }
        if rationale is not None:
            arguments["rationale"] = rationale
        if files is not None:
            arguments["files"] = files
        if tags is not None:
            arguments["tags"] = tags
        if supersedes is not None:
            arguments["supersedes"] = supersedes
        return dict(await self._call("remember", arguments))

    async def supersede_memory(
        self,
        old_memory_id: str,
        title: str,
        content: str,
        *,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "old_memory_id": old_memory_id,
            "title": title,
            "content": content,
        }
        if rationale is not None:
            arguments["rationale"] = rationale
        if files is not None:
            arguments["files"] = files
        if tags is not None:
            arguments["tags"] = tags
        if importance is not None:
            arguments["importance"] = importance
        if pinned is not None:
            arguments["pinned"] = pinned
        return dict(await self._call("supersede_memory", arguments))

    async def manage_memory(
        self,
        memory_id: str,
        action: str = "pin",
    ) -> dict[str, Any]:
        return dict(await self._call("manage_memory", {"memory_id": memory_id, "action": action}))

    async def get_file_history(
        self,
        path: str,
        *,
        limit: int = 25,
        include_symbols: bool = True,
    ) -> dict[str, Any]:
        return dict(
            await self._call("get_file_history", {"path": path, "limit": limit, "include_symbols": include_symbols})
        )

    async def get_event(self, event_id: str) -> dict[str, Any]:
        return dict(await self._call("get_event", {"event_id": event_id}))

    async def upsert_relation(
        self,
        subject: str,
        predicate: str,
        object: str,
        *,
        cardinality: str = "one",
        valid_from: str | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "subject": subject,
            "predicate": predicate,
            "object": object,
            "cardinality": cardinality,
        }
        if valid_from is not None:
            arguments["valid_from"] = valid_from
        return dict(await self._call("upsert_relation", arguments))

    async def claim_paths(
        self,
        paths: list[str],
        *,
        task_id: str | None = None,
        reason: str | None = None,
        ttl_seconds: int = 300,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"paths": paths, "ttl_seconds": ttl_seconds}
        if task_id is not None:
            arguments["task_id"] = task_id
        if reason is not None:
            arguments["reason"] = reason
        return dict(await self._call("claim_paths", arguments))

    async def release_paths(
        self,
        *,
        paths: list[str] | None = None,
        lock_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if paths is not None:
            arguments["paths"] = paths
        if lock_ids is not None:
            arguments["lock_ids"] = lock_ids
        return dict(await self._call("release_paths", arguments))

    async def list_locks(self, *, path_prefix: str | None = None) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if path_prefix is not None:
            arguments["path_prefix"] = path_prefix
        return dict(await self._call("list_locks", arguments))

    async def send_message(
        self,
        to_agent: str,
        body: str,
        *,
        subject: str | None = None,
        channel: str = "direct",
        thread_id: str | None = None,
        task_id: str | None = None,
        requires_ack: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "to_agent": to_agent,
            "body": body,
            "channel": channel,
            "requires_ack": requires_ack,
        }
        if subject is not None:
            arguments["subject"] = subject
        if thread_id is not None:
            arguments["thread_id"] = thread_id
        if task_id is not None:
            arguments["task_id"] = task_id
        return dict(await self._call("send_message", arguments))

    async def read_inbox(
        self,
        *,
        unread_only: bool = False,
        channel: str | None = None,
        thread_id: str | None = None,
        limit: int = 50,
        mark_read: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "unread_only": unread_only,
            "limit": limit,
            "mark_read": mark_read,
        }
        if channel is not None:
            arguments["channel"] = channel
        if thread_id is not None:
            arguments["thread_id"] = thread_id
        return dict(await self._call("read_inbox", arguments))

    async def ack_message(self, message_id: str) -> dict[str, Any]:
        return dict(await self._call("ack_message", {"message_id": message_id}))

    async def wait_for_events(
        self,
        *,
        since_position: int | None = None,
        types: list[str] | None = None,
        task_id: str | None = None,
        timeout_seconds: float = 5.0,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"timeout_seconds": timeout_seconds}
        if since_position is not None:
            arguments["since_position"] = since_position
        if types is not None:
            arguments["types"] = types
        if task_id is not None:
            arguments["task_id"] = task_id
        return dict(await self._call("wait_for_events", arguments))

    async def request_approval(
        self,
        action: str,
        summary: str,
        *,
        task_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"action": action, "summary": summary}
        if task_id is not None:
            arguments["task_id"] = task_id
        if details is not None:
            arguments["details"] = details
        return dict(await self._call("request_approval", arguments))

    async def resolve_approval(
        self,
        approval_id: str,
        decision: str,
        *,
        comment: str | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"approval_id": approval_id, "decision": decision}
        if comment is not None:
            arguments["comment"] = comment
        return dict(await self._call("resolve_approval", arguments))

    async def list_approvals(
        self,
        *,
        status: str | None = "pending",
        limit: int = 50,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"limit": limit}
        if status is not None:
            arguments["status"] = status
        return dict(await self._call("list_approvals", arguments))

    async def list_resources(self) -> list[ResourceDescriptor]:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        resources = await self._client.list_resources()
        return [
            ResourceDescriptor(
                uri=str(item.uri),
                name=item.name,
                description=item.description,
                mime_type=item.mimeType,
            )
            for item in resources
        ]

    async def list_resource_templates(self) -> list[ResourceTemplateDescriptor]:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        templates = await self._client.list_resource_templates()
        return [
            ResourceTemplateDescriptor(
                uri_template=str(_template_uri(item)),
                name=item.name,
                description=item.description,
                mime_type=item.mimeType,
            )
            for item in templates
        ]

    async def list_prompts(self) -> list[PromptDescriptor]:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        prompts = await self._client.list_prompts()
        return [
            PromptDescriptor(
                name=item.name,
                description=item.description,
                arguments=[arg.model_dump() for arg in item.arguments] if item.arguments else [],
            )
            for item in prompts
        ]

    async def read_resource(self, uri: str) -> ResourceRead:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        contents = await self._client.read_resource(uri)
        first = contents[0] if contents else None
        if first is None:
            raise AllBrainProtocolError(f"MCP resource '{uri}' returned no content")
        return ResourceRead(
            uri=str(getattr(first, "uri", uri)),
            mime_type=getattr(first, "mimeType", None),
            text=getattr(first, "text", None),
            blob=getattr(first, "blob", None),
        )

    async def get_prompt(self, name: str, /, **arguments: Any) -> PromptResult:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        result = await self._client.get_prompt(name, arguments=arguments or None)
        parsed_messages: list[PromptMessage] = []
        for message in result.messages:
            content = message.content
            if isinstance(content, TextContent):
                text = content.text
            else:
                text = json.dumps(content.model_dump(mode="json"), default=str, sort_keys=True)
            parsed_messages.append(PromptMessage(role=message.role, content=text))
        return PromptResult(
            name=name,
            description=result.description,
            messages=parsed_messages,
        )

    async def project_resume_raw(self) -> ResourceRead:
        return await self.read_resource("project://resume")

    async def tasks_graph_raw(self) -> ResourceRead:
        return await self.read_resource("tasks://graph")

    async def git_fingerprint_raw(self) -> ResourceRead:
        return await self.read_resource("git://fingerprint")

    async def session_summary(self, session_id: int) -> ResourceRead:
        return await self.read_resource(f"session://{session_id}/summary")

    async def event_by_id(self, event_id: str) -> ResourceRead:
        return await self.read_resource(f"event://{event_id}")

    async def resume_project_prompt(self, limit: int = 5000) -> PromptResult:
        return await self.get_prompt("resume_project", limit=limit)

    async def task_handoff_prompt(
        self,
        task_id: str,
        from_agent: str,
        reason: str | None = None,
    ) -> PromptResult:
        arguments: dict[str, Any] = {"task_id": task_id, "from_agent": from_agent}
        if reason is not None:
            arguments["reason"] = reason
        return await self.get_prompt("task_handoff", **arguments)

    async def investigate_conflict_prompt(self, session_id: int) -> PromptResult:
        return await self.get_prompt("investigate_conflict", session_id=session_id)

    async def _call(self, tool_name: str, arguments: dict[str, Any], *, allow_none: bool = False) -> Any:
        if self._client is None:
            raise AllBrainProtocolError("Client is not connected; use 'async with' or await connect()")
        # raise_on_error=False: since 8306977 AllBrain sets isError=true on ok=false
        # results. fastmcp's default would raise ToolError before we see the envelope.
        result = await self._client.call_tool(tool_name, arguments, raise_on_error=False)
        if result.is_error:
            body = getattr(result, "structured_content", None)
            if not (isinstance(body, dict) and body.get("ok") is False):
                raise AllBrainProtocolError(f"MCP tool '{tool_name}' failed: {result.content}")
        else:
            body = result.data
        try:
            envelope = ToolEnvelope[Any].model_validate(body)
        except ValidationError as exc:
            raise AllBrainProtocolError(f"MCP tool '{tool_name}' returned an invalid AllBrain envelope") from exc
        if not envelope.ok:
            raise AllBrainToolError(envelope.error or f"AllBrain tool '{tool_name}' failed")
        if envelope.data is None:
            if allow_none:
                return None
            raise AllBrainProtocolError(f"AllBrain tool '{tool_name}' returned no data")
        return envelope.data
