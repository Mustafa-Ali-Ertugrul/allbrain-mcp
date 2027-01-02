from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from allbrain.security.quarantine import compute_promoted_set, filter_quarantined


def select_visible_snapshot_events(events: Iterable[Any], *, valid_sessions: set[int | None]) -> list[Any]:
    """Select visible events and drop summaries that reference tainted or unknown sessions."""
    raw = list(events)
    promoted_ids = compute_promoted_set(filter_quarantined(raw))
    visible = filter_quarantined(raw, promoted_ids)
    tainted_sessions = {event.session_id for event in raw if event.quarantined and event.id not in promoted_ids}

    return [
        event
        for event in visible
        if event.type != "session_summary" or _summary_is_safe(event, valid_sessions, tainted_sessions)
    ]


def _summary_is_safe(event, valid_sessions: set[int | None], tainted_sessions: set[int | None]) -> bool:
    payload = event.payload
    if not isinstance(payload, dict):
        return False
    source_id = payload.get("session_id", event.session_id)
    if isinstance(source_id, str) and source_id.isascii() and source_id.isdigit():
        source_id = int(source_id)
    if (
        type(source_id) is not int
        or not 1 <= source_id <= 9223372036854775807
        or event.session_id not in valid_sessions
        or source_id not in valid_sessions
    ):
        return False
    return not ({source_id, event.session_id} & tainted_sessions)
