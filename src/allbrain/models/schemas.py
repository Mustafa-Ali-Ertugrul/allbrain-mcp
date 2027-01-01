from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from allbrain.events import EventType
from allbrain.events.schemas import normalize_event_type_name
from allbrain.security.input_guard import sanitize_input_value
from allbrain.security.redaction import _get_max_sanitize_depth, sanitize_payload


class UserInputError(ValueError):
    """Raised when user-provided input is invalid.
    This is distinguishable from internal ValueError by exception handler,
    so user-visible validation errors are not confused with system errors.
    """

    pass


_MAX_PAYLOAD_BYTES = 250_000
_MAX_DICT_BYTES = 50_000


def _get_max_payload_bytes() -> int:
    """Read max payload size from env (ALLBRAIN_MAX_PAYLOAD_BYTES).

    Default 250KB, max 1MB (1_048_576). Bounds-checked to prevent
    misconfiguration DoS or accidental disablement.
    """
    import os

    raw = os.environ.get("ALLBRAIN_MAX_PAYLOAD_BYTES", "").strip()
    if not raw:
        return _MAX_PAYLOAD_BYTES
    try:
        val = int(raw)
    except ValueError:
        return _MAX_PAYLOAD_BYTES
    return max(1_000, min(1_048_576, val))


def max_payload_bytes() -> int:
    """Public accessor for the effective payload size cap."""
    return _get_max_payload_bytes()


