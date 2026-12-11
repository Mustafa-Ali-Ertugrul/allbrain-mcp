from __future__ import annotations

import statistics
import time
from pathlib import Path

from allbrain.domains.analysis.compression import EventCompressor
from allbrain.domains.memory.resume import ResumeEngine
from allbrain.domains.memory.resume.incremental import IncrementalResumeEngine
from allbrain.events import EventType
from allbrain.models.entities import utc_now
from allbrain.server import BrainContext
from allbrain.server.tools._events import load_task_projection
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.projections import apply_canonical_task_view
from allbrain.server.tools.snapshots import (
    create_snapshot_impl,
    resume_project_impl,
)
from allbrain.server.tools.tasks import create_task_impl
from allbrain.snapshot import SnapshotCompactor
from allbrain.snapshot.engine import Snapshot
from allbrain.snapshot.versions import snapshot_versions
from allbrain.storage import BrainRepository, SnapshotRepo
from tests._helpers import make_context_from_repo, make_repo


def seed_events(context: BrainContext, count: int) -> None:
    for index in range(count):
        if index % 10 == 0:
            result = save_event_impl(context, type="failure", payload={"error": "Repeated failure"})
        elif index % 4 == 0:
            result = save_event_impl(context, type="task_started", payload={"task": f"Task {index % 7}"})
        elif index % 4 == 1:
            result = save_event_impl(context, type="task_completed", payload={"task": f"Task {index % 7}"})
        else:
            result = save_event_impl(
                context,
                type="file_modified",
                payload={"index": index},
                file_path=f"module_{index % 13}.py",
            )
        assert result.ok, result.error


def seed_raw_file_events(repo: BrainRepository, project_root: Path, count: int) -> None:
    session = repo.create_session(project_root, "seeder")
    for index in range(count):
        repo.append_event(
            project_path=project_root,
            session_id=session.id or 0,
            type="file_modified",
            source="test",
            payload={"index": index},
            file_path=f"module_{index % 100}.py",
        )


def comparable_resume(data: dict) -> dict:
    return {
        key: data[key]
        for key in [
            "goal",
            "working_files",
            "open_tasks",
            "completed",
            "blocked",
            "failures",
            "tool_usage",
            "next_step",
            "event_count",
            "last_event_id",
        ]
    }


def test_snapshot_correctness_matches_full_replay_for_500_events(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 500)

    snapshot_result = create_snapshot_impl(context, force=True, limit=5000)
    events_after_snapshot = repo.list_events(project_path=project_root, limit=5000)
    full_data = ResumeEngine().resume(events=events_after_snapshot, project_path=str(project_root), include_git=False)
    incremental = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=5000)

    assert snapshot_result.ok
    assert incremental.ok
    assert incremental.data["snapshot_used"] is True
    assert comparable_resume(incremental.data) == comparable_resume(full_data)


