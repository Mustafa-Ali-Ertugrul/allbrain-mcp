from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import Index, UniqueConstraint
from sqlmodel import Field, SQLModel


def utc_now() -> datetime:
    return datetime.now(UTC)


class Project(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    canonical_project_path: str = Field(index=True, unique=True)
    key: str = Field(index=True, unique=True)
    name: str
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    next_event_position: int = Field(default=1)


CLAUDE_HOOK_CLIENT_NAME = "claude-code-hook"
"""client_name of the short-lived session row written by `allbrain hook --claude`."""


class Session(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    agent_name: str
    server_instance_id: str | None = Field(default=None, index=True)
    client_name: str | None = None
    client_version: str | None = None
    started_at: datetime = Field(default_factory=utc_now)
    last_heartbeat_at: datetime | None = Field(default_factory=utc_now, index=True)
    ended_at: datetime | None = None
    status: str = Field(default="active", index=True)
    close_reason: str | None = None


class Event(SQLModel, table=True):
    __table_args__ = (
        Index("ix_event_project_id_id", "project_id", "id"),
        Index("ix_event_stream_position", "stream_position"),
        Index("ix_event_project_type_created", "project_id", "type", "created_at"),
        Index("ix_event_session_type_created", "session_id", "type", "created_at"),
        Index("ix_event_project_file_path", "project_id", "file_path"),
        # DB-level stream invariant: one position per project (see Alembic 0002).
        UniqueConstraint("project_id", "stream_position", name="uq_event_project_stream_position"),
    )

    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    session_id: int = Field(foreign_key="session.id", index=True)
    agent_id: str | None = Field(default=None, index=True)
    type: str = Field(index=True)
    source: str = Field(default="agent", index=True)
    file_path: str | None = None
    payload_json: str
    payload_version: int = Field(default=1, ge=1)
    task_hint: str | None = None
    importance: int | None = Field(default=None, ge=1, le=5)
    impact_score: float | None = Field(default=None, ge=0.0, le=1.0)
    caused_by: str | None = Field(default=None, foreign_key="event.id")
    branch: str | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utc_now, index=True)
    stream_position: int = Field(nullable=False)
    integrity_hash: str | None = Field(default=None, index=True)
    meta_json: str | None = Field(default=None)
    status: str = Field(default="active", index=True)


class SnapshotRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    event_cursor: str | None = Field(default=None, index=True)
    state_json: str
    metadata_json: str
    created_at: datetime = Field(default_factory=utc_now, index=True)


class QueueItemRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    # Project scope: new rows always carry the enqueueing project; legacy rows
    # stay NULL and fail closed for claim/preview/recovery (see Alembic 0007).
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    idempotency_key: str = Field(index=True, unique=True)
    workflow_id: str = Field(index=True)
    task_id: str = Field(index=True)
    node_id: str = Field(index=True)
    agent_id: str = Field(index=True)
    state: str = Field(default="queued", index=True)
    payload_json: str
    attempts: int = Field(default=0)
    lease_id: str | None = Field(default=None, index=True)
    leased_by: str | None = Field(default=None, index=True)
    lease_expires_at: datetime | None = Field(default=None, index=True)
    created_at: datetime = Field(default_factory=utc_now, index=True)
    updated_at: datetime = Field(default_factory=utc_now, index=True)


class WorkerLeaseRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    queue_item_id: str = Field(foreign_key="queueitemrecord.id", index=True)
    worker_id: str = Field(index=True)
    state: str = Field(default="active", index=True)
    acquired_at: datetime = Field(default_factory=utc_now, index=True)
    renewed_at: datetime = Field(default_factory=utc_now, index=True)
    expires_at: datetime = Field(index=True)
    released_at: datetime | None = Field(default=None, index=True)


class WorkerHeartbeatRecord(SQLModel, table=True):
    worker_id: str = Field(primary_key=True)
    status: str = Field(default="active", index=True)
    started_at: datetime = Field(default_factory=utc_now, index=True)
    last_seen_at: datetime = Field(default_factory=utc_now, index=True)
    metadata_json: str = Field(default="{}")


class MemoryRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    project_id: int | None = Field(default=None, foreign_key="project.id", index=True)
    scope: str = Field(default="project", index=True)
    kind: str = Field(index=True)
    title: str
    content: str
    rationale: str | None = None
    files_json: str = "[]"
    tags_json: str = "[]"
    importance: int = Field(default=3, ge=1, le=5)
    pinned: bool = Field(default=False, index=True)
    status: str = Field(default="active", index=True)
    superseded_by: str | None = None
    source_event_id: str | None = None
    agent_id: str | None = Field(default=None, index=True)
    embedding_json: str | None = None
    created_at: datetime = Field(default_factory=utc_now, index=True)
    updated_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime | None = Field(default=None, index=True)


class PathLockRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    path_pattern: str = Field(index=True)
    owner_agent: str = Field(index=True)
    task_id: str | None = None
    reason: str | None = None
    acquired_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime = Field(index=True)
    released_at: datetime | None = Field(default=None, index=True)


class AgentMessageRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    from_agent: str = Field(index=True)
    to_agent: str = Field(index=True)
    channel: str = Field(default="direct", index=True)
    thread_id: str | None = Field(default=None, index=True)
    task_id: str | None = None
    subject: str | None = None
    body: str
    requires_ack: bool = Field(default=False)
    read_at: datetime | None = None
    acked_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now, index=True)


class AgentMessageReceiptRecord(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("message_id", "agent_id", name="uq_agentmessagereceipt_message_agent"),)

    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    message_id: str = Field(foreign_key="agentmessagerecord.id", index=True)
    agent_id: str = Field(index=True)
    read_at: datetime | None = None
    acked_at: datetime | None = None
    created_at: datetime = Field(default_factory=utc_now, index=True)


class ApprovalCheckpointRecord(SQLModel, table=True):
    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    task_id: str | None = None
    requested_by: str
    action: str
    summary: str
    details_json: str = "{}"
    status: str = Field(default="pending", index=True)
    decided_by: str | None = None
    decided_at: datetime | None = None
    comment: str | None = None
    created_at: datetime = Field(default_factory=utc_now, index=True)
