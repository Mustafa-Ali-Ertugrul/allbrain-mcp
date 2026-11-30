"""Database model for keyed ``save_events`` batch idempotency receipts."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel

from allbrain.models.entities import utc_now


class BatchReceiptRecord(SQLModel, table=True):
    """Idempotency receipt for a keyed ``save_events`` batch.

    One row is claimed per ``(project_id, agent_id, batch_key)`` before any
    event is written. It starts in the ``claimed`` status and stores the
    canonical request hash; the original event IDs produced by the first
    successful write are recorded and the receipt is finalized to
    ``completed`` in the same transaction, so a retry with the same key
    replays the identical result without duplicate writes. The raw request
    payload is never stored. ``agent_id`` is the trusted server-context
    agent identity and is never NULL.
    """

    __table_args__ = (
        UniqueConstraint(
            "project_id", "agent_id", "batch_key", name="uq_batchreceipt_project_agent_key"
        ),
    )

    id: str = Field(primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True, nullable=False)
    agent_id: str = Field(index=True, nullable=False)
    batch_key: str = Field(index=True, nullable=False)
    request_hash: str = Field(nullable=False)
    event_ids_json: str | None = Field(default=None)
    status: str = Field(default="claimed", index=True)
    created_at: datetime = Field(default_factory=utc_now, index=True)
    updated_at: datetime = Field(default_factory=utc_now)