def test_compression_safety_collapses_file_churn_and_groups_failure_metadata(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    for _ in range(5):
        assert save_event_impl(context, type="file_modified", payload={}, file_path="auth.py").ok
    for _ in range(3):
        assert save_event_impl(context, type="failure", payload={"error": "same"}).ok

    events = repo.list_events(project_path=project_root, limit=100)
    compressed = EventCompressor().compress(events)
    snapshot_result = create_snapshot_impl(context, force=True, limit=100)

    assert snapshot_result.ok
    for key, value in snapshot_versions().items():
        assert snapshot_result.data["metadata"][key] == value
    assert len([event for event in compressed if event.type == "file_modified"]) == 1
    assert snapshot_result.data["metadata"]["repeated_failures"] == [{"payload": {"error": "same"}, "count": 3}]
    assert snapshot_result.data["metadata"]["snapshot_profile"] == "core"
    assert snapshot_result.data["metadata"]["derived_layers_included"] is False


def test_compression_is_idempotent_and_deterministic(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    for index in range(10):
        assert save_event_impl(context, type="file_modified", payload={"index": index}, file_path="auth.py").ok
    assert save_event_impl(context, type="failure", payload={"error": "same"}).ok

    events = repo.list_events(project_path=project_root, limit=100)
    compressor = EventCompressor()
    once = compressor.compress(events)
    twice = compressor.compress(once)

    assert [event.id for event in once] == [event.id for event in twice]


def test_incremental_resume_applies_delta_after_snapshot_cursor(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 40)
    snapshot_result = create_snapshot_impl(context, force=True, limit=500)
    assert snapshot_result.ok

    assert save_event_impl(context, type="task_started", payload={"task": "Delta task"}).ok
    incremental = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=500)

    assert incremental.ok
    assert incremental.data["snapshot_used"] is True
    assert incremental.data["snapshot_cursor"] == snapshot_result.data["event_cursor"]
    assert incremental.data["delta_event_count"] == 3
    assert "Delta task" in incremental.data["open_tasks"]


def test_snapshot_limit_is_batch_size_and_preserves_early_history(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    session_id = context.active_session_id or 0
    repo.append_event(
        project_path=project_root,
        session_id=session_id,
        type=EventType.TASK_CREATED.value,
        source="test",
        payload={"task_id": "early-task", "goal": "Keep early history", "kind": "test", "priority": 3},
    )
    for index in range(6):
        repo.append_event(
            project_path=project_root,
            session_id=session_id,
            type="file_modified",
            source="test",
            payload={"index": index},
            file_path=f"file_{index}.py",
        )

    snapshot_result = create_snapshot_impl(context, force=True, limit=2)
    events = repo.list_events(project_path=project_root, limit=100)
    full = ResumeEngine().resume(events=events, project_path=str(project_root), include_git=False)
    project = context.repository.get_project_by_path(project_root)
    assert project is not None and project.id is not None
    full_task_view, full_metrics = load_task_projection(
        context, project_id=project.id, batch_size=100, use_snapshot=False
    )
    full = apply_canonical_task_view(full, full_task_view, full_metrics)
    incremental = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=2)

    assert snapshot_result.ok
    assert "early-task" in snapshot_result.data["state"]["task_view"]["tasks"]
    assert incremental.ok
    assert comparable_resume(incremental.data) == comparable_resume(full)


def test_snapshot_uses_high_water_cursor_and_later_events_resume_as_delta(tmp_path: Path, monkeypatch) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    session_id = context.active_session_id or 0
    before = repo.append_event(
        project_path=project_root,
        session_id=session_id,
        type="file_modified",
        source="test",
        payload={"index": 1},
    )

    original_list_events_after = repo.list_events_after
    injected = False

    def list_events_after_with_concurrent_append(**kwargs):
        nonlocal injected
        batch = original_list_events_after(**kwargs)
        if not injected and kwargs.get("event_cursor") is None:
            repo.append_event(
                project_path=project_root,
                session_id=session_id,
                type="task_started",
                source="test",
                payload={"task": "After high water"},
            )
            injected = True
        return batch

    monkeypatch.setattr(repo, "list_events_after", list_events_after_with_concurrent_append)

    snapshot_result = create_snapshot_impl(context, force=True, limit=1)
    resumed = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=100)

    assert snapshot_result.ok
    assert snapshot_result.data["event_cursor"] == before.id
    assert resumed.ok
    assert resumed.data["snapshot_used"] is True
    assert "After high water" in resumed.data["open_tasks"]


