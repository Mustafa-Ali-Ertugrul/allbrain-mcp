"""Receipt storage for keyed ``save_events`` batch idempotency claims."""

from __future__ import annotations

from sqlalchemy.engine import Engine
from sqlmodel import Session as DbSession
from sqlmodel import select
from uuid6 import uuid7

from allbrain.models.batch_receipt import BatchReceiptRecord
from allbrain.models.entities import utc_now
from allbrain.storage._json import dumps as _dumps_json


class BatchReceiptRepository:
    """Claim-and-finalize receipts that make keyed batches idempotent.

    The receipt row is claimed inside the same write transaction as the
    events, so exactly one concurrent writer can win a batch key (the unique
    constraint on ``(project_id, agent_id, batch_key)`` decides). A failed
    batch rolls the receipt back too, so the key is never poisoned.
    """

    def __init__(self, engine: Engine, *, owns_engine: bool = False):
        self.engine = engine
        self.owns_engine = owns_engine

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def get_by_key(
        self,
        db: DbSession,
        *,
        project_id: int,
        agent_id: str,
        batch_key: str,
    ) -> BatchReceiptRecord | None:
        """Return the existing receipt for ``(project, agent, key)`` if any.

        ``agent_id`` is the trusted server-context agent identity and is
        never NULL, so plain equality matching is exact.
        """
        statement = select(BatchReceiptRecord).where(
            BatchReceiptRecord.project_id == project_id,
            BatchReceiptRecord.agent_id == agent_id,
            BatchReceiptRecord.batch_key == batch_key,
        )
        return db.exec(statement).first()

    def insert_receipt(
        self,
        db: DbSession,
        *,
        project_id: int,
        agent_id: str,
        batch_key: str,
        request_hash: str,
    ) -> BatchReceiptRecord:
        """Claim a new receipt in the ``claimed`` status.

        Raises ``IntegrityError`` when another writer already claimed
        ``(project_id, agent_id, batch_key)``. The claim only becomes
        authoritative once :meth:`finalize_receipt` records the event IDs
        and the surrounding transaction commits.
        """
        receipt = BatchReceiptRecord(
            id=str(uuid7()),
            project_id=project_id,
            agent_id=agent_id,
            batch_key=batch_key,
            request_hash=request_hash,
        )
        db.add(receipt)
        db.flush()
        return receipt

    def finalize_receipt(
        self,
        db: DbSession,
        receipt: BatchReceiptRecord,
        *,
        event_ids: list[str],
    ) -> None:
        """Record the produced event IDs and mark the receipt completed.

        Must run inside the same write transaction as the event writes so a
        failed batch rolls the claim back with everything else.
        """
        receipt.event_ids_json = _dumps_json(event_ids)
        receipt.status = "completed"
        receipt.updated_at = utc_now()
        db.add(receipt)
        db.flush()
