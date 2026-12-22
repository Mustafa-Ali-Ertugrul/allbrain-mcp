"""Bug A: wait_for_events can permanently skip events older than the newest 100 rows."""

from __future__ import annotations

from pathlib import Path

from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    return BrainRepository(engine)


def test_wait_for_events_delivers_event_older_than_newest_100(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        session = repo.create_session(project, "worker")
        sid = session.id or 0

        awaited = repo.append_event(
            project_path=project,
            session_id=sid,
            type="target_event",
            source="agent",
            payload={"kind": "awaited"},
        )
        awaited_pos = awaited.stream_position

        for i in range(150):
            repo.append_event(
                project_path=project,
                session_id=sid,
                type="unrelated_event",
                source="agent",
                payload={"i": i},
            )

        res = repo.collab.wait_for_events(
            project,
            since_position=0,
            timeout_seconds=2.0,
            poll_interval=0.02,
        )
        assert res["timed_out"] is False
        returned_ids = {e["id"] for e in res["events"]}
        assert awaited.id in returned_ids
        returned_positions = [e["stream_position"] for e in res["events"]]
        assert awaited_pos in returned_positions

        res2 = repo.collab.wait_for_events(
            project,
            since_position=res["last_position"],
            timeout_seconds=0.05,
            poll_interval=0.02,
        )
        assert awaited.id not in {e["id"] for e in res2["events"]}
    finally:
        repo.close()


def test_wait_for_events_delivers_event_with_task_id_filter(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        session = repo.create_session(project, "worker")
        sid = session.id or 0

        awaited = repo.append_event(
            project_path=project,
            session_id=sid,
            type="any_event",
            source="agent",
            task_hint="task-1",
            payload={"task_id": "task-1", "kind": "awaited"},
        )
        awaited_pos = awaited.stream_position

        for i in range(150):
            repo.append_event(
                project_path=project,
                session_id=sid,
                type="any_event",
                source="agent",
                task_hint=f"task-{i + 100}",
                payload={"task_id": f"task-{i + 100}"},
            )

        res = repo.collab.wait_for_events(
            project,
            since_position=0,
            task_id="task-1",
            timeout_seconds=2.0,
            poll_interval=0.02,
        )
        assert res["timed_out"] is False
        returned_ids = {e["id"] for e in res["events"]}
        assert awaited.id in returned_ids
        assert res["events"][0]["stream_position"] == awaited_pos

        res2 = repo.collab.wait_for_events(
            project,
            since_position=res["last_position"],
            task_id="task-1",
            timeout_seconds=0.05,
            poll_interval=0.02,
        )
        assert res2["timed_out"] is True
        assert res2["events"] == []
    finally:
        repo.close()
