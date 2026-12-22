"""Regression tests for context-pack file-history and staleness projection.

Both cases cover the same defect class: a bounded recent-event page drives
file history even when later session noise crowds real file events out, and
staleness reports the source store's latest event even after the returned
page is emptied by budget trimming.
"""

from __future__ import annotations

from pathlib import Path

from allbrain.server.context import BrainContext
from allbrain.server.tools.context_pack import get_context_pack_impl
from allbrain.server.tools.events import save_event_impl
from tests._helpers import make_context


def _append_session_noise(context: BrainContext, *, count: int, event_type: str = "session_started") -> None:
    for index in range(count):
        context.repository.append_event(
            project_path=context.project_path,
            session_id=context.active_session_id,
            type=event_type,
            source="agent",
            payload={"session_id": context.active_session_id, "index": index},
        )


def test_file_history_survives_session_noise_starvation(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    file_event = save_event_impl(
        context,
        type="file_modified",
        payload={"note": "older visible file event"},
        file_path="starved.py",
    )
    assert file_event.ok, file_event.error
    _append_session_noise(context, count=60)

    result = get_context_pack_impl(context, include_git=False, event_limit=5, window_hours=24)
    assert result.ok is True, result.error
    pack = result.data

    # The bounded recent-event page is fully consumed by session noise.
    assert len(pack["recent_events"]) == 5
    assert all(event["file_path"] is None for event in pack["recent_events"])

    # File history must still see the earlier visible file event.
    assert pack["file_history"], "file history was starved by session noise"
    assert [item["file_path"] for item in pack["file_history"]] == ["starved.py"]
    assert pack["file_history"][0]["latest_event_id"] == file_event.data["id"]

    staleness = pack["staleness"]
    assert staleness["returned_event_count"] == len(pack["recent_events"])
    assert staleness["returned_latest_event_at"] is not None
    assert staleness["source_latest_event_at"] == staleness["latest_event_at"]


def test_staleness_separates_source_latest_from_returned_page_trimmed_to_zero(tmp_path: Path) -> None:
    context = make_context(tmp_path, agent="codex")
    saved = save_event_impl(
        context,
        type="goal_set",
        payload={"goal": "x" * 400, "note": "fresh source event"},
    )
    assert saved.ok, saved.error

    result = get_context_pack_impl(context, include_git=False, max_tokens=100)
    assert result.ok is True, result.error
    pack = result.data

    # Budget trimming removed the returned page entirely.
    assert pack["recent_events"] == []

    staleness = pack["staleness"]
    assert staleness["source_latest_event_at"] is not None
    assert staleness["latest_event_at"] == staleness["source_latest_event_at"]
    assert staleness["returned_latest_event_at"] is None
    assert staleness["returned_event_count"] == 0
