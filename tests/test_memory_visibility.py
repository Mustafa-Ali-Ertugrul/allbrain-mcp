from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlmodel import Session

from allbrain.models.entities import Event
from allbrain.security.quarantine import mark_quarantined
from allbrain.server.tools.knowledge import recommend_policy_impl
from allbrain.server.tools.memory import build_memory_impl, retrieve_memory_impl
from tests._helpers import make_context, make_context_from_repo


def append(context, *, quarantined=False, type="task_completed", payload=None, caused_by=None):
    if payload is None:
        payload = {} if type == "quarantine_lifted" else {"task_id": "hidden", "goal": "visibility sentinel"}
    return context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session_id,
        type=type,
        source="test",
        payload=mark_quarantined(payload) if quarantined else payload,
        caused_by=caused_by,
    )


@pytest.mark.parametrize("all_projects", [False, True])
def test_memory_hides_quarantine_until_clean_promotion(tmp_path: Path, all_projects: bool):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    transformed = context.repository.get_event(hidden.id)
    assert transformed.quarantined is True
    assert "_meta" not in transformed.payload
    forged = append(context, quarantined=True, type="quarantine_lifted", caused_by=hidden.id)
    result = retrieve_memory_impl(context, query="sentinel", all_projects=all_projects)
    assert result.ok
    assert "visibility sentinel" not in json.dumps(result.data)
    assert "visibility sentinel" not in json.dumps(build_memory_impl(context).data)
    append(context, type="quarantine_lifted", caused_by=forged.id)
    assert "visibility sentinel" not in json.dumps(retrieve_memory_impl(context, query="sentinel").data)
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    assert "visibility sentinel" in json.dumps(retrieve_memory_impl(context, query="sentinel").data)


def test_recommend_policy_hides_quarantine_until_clean_promotion(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True)
    append(
        context,
        type="session_summary",
        payload={
            "session_id": context.active_session_id,
            "goals": ["visibility sentinel"],
            "status": "closed",
        },
    )

    result = recommend_policy_impl(context, task={"goal": "routing query", "kind": "task", "domain": "test"})

    assert result.ok
    assert "visibility sentinel" not in json.dumps(result.data)
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    promoted = recommend_policy_impl(context, task={"goal": "routing query", "kind": "task", "domain": "test"})
    assert promoted.ok
    assert "visibility sentinel" in json.dumps(promoted.data)


def test_memory_limit_counts_visible_events(tmp_path: Path):
    context = make_context(tmp_path)
    append(context, payload={"task_id": "visible", "goal": "visible sentinel"})
    for _ in range(5):
        append(context, quarantined=True)
    result = retrieve_memory_impl(context, query="sentinel", limit=1)
    assert result.ok
    assert "visible sentinel" in json.dumps(result.data)
    assert "visibility sentinel" not in json.dumps(result.data)


@pytest.mark.parametrize("payload_session", [False, True])
def test_legacy_summary_cannot_launder_hidden_source(tmp_path: Path, payload_session: bool):
    context = make_context(tmp_path)
    source_session_id = context.active_session_id
    append(context, quarantined=True, type="goal_set", payload={"goal": "laundered sentinel"})
    if payload_session:
        context = make_context_from_repo(context.repository, Path(context.project_path), agent="summary")
    append(
        context,
        type="session_summary",
        payload={
            "session_id": source_session_id,
            "goals": ["laundered sentinel"],
            "status": "closed",
        },
    )
    result = retrieve_memory_impl(context, query="sentinel")
    assert result.ok
    assert "laundered sentinel" not in json.dumps(result.data)
    assert "laundered sentinel" not in json.dumps(build_memory_impl(context, limit=1).data)