def payload_utf8_size(value: Any) -> int:
    """Size in UTF-8 bytes of the compact JSON dump of *value*.

    Non-ASCII text (e.g. Turkish letters, emoji) is counted as its real UTF-8
    bytes, not as ``\\uXXXX`` escapes, so the cap reflects the stored size.
    """
    import json

    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _coerce_iso_datetime(value: Any) -> Any:
    """Coerce ISO 8601 strings into ``datetime`` for strict-mode models.

    MCP clients transmit datetime fields as JSON strings, but Pydantic v2
    ``strict=True`` rejects ``str`` for ``datetime`` fields. This helper is used
    by ``mode="before"`` validators so that strings such as
    ``"2026-07-17T00:00:00Z"``, ``"2026-07-17T23:59:59+03:00"`` and naive ISO
    timestamps are accepted, while invalid strings still raise a validation
    error and non-string inputs (e.g. real ``datetime`` objects) pass through
    unchanged.

    Naive datetimes (whether parsed from a string or passed directly) are
    assumed to be UTC so that downstream range comparisons never mix
    offset-naive and offset-aware values.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return value
        # ``datetime.fromisoformat`` accepts "+00:00" but historically not the
        # trailing "Z"; normalize it for broad ISO 8601 compatibility.
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        value = datetime.fromisoformat(text)
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _coerce_bool(value: Any) -> Any:
    """Coerce common truthy/falsey string forms into ``bool``.

    MCP clients may transmit boolean flags as JSON strings (e.g. ``"true"``),
    which Pydantic v2 ``strict=True`` rejects. This helper accepts the usual
    string spellings while leaving real booleans and other types unchanged so
    invalid values still raise a validation error.
    """
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes", "on"}:
            return True
        if lowered in {"false", "0", "no", "off"}:
            return False
    return value


def _check_null_bytes_recursive(obj: Any, *, _depth: int = 0) -> None:
    """Reject null bytes in strings, dict keys/values, and list items.

    Depth is bounded to prevent RecursionError on adversarially deep input.
    """
    if _depth > 64:
        raise ValueError("input exceeds maximum nesting depth")
    if isinstance(obj, str):
        if "\x00" in obj:
            raise ValueError("null byte (\\x00) is not allowed in input")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and "\x00" in k:
                raise ValueError("null byte (\\x00) is not allowed in input")
            _check_null_bytes_recursive(v, _depth=_depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _check_null_bytes_recursive(item, _depth=_depth + 1)


_INT64_SIGNED_MIN = -(2**63)
_INT64_UNSIGNED_MAX = 2**64 - 1


def _reject_int_overflow(obj: Any, *, _depth: int = 0) -> None:
    """Reject integers outside the 64-bit range, which other JSON readers would round."""
    if _depth > 64:
        raise ValueError("input exceeds maximum nesting depth")
    if isinstance(obj, bool):
        return
    if isinstance(obj, int):
        if obj < _INT64_SIGNED_MIN or obj > _INT64_UNSIGNED_MAX:
            raise ValueError("integer exceeds 64-bit range")
    elif isinstance(obj, dict):
        for v in obj.values():
            _reject_int_overflow(v, _depth=_depth + 1)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            _reject_int_overflow(item, _depth=_depth + 1)


# Top-level payload keys owned by the server: a client-supplied value would be
# silently dropped or rewritten by the storage layer (integrity hash chain,
# quarantine metadata), so they are rejected up front instead.
_RESERVED_PAYLOAD_KEYS: frozenset[str] = frozenset({"integrity_hash", "_meta"})
# The only server-injected _meta shape that reaches save_event validation:
# events.py injects ``_meta.quarantined = True`` before validation.
_QUARANTINE_META_KEYS: frozenset[str] = frozenset({"quarantined"})

# Task kinds honoured by create_task (docstring + peer scoring table).
TASK_KINDS: frozenset[str] = frozenset(
    {"architecture", "bugfix", "design", "implementation", "refactor", "research", "review", "reasoning", "testing"}
)


def _payload_depth(obj: Any, *, depth: int = 0) -> int:
    """Return the nesting depth of the deepest leaf in *obj* (root is depth 0)."""
    if not isinstance(obj, (dict, list)):
        return depth
    children = obj.values() if isinstance(obj, dict) else obj
    return max((_payload_depth(item, depth=depth + 1) for item in children), default=depth)


def _validate_payload_numbers(value: Any, *, path: str = "$") -> list[str]:
    """Collect paths of numbers that storage cannot represent faithfully.

    NaN / Infinity floats are silently coerced to null by JSON serialisation,
    and integers outside the 64-bit range fail serialisation entirely.  Reject
    them up front so the MCP layer answers with a structured validation_error.
    """
    problems: list[str] = []
    if isinstance(value, bool):
        return problems
    if isinstance(value, float):
        if not math.isfinite(value):
            problems.append(f"{path}: non-finite float ({value!r}) cannot be stored")
    elif isinstance(value, int):
        if value < _INT64_SIGNED_MIN or value > _INT64_UNSIGNED_MAX:
            problems.append(f"{path}: integer {value} exceeds 64-bit range")
    elif isinstance(value, dict):
        for key, item in value.items():
            problems.extend(_validate_payload_numbers(item, path=f"{path}.{key}"))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for index, item in enumerate(value):
            problems.extend(_validate_payload_numbers(item, path=f"{path}[{index}]"))
    return problems


class BaseInputModel(BaseModel):
    """Base for all input models with security validation.

    Rejects null bytes, sanitizes strings for prompt injection,
    and enforces size limits on dict fields to prevent DoS attacks.
    All MCP tool input models should inherit from this.

    Legacy/server-context fields such as ``project_path`` are stripped
    before validation: project binding always comes from BrainContext,
    never from client or wrapper kwargs. Stripping (rather than rejecting)
    keeps ``extra='forbid'`` tools compatible with older MCP clients and
    internal wrappers that still pass ``project_path=context.project_path``.
    """

    @model_validator(mode="before")
    @classmethod
    def _strip_server_context_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        # Copy only when a legacy key is present to avoid unnecessary allocs.
        if "project_path" not in data:
            return data
        cleaned = dict(data)
        cleaned.pop("project_path", None)
        return cleaned

    @field_validator("*", mode="after")
    @classmethod
    def _reject_null_bytes(cls, v: Any) -> Any:
        _check_null_bytes_recursive(v)
        return v

    @field_validator("*", mode="after")
    @classmethod
    def _sanitize_strings(cls, v: Any) -> Any:
        if isinstance(v, (str, dict, list)):
            return sanitize_input_value(v)
        return v

    @model_validator(mode="after")
    def _check_dict_sizes(self) -> BaseInputModel:
        """Enforce size limits on all non-payload dict-typed fields.

        Payload size is enforced by ``SaveEventInput.validate_payload_size``
        (which reads ``ALLBRAIN_MAX_PAYLOAD_BYTES`` from env), so this
        validator skips payload fields to avoid a duplicate check with a
        potentially stale default value. Non-payload dicts (e.g. ``objective``)
        are capped at ``_MAX_DICT_BYTES``.
        """
        import json

        for field_name, field_value in self.__dict__.items():
            if not isinstance(field_value, dict):
                continue
            if "payload" in field_name:
                continue  # delegated to SaveEventInput.validate_payload_size
            raw = json.dumps(field_value)
            if len(raw) > _MAX_DICT_BYTES:
                raise ValueError(
                    f"field '{field_name}' exceeds maximum size of {_MAX_DICT_BYTES // 1000}KB (got {len(raw)} bytes)"
                )
        return self


class SaveEventInput(BaseInputModel):
    """Input model for save_event MCP tool.

    Validates event type, payload size, and optional metadata fields.
    Inherits security validation from BaseInputModel.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    type: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any]
    file_path: str | None = Field(default=None, max_length=4000)
    source: str = Field(default="agent", min_length=1, max_length=100)
    session_id: int | None = None
    agent_id: str | None = None
    task_hint: str | None = Field(default=None, max_length=4000)
    importance: int | None = Field(default=None, ge=1, le=5)
    impact_score: float | None = Field(default=None, ge=0.0, le=1.0)
    caused_by: str | None = Field(default=None, max_length=255)
    branch: str | None = Field(default=None, max_length=255)

    @model_validator(mode="before")
    @classmethod
    def _reject_reserved_payload_keys(cls, data: Any) -> Any:
        """Reject server-owned top-level payload keys and excessive nesting.

        ``integrity_hash`` is dropped by the integrity hash chain and ``_meta``
        is rewritten by it, so a client-supplied value can never be stored
        faithfully. Nesting beyond the sanitize depth limit is silently masked,
        so it is rejected instead of stored under false pretences.
        """
        if not isinstance(data, dict):
            return data
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return data
        if _payload_depth(payload) > _get_max_sanitize_depth():
            raise ValueError(
                f"payload nesting depth exceeds the sanitize limit of {_get_max_sanitize_depth()}; "
                "deeper values would be silently masked"
            )
        for key in _RESERVED_PAYLOAD_KEYS:
            if key not in payload:
                continue
            if key == "_meta":
                meta = payload["_meta"]
                if isinstance(meta, dict) and set(meta) <= _QUARANTINE_META_KEYS:
                    continue  # server-injected quarantine mark only
            raise ValueError(f"reserved top-level payload key {key!r} is managed by the server and cannot be supplied")
        return data

    @field_validator("payload")
    @classmethod
    def validate_payload_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        value = sanitize_payload(value)
        problems = _validate_payload_numbers(value)
        if problems:
            raise ValueError("payload cannot be stored faithfully: " + "; ".join(problems))
        size = payload_utf8_size(value)
        max_bytes = max_payload_bytes()
        if size > max_bytes:
            raise ValueError(f"payload exceeds maximum size of {max_bytes // 1000}KB (got {size // 1000}KB)")
        return value

    @field_validator("type")
    @classmethod
    def validate_type(cls, value: str) -> str:
        value = normalize_event_type_name(value)
        if value == EventType.QUARANTINE_LIFTED.value:
            raise ValueError("quarantine_lifted is written by promote_event only, after another agent's review")
        return value

    @model_validator(mode="after")
    def validate_task_payload(self) -> SaveEventInput:
        task_events_requiring_id = {
            EventType.TASK_ASSIGNED.value,
            EventType.SELECTION_DECISION.value,
            EventType.TASK_FAILED.value,
            EventType.TASK_DEPENDENCY_ADDED.value,
            EventType.TASK_PRIORITY_CHANGED.value,
            EventType.TASK_UPDATED.value,
            EventType.TASK_DELETED.value,
            EventType.HANDOFF_CREATED.value,
        }
        if self.type in task_events_requiring_id and not self.payload.get("task_id"):
            raise ValueError(f"{self.type} payload must include task_id")
        if self.type == EventType.TASK_DEPENDENCY_ADDED.value and not self.payload.get("depends_on"):
            raise ValueError("task_dependency_added payload must include depends_on")
        if self.type == EventType.TASK_PRIORITY_CHANGED.value and "new" not in self.payload:
            raise ValueError("task_priority_changed payload must include new")
        self._check_projected_task_fields()
        return self

    def _check_projected_task_fields(self) -> None:
        """Reject values the task projection cannot use, so the writer hears about it."""
        if self.type not in (
            EventType.TASK_CREATED.value,
            EventType.TASK_UPDATED.value,
            EventType.TASK_PRIORITY_CHANGED.value,
        ):
            return
        for key in ("priority", "new"):
            value = self.payload.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(f"{self.type} payload {key} must be an integer, for example 3")
        files = self.payload.get("related_files")
        if files is not None and not (isinstance(files, list) and all(isinstance(item, str) for item in files)):
            raise ValueError(f"{self.type} payload related_files must be a list of paths")


class ListEventsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: int | None = None
    type: str | None = None
    types: list[str] | None = Field(default=None, max_length=100)
    exclude_types: list[str] | None = Field(default=None, max_length=100)
    include_audit: bool = True
    file_path: str | None = Field(default=None, max_length=4000)
    text_query: str | None = Field(default=None, max_length=1000)
    # No max_length: match SaveEventInput.agent_id so long ids stay queryable.
    agent_id: str | None = None
    branch: str | None = Field(default=None, max_length=255)
    since: datetime | None = None
    until: datetime | None = None
    limit: int = Field(default=50, ge=1, le=1000)
    # Sprint 74: cursor pagination + summary mode.
    cursor: str | None = Field(default=None, max_length=64)
    summary: bool = False
    # §1 Security: exclude quarantined events from default context
    include_quarantined: bool = False
    # Ordering: "asc" (oldest first, cursor-paginated) or "desc" (newest first).
    order: Literal["asc", "desc"] = "asc"

    @field_validator("since", "until", mode="before")
    @classmethod
    def coerce_iso_datetime(cls, value: Any) -> Any:
        return _coerce_iso_datetime(value)

    @field_validator("summary", "include_audit", mode="before")
    @classmethod
    def coerce_summary_flag(cls, value: Any) -> Any:
        return _coerce_bool(value)

    @field_validator("type")
    @classmethod
    def validate_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_event_type_name(value)

    @field_validator("types", "exclude_types")
    @classmethod
    def validate_type_lists(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return [normalize_event_type_name(item) for item in value]

    @model_validator(mode="after")
    def validate_time_range(self) -> ListEventsInput:
        if self.since is not None and self.until is not None and self.since > self.until:
            raise ValueError("since must be less than or equal to until")
        return self


class ResumeProjectInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)
    include_git: bool = True
    use_snapshot: bool = True
    # Agents should get compact context by default; pass detail="full" for dumps.
    detail: str = Field(default="slim", pattern="^(slim|full)$")
    # §1 Security: exclude quarantined events from default resume context
    include_quarantined: bool = False


