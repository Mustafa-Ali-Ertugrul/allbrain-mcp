"""Domain module: memory."""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from typing import Any

from allbrain.config import PathTraversalError
from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever, WorkflowMemoryStore
from allbrain.domains.memory.memory.dense import load_local_encoder
from allbrain.domains.memory.memory.semantic_memory import MemoryItem
from allbrain.models.schemas import (
    ToolResult,
    UserInputError,
)
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools._tasks import observability_project_and_limit
from allbrain.server.tools.decorators import handle_tool_errors

logger = logging.getLogger(__name__)


@handle_tool_errors
def build_memory_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    project_path, limit = observability_project_and_limit(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=limit, exclude_unsafe_summaries=True
    )
    store = WorkflowMemoryStore(MemoryBuilder().build(events))
    audit_tool_call(
        context,
        tool_name="build_memory",
        tool_args={"limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=store.to_dict())


@handle_tool_errors
def retrieve_memory_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    query = kwargs.get("query")
    if not isinstance(query, str) or not query:
        raise UserInputError("query is required")
    project_path, limit = observability_project_and_limit(context, kwargs)
    top_k = int(kwargs.get("top_k", 5) or 5)
    if top_k < 1 or top_k > 50:
        raise UserInputError("top_k must be between 1 and 50")
    all_projects = bool(kwargs.get("all_projects", False))
    bound_session_id = bind_session_id(context, None)
    if all_projects:
        items = _memory_items_across_projects(context, limit)
    else:
        events = context.repository.list_visible_events(
            project_path=context.project_path, limit=limit, exclude_unsafe_summaries=True
        )
        items = MemoryBuilder().build(events)
    backend = os.environ.get("ALLBRAIN_MEMORY_BACKEND", "lexical")
    if backend not in {"lexical", "dense"}:
        raise UserInputError("ALLBRAIN_MEMORY_BACKEND must be lexical or dense")
    retriever = MemoryRetriever(items, encoder=load_local_encoder() if backend == "dense" else None)
    workflows = retriever.retrieve_similar_workflows(query, top_k=top_k)
    result: dict[str, object] = {
        "similar_workflows": workflows,
        "failure_patterns": retriever.retrieve_failure_patterns(query, top_k=top_k),
    }
    if backend == "dense":
        result["retrieval_backend"] = backend
    hints = _outcome_hints(workflows)
    if hints:
        result["outcome_hints"] = hints
    tool_args: dict[str, Any] = {"query": query, "limit": limit, "top_k": top_k}
    if all_projects:
        tool_args["all_projects"] = True
    audit_tool_call(
        context,
        tool_name="retrieve_memory",
        tool_args=tool_args,
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


_OUTCOME_HINT_FIELDS = ("root_cause", "solution", "verification")


def _outcome_hints(workflows: list[dict[str, object]]) -> list[dict[str, object]]:
    hints: list[dict[str, object]] = []
    for item in workflows:
        tags = item.get("tags")
        if not isinstance(tags, dict) or tags.get("kind") != "workflow":
            continue
        fields = tags.get("outcome_fields")
        present = {field for field in fields.split(",") if field} if isinstance(fields, str) else set()
        missing = [field for field in _OUTCOME_HINT_FIELDS if field not in present]
        if missing:
            hint: dict[str, object] = {"id": str(item.get("id")), "missing_fields": missing}
            project = tags.get("project")
            if isinstance(project, str) and project:
                hint["project"] = project
            hints.append(hint)
        if len(hints) == 3:
            break
    return hints


def _memory_items_across_projects(context: BrainContext, limit: int) -> list[MemoryItem]:
    """Build memory per project (task ids repeat across projects) and tag each item with its project."""
    items: list[MemoryItem] = []
    for path in context.repository.list_project_paths():
        try:
            events = context.repository.list_visible_events(
                project_path=path, limit=limit, exclude_unsafe_summaries=True
            )
        except PathTraversalError:
            continue  # stored project now outside the allowed roots
        items.extend(replace(item, tags={**item.tags, "project": path}) for item in MemoryBuilder().build(events))
    return items


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def build_memory(limit: int = 5000) -> dict[str, Any]:
        """Build a semantic memory index from project events for similarity search.

        Use this to inspect the memory index directly. Retrieval tools build the
        same index on demand, so this is not a prerequisite for `retrieve_memory`.

        Side effects: Reads visible project events and builds an in-memory store.
        Records a tool-call audit event; does not persist the index.

        Args:
            limit: Maximum number of latest visible events to index (default 5000). Increase for
                projects with extensive history, but note this may affect performance.

        Returns:
            Semantic memory store as a JSON-serializable dict containing similar_workflows
            and failure_patterns indices.
        """
        result = build_memory_impl(context, limit=limit)
        return result.model_dump(mode="json")

    @mcp.tool
    def retrieve_memory(
        query: str,
        limit: int = 5000,
        top_k: int = 5,
        all_projects: bool = False,
    ) -> dict[str, Any]:
        """Search stored memories for similar workflows and patterns.

        Use this to discover relevant past work when facing a new task. Returns
        matching workflows, session summaries, goals, and failure patterns.

        Side effects: Builds the index from visible project events on each call.
        Records a tool-call audit event; does not persist the index.

        Args:
            query: Search query string describing the problem or goal.
                Default lexical mode requires a shared normalized word. Optional
                dense mode uses a locally provisioned trained embedding model.
            limit: Maximum number of latest visible events to index (default 5000).
            top_k: Number of top results to return (default 5, max 50).
            all_projects: Search every project in the shared database, not only
                the bound one (default False). Each result's tags then carry its
                ``project`` path; ``limit`` applies per project.

        Returns:
            Dict with similar_workflows and failure_patterns lists, each containing
            matched items with metadata. In lexical mode, ``similar_workflows`` is ordered by
            ``match_coverage``, then workflow/goal/session priority, then
            similarity; ``score`` remains the cosine similarity and is not the
            sort key. Dense mode ranks by cosine similarity. ``failure_patterns``
            remains similarity-ordered. Session
            file/tool inventories are eligibility-only, so a file-only query can
            return a session with ``match_coverage`` 0. When a matching workflow
            lacks ``root_cause``, ``solution``, or ``verification``, the response
            also carries ``outcome_hints`` with the workflow id and missing fields
            (at most three workflows); ``all_projects`` hints also carry the
            project path.
        """
        result = retrieve_memory_impl(context, query=query, limit=limit, top_k=top_k, all_projects=all_projects)
        return result.model_dump(mode="json")