def test_incremental_resume_accepts_protocol_stores(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    assert save_event_impl(context, type="task_started", payload={"task": "Protocol task"}).ok

    class FakeRepository:
        def list_events(self, *, project_path: str, limit: int = 50):
            return repo.list_events(project_path=project_path, limit=limit)

        def list_events_after(self, *, project_path: str, event_cursor: str | None):
            return repo.list_events_after(project_path=project_path, event_cursor=event_cursor)

    class FakeSnapshotStore:
        def get_latest(self, project_id: int):
            return Snapshot(
                id="snapshot-1",
                project_id=project_id,
                created_at=utc_now(),
                event_cursor=None,
                state={},
                metadata={"snapshot_schema_version": "old"},
            )

    project = repo.get_project_by_path(project_root)
    assert project is not None

    resumed = IncrementalResumeEngine(FakeRepository(), FakeSnapshotStore()).resume(
        project_path=str(project_root),
        project_id=project.id or 0,
        include_git=False,
        use_snapshot=True,
    )

    assert resumed["snapshot_used"] is False
    assert resumed["snapshot_rebuild_required"] is True
    assert "Protocol task" in resumed["open_tasks"]


def test_agent_switch_uses_snapshot_for_context_reconstruction(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    codex = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(codex, 100)
    snapshot_result = create_snapshot_impl(codex, force=True, limit=1000)
    assert snapshot_result.ok

    claude = make_context_from_repo(repo, project_root, "claude", auto_snapshot_threshold=10_000)
    resumed = resume_project_impl(claude, detail="full", include_git=False, use_snapshot=True, limit=1000)

    assert resumed.ok
    assert resumed.data["snapshot_used"] is True
    assert resumed.data["event_count"] == 201
    assert resumed.data["snapshot_cursor"] == snapshot_result.data["event_cursor"]


def test_auto_snapshot_trigger_uses_weighted_event_score(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(
        repo, project_root, "codex", auto_snapshot_threshold=100, snapshot_check_interval=1
    )
    for index in range(13):
        assert save_event_impl(context, type="failure", payload={"error": f"failure-{index}"}).ok
    project = repo.get_project_by_path(project_root)
    assert project is not None

    latest = SnapshotRepo(repo.engine).get_latest(project.id or 0)

    assert latest is not None
    assert latest.metadata["raw_event_count"] == 26


def test_snapshot_delta_rebuild_equals_full_replay(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 120)
    snapshot_result = create_snapshot_impl(context, force=True, limit=1000)
    assert snapshot_result.ok
    assert save_event_impl(context, type="task_started", payload={"task": "After snapshot"}).ok
    assert save_event_impl(context, type="file_modified", payload={}, file_path="after.py").ok

    events = repo.list_events(project_path=project_root, limit=1000)
    full = ResumeEngine().resume(events=events, project_path=str(project_root), include_git=False)
    incremental = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=1000)

    assert incremental.ok
    assert comparable_resume(incremental.data) == comparable_resume(full)


def test_incompatible_snapshot_falls_back_to_full_replay(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 20)
    snapshot_result = create_snapshot_impl(context, force=True, limit=100)
    assert snapshot_result.ok

    project = repo.get_project_by_path(project_root)
    assert project is not None
    SnapshotRepo(repo.engine).save(
        project_id=project.id or 0,
        event_cursor=snapshot_result.data["event_cursor"],
        state=snapshot_result.data["state"],
        metadata={"reducer_version": "old", "compression_version": "old", "snapshot_schema_version": "old"},
    )

    resumed = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=100)

    assert resumed.ok
    assert resumed.data["snapshot_used"] is False
    assert resumed.data["snapshot_rebuild_required"] is True


def test_v6_snapshot_adapter_adds_scheduler_defaults(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 5)
    project = repo.get_project_by_path(project_root)
    assert project is not None
    SnapshotRepo(repo.engine).save(
        project_id=project.id or 0,
        event_cursor=None,
        state={
            "global_view": {},
            "task_view": {
                "tasks": {},
                "dependencies": [],
                "handoffs": [],
                "agent_queue": {},
                "open_task_ids": [],
                "completed_task_ids": [],
            },
        },
        metadata={"snapshot_schema_version": "6.0", "reducer_version": "6.0", "compression_version": "1.1"},
    )

    resumed = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=100)

    assert resumed.ok
    assert resumed.data["snapshot_used"] is True


