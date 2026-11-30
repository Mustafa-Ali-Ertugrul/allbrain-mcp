from datetime import UTC, datetime

import pytest

from allbrain.server.tools.context_pack import _filter_events, _filter_session_details, _parse_iso


@pytest.mark.parametrize("value", [None, "", 123, "not-a-date"])
def test_context_timestamp_rejects_invalid_values(value):
    assert _parse_iso(value) is None


@pytest.mark.parametrize("value", ["2026-10-31T12:00:00Z", "2026-10-31T12:00:00"])
def test_context_timestamp_normalizes_timezone(value):
    assert _parse_iso(value) == datetime(2026, 10, 31, 12, tzinfo=UTC)


@pytest.mark.parametrize("envelope", [False, True])
def test_context_filter_accepts_pages_without_reordering(envelope):
    events = [
        None,
        {"id": "old", "created_at": "2026-10-01T00:00:00Z"},
        {"id": "invalid", "created_at": "invalid"},
        {"id": "first", "created_at": "2026-10-31T00:00:00Z"},
        {"id": "second", "created_at": "2026-10-31T01:00:00Z"},
    ]
    result = _filter_events(
        {"events": events} if envelope else events,
        cutoff=datetime(2026, 10, 30, tzinfo=UTC),
        limit=1,
    )
    assert [event["id"] for event in result] == ["first"]


@pytest.mark.parametrize("value", [None, {}, {"events": None}, {"events": "invalid"}])
def test_context_filter_handles_missing_event_lists(value):
    assert _filter_events(value, cutoff=datetime(2026, 10, 30, tzinfo=UTC), limit=1) == []


def test_context_session_filter_ignores_old_and_malformed_rows():
    cutoff = datetime(2026, 10, 30, tzinfo=UTC)
    assert _filter_session_details(None, cutoff=cutoff) == []
    details = [
        None,
        {"session_id": 1, "started_at": "2026-10-01T00:00:00Z"},
        {"session_id": 2, "started_at": "invalid"},
        {"session_id": 3, "started_at": "2026-10-31T00:00:00Z"},
    ]
    assert [row["session_id"] for row in _filter_session_details(details, cutoff=cutoff)] == [3]
