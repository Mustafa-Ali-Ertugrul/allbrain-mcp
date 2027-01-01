from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from uuid6 import uuid7

from allbrain.models.entities import Event, Project
from allbrain.security.quarantine import mark_quarantined
from allbrain.server.tools._snapshot import maybe_auto_snapshot
from allbrain.server.tools.events import promote_event_impl
from allbrain.server.tools.snapshots import create_snapshot_impl, resume_project_impl, resume_with_intent_impl
from allbrain.storage.database import open_session, open_write_session
from allbrain.storage.snapshot_repo import SnapshotRepo, snapshot_is_stale
from tests._helpers import make_context, make_context_from_repo


def _append(
    context, event_type: str, payload: dict[str, Any], *, quarantined: bool = False, agent_id: str | None = None
):
    return context.repository.append_event(
        project_path=context.project_path,
        session_id=context.active_session_id,
        type=event_type,
        source="test",
        payload=mark_quarantined(payload) if quarantined else payload,
        agent_id=agent_id,
    )


def _bulk_append(context, events: list[tuple[str, dict[str, Any], str | None, str]]) -> None:
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    now = datetime.now(UTC)
    with open_write_session(context.repository.engine) as db:
        project_row = db.get(Project, project.id)
        assert project_row is not None
        position = project_row.next_event_position
        for event_type, payload, agent_id, source in events:
            db.add(
                Event(
                    id=str(uuid7()),
                    project_id=project.id,
                    session_id=context.active_session_id,
                    agent_id=agent_id,
                    type=event_type,
                    source=source,
                    file_path=payload.get("file_path"),
                    payload_json=json.dumps(payload),
                    payload_version=1,
                    created_at=now + timedelta(milliseconds=position),
                    stream_position=position,
                    status="active",
                )
            )
            position += 1
        project_row.next_event_position = position
        db.add(project_row)


def _resume(context, *, use_snapshot: bool, detail: str = "full") -> dict[str, Any]:
    result = resume_project_impl(context, detail=detail, include_git=False, use_snapshot=use_snapshot)
    assert result.ok and isinstance(result.data, dict), result.error
    return result.data