class ContextPackInput(BaseInputModel):
    """Compact multi-source context for agents (Sprint B)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str | None = Field(default=None, max_length=255)
    query: str | None = Field(default=None, max_length=4000)
    window_hours: int = Field(default=24, ge=1, le=720)
    limit: int = Field(default=500, ge=1, le=5000)
    include_git: bool = True
    top_k: int = Field(default=5, ge=1, le=50)
    event_limit: int = Field(default=30, ge=1, le=100)
    session_limit: int = Field(default=20, ge=1, le=150)
    session_detail_limit: int = Field(default=8, ge=0, le=50)
    max_tokens: int | None = Field(default=None, ge=100, le=200_000)
    exclude_audit: bool = True
    include_global_memory: bool = True

    @field_validator("exclude_audit", "include_global_memory", mode="before")
    @classmethod
    def coerce_pack_flags(cls, value: Any) -> Any:
        return _coerce_bool(value)


class CreateSnapshotInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)
    force: bool = False
    include_derived: bool = False


class GitContextInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class RecentChangesInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=10, ge=1, le=100)


class WorkSummaryInput(BaseInputModel):
    """Validated time window for cross-branch Git work summaries."""

    model_config = ConfigDict(extra="forbid", strict=True)

    since: datetime | None = None
    until: datetime | None = None
    limit: int = Field(default=100, ge=1, le=1000)

    @field_validator("since", "until", mode="before")
    @classmethod
    def coerce_iso_datetime(cls, value: Any) -> Any:
        return _coerce_iso_datetime(value)

    @model_validator(mode="after")
    def validate_window(self) -> WorkSummaryInput:
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError("since must be earlier than until")
        return self


class ConflictInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)
    threshold: float = Field(default=0.7, ge=0.0, le=1.0)


class IntentInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)
    include_git: bool = True
    use_snapshot: bool = True


class CreateTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # 255 matches the neighbouring task id fields (claim_task/agent_id/memory ids)
    # and is far below the 10,000-char ids that were silently accepted before.
    task_id: str | None = Field(default=None, max_length=255)
    goal: str = Field(min_length=1, max_length=10000)
    kind: str = Field(default="implementation", min_length=1, max_length=50)
    related_files: list[str] = Field(default_factory=list, max_length=50)
    priority: int = Field(default=3, ge=1, le=5)
    agent_id: str | None = Field(default=None, max_length=255)
    enqueue: bool = False

    @field_validator("kind")
    @classmethod
    def validate_kind(cls, value: str) -> str:
        if value not in TASK_KINDS:
            raise UserInputError(f"invalid kind '{value}'; allowed: {', '.join(sorted(TASK_KINDS))}")
        return value

    @field_validator("related_files")
    @classmethod
    def validate_related_files(cls, v: list[str]) -> list[str]:
        for i, item in enumerate(v):
            if len(item) > 512:
                raise UserInputError(f"related_files[{i}] exceeds 512 characters")
        if len(v) > 50:
            raise UserInputError("related_files must have at most 50 items")
        return v


class AssignTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    agent_id: str | None = Field(default=None, max_length=255)
    limit: int = Field(default=5000, ge=1, le=50000)


class HandoffTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    from_agent: str = Field(min_length=1)
    to_agent: str | None = None
    reason: str | None = None
    limit: int = Field(default=5000, ge=1, le=50000)


class TaskDependencyInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    depends_on: str = Field(min_length=1)


class TaskPriorityInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    old: int | None = Field(default=None, ge=1, le=5)
    new: int = Field(ge=1, le=5)


class UpdateTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    goal: str | None = Field(default=None, min_length=1, max_length=10000)
    kind: str | None = Field(default=None, min_length=1, max_length=50)
    related_files: list[str] | None = Field(default=None, max_length=50)
    next_step: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def validate_change(self) -> UpdateTaskInput:
        if self.goal is None and self.kind is None and self.related_files is None and self.next_step is None:
            raise UserInputError("update_task needs goal, kind, related_files or next_step")
        if self.kind is not None and self.kind not in TASK_KINDS:
            raise UserInputError(f"invalid kind '{self.kind}'; allowed: {', '.join(sorted(TASK_KINDS))}")
        return self

    @field_validator("related_files")
    @classmethod
    def validate_related_files(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        for i, item in enumerate(v):
            if len(item) > 512:
                raise UserInputError(f"related_files[{i}] exceeds 512 characters")
        if len(v) > 50:
            raise UserInputError("related_files must have at most 50 items")
        return v


class DeleteTaskInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(min_length=1)
    reason: str | None = Field(default=None, max_length=1000)


class ClaimTaskInput(BaseInputModel):
    """Input for claim_task: exact task_id match when provided, otherwise pool claim."""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str | None = Field(default=None, min_length=1, max_length=255)
    workflow_id: str | None = Field(default=None, min_length=1, max_length=255)
    lease_ttl_seconds: int = Field(default=120, ge=30, le=3600)
    include_shared_pool: bool = True
    rescue_expired: bool = True


class PreviewClaimableTasksInput(BaseInputModel):
    """Read-only preview input for claimable queue items (no lease, no recovery)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    workflow_id: str | None = Field(default=None, min_length=1, max_length=255)
    include_shared_pool: bool = True
    limit: int = Field(default=50, ge=1, le=500)


