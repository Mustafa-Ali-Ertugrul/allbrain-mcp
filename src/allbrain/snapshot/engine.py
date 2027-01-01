from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from allbrain.snapshot.visibility import select_visible_snapshot_events


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    project_id: int
    created_at: datetime
    event_cursor: str | None
    state: dict[str, Any]
    metadata: dict[str, Any] = {}


class SnapshotEngine:
    def __init__(self, builder, snapshot_repo):
        self.builder = builder
        self.snapshot_repo = snapshot_repo

    def build_snapshot(self, *, project_id: int, events):
        raw_events = list(events)
        visible_events = select_visible_snapshot_events(
            raw_events, valid_sessions=self.snapshot_repo.session_ids(project_id)
        )
        state, metadata = self.builder.build(visible_events)
        event_cursor = raw_events[-1].id if raw_events else None
        # An event aborted after it was read is in this state; the lower count then makes the snapshot stale.
        aborted = self.snapshot_repo.aborted_ids_through_cursor(project_id=project_id, event_cursor=event_cursor)
        metadata["aborted_count_through_cursor"] = len(aborted - {event.id for event in raw_events})
        return self.snapshot_repo.save(
            project_id=project_id,
            event_cursor=event_cursor,
            state=state,
            metadata=metadata,
            replace_existing=True,
        )
