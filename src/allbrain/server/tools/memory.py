"""Domain module: memory."""

from __future__ import annotations

import importlib
import logging
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from allbrain.config import PathTraversalError
from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever, WorkflowMemoryStore
from allbrain.domains.memory.memory.dense import load_local_encoder
from allbrain.domains.memory.memory.memory_builder import EXTRA_KIND_EVENT_TYPES, MEMORY_EVENT_TYPES
from allbrain.domains.memory.memory.memory_retriever import _SIMILAR_WORKFLOW_KINDS
from allbrain.domains.memory.memory.semantic_memory import MemoryItem, _tokens, filter_query_tokens
from allbrain.events import EventType
from allbrain.models.schemas import (
    BaseInputModel,
    ToolResult,
    UserInputError,
    _coerce_bool,
    _coerce_iso_datetime,
)
from allbrain.security.input_guard import validate_relative_project_path
from allbrain.security.quarantine import classify_memory_payload
from allbrain.security.redaction import sanitize_text
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import (
    audit_tool_call,
    bind_session_id,
)
from allbrain.server.tools._tasks import observability_project_and_limit, whole_number
from allbrain.server.tools.decorators import handle_tool_errors
from allbrain.server.tools.knowledge_graph import capture_knowledge_graph
from allbrain.storage.memory_repository import VALID_MEMORY_KINDS, VALID_MEMORY_SCOPES

logger = logging.getLogger(__name__)

_BUILD_MEMORY_MAX_ITEMS = 1000
_OUTCOME_HINT_FIELDS = ("root_cause", "solution", "verification")
_VALID_RETRIEVE_SCOPES = frozenset({"project", "global", "all"})
_MEMORY_EVENT_KINDS = frozenset(
    {
        "workflow",
        "failure_pattern",
        "fallback_pattern",
        "session",
        "goal",
        "decision",
        "fact",
        "rejected_alternative",
        "runtime_final_decision",
    }
)
_NOTE_ONLY_KINDS = VALID_MEMORY_KINDS - _MEMORY_EVENT_KINDS  # no event produces these
_WEAK_MATCH_COVERAGE = 0.2
_FEW_MATCHES_HINT = (
    "Few query words match the stored notes. If the query is in one language and the notes may be in another, search "
    "again with both languages in one query. Otherwise use exact names such as files, error texts, or identifiers."
)

# ``get_file_history_impl`` ignores these self-generated tool audit events when
# computing the graph watermark, so capturing and auditing one history call does
# not invalidate the cache for the next identical call.
_GRAPH_CACHE_WATERMARK_IGNORED_TYPES = frozenset({"tool_call", "tool_call_outcome"})
_GRAPH_CACHE_LOCK = threading.RLock()
_SHOWN_SOURCE_IDS = 3

MemoryKindArg = Annotated[str, Field(json_schema_extra={"enum": sorted(VALID_MEMORY_KINDS)})]


def _check_memory_files(files: list[str] | None) -> list[str] | None:
    for item in files or []:
        if ".." in item.replace("\\", "/").split("/"):
            raise UserInputError(f"files must not contain '..': {item}")
    return files


class RememberInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kind: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1, max_length=20_000)
    rationale: str | None = Field(default=None, max_length=10_000)
    files: list[str] | None = Field(default=None, max_length=100)
    tags: list[str] | None = Field(default=None, max_length=50)
    importance: int = Field(default=3, ge=1, le=5)
    pinned: bool = False
    scope: Literal["project", "global"] = "project"
    supersedes: str | None = Field(default=None, max_length=255)
    task_id: str | None = None

    @field_validator("files")
    @classmethod
    def check_files(cls, value: list[str] | None) -> list[str] | None:
        return _check_memory_files(value)

    @field_validator("pinned", mode="before")
    @classmethod
    def coerce_pinned(cls, value: Any) -> Any:
        return _coerce_bool(value)

    @model_validator(mode="after")
    def check_task_id(self) -> RememberInput:
        if self.task_id is None:
            return self
        self.task_id = self.task_id.strip()
        if not self.task_id or len(self.task_id) > 200 or not self.task_id.isprintable():
            raise UserInputError("task_id must be 1-200 characters on one line")
        if self.scope == "global":
            raise UserInputError("task_id needs scope 'project': a task belongs to one project")
        return self


class SupersedeMemoryInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    old_memory_id: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=500)
    content: str = Field(min_length=1, max_length=20_000)
    rationale: str | None = Field(default=None, max_length=10_000)
    files: list[str] | None = Field(default=None, max_length=100)
    tags: list[str] | None = Field(default=None, max_length=50)
    importance: int | None = Field(default=None, ge=1, le=5)
    pinned: bool | None = None

    @field_validator("files")
    @classmethod
    def check_files(cls, value: list[str] | None) -> list[str] | None:
        return _check_memory_files(value)

    @field_validator("pinned", mode="before")
    @classmethod
    def coerce_pinned(cls, value: Any) -> Any:
        return value if value is None else _coerce_bool(value)


class ManageMemoryInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    memory_id: str = Field(min_length=1, max_length=255)
    action: Literal["pin", "unpin", "forget"]


class FileHistoryInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=25, ge=1, le=500)
    include_symbols: bool = True

    @field_validator("include_symbols", mode="before")
    @classmethod
    def coerce_include_symbols(cls, value: Any) -> Any:
        return _coerce_bool(value)


def _normalize_rel_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned != "/":
        cleaned = cleaned.rstrip("/")
    return cleaned


def _safe_project_file(project_path: str, rel_path: str) -> Path | None:
    root = Path(project_path).resolve()
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _extract_symbols_if_available(context: BrainContext, norm_path: str) -> dict[str, Any] | None:
    if not norm_path.endswith(".py"):
        return None
    try:
        mod = importlib.import_module("allbrain.domains.analysis.graph.symbol_index")
        extractor = getattr(mod, "extract_python_symbols", None)
    except ImportError:
        return None
    if not callable(extractor):
        return None
    target = _safe_project_file(context.project_path, norm_path)
    if target is None or not target.is_file():
        return None
    try:
        extracted = extractor(target)
    except Exception:
        return None
    return extracted if isinstance(extracted, dict) else None


def _parse_since(raw: Any) -> datetime | None:
    if raw is None:
        return None
    try:
        parsed = _coerce_iso_datetime(raw)
    except ValueError as exc:
        raise UserInputError(f"invalid since timestamp: {exc}") from exc
    if not isinstance(parsed, datetime):
        raise UserInputError("since must be an ISO-8601 datetime string")
    return parsed


def _emit_memory_side_effects(
    context: BrainContext,
    *,
    record: dict[str, Any],
    session_id: int,
    quarantined: bool = False,
) -> str | None:
    """Append a lightweight history event and best-effort KG relations for a durable memory."""
    now_iso = datetime.now(UTC).isoformat()
    kind = str(record.get("kind") or "fact")
    title = str(record.get("title") or "")
    files = [str(f) for f in (record.get("files") or []) if f]
    event_type = EventType.FINAL_DECISION_RECORDED.value if kind == "decision" else EventType.EVIDENCE_RECORDED.value
    event_id: str | None = None
    try:
        if quarantined:
            payload: dict[str, Any] = {
                "memory_id": record["id"],
                "kind": kind,
                "scope": record.get("scope", "project"),
                "summary": "<quarantined>",
                "_meta": {"quarantined": True},
            }
        else:
            payload = {
                "memory_id": record["id"],
                "kind": kind,
                "title": title,
                "summary": str(record.get("content") or "")[:240],
                "files": files,
                "scope": record.get("scope", "project"),
            }
        ev = context.repository.append_event(
            project_path=context.project_path,
            session_id=session_id,
            type=event_type,
            source="agent",
            file_path=files[0] if files else None,
            payload=payload,
            agent_id=context.agent_name,
            importance=int(record.get("importance") or 3),
        )
        event_id = ev.id
    except Exception:
        count, should_log = context.note_failure("memory_event_write")
        if should_log:
            logger.warning("Lightweight memory event write failed, failures=%d", count, exc_info=True)

    if not quarantined:
        _auto_assert_memory_relations(context, record=record, session_id=session_id, now_iso=now_iso)
    return event_id