class ClaimableTaskPreview(BaseModel):
    """Single entry in a preview_claimable_tasks result."""

    queue_item_id: str
    task_id: str
    workflow_id: str
    node_id: str
    agent_id: str
    state: str
    attempts: int
    priority: int
    lease_id: str | None = None
    lease_expires_at: str | None = None
    expired_lease: bool = False


class OrchestratorInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)
    include_git: bool = True
    use_snapshot: bool = True
    detail: str = Field(default="slim", pattern="^(slim|full)$")


class RunDecisionPipelineInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    objective: dict[str, Any]
    execute_mode: str = Field(default="event_only", pattern="^(event_only|mock_runtime|queued_runtime)$")
    limit: int = Field(default=5000, ge=1, le=50000)
    simulate_before_execute: bool = False
    risk_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    enable_counterfactual: bool = False
    counterfactual_limit: int = Field(default=3, ge=1, le=100)
    regret_threshold: float = Field(default=0.20, ge=0.0, le=1.0)
    enable_scenarios: bool = False
    scenarios_limit: int = Field(default=4, ge=1, le=20)
    scenario_recommendation_threshold: float = Field(default=0.50, ge=0.0, le=1.0)
    enable_foresight: bool = False
    foresight_limit: int = Field(default=5, ge=1, le=20)
    max_horizon: int = Field(default=5, ge=1, le=20)
    enable_meta_reasoning: bool = False
    enable_uncertainty: bool = False
    enable_information_seeking: bool = False


class ObserveWorldInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    limit: int = Field(default=5000, ge=1, le=50000)


class SimulateActionInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class CounterfactualInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    counterfactual_limit: int = Field(default=3, ge=1, le=100)


class AlternativeRankingInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    actions: list[str] = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class GenerateScenariosInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    scenarios_limit: int = Field(default=4, ge=1, le=20)


class EvaluateScenariosInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    scenarios: list[dict[str, Any]] = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class GenerateFuturePlansInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    foresight_limit: int = Field(default=5, ge=1, le=20)
    max_horizon: int = Field(default=5, ge=1, le=20)


class EvaluatePlanInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    actions: list[str] = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    max_horizon: int = Field(default=5, ge=1, le=20)


class ExplainDecisionInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan_id: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class EstimateConfidenceInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    plan_id: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class EstimateUncertaintyInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision_id: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class DetectKnowledgeGapsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision_id: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class IdentifyInformationNeedsInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision_id: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class EstimateInformationGainInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)


class QueryBeliefInput(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    context_key: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    prior_alpha: float = Field(default=1.0, ge=0.0)
    prior_beta: float = Field(default=1.0, ge=0.0)


class EstimateInformationGainV2Input(BaseInputModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: str = Field(min_length=1)
    context_key: str = Field(min_length=1)
    limit: int = Field(default=5000, ge=1, le=50000)
    prior_alpha: float = Field(default=1.0, ge=0.0)
    prior_beta: float = Field(default=1.0, ge=0.0)


class EventRead(BaseModel):
    id: str
    project_id: int
    session_id: int
    agent_id: str | None = None
    type: str
    source: str
    file_path: str | None
    payload: dict[str, Any]
    task_hint: str | None
    importance: int | None
    impact_score: float | None = None
    caused_by: str | None = None
    branch: str | None = None
    created_at: datetime
    payload_version: int = Field(default=1, ge=1)
    stream_position: int | None = None
    # Security: quarantine flag derived from payload _meta (§1 defense)
    quarantined: bool = False


class ToolResult(BaseModel):
    ok: bool
    data: Any | None = None
    error: str | None = None
    error_code: str | None = None


class ListEventsPage(BaseModel):
    """Paginated ``list_events`` response (Sprint 74).

    Returned when the caller opts into pagination via a ``cursor`` argument.
    ``next_cursor`` is the ID of the last event in this page; pass it back on
    the next call to fetch the following page. ``has_more`` (and its alias
    ``truncated``) indicate that additional events exist beyond this page.
    """

    events: list[EventRead]
    next_cursor: str | None = None
    has_more: bool = False
    truncated: bool = False


class ListEventsSummary(BaseModel):
    """Aggregated ``list_events`` response (Sprint 74).

    Returned when ``summary=True``. Provides counts grouped by type, agent,
    and calendar date without transmitting individual event records, keeping
    the payload small for large time windows.
    """

    total: int
    by_type: dict[str, int] = Field(default_factory=dict)
    by_agent: dict[str, int] = Field(default_factory=dict)
    by_date: dict[str, int] = Field(default_factory=dict)
    first_event_at: datetime | None = None
    last_event_at: datetime | None = None
