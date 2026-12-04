"""Domain module: intents."""

from __future__ import annotations

import logging
from typing import Any

from allbrain.domains.analysis.contradiction.detector import ContradictionDetector
from allbrain.domains.reasoning.intent.extractor import IntentExtractor
from allbrain.models.schemas import (
    IntentInput,
    ToolResult,
    UserInputError,
)
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools.decorators import handle_tool_errors

logger = logging.getLogger(__name__)

_DEFAULT_MAX_ITEMS = 100


def _pop_max_items(kwargs: dict[str, Any]) -> int:
    """Remove and validate the max_items response cap."""
    value = kwargs.pop("max_items", _DEFAULT_MAX_ITEMS)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
        raise UserInputError("max_items must be an integer between 1 and 10000")
    return value


@handle_tool_errors
def extract_intents_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    kwargs.pop("project_path", None)  # backward compat
    max_items = _pop_max_items(kwargs)
    data = IntentInput.model_validate({"include_git": True, "use_snapshot": True, **kwargs})
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    intents = IntentExtractor().extract(events)
    audit_tool_call(
        context,
        tool_name="extract_intents",
        tool_args={"limit": data.limit, "max_items": max_items},
        session_id=bound_session_id,
    )
    shown = intents[-max_items:] if len(intents) > max_items else intents
    return ToolResult(
        ok=True,
        data={
            "intents": [intent.model_dump(mode="json") for intent in shown],
            "count": len(shown),
            "total_count": len(intents),
            "truncated": len(intents) > len(shown),
        },
    )


@handle_tool_errors
def detect_contradictions_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    kwargs.pop("project_path", None)  # backward compat
    max_items = _pop_max_items(kwargs)
    data = IntentInput.model_validate({"include_git": True, "use_snapshot": True, **kwargs})
    bound_session_id = bind_session_id(context, None)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=data.limit)
    intents = IntentExtractor().extract(events)
    contradictions = ContradictionDetector().detect(intents)
    audit_tool_call(
        context,
        tool_name="detect_contradictions",
        tool_args={"limit": data.limit, "max_items": max_items},
        session_id=bound_session_id,
    )
    shown = contradictions[:max_items] if len(contradictions) > max_items else contradictions
    return ToolResult(
        ok=True,
        data={
            "contradictions": shown,
            "count": len(shown),
            "total_count": len(contradictions),
            "truncated": len(contradictions) > len(shown),
        },
    )


def register_tools(mcp, context: BrainContext) -> None:
    @mcp.tool
    def extract_intents(limit: int = 5000, max_items: int = 100) -> dict[str, Any]:
        """Extract semantic intents from agent actions in the event log.

        Use this to understand what goals, constraints, and decisions agents were
        pursuing. Intents are extracted from task_started, task_completed,
        task_blocked, failure, and file_modified events.

        Side effects: Read-only operation; analyzes events without modification.

        Args:
            limit: Maximum number of events to analyze (default 5000).
            max_items: Maximum intents returned (most recent; default 100). The
                response reports ``total_count`` and ``truncated``.

        Returns:
            List of extracted intents with goal, constraints, and context from each
            agent's actions.
        """
        result = extract_intents_impl(context, limit=limit, max_items=max_items)
        return result.model_dump(mode="json")

    @mcp.tool
    def detect_contradictions(limit: int = 5000, max_items: int = 100) -> dict[str, Any]:
        """Identify logical contradictions in extracted agent intents.

        Use this to find when agents have contradictory goals, constraints, or
        decisions. Unlike `detect_conflicts` (which finds conflicting outputs),
        this finds logical inconsistencies in what agents were trying to achieve.

        Use `detect_conflicts` for semantic state contradictions between agents.

        Side effects: Read-only operation; analyzes extracted intents.

        Args:
            limit: Maximum number of events to analyze (default 5000).
            max_items: Maximum contradictions returned (default 100). The response
                reports ``total_count`` and ``truncated``.

        Returns:
            List of detected contradictions with the conflicting intent elements,
            agent IDs involved, and suggested resolutions.
        """
        result = detect_contradictions_impl(context, limit=limit, max_items=max_items)
        return result.model_dump(mode="json")