def _memory_relations(record: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Return the (subject, predicate, object, cardinality) edges a memory adds to the knowledge graph."""
    kind = str(record.get("kind") or "")
    title = str(record.get("title") or "").strip()[:255]
    files = [str(path)[:255] for path in (record.get("files") or []) if path]
    if not title:
        return []
    if files:
        predicate = "decides_on" if kind == "decision" else "documented_for"
        return [(title, predicate, path, "many") for path in files[:5]]
    if kind == "decision":
        return [(f"decision:{record['id']}"[:255], "decided", title, "one")]
    return []


def _auto_assert_memory_relations(
    context: BrainContext,
    *,
    record: dict[str, Any],
    session_id: int,
    now_iso: str,
) -> None:
    try:
        for subject, predicate, target, cardinality in _memory_relations(record):
            context.repository.append_event(
                project_path=context.project_path,
                session_id=session_id,
                type=EventType.KNOWLEDGE_RELATION_ASSERTED.value,
                source="agent",
                payload={
                    "subject": subject,
                    "predicate": predicate,
                    "object": target,
                    "valid_from": now_iso,
                    "cardinality": cardinality,
                },
                agent_id=context.agent_name,
            )
    except Exception:
        count, should_log = context.note_failure("memory_kg_relation")
        if should_log:
            logger.warning("Best-effort KG relation assertion for memory failed, failures=%d", count, exc_info=True)


def _retract_memory_relations(context: BrainContext, memory_id: str, *, session_id: int) -> None:
    """End the graph edges of a memory that was forgotten or replaced."""
    try:
        record = context.repository.memories.get_memory(memory_id, project_path=context.project_path)
        edges = {(subject, predicate, target) for subject, predicate, target, _ in _memory_relations(record or {})}
        if not edges:
            return
        graph = capture_knowledge_graph(context, limit=500, full_history=True)
        now_iso = datetime.now(UTC).isoformat()
        for edge in graph["relations"]:
            if (edge["subject"], edge["predicate"], edge["object"]) not in edges:
                continue
            context.repository.append_event(
                project_path=context.project_path,
                session_id=session_id,
                type=EventType.KNOWLEDGE_RELATION_RETRACTED.value,
                source="agent",
                payload={"source_event_id": edge["source_event_id"], "valid_from": now_iso},
                agent_id=context.agent_name,
            )
    except Exception:
        logger.warning("Could not retract the graph relations of memory %s", memory_id, exc_info=True)


@handle_tool_errors
def remember_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = RememberInput.model_validate(kwargs)
    if data.kind not in VALID_MEMORY_KINDS:
        allowed = ", ".join(sorted(VALID_MEMORY_KINDS))
        raise UserInputError(f"invalid memory kind '{data.kind}'; allowed: {allowed}")
    if data.scope not in VALID_MEMORY_SCOPES:
        raise UserInputError(f"invalid memory scope '{data.scope}'; allowed: global, project")
    bound_session_id = bind_session_id(context, None)
    raw_payload = {
        "content": kwargs.get("content", ""),
        "title": kwargs.get("title", ""),
        "rationale": kwargs.get("rationale"),
    }
    quarantined = classify_memory_payload(
        title=raw_payload["title"],
        content=raw_payload["content"],
        rationale=raw_payload["rationale"],
        labels=[kwargs.get(name) for name in ("tags", "files", "task_id")],
        tool_name="remember",
    )
    created = context.repository.memories.create_memory(
        context.project_path,
        kind=data.kind,
        title=data.title,
        content=data.content,
        rationale=data.rationale,
        files=data.files,
        tags=[*(data.tags or []), *([f"task:{data.task_id}"] if data.task_id else [])],
        importance=data.importance,
        pinned=data.pinned,
        scope=data.scope,
        agent_id=context.agent_name,
        supersedes=data.supersedes,
        quarantined=quarantined,
    )
    if data.supersedes is not None and not quarantined:
        _retract_memory_relations(context, data.supersedes, session_id=bound_session_id)
    if data.supersedes is not None and quarantined:
        created["warning"] = (
            f"quarantined, so {data.supersedes} stays active; after promoting this memory, forget the old one"
        )
    event_id = _emit_memory_side_effects(context, record=created, session_id=bound_session_id, quarantined=quarantined)
    if event_id is not None:
        created["event_id"] = event_id
    audit_tool_call(
        context,
        tool_name="remember",
        tool_args={"kind": data.kind, "title": data.title, "scope": data.scope, "pinned": data.pinned},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=created)


@handle_tool_errors
def supersede_memory_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = SupersedeMemoryInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    raw_payload = {
        "content": kwargs.get("content", ""),
        "title": kwargs.get("title", ""),
        "rationale": kwargs.get("rationale"),
    }
    created = context.repository.memories.supersede_memory(
        context.project_path,
        old_memory_id=data.old_memory_id,
        title=data.title,
        content=data.content,
        rationale=data.rationale,
        files=data.files,
        tags=data.tags,
        importance=data.importance,
        pinned=data.pinned,
        agent_id=context.agent_name,
        raw_title=raw_payload["title"],
        raw_content=raw_payload["content"],
        raw_rationale=raw_payload["rationale"],
        raw_labels=[kwargs.get(name) for name in ("tags", "files")],
    )
    quarantined = created["status"] == "quarantined"
    if not quarantined:
        _retract_memory_relations(context, data.old_memory_id, session_id=bound_session_id)
    event_id = _emit_memory_side_effects(
        context,
        record=created,
        session_id=bound_session_id,
        quarantined=quarantined,
    )
    if event_id is not None:
        created["event_id"] = event_id
    audit_tool_call(
        context,
        tool_name="supersede_memory",
        tool_args={"old_memory_id": data.old_memory_id, "new_memory_id": created["id"]},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=created)


@handle_tool_errors
def manage_memory_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = ManageMemoryInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    if data.action == "pin":
        updated = context.repository.memories.pin_memory(context.project_path, data.memory_id, pinned=True)
    elif data.action == "unpin":
        updated = context.repository.memories.pin_memory(context.project_path, data.memory_id, pinned=False)
    else:
        updated = context.repository.memories.forget_memory(context.project_path, data.memory_id)
    if updated is None:
        return ToolResult(ok=False, error=f"Memory {data.memory_id} not found", error_code="not_found")
    if data.action == "forget":
        _retract_memory_relations(context, data.memory_id, session_id=bound_session_id)
    audit_tool_call(
        context,
        tool_name="manage_memory",
        tool_args={"memory_id": data.memory_id, "action": data.action},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=updated)


def _file_history_graph_watermark(context: BrainContext) -> tuple[str | None, str | None]:
    latest = context.repository.list_events(
        project_path=context.project_path,
        exclude_types=_GRAPH_CACHE_WATERMARK_IGNORED_TYPES,
        limit=1,
    )
    return (context.project_path, latest[0].id if latest else None)


def _file_history_graph(context: BrainContext) -> dict[str, Any]:
    key = _file_history_graph_watermark(context)
    with _GRAPH_CACHE_LOCK:
        cache = getattr(context, "_file_history_graph_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        graph = capture_knowledge_graph(context, limit=500, full_history=True)
        context.__dict__["_file_history_graph_cache"] = (key, graph)
        return graph


@handle_tool_errors
def get_file_history_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    data = FileHistoryInput.model_validate(kwargs)
    bound_session_id = bind_session_id(context, None)
    norm_path = validate_relative_project_path(data.path)
    if _safe_project_file(context.project_path, norm_path) is None:
        raise UserInputError("path resolves outside project root")
    fetch = data.limit
    while True:
        found = context.repository.list_visible_events(
            project_path=context.project_path,
            file_path=norm_path,
            limit=fetch,
            exclude_unsafe_summaries=True,
        )
        # The event a memory left behind repeats its text; hide it once the memory was forgotten or replaced.
        linked = {str(event.payload["memory_id"]) for event in found if event.payload.get("memory_id")}
        statuses = context.repository.memories.get_statuses(linked)
        events = [event for event in found if statuses.get(str(event.payload.get("memory_id")), "active") == "active"]
        if len(events) >= data.limit or len(found) < fetch:
            events = events[-data.limit :]
            break
        fetch *= 4  # hidden events used up the limit; look further back
    memories = context.repository.memories.list_memories(
        context.project_path,
        scope="all",
        file_path=norm_path,
        status="active",
        limit=data.limit,
    )
    active_locks = context.repository.collab.list_active_locks(
        context.project_path,
        path_prefix=norm_path,
    )
    graph = _file_history_graph(context)
    relations = [edge for edge in (graph.get("relations") or []) if _edge_mentions_path(edge, norm_path)]
    symbols = _extract_symbols_if_available(context, norm_path) if data.include_symbols else None
    audit_tool_call(
        context,
        tool_name="get_file_history",
        tool_args={"path": norm_path, "limit": data.limit, "include_symbols": data.include_symbols},
        session_id=bound_session_id,
    )
    return ToolResult(
        ok=True,
        data={
            "path": norm_path,
            "events": [event.model_dump(mode="json") for event in events],
            "memories": memories,
            "active_locks": active_locks,
            "relations": relations,
            "symbols": symbols,
        },
    )


def _edge_mentions_path(edge: dict[str, Any], norm_path: str) -> bool:
    path = norm_path.casefold() if os.name == "nt" else norm_path
    for field in ("subject", "object"):
        val = _normalize_rel_path(str(edge.get(field) or ""))
        if os.name == "nt":
            val = val.casefold()
        if val == path or val.startswith(f"{path}/"):
            return True
    return False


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
    return ToolResult(ok=True, data=store.to_dict(include_embedding=False, max_items=_BUILD_MEMORY_MAX_ITEMS))


def _search_durable_memories(
    context: BrainContext,
    *,
    query: str,
    scope: str,
    kind: str | None,
    file_path: str | None,
    since_dt: datetime | None,
    top_k: int,
    all_projects: bool,
    include_superseded: bool,
    include_embeddings: bool,
) -> list[dict[str, Any]]:
    if kind is not None and kind not in VALID_MEMORY_KINDS:
        return []

    def _search(path: str, searched_scope: str) -> list[dict[str, Any]]:
        return context.repository.memories.search_memories(
            path,
            query,
            scope=searched_scope,
            kind=kind,
            file_path=file_path,
            since=since_dt,
            top_k=top_k,
            include_superseded=include_superseded,
            include_embeddings=include_embeddings,
        )

    if not all_projects or scope == "global":
        return _search(context.project_path, scope)
    # Global memories belong to no project: search them once and leave them without a project label.
    collected = {hit["id"]: hit for hit in (_search(context.project_path, "global") if scope == "all" else [])}
    for path in context.repository.list_project_paths():
        try:
            hits = _search(path, "project")
        except PathTraversalError:
            continue
        for hit in hits:
            hit.setdefault("project", path)
            if hit["id"] not in collected or hit["score"] > collected[hit["id"]]["score"]:
                collected[hit["id"]] = hit
    return sorted(
        collected.values(),
        key=lambda hit: (
            hit["score"],
            hit.get("pinned", False),
            hit.get("importance", 0),
            hit.get("updated_at") or "",
            hit["id"],
        ),
        reverse=True,
    )[:top_k]


def _memory_event_types(kind: str | None) -> set[str] | None:
    """Return the event types that can produce the requested kind; an unknown kind reads every type."""
    if kind is None:
        return set(MEMORY_EVENT_TYPES)
    own = EXTRA_KIND_EVENT_TYPES.get(kind)
    if own is not None:
        return set(own)
    if kind in _MEMORY_EVENT_KINDS:
        return set(MEMORY_EVENT_TYPES)
    return None


def _normalize_event_workflow(item: dict[str, object]) -> dict[str, object]:
    entry = dict(item)
    tags = item.get("tags")
    tag_map = tags if isinstance(tags, dict) else {}
    content = item.get("content")
    title = ""
    if isinstance(content, str):
        title = (sanitize_text(content) if ";" in content else content).split(";", 1)[0].strip()
    score = item.get("importance_score")
    importance = int(round(float(score) * 5)) if isinstance(score, (int, float)) else 3
    entry["kind"] = str(tag_map.get("kind") or "workflow")
    entry["title"] = title or str(tag_map.get("task_id") or item.get("id") or "workflow")
    source_project = tag_map.get("project")
    source_scope = item.get("scope")
    if isinstance(source_project, str) and source_project:
        entry["scope"] = "project"
    elif isinstance(source_scope, str) and source_scope:
        entry["scope"] = source_scope
    else:
        entry["scope"] = "project"
    entry["importance"] = max(1, min(5, importance))
    entry["status"] = str(tag_map.get("status") or "active")
    return entry


def _retrieve_event_memories(
    context: BrainContext,
    *,
    query: str,
    limit: int,
    top_k: int,
    all_projects: bool,
    scope: str,
    kind: str | None,
    file_path: str | None,
    since_dt: datetime | None,
    include_embeddings: bool,
    session_safety: dict[int, bool] | None = None,
) -> tuple[list[dict[str, object]], list[dict[str, object]], str, bool]:
    backend = os.environ.get("ALLBRAIN_MEMORY_BACKEND", "lexical")
    if backend not in {"lexical", "dense"}:
        raise UserInputError("ALLBRAIN_MEMORY_BACKEND must be lexical or dense")
    if scope == "global" or kind in _NOTE_ONLY_KINDS:
        return [], [], backend, False
    event_types = _memory_event_types(kind)
    if all_projects:
        items = _memory_items_across_projects(context, limit, types=event_types, since=since_dt, file_path=file_path)
    else:
        events = context.repository.list_visible_events(
            project_path=context.project_path,
            since=since_dt,
            file_path=file_path,
            types=event_types,
            limit=limit,
            exclude_unsafe_summaries=True,
            _session_safety=session_safety,
        )
        items = MemoryBuilder().build(events)
    retriever = MemoryRetriever(
        items,
        encoder=load_local_encoder() if backend == "dense" else None,
        include_embeddings=include_embeddings,
    )
    target_kinds = {kind} if kind and kind != "failure_pattern" else None
    workflows = (
        []
        if kind == "failure_pattern"
        else retriever.retrieve_similar_workflows(query, top_k=top_k, kinds=target_kinds)
    )
    failures = (
        []
        if kind is not None and kind != "failure_pattern"
        else retriever.retrieve_failure_patterns(query, top_k=top_k)
    )
    searched_kinds = {kind} if kind else {*_SIMILAR_WORKFLOW_KINDS, "failure_pattern"}
    return workflows, failures, backend, any(item.tags.get("kind") in searched_kinds for item in items)


def _reject_null_bytes(*values: Any) -> None:
    if any(isinstance(value, str) and "\x00" in value for value in values):
        raise UserInputError("null byte (\\x00) is not allowed in input")


def _parse_retrieve_args(context: BrainContext, kwargs: dict[str, Any]) -> dict[str, Any]:
    query = kwargs.get("query")
    if not isinstance(query, str) or not query.strip():
        raise UserInputError("query is required")
    if any("\ud800" <= character <= "\udfff" for character in query):
        raise UserInputError("query is not valid text")
    _reject_null_bytes(*(kwargs.get(name) for name in ("query", "kind", "file_path", "scope", "since")))
    all_projects = _coerce_bool(kwargs.get("all_projects", False))
    if not isinstance(all_projects, bool):
        raise UserInputError("all_projects must be true or false")
    _, limit = observability_project_and_limit(context, kwargs)
    top_k_raw = kwargs.get("top_k", 5)
    if top_k_raw is None:
        top_k_raw = 5
    top_k = whole_number(top_k_raw, "top_k")
    if top_k < 1 or top_k > 50:
        raise UserInputError("top_k must be between 1 and 50")
    scope = str(kwargs.get("scope", "project") or "project")
    if scope not in _VALID_RETRIEVE_SCOPES:
        raise UserInputError(f"invalid scope '{scope}'; allowed: project, global, all")
    kind_raw = kwargs.get("kind")
    file_path_raw = kwargs.get("file_path")
    if isinstance(file_path_raw, str) and len(file_path_raw) > 4096:  # SQLite refuses very long LIKE patterns
        raise UserInputError("file_path must be at most 4096 characters")
    return {
        "query": query,
        "limit": limit,
        "top_k": top_k,
        "all_projects": all_projects,
        "scope": scope,
        "kind": kind_raw.strip() if isinstance(kind_raw, str) and kind_raw.strip() else None,
        "file_path": file_path_raw.strip() if isinstance(file_path_raw, str) and file_path_raw.strip() else None,
        "since_dt": _parse_since(kwargs.get("since")),
        "include_embeddings": bool(_coerce_bool(kwargs.get("include_embeddings", False))),
        "include_superseded": bool(_coerce_bool(kwargs.get("include_superseded", False))),
    }


def _merge_workflow_results(
    durable_hits: list[dict[str, Any]],
    event_workflows: list[dict[str, object]],
    top_k: int,
) -> list[dict[str, object]]:
    durable_ids = {str(hit["id"]) for hit in durable_hits}
    durable_keys = {(str(hit["id"]), str(hit.get("project") or hit.get("project_path") or "")) for hit in durable_hits}
    durable_source_ids = {
        hit["source_event_id"]
        for hit in durable_hits
        if isinstance(hit.get("source_event_id"), str) and hit["source_event_id"]
    }
    merged: list[dict[str, object]] = []
    seen_keys: set[tuple[str, str]] = set()
    for item in event_workflows:
        tags = item.get("tags")
        tag_map = tags if isinstance(tags, dict) else {}
        project_key = str(tag_map.get("project") or "")
        item_id = str(item.get("id") or "")
        item_key = (item_id, project_key)
        if item_id in durable_ids and (not project_key or item_key in durable_keys):
            continue
        if item_key in seen_keys:
            continue
        sources = item.get("source_event_ids")
        if isinstance(sources, (list, tuple)) and any(str(source) in durable_source_ids for source in sources):
            continue
        seen_keys.add(item_key)
        merged.append(_normalize_event_workflow(item))
        if len(merged) >= top_k:
            break
    return merged[:top_k]


def _with_newest_sources(hit: dict[str, object]) -> dict[str, object]:
    """Name only the newest source events: a long task can have hundreds."""
    sources = hit.get("source_event_ids")
    if not isinstance(sources, (list, tuple)) or len(sources) <= _SHOWN_SOURCE_IDS:
        return hit
    return {**hit, "source_event_ids": list(sources[-_SHOWN_SOURCE_IDS:]), "source_event_count": len(sources)}


def _search_diagnostics(
    context: BrainContext,
    *,
    scope: str,
    all_projects: bool,
    durable_hits: list[dict[str, Any]],
) -> dict[str, object]:
    scopes = ["project", "global"] if scope == "all" else [scope]
    matched = {name: 0 for name in scopes}
    for hit in durable_hits:
        hit_scope = str(hit.get("scope") or "")
        if hit_scope in matched:
            matched[hit_scope] += 1
    diagnostics: dict[str, object] = {
        "requested_scope": scope,
        "scopes_searched": scopes,
        "matched": matched,
    }
    if all_projects and scope != "global":
        diagnostics["all_projects"] = True
    else:
        diagnostics["stored_active"] = context.repository.memories.count_memories_by_scope(
            context.project_path, scope=scope
        )
    return diagnostics


def _few_matches_hint(
    opts: dict[str, Any],
    *,
    backend: str,
    durable_hits: list[dict[str, Any]],
    event_workflows: list[dict[str, object]],
    failure_patterns: list[dict[str, object]],
    event_items_searched: bool,
    stored_active: object,
) -> str | None:
    """Advise a bilingual query only when notes were searched and the words, not a filter, missed them."""
    words = set(filter_query_tokens(_tokens(opts["query"])))
    coverages = [float(str(item.get("match_coverage", 0.0))) for item in event_workflows]
    # Failure patterns carry no coverage, and one word of their fixed prefix is enough for a hit.
    coverages += [len(words & set(_tokens(str(item["content"])))) / max(len(words), 1) for item in failure_patterns]
    if backend != "lexical" or durable_hits or max(coverages, default=0.0) > _WEAK_MATCH_COVERAGE:
        return None
    # The stored counts ignore these filters, so a filtered search cannot tell a missing word from a filtered note.
    filtered = any(opts[name] is not None for name in ("kind", "file_path", "since_dt"))
    durable_searched = not filtered and isinstance(stored_active, dict) and any(stored_active.values())
    return _FEW_MATCHES_HINT if event_items_searched or durable_searched else None


@handle_tool_errors
def retrieve_memory_impl(context: BrainContext, **kwargs: Any) -> ToolResult:
    """Search durable memories and event-derived workflows.

    Durable records are returned only in ``memories``; ``similar_workflows``
    contains event-derived workflows. ``search`` reports which scopes were
    searched, how many records matched per scope, and how many active records
    are stored per scope so an empty result set can be interpreted correctly.
    ``search["hint"]`` appears for a weak lexical match and suggests searching
    again with the question in both languages in one query. ``outcome_hints``
    covers both sources once per record.
    """
    session_safety = kwargs.pop("_session_safety", None)
    opts = _parse_retrieve_args(context, kwargs)
    bound_session_id = bind_session_id(context, None)
    durable_hits = _search_durable_memories(
        context,
        query=opts["query"],
        scope=opts["scope"],
        kind=opts["kind"],
        file_path=opts["file_path"],
        since_dt=opts["since_dt"],
        top_k=opts["top_k"],
        all_projects=opts["all_projects"],
        include_superseded=opts["include_superseded"],
        include_embeddings=opts["include_embeddings"],
    )
    event_workflows, failure_patterns, backend, event_items_searched = _retrieve_event_memories(
        context,
        query=opts["query"],
        limit=opts["limit"],
        top_k=opts["top_k"],
        all_projects=opts["all_projects"],
        scope=opts["scope"],
        kind=opts["kind"],
        file_path=opts["file_path"],
        since_dt=opts["since_dt"],
        include_embeddings=opts["include_embeddings"],
        session_safety=session_safety,
    )
    merged_workflows = _merge_workflow_results(durable_hits, event_workflows, opts["top_k"])
    search = _search_diagnostics(
        context,
        scope=opts["scope"],
        all_projects=opts["all_projects"],
        durable_hits=durable_hits,
    )
    hint = _few_matches_hint(
        opts,
        backend=backend,
        durable_hits=durable_hits,
        event_workflows=event_workflows,
        failure_patterns=failure_patterns,
        event_items_searched=event_items_searched,
        stored_active=search.get("stored_active"),
    )
    if hint:
        search["hint"] = hint
    result: dict[str, object] = {
        "memories": durable_hits,
        "similar_workflows": [_with_newest_sources(hit) for hit in merged_workflows],
        "failure_patterns": [_with_newest_sources(hit) for hit in failure_patterns],
        "search": search,
    }
    if backend == "dense":
        result["retrieval_backend"] = backend
    hints = _outcome_hints(_outcome_hint_candidates(durable_hits, merged_workflows))
    if hints:
        result["outcome_hints"] = hints
    tool_args: dict[str, Any] = {
        "query": opts["query"],
        "limit": opts["limit"],
        "top_k": opts["top_k"],
        "scope": opts["scope"],
    }
    if opts["all_projects"]:
        tool_args["all_projects"] = True
    audit_tool_call(
        context,
        tool_name="retrieve_memory",
        tool_args=tool_args,
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=result)


def _outcome_hint_candidates(
    durable_hits: list[dict[str, Any]],
    workflows: list[dict[str, object]],
) -> list[dict[str, object]]:
    candidates: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for item in [*durable_hits, *workflows]:
        tags = item.get("tags")
        tag_map = tags if isinstance(tags, dict) else {}
        project = item.get("project") or item.get("project_path") or tag_map.get("project") or ""
        key = (str(item.get("id") or ""), str(project))
        if key in seen:
            continue
        seen.add(key)
        candidates.append(item)
    return candidates


def _outcome_hints(workflows: list[dict[str, object]]) -> list[dict[str, object]]:
    hints: list[dict[str, object]] = []
    for item in workflows:
        tags = item.get("tags")
        project: object = None
        if isinstance(tags, dict):
            if tags.get("kind") != "workflow":
                continue
            fields = tags.get("outcome_fields")
            present = {field for field in fields.split(",") if field} if isinstance(fields, str) else set()
            project = tags.get("project")
        elif isinstance(tags, list):
            present = {str(tag) for tag in tags if str(tag) in _OUTCOME_HINT_FIELDS}
            if not present:
                continue
            project = item.get("project") or item.get("project_path")
        else:
            continue
        missing = [field for field in _OUTCOME_HINT_FIELDS if field not in present]
        if missing:
            hint: dict[str, object] = {"id": str(item.get("id")), "missing_fields": missing}
            if isinstance(project, str) and project:
                hint["project"] = project
            hints.append(hint)
        if len(hints) == 3:
            break
    return hints


def _memory_items_across_projects(
    context: BrainContext,
    limit: int,
    *,
    types: set[str] | None = None,
    since: datetime | None = None,
    file_path: str | None = None,
) -> list[MemoryItem]:
    """Build memory per project (task ids repeat across projects) and tag each item with its project."""
    items: list[MemoryItem] = []
    for path in context.repository.list_project_paths():
        try:
            events = context.repository.list_visible_events(
                project_path=path,
                types=types,
                since=since,
                file_path=file_path,
                limit=limit,
                exclude_unsafe_summaries=True,
            )
        except PathTraversalError:
            continue
        items.extend(replace(item, tags={**item.tags, "project": path}) for item in MemoryBuilder().build(events))
    return items


def _register_remember(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def remember(
        kind: MemoryKindArg,
        title: str,
        content: str,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int = 3,
        pinned: bool = False,
        scope: Literal["project", "global"] = "project",
        supersedes: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Store a typed, mutable durable memory (decision, gotcha, convention, bug_root_cause, etc.).

        With ``task_id`` the note belongs to that task: ``get_context_pack`` shows it first
        when the task is continued.
        """
        return remember_impl(
            context,
            kind=kind,
            title=title,
            content=content,
            rationale=rationale,
            files=files,
            tags=tags,
            importance=importance,
            pinned=pinned,
            scope=scope,
            supersedes=supersedes,
            task_id=task_id,
        ).model_dump(mode="json")


def _register_supersede_memory(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def supersede_memory(
        old_memory_id: str,
        title: str,
        content: str,
        rationale: str | None = None,
        files: list[str] | None = None,
        tags: list[str] | None = None,
        importance: int | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any]:
        """Replace an existing durable memory with a newer version while preserving lineage."""
        return supersede_memory_impl(
            context,
            old_memory_id=old_memory_id,
            title=title,
            content=content,
            rationale=rationale,
            files=files,
            tags=tags,
            importance=importance,
            pinned=pinned,
        ).model_dump(mode="json")


def _register_manage_memory(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def manage_memory(
        memory_id: str,
        action: Literal["pin", "unpin", "forget"],
    ) -> dict[str, Any]:
        """Pin, unpin, or soft-forget a durable memory by id."""
        return manage_memory_impl(context, memory_id=memory_id, action=action).model_dump(mode="json")


def _register_get_file_history(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def get_file_history(
        path: str,
        limit: int = 25,
        include_symbols: bool = True,
    ) -> dict[str, Any]:
        """Return events, durable memories, active locks, KG relations, and Python AST symbols for a file."""
        return get_file_history_impl(
            context,
            path=path,
            limit=limit,
            include_symbols=include_symbols,
        ).model_dump(mode="json")


def _register_retrieve_memory(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def retrieve_memory(
        query: str,
        limit: int = 5000,
        top_k: int = 5,
        all_projects: bool = False,
        scope: Literal["project", "global", "all"] = "project",
        kind: str | None = None,
        file_path: str | None = None,
        since: str | None = None,
        include_embeddings: bool = False,
        include_superseded: bool = False,
    ) -> dict[str, Any]:
        """Search durable memories first, merged with event-derived workflows, sessions, and failure patterns.

        Durable records appear only in ``memories``; ``similar_workflows`` holds event-derived
        items. ``outcome_hints`` covers durable and workflow records without duplicates.
        Search compares words: if the notes may be in another language than the question, write the
        question in both languages in one query. Include exact names such as files, error texts, or
        identifiers. A weak lexical match returns ``search["hint"]`` with this advice.
        ``kind`` is a memory kind (decision, gotcha, convention, bug_root_cause, preference,
        rejected_alternative, fact) or an event kind such as workflow or failure_pattern.
        """
        return retrieve_memory_impl(
            context,
            query=query,
            limit=limit,
            top_k=top_k,
            all_projects=all_projects,
            scope=scope,
            kind=kind,
            file_path=file_path,
            since=since,
            include_embeddings=include_embeddings,
            include_superseded=include_superseded,
        ).model_dump(mode="json")


@handle_tool_errors
def list_quarantined_memories_impl(context: BrainContext, *, scope: str = "project", limit: int = 50) -> ToolResult:
    if limit < 1 or limit > 100:
        raise UserInputError("limit must be between 1 and 100")
    bound_session_id = bind_session_id(context, None)
    memories = context.repository.memories.list_quarantined_memories(context.project_path, scope=scope, limit=limit)
    audit_tool_call(
        context,
        tool_name="list_quarantined_memories",
        tool_args={"scope": scope, "limit": limit},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data={"memories": memories, "count": len(memories)})


def _register_list_quarantined_memories(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def list_quarantined_memories(
        scope: Literal["project", "global", "all"] = "project",
        limit: int = 50,
    ) -> dict[str, Any]:
        """List quarantined durable memories for security review.

        Quarantined memories are excluded from normal retrieve and context
        until explicitly promoted through ``promote_memory``.
        """
        return list_quarantined_memories_impl(context, scope=scope, limit=limit).model_dump(mode="json")


@handle_tool_errors
def promote_memory_impl(context: BrainContext, memory_id: str) -> ToolResult:
    """Promote a quarantined durable memory back to active status.

    The memory must be quarantined and in scope. Self promotion is not
    allowed: the calling agent cannot promote a memory it created.
    """
    _reject_null_bytes(memory_id)
    bound_session_id = bind_session_id(context, None)
    updated = context.repository.memories.promote_memory(
        context.project_path,
        memory_id,
        agent_id=context.agent_name,
    )
    if updated is None:
        return ToolResult(
            ok=False,
            error=f"Memory {memory_id} not found, not quarantined, out of scope, or self promotion",
            error_code="not_found",
        )
    audit_tool_call(
        context,
        tool_name="promote_memory",
        tool_args={"memory_id": memory_id},
        session_id=bound_session_id,
    )
    return ToolResult(ok=True, data=updated)


def _register_promote_memory(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def promote_memory(memory_id: str) -> dict[str, Any]:
        """Promote a quarantined durable memory back to active status.

        The memory must be quarantined and in scope. Self promotion is not
        allowed: the calling agent cannot promote a memory it created.
        """
        return promote_memory_impl(context, memory_id=memory_id).model_dump(mode="json")


def register_tools(mcp: Any, context: BrainContext) -> None:
    @mcp.tool
    def build_memory(limit: int = 5000) -> dict[str, Any]:
        """Build a semantic memory index from project events for similarity search."""
        return build_memory_impl(context, limit=limit).model_dump(mode="json")

    _register_remember(mcp, context)
    _register_supersede_memory(mcp, context)
    _register_manage_memory(mcp, context)
    _register_get_file_history(mcp, context)
    _register_retrieve_memory(mcp, context)
    _register_list_quarantined_memories(mcp, context)
    _register_promote_memory(mcp, context)
