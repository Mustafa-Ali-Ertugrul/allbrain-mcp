from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlmodel import Session

from allbrain.server.tools.context_pack import get_context_pack_impl
from tests._helpers import make_context
from tests.test_memory_visibility import append


def test_context_pack_latest_visible_refills_limit(tmp_path: Path):
    context = make_context(tmp_path)
    visible = [append(context, type="file_modified", payload={"n": n}) for n in range(6)]
    for _ in range(5):
        append(context, quarantined=True, type="file_modified")
    result = get_context_pack_impl(context, include_git=False, event_limit=2)
    assert result.ok, result.error
    assert [e["id"] for e in result.data["recent_events"]] == [e.id for e in reversed(visible[-2:])]


def test_context_pack_applies_since_before_limit(tmp_path: Path):
    context = make_context(tmp_path)
    old = append(context, type="file_modified")
    with Session(context.repository.engine) as db:
        db.add(old)
        old.created_at = datetime.now(UTC) - timedelta(days=10)
        db.commit()
    recent = append(context, type="file_modified")
    result = get_context_pack_impl(context, include_git=False, event_limit=1, window_hours=24)
    assert result.ok, result.error
    assert [e["id"] for e in result.data["recent_events"]] == [recent.id]


def test_context_pack_only_clean_promotion_grants_visibility(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True, type="file_modified")
    append(context, type="quarantine_lifted", quarantined=True, caused_by=hidden.id)
    result = get_context_pack_impl(context, include_git=False, event_limit=100)
    assert result.ok, result.error
    assert hidden.id not in {e["id"] for e in result.data["recent_events"]}
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    result = get_context_pack_impl(context, include_git=False, event_limit=100)
    assert result.ok, result.error
    assert hidden.id in {e["id"] for e in result.data["recent_events"]}


def test_context_pack_fails_closed_when_visibility_read_fails(tmp_path: Path, monkeypatch):
    from allbrain.models.schemas import UserInputError

    context = make_context(tmp_path)

    def fail(**kwargs):
        raise UserInputError("visibility lookup unavailable")

    monkeypatch.setattr(context.repository, "list_visible_events", fail)
    result = get_context_pack_impl(context, include_git=False)
    assert not result.ok
    assert result.data is None
