from pathlib import Path

import pytest

from allbrain.server.tools.events import list_events_impl
from tests._helpers import make_context, make_context_from_repo
from tests.test_memory_visibility import append


def test_desc_pages_walk_without_loss_or_duplicates(tmp_path: Path):
    context = make_context(tmp_path)
    created = [append(context) for _ in range(5)]
    cursor = None
    seen = []
    for _ in range(5):
        result = list_events_impl(context, type="task_completed", order="desc", limit=2, cursor=cursor)
        assert result.ok
        page = result.data
        seen.extend(event["id"] for event in page["events"])
        assert page["truncated"] == page["has_more"]
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]
        assert cursor == page["events"][-1]["id"]
    assert seen == [event.id for event in reversed(created)]


def test_desc_hidden_page_preserves_raw_cursor(tmp_path: Path):
    context = make_context(tmp_path)
    visible = append(context)
    hidden = append(context, quarantined=True)
    first = list_events_impl(context, order="desc", limit=1, type="task_completed")
    assert first.ok
    assert first.data["events"] == []
    assert first.data["has_more"] is True
    assert first.data["next_cursor"] == hidden.id
    second = list_events_impl(
        context, order="desc", limit=1, type="task_completed", cursor=first.data["next_cursor"]
    )
    assert [event["id"] for event in second.data["events"]] == [visible.id]
    assert second.data["has_more"] is False


@pytest.mark.parametrize("foreign", [False, True])
def test_desc_cursor_validation(tmp_path: Path, foreign: bool):
    context = make_context(tmp_path)
    append(context)
    cursor = "missing"
    if foreign:
        root = tmp_path / "other"
        root.mkdir()
        other = make_context_from_repo(context.repository, root)
        cursor = append(other).id
    result = list_events_impl(context, order="desc", cursor=cursor)
    assert not result.ok


def test_desc_repository_filter_and_promotion(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    latest = append(context)
    page, more = context.repository.list_events_paginated(
        project_path=context.project_path, type="task_completed", order="desc", limit=1
    )
    assert page[0].id == latest.id
    assert more
    result = list_events_impl(context, order="desc", limit=1, type="task_completed", cursor=latest.id)
    assert result.ok
    assert [event["id"] for event in result.data["events"]] == [hidden.id]
