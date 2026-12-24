"""Tool registration - delegates to domain modules dynamically."""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Callable
from typing import Any, Literal

import allbrain.server.tools

logger = logging.getLogger(__name__)

ToolProfile = Literal["core", "full", "minimal", "memory", "collaboration", "reasoning", "coding", "research"]

CORE_TOOL_NAMES = frozenset(
    {
        "save_event",
        "list_events",
        "retrieve_memory",
        "git_info",
        "create_task",
        "get_task_graph",
        "orchestrate_project",
        "run_decision_pipeline",
        "create_snapshot",
        "resume_project",
        "get_context_pack",
    }
)

MINIMAL_TOOL_NAMES = frozenset(
    {
        "save_event",
        "list_events",
        "resume_project",
    }
)

MEMORY_TOOL_NAMES = MINIMAL_TOOL_NAMES | {
    "retrieve_memory",
    "get_context_pack",
    "query_knowledge_graph",
    "list_quarantined_memories",
    "promote_memory",
}

COLLABORATION_TOOL_NAMES = MEMORY_TOOL_NAMES | {
    "create_task",
    "get_task_graph",
    "orchestrate_project",
    "detect_conflicts",
    "resolve_conflicts",
}

REASONING_TOOL_NAMES = MEMORY_TOOL_NAMES | {
    "run_decision_pipeline",
    "generate_counterfactual",
    "generate_scenarios",
    "generate_future_plans",
    "evaluate_plan",
    "evaluate_scenarios",
    "estimate_uncertainty",
    "estimate_information_gain",
    "identify_information_needs",
}


CODING_TOOL_NAMES = frozenset(
    {
        "get_context_pack",
        "remember",
        "supersede_memory",
        "manage_memory",
        "retrieve_memory",
        "get_file_history",
        "get_event",
        "list_events",
        "save_event",
        "save_events",
        "query_knowledge_graph",
        "upsert_relation",
        "git_info",
        "resume_project",
        "create_task",
        "update_task",
        "claim_task",
        "complete_task",
        "handoff_task",
        "get_task_graph",
        "claim_paths",
        "release_paths",
        "list_locks",
        "preview_claimable_tasks",
        "renew_task_lease",
        "fail_task",
        "send_message",
        "read_inbox",
        "ack_message",
    }
)

RESEARCH_TOOL_NAMES = REASONING_TOOL_NAMES | {
    "observe_world",
    "simulate_action",
    "rank_alternatives",
    "explain_decision",
    "estimate_confidence",
    "detect_knowledge_gaps",
    "recommend_policy",
}


# Module that defines each core tool. The core profile imports only these
# modules. A core tool missing from this map is not registered, and the
# "profile is incomplete" check in register_all_tools fails startup.
CORE_TOOL_MODULES: dict[str, str] = {
    "save_event": "events",
    "list_events": "events",
    "retrieve_memory": "memory",
    "git_info": "git",
    "create_task": "tasks",
    "get_task_graph": "tasks",
    "orchestrate_project": "orchestrator",
    "run_decision_pipeline": "orchestrator",
    "create_snapshot": "snapshots",
    "resume_project": "snapshots",
    "get_context_pack": "context_pack",
}


def _tool_modules(tool_profile: ToolProfile) -> list[str]:
    """Return the domain module names to import for a profile."""
    names = [
        module_name
        for _, module_name, _ in pkgutil.iter_modules(allbrain.server.tools.__path__)
        # Skip private helpers and decorators which don't register tools
        if not module_name.startswith("_") and module_name != "decorators"
    ]
    if tool_profile == "core":
        wanted = set(CORE_TOOL_MODULES.values())
        return [name for name in names if name in wanted]
    return names


def _allowed_for_profile(profile: ToolProfile) -> frozenset[str] | None:
    mapping: dict[ToolProfile, frozenset[str]] = {
        "minimal": MINIMAL_TOOL_NAMES,
        "memory": MEMORY_TOOL_NAMES,
        "collaboration": COLLABORATION_TOOL_NAMES,
        "reasoning": REASONING_TOOL_NAMES,
        "coding": CODING_TOOL_NAMES,
        "research": RESEARCH_TOOL_NAMES,
    }
    return mapping.get(profile)  # type: ignore[arg-type]


class _ProfiledToolRegistrar:
    """Filter tool registration and reject duplicate public tool names."""

    def __init__(self, mcp: Any, *, allowed: frozenset[str] | None):
        self._mcp = mcp
        self._allowed = allowed
        self.registered: set[str] = set()

    def tool(self, function: Callable[..., Any] | None = None, **kwargs: Any):
        def register(candidate: Callable[..., Any]):
            name = str(kwargs.get("name") or candidate.__name__)
            if self._allowed is not None and name not in self._allowed:
                return candidate
            if name in self.registered:
                raise RuntimeError(f"Duplicate MCP tool registration: {name}")
            self.registered.add(name)
            return self._mcp.tool(candidate, **kwargs)

        return register if function is None else register(function)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mcp, name)


def register_all_tools(mcp: Any, context: Any, *, tool_profile: ToolProfile = "full") -> frozenset[str]:
    valid_profiles = {"core", "full", "minimal", "memory", "collaboration", "reasoning", "coding", "research"}
    if tool_profile not in valid_profiles:
        raise ValueError(f"Unknown tool profile: {tool_profile}")
    if tool_profile == "core":
        allowed: frozenset[str] | None = CORE_TOOL_NAMES
    elif tool_profile == "full":
        allowed = None
    else:
        allowed = _allowed_for_profile(tool_profile)
    registrar = _ProfiledToolRegistrar(mcp, allowed=allowed)

    # Import and register the domain modules for this profile
    for module_name in _tool_modules(tool_profile):
        try:
            domain = importlib.import_module(f"allbrain.server.tools.{module_name}")
            if hasattr(domain, "register_tools"):
                domain.register_tools(registrar, context)
        except Exception:
            logger.exception("Failed to load and register tools from domain module: %s", module_name)
            raise

    if tool_profile in ("core", "coding") and allowed is not None and registrar.registered != allowed:
        missing = sorted(allowed - registrar.registered)
        raise RuntimeError(f"{tool_profile.capitalize()} MCP tool profile is incomplete: {missing}")
    return frozenset(registrar.registered)