def test_snapshot_compaction_creates_checkpoint_from_latest_snapshot(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    seed_events(context, 30)
    snapshot_result = create_snapshot_impl(context, force=True, limit=100)
    assert snapshot_result.ok

    project = repo.get_project_by_path(project_root)
    assert project is not None
    compacted = SnapshotCompactor(SnapshotRepo(repo.engine)).compact_latest(project.id or 0)

    assert compacted is not None
    assert compacted.event_cursor == snapshot_result.data["event_cursor"]
    assert compacted.metadata["compacted_from_snapshot_id"] == snapshot_result.data["id"]


def test_snapshot_resume_10k_events_far_faster_than_full_replay(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=100_000)
    seed_raw_file_events(repo, project_root, 10_000)

    def timed_resume(use_snapshot: bool):
        started = time.perf_counter()
        result = resume_project_impl(context, detail="full", include_git=False, use_snapshot=use_snapshot, limit=25_000)
        return (time.perf_counter() - started) * 1000, result

    # Warm-up full replay does not count toward the baseline or budget.
    _, warmup = timed_resume(use_snapshot=False)
    assert warmup.ok, warmup.error
    assert warmup.data["snapshot_used"] is False
    # Machine-speed calibration: the same resume with the snapshot fast path disabled,
    # i.e. a full replay of all 10_000 events. Measured in this process, so the budget
    # follows this machine instead of a hard-coded wall-clock constant.
    replay_ms = []
    for _ in range(5):
        control_ms, control = timed_resume(use_snapshot=False)
        assert control.ok, control.error
        assert control.data["snapshot_used"] is False
        replay_ms.append(control_ms)

    snapshot_result = create_snapshot_impl(context, force=True, limit=25_000)
    assert snapshot_result.ok

    # Repeat only the recovered call; the 10k seed and snapshot above are paid once.
    # Each resume appends one audit event, so delta work grows with replay samples and
    # earlier snapshot samples rather than staying identical.
    resume_ms = []
    for _ in range(5):
        rep_ms, rep = timed_resume(use_snapshot=True)
        assert rep.ok, rep.error
        assert rep.data["snapshot_used"] is True
        assert rep.data["delta_event_count"] <= 1 + len(replay_ms) + len(resume_ms)
        resume_ms.append(rep_ms)

    baseline_ms = min(replay_ms)
    measured_ms = statistics.median(resume_ms)
    # The measured resume/replay ratio on this machine is ~1/20, so requiring the
    # snapshot path to stay at least 5x faster than full replay leaves ~4x headroom
    # for noise while still failing on an order-of-magnitude regression.
    budget_ms = baseline_ms / 5
    print(
        f"SNAPSHOT_RESUME_TIMING resume_ms={[round(value, 1) for value in resume_ms]} "
        f"median={measured_ms:.1f} replay_ms={[round(value, 1) for value in replay_ms]} "
        f"replay_min={baseline_ms:.1f} budget={budget_ms:.1f}"
    )
    assert measured_ms < budget_ms, (
        f"snapshot resume median {measured_ms:.1f}ms exceeds {budget_ms:.1f}ms "
        f"(1/5 of the {baseline_ms:.1f}ms minimum full-replay sample measured on this machine)"
    )
    assert measured_ms < min(budget_ms, 250.0), (
        f"snapshot resume median {measured_ms:.1f}ms exceeds "
        f"the {min(budget_ms, 250.0):.1f}ms relative/absolute ceiling"
    )


def test_snapshot_can_include_derived_layers_on_demand(tmp_path: Path) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=10_000)
    assert save_event_impl(context, type="task_started", payload={"task": "JWT"}, file_path="auth.py").ok

    snapshot_result = create_snapshot_impl(context, force=True, include_derived=True, limit=100)

    assert snapshot_result.ok
    assert snapshot_result.data["metadata"]["snapshot_profile"] == "full"
    assert snapshot_result.data["metadata"]["derived_layers_included"] is True
    assert snapshot_result.data["state"]["intent_view"]["active_intents"] == 1


def test_snapshot_resume_reuses_snapshot_delta_for_task_projection(tmp_path: Path, monkeypatch) -> None:
    repo, project_root = make_repo(tmp_path)
    context = make_context_from_repo(repo, project_root, "codex", auto_snapshot_threshold=100_000)
    assert create_task_impl(context, goal="ship csv parser", kind="implementation", priority=3).ok
    assert create_snapshot_impl(context, force=True, limit=1_000).ok

    import allbrain.server.tools.snapshots as snapshots_module

    def _fail_replay(*args, **kwargs):
        raise AssertionError("snapshot resume must not re-query the generic task projection")

    monkeypatch.setattr(snapshots_module, "load_task_projection", _fail_replay)
    resumed = resume_project_impl(context, detail="full", include_git=False, use_snapshot=True, limit=1_000)

    assert resumed.ok is True, resumed.error
    assert resumed.data["snapshot_used"] is True
    assert resumed.data["delta_event_count"] == 1
    assert resumed.data["open_task_count"] == 1
    assert resumed.data["decision_view"]["next_step"].startswith("continue task ")
