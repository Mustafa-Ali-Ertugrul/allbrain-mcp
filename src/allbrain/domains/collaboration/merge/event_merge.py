from __future__ import annotations

from allbrain.domains.collaboration.conflict.scoring import event_file
from allbrain.events import EventType
from allbrain.models.schemas import EventRead


class EventMergeEngine:
    def merge(self, events: list[EventRead], resolved_conflicts: list[dict]) -> list[EventRead]:
        resolved_with_winner = [item for item in resolved_conflicts if item.get("winner_event_id")]
        loser_ids = {
            event_id
            for item in resolved_with_winner
            for event_id in item["conflict"]["evidence_event_ids"]
            if event_id != item["winner_event_id"]
        }
        unresolved_ids = {
            event_id
            for item in resolved_conflicts
            if not item.get("winner_event_id")
            for event_id in item["conflict"]["evidence_event_ids"]
        }
        by_file: dict[str, EventRead] = {}
        merged: list[EventRead] = []
        for event in events:
            if event.id in loser_ids:  # one lost conflict is enough, even if it won another one
                continue
            file = event_file(event) if event.type == EventType.FILE_MODIFIED.value else None
            if file and event.id not in unresolved_ids:
                by_file[file] = event
                continue
            merged.append(event)
        merged.extend(by_file.values())
        return sorted(merged, key=lambda event: event.id)