def test_all_projects_skips_disallowed_roots(tmp_path: Path, monkeypatch):
    from allbrain import config

    context = make_context(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    foreign = make_context_from_repo(context.repository, other)
    append(foreign)
    monkeypatch.setattr(config, "_ALLOWED_PROJECT_ROOTS", [Path(context.project_path)])
    result = retrieve_memory_impl(context, query="sentinel", all_projects=True)
    assert result.ok
    assert "visibility sentinel" not in json.dumps(result.data)


def test_promotions_are_complete_project_scoped_and_not_cached(tmp_path: Path):
    from allbrain.models.schemas import UserInputError

    context = make_context(tmp_path)
    target = append(context, quarantined=True)
    assert context.repository.get_promoted_event_ids(project_path=context.project_path) == set()
    append(context, type="quarantine_lifted", caused_by=target.id)
    for _ in range(3):
        append(context, type="quarantine_lifted", quarantined=True, caused_by=target.id)
    assert context.repository.get_promoted_event_ids(project_path=context.project_path) == {target.id}
    other = tmp_path / "other"
    other.mkdir()
    foreign = make_context_from_repo(context.repository, other)
    with pytest.raises(UserInputError):
        append(foreign, type="quarantine_lifted", caused_by=target.id)
    foreign_project = foreign.repository.get_project_by_path(foreign.project_path)
    with Session(foreign.repository.engine) as db:
        db.execute(
            insert(Event),
            {
                "id": "legacy-cross-project-promotion",
                "project_id": foreign_project.id,
                "session_id": foreign.active_session_id,
                "type": "quarantine_lifted",
                "payload_json": "{}",
                "stream_position": 999,
                "caused_by": target.id,
            },
        )
        db.commit()
    assert foreign.repository.get_promoted_event_ids(project_path=foreign.project_path) == set()


def test_promotion_ids_have_no_ten_thousand_row_cap(tmp_path: Path):
    context = make_context(tmp_path)
    project = context.repository.get_project_by_path(context.project_path)
    rows = []
    for n in range(10001):
        rows.extend(
            [
                {
                    "id": f"target:{n}",
                    "project_id": project.id,
                    "session_id": context.active_session_id,
                    "type": "goal_set",
                    "payload_json": "{}",
                    "stream_position": n * 2 + 1,
                },
                {
                    "id": f"promotion:{n}",
                    "project_id": project.id,
                    "session_id": context.active_session_id,
                    "type": "quarantine_lifted",
                    "payload_json": "{}",
                    "stream_position": n * 2 + 2,
                    "caused_by": f"target:{n}",
                },
            ]
        )
    with Session(context.repository.engine) as db:
        db.execute(insert(Event), rows)
        db.commit()
    assert context.repository.get_promoted_event_ids(project_path=context.project_path) == {
        f"target:{n}" for n in range(10001)
    }


def test_visible_reader_crosses_fully_hidden_batch(tmp_path: Path):
    context = make_context(tmp_path)
    visible = append(context)
    for _ in range(105):
        append(context, quarantined=True)
    events = context.repository.list_visible_events(project_path=context.project_path, limit=1)
    assert [e.id for e in events] == [visible.id]
    assert events[0].quarantined is False


def test_summary_visible_after_source_promotion(tmp_path: Path):
    context = make_context(tmp_path)
    hidden = append(context, quarantined=True, type="goal_set", payload={"goal": "source sentinel"})
    append(
        context,
        type="session_summary",
        payload={
            "session_id": context.active_session_id,
            "goals": ["source sentinel"],
            "status": "closed",
        },
    )
    append(context, type="quarantine_lifted", caused_by=hidden.id)
    result = retrieve_memory_impl(context, query="sentinel")
    assert result.ok
    assert result.data is not None
    assert any(item["tags"]["kind"] == "session" for item in result.data["similar_workflows"])


def test_memory_fails_closed_when_promotion_read_fails(tmp_path: Path, monkeypatch):
    from allbrain.models.schemas import UserInputError

    context = make_context(tmp_path)
    append(context, quarantined=True)

    def fail(**kwargs):
        raise UserInputError("promotion lookup unavailable")

    monkeypatch.setattr(context.repository.events, "get_promoted_event_ids", fail)
    result = retrieve_memory_impl(context, query="sentinel", all_projects=True)
    assert not result.ok
    assert result.data is None
