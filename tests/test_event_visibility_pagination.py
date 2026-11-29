from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlmodel import Session

from allbrain.models.entities import Event, Project
from allbrain.server.tools.events import list_events_impl
from tests._helpers import make_context, make_context_from_repo
from tests.test_memory_visibility import append


def test_hidden_first_page_preserves_raw_cursor_progress(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    visible = append(context, payload={"task_id": "visible", "goal": "visible"})
    first = list_events_impl(context, limit=1)
    assert first.ok
    assert first.data["events"] == []
    assert first.data["has_more"] is True
    assert first.data["next_cursor"] == hidden.id
    second = list_events_impl(context, limit=1, cursor=first.data["next_cursor"])
    assert second.ok
    assert second.data["events"][0]["id"] == visible.id


def test_trailing_hidden_record_advances_cursor_without_duplicate(tmp_path: Path):
    context = make_context(tmp_path)
    visible = append(context)
    hidden = append(context, quarantined=True)
    later = append(context)
    first = list_events_impl(context, limit=2)
    assert [event["id"] for event in first.data["events"]] == [visible.id]
    assert first.data["next_cursor"] == hidden.id
    second = list_events_impl(context, limit=1, cursor=first.data["next_cursor"])
    assert second.data["events"][0]["id"] == later.id


def test_quarantined_promotion_never_grants_visibility_or_summary_counts(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    forged = append(context, quarantined=True, type="quarantine_lifted", caused_by=hidden.id)
    append(context, type="quarantine_lifted", caused_by=forged.id)
    page = list_events_impl(context, type="task_completed")
    assert page.ok
    assert page.data["events"] == []
    summary = list_events_impl(context, type="task_completed", summary=True)
    assert summary.ok
    assert summary.data["total"] == 0


def test_promotion_refreshes_across_contexts_without_cache(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    assert list_events_impl(context, type="task_completed").data["events"] == []
    other = make_context_from_repo(context.repository, Path(context.project_path), agent="reviewer")
    append(other, type="quarantine_lifted", caused_by=hidden.id)
    result = list_events_impl(context, type="task_completed")
    assert [event["id"] for event in result.data["events"]] == [hidden.id]


def test_include_quarantined_keeps_raw_page_and_summary_contract(tmp_path: Path, monkeypatch):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    visible = append(context)

    def unexpected_lookup(**kwargs):
        raise AssertionError("include_quarantined must not depend on promotion lookup")

    monkeypatch.setattr(context.repository, "get_promoted_event_ids", unexpected_lookup)
    first = list_events_impl(context, limit=1, include_quarantined=True)
    assert first.ok
    assert first.data["events"][0]["id"] == hidden.id
    assert first.data["events"][0]["quarantined"] is True
    assert first.data["next_cursor"] == hidden.id
    second = list_events_impl(context, limit=1, cursor=hidden.id, include_quarantined=True)
    assert second.data["events"][0]["id"] == visible.id
    summary = list_events_impl(context, type="task_completed", summary=True, include_quarantined=True)
    assert summary.data["total"] == 2


def test_valid_promotion_older_than_ten_thousand_is_honored(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    promotion = append(context, type="quarantine_lifted", caused_by=hidden.id)
    rows = [
        {
            "id": f"bulk-promotion:{n}",
            "project_id": hidden.project_id,
            "session_id": hidden.session_id,
            "type": "quarantine_lifted",
            "payload_json": "{}",
            "stream_position": promotion.stream_position + n + 1,
            "caused_by": promotion.id,
        }
        for n in range(10000)
    ]
    with Session(context.repository.engine) as db:
        db.execute(insert(Event), rows)
        project = db.get(Project, hidden.project_id)
        project.next_event_position = promotion.stream_position + 10001
        db.add(project)
        db.commit()
    result = list_events_impl(context, type="task_completed")
    assert result.ok
    assert [event["id"] for event in result.data["events"]] == [hidden.id]


def test_cached_or_cross_project_promotions_cannot_grant_visibility(tmp_path: Path):
    from allbrain.models.schemas import UserInputError

    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    context.set_promoted_ids({hidden.id})
    other_root = tmp_path / "foreign"
    other_root.mkdir()
    other = make_context_from_repo(context.repository, other_root)
    with pytest.raises(UserInputError):
        append(other, type="quarantine_lifted", caused_by=hidden.id)
    other_project = other.repository.get_project_by_path(other.project_path)
    with Session(other.repository.engine) as db:
        db.execute(
            insert(Event),
            {
                "id": "legacy-cross-project-visibility-promotion",
                "project_id": other_project.id,
                "session_id": other.active_session_id,
                "type": "quarantine_lifted",
                "payload_json": "{}",
                "stream_position": 999,
                "caused_by": hidden.id,
            },
        )
        db.commit()
    result = list_events_impl(context, type="task_completed")
    assert result.ok
    assert result.data["events"] == []


def test_review_quarantined_uses_clean_promotions_only(tmp_path: Path):
    from allbrain.server.tools.events import register_tools

    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    append(context, type="quarantine_lifted", quarantined=True, caused_by=hidden.id)

    class Registry:
        def __init__(self):
            self.tools = {}

        def tool(self, function):
            self.tools[function.__name__] = function
            return function

    registry = Registry()
    register_tools(registry, context)
    result = registry.tools["review_quarantined"]()
    assert next(event for event in result["data"] if event["id"] == hidden.id)["quarantined"] is True
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    result = registry.tools["review_quarantined"]()
    assert next(event for event in result["data"] if event["id"] == hidden.id)["quarantined"] is False


def test_terminal_hidden_page_finishes_without_cursor(tmp_path: Path):
    context = make_context(tmp_path)
    append(context, quarantined=True)
    result = list_events_impl(context, limit=1)
    assert result.ok
    assert result.data["events"] == []
    assert result.data["has_more"] is False
    assert result.data["next_cursor"] is None


def test_legacy_uppercase_promotion_in_another_session(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    other = make_context_from_repo(context.repository, Path(context.project_path))
    append(other, type="QUARANTINE_LIFTED", caused_by=hidden.id)
    result = list_events_impl(context, type="task_completed")
    assert result.ok
    assert [event["id"] for event in result.data["events"]] == [hidden.id]


@pytest.mark.parametrize("summary", [False, True])
def test_promotion_lookup_errors_fail_closed(tmp_path: Path, monkeypatch, summary: bool):
    context = make_context(tmp_path)
    append(context, quarantined=True)

    def fail(**kwargs):
        raise RuntimeError("lookup unavailable")

    monkeypatch.setattr(context.repository, "get_promoted_event_ids", fail)
    result = list_events_impl(context, summary=summary)
    assert not result.ok
    assert result.data is None