def test_promotion_invalidates_snapshot_and_replays_promoted_event(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    hidden = _append(context, "file_modified", {"file_path": "promoted.py"}, quarantined=True)
    _append(context, "file_modified", {"file_path": "clean.py"})
    assert create_snapshot_impl(context, force=True).ok
    reviewer = make_context_from_repo(context.repository, Path(context.project_path), agent="reviewer")
    assert promote_event_impl(reviewer, event_id=hidden.id).ok

    with_snapshot = _resume(context, use_snapshot=True)
    replay = _resume(context, use_snapshot=False)
    assert with_snapshot["global_view"]["working_files"] == replay["global_view"]["working_files"]
    assert "promoted.py" in with_snapshot["global_view"]["working_files"]


def test_auto_snapshot_replaces_snapshot_after_promotion(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(context, "file_modified", {"file_path": "clean.py"})
    hidden = _append(context, "file_modified", {"file_path": "promoted.py"}, quarantined=True)
    maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    previous = SnapshotRepo(context.repository.engine).get_latest(project.id)
    assert previous is not None

    reviewer = make_context_from_repo(context.repository, Path(context.project_path), agent="reviewer")
    assert promote_event_impl(reviewer, event_id=hidden.id).ok
    maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)

    latest = SnapshotRepo(context.repository.engine).get_latest(project.id)
    assert latest is not None
    assert latest.event_cursor != previous.event_cursor
    assert "promoted.py" in latest.state["global_view"]["working_files"]
    assert _resume(context, use_snapshot=True)["snapshot_used"] is True


def test_abort_rebuild_is_reused_on_next_resume(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    aborted = _append(context, "file_modified", {"file_path": "aborted.py"})
    _append(context, "file_modified", {"file_path": "current.py"})
    assert create_snapshot_impl(context, force=True).ok
    assert context.repository.events.abort_events(project_path=context.project_path, event_ids=[aborted.id]) == 1

    rebuilt = create_snapshot_impl(context, force=True)
    assert rebuilt.ok and rebuilt.data["reused"] is False
    reused = _resume(context, use_snapshot=True)
    assert reused["snapshot_used"] is True
    assert reused["global_view"]["working_files"] == ["current.py"]
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    latest = SnapshotRepo(context.repository.engine).get_latest(project.id)
    assert latest is not None
    assert latest.metadata["aborted_count_through_cursor"] == 1
    with open_session(context.repository.engine) as db:
        assert SnapshotRepo(context.repository.engine).get_latest(project.id, _session=db) == latest
        assert not snapshot_is_stale(latest, _session=db)


def test_event_aborted_while_the_snapshot_is_built_makes_it_stale(tmp_path: Path) -> None:
    from allbrain.snapshot import SnapshotBuilder, SnapshotEngine

    context = make_context(tmp_path)
    doomed = _append(context, "file_modified", {"file_path": "aborted.py"})
    _append(context, "file_modified", {"file_path": "current.py"})
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    builder = SnapshotBuilder(include_derived=False)

    class AbortingBuilder:
        def build(self, events):
            context.repository.events.abort_events(project_path=context.project_path, event_ids=[doomed.id])
            return builder.build(events)

    events = context.repository.list_events_after(project_path=context.project_path, event_cursor=None)
    snapshot = SnapshotEngine(AbortingBuilder(), SnapshotRepo(context.repository.engine)).build_snapshot(
        project_id=project.id, events=events
    )
    assert snapshot_is_stale(snapshot, engine=context.repository.engine)


def test_stale_check_handles_unknown_and_aborted_cursors(tmp_path: Path) -> None:
    from allbrain.models.entities import utc_now
    from allbrain.snapshot.engine import Snapshot
    from allbrain.snapshot.versions import snapshot_versions

    context = make_context(tmp_path)
    aborted = _append(context, "file_modified", {"file_path": "aborted.py"})
    assert context.repository.events.abort_events(project_path=context.project_path, event_ids=[aborted.id]) == 1
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    for cursor in ("missing-cursor", aborted.id):
        snapshot = Snapshot(
            id="stale-cursor",
            project_id=project.id,
            created_at=utc_now(),
            event_cursor=cursor,
            state={},
            metadata=snapshot_versions() | {"aborted_count_through_cursor": 0},
        )
        assert snapshot_is_stale(snapshot, engine=context.repository.engine)


def test_snapshots_of_other_versions_are_not_used(tmp_path: Path) -> None:
    from allbrain.snapshot.engine import Snapshot
    from allbrain.snapshot.versions import COMPRESSION_VERSION, is_compatible

    for old in ("3.1", "4.0", "5.0", "6.0", "7.0", "7.1", "7.2", "7.3", "7.4", "7.5", "7.6"):
        assert not is_compatible(
            {
                "snapshot_schema_version": "7.2",
                "reducer_version": old,
                "compression_version": COMPRESSION_VERSION,
            }
        ), old

    context = make_context(tmp_path)
    event = _append(context, "task_created", {"task_id": "t1", "goal": "g"})
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    stale = Snapshot(
        id="snap-old",
        project_id=project.id,
        created_at=event.created_at,
        event_cursor=event.id,
        state={"task_view": {"tasks": {"t1": {"task_id": "t1", "status": "started", "goal": "g"}}}},
        metadata={"snapshot_schema_version": "6.0", "reducer_version": "6.0", "compression_version": "1.1"},
    )
    assert snapshot_is_stale(stale, engine=context.repository.engine)
    SnapshotRepo(context.repository.engine).save(
        project_id=project.id,
        event_cursor=stale.event_cursor,
        state=stale.state,
        metadata=stale.metadata,
    )
    assert _resume(context, use_snapshot=True)["snapshot_used"] is False


def test_snapshot_visibility_excludes_tainted_summaries(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    source_session_id = context.active_session_id
    _append(context, "goal_set", {"goal": "poison sentinel"}, quarantined=True)
    _append(
        context,
        "session_summary",
        {"session_id": source_session_id, "goals": ["poison sentinel"], "status": "closed"},
    )
    maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    snapshot = SnapshotRepo(context.repository.engine).get_latest(project.id)
    assert snapshot is not None
    assert "poison sentinel" not in json.dumps({"state": snapshot.state, "metadata": snapshot.metadata})

    last_read_event_id = context.repository.list_events(project_path=context.project_path, limit=1)[0].id
    rebuilt = create_snapshot_impl(context, force=True)
    assert rebuilt.ok
    assert "poison sentinel" not in json.dumps(rebuilt.data)
    assert rebuilt.data["event_cursor"] == last_read_event_id
    assert rebuilt.data["state"]["event_count"] == snapshot.state["event_count"]


def test_slim_conflict_view_matches_with_and_without_snapshot(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-a")
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-b")
    assert create_snapshot_impl(context, force=True).ok

    with_snapshot = _resume(context, use_snapshot=True, detail="slim")
    replay = _resume(context, use_snapshot=False, detail="slim")
    assert with_snapshot["snapshot_used"] is True
    assert with_snapshot["conflict_view"] == replay["conflict_view"]
    assert with_snapshot["conflict_view"]["count"] == 1


def test_snapshot_does_not_store_conflict_candidates(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-a")
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-b")

    snapshot = create_snapshot_impl(context, force=True, include_derived=True)

    assert snapshot.ok
    assert snapshot.data["state"]["conflict_view"] == {"conflicts": [], "count": 0}


def test_full_detail_reads_history_while_using_snapshot_state(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-a")
    _append(context, "file_modified", {"file_path": "shared.py"}, agent_id="agent-b")
    for index in range(1_200):
        _append(context, "task_updated", {"task_id": f"t{index % 10}", "done": str(index)})
    assert create_snapshot_impl(context, force=True, limit=2_000).ok

    with_snapshot = _resume(context, use_snapshot=True, detail="full")
    replay = _resume(context, use_snapshot=False, detail="full")
    assert with_snapshot["snapshot_used"] is True
    assert with_snapshot["conflict_view"] == replay["conflict_view"]
    assert with_snapshot["agent_view"] == replay["agent_view"]
    assert with_snapshot["merged_state"] == replay["merged_state"]
    assert with_snapshot["decision_view"] == replay["decision_view"]


def test_git_observer_burst_does_not_hide_fresh_conflict(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _append(context, "file_modified", {"file_path": "fresh.py"}, agent_id="agent-a")
    _append(context, "file_modified", {"file_path": "fresh.py"}, agent_id="agent-b")
    _bulk_append(
        context,
        [("file_modified", {"file_path": "observed.py"}, "git", "git_observer") for _ in range(2_000)],
    )
    assert create_snapshot_impl(context, force=True, limit=2_500).ok

    with_snapshot = _resume(context, use_snapshot=True, detail="slim")
    replay = _resume(context, use_snapshot=False, detail="slim")
    assert with_snapshot["conflict_view"] == replay["conflict_view"]
    assert with_snapshot["conflict_view"]["count"] == 1


def test_rebuilt_snapshot_is_the_latest_one_even_in_the_same_clock_tick(tmp_path: Path, monkeypatch) -> None:
    context = make_context(tmp_path)
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    repo = SnapshotRepo(context.repository.engine)
    _append(context, "file_modified", {"file_path": "a.py"})
    maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)
    first = repo.get_latest(project.id)
    newest = _append(context, "file_modified", {"file_path": "b.py"})
    repo.save(
        project_id=project.id,
        event_cursor=newest.id,
        state=first.state,
        metadata={**first.metadata, "aborted_count_through_cursor": 0},
    )
    second = repo.get_latest(project.id)
    assert second is not None and second.event_cursor == newest.id
    context.repository.events.abort_events(project_path=context.project_path, event_ids=[newest.id])

    monkeypatch.setattr("allbrain.storage.snapshot_repo.utc_now", lambda: second.created_at)
    repo.save(
        project_id=project.id,
        event_cursor=first.event_cursor,
        state=first.state,
        metadata=first.metadata,
        replace_existing=True,
    )

    latest = repo.get_latest(project.id)
    assert latest is not None and latest.id == first.id
    assert not snapshot_is_stale(latest, engine=context.repository.engine)


def test_unforced_snapshot_after_abort_is_rebuilt_once_and_then_reused(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    aborted = _append(context, "file_modified", {"file_path": "aborted.py"})
    _append(context, "file_modified", {"file_path": "current.py"})
    assert create_snapshot_impl(context, force=True).ok
    context.repository.events.abort_events(project_path=context.project_path, event_ids=[aborted.id])

    for detail_of in (
        lambda: _resume(context, use_snapshot=True),
        lambda: _resume(context, use_snapshot=True)["global_view"],
        lambda: resume_with_intent_impl(context, detail="full", include_git=False).data["global_state"],
    ):
        assert detail_of()["snapshot_rebuild_required"] is True
    assert create_snapshot_impl(context, force=False).data["reused"] is False
    assert create_snapshot_impl(context, force=False).data["reused"] is True
    assert _resume(context, use_snapshot=True)["snapshot_rebuild_required"] is False


def test_auto_snapshot_ignores_the_waiting_time_when_the_last_one_is_stale(tmp_path: Path) -> None:
    context = make_context(tmp_path, snapshot_check_interval=1, snapshot_min_interval_seconds=3600)
    hidden = _append(context, "file_modified", {"file_path": "promoted.py"}, quarantined=True)
    _append(context, "file_modified", {"file_path": "clean.py"})
    maybe_auto_snapshot(context, project_path=context.project_path, force_baseline=True)
    reviewer = make_context_from_repo(context.repository, Path(context.project_path), agent="reviewer")
    assert promote_event_impl(reviewer, event_id=hidden.id).ok

    maybe_auto_snapshot(context, project_path=context.project_path)

    project = context.repository.get_project_by_path(context.project_path)
    latest = SnapshotRepo(context.repository.engine).get_latest(project.id)
    assert "promoted.py" in latest.state["global_view"]["working_files"]
