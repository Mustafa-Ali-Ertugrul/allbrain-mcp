"""Focused tests for keyed save_events batch idempotency and retry routing.

Coverage: first write, replay with same key/request, key conflict on
different request, legacy unkeyed semantics, failed-batch key recovery,
agent/project/session boundaries, concurrent writers, receipt contents,
and migration chain (fresh + upgrade from 0005).
"""

from __future__ import annotations

import json
import multiprocessing
import threading
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, inspect
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from allbrain.models.batch_receipt import BatchReceiptRecord
from allbrain.server.tools import events
from allbrain.storage.database import create_engine_for_path, init_db
from allbrain.storage.repository import BrainRepository
from tests._helpers import make_context, make_context_from_repo, make_repo


def batch(context, items, key=None):
    return events.save_events_impl(context, events=items, batch_key=key)


def item(name="first", **kwargs):
    return {"type": "task_started", "payload": {"task": name}, **kwargs}


def receipt_count(engine) -> int:
    with Session(engine) as db:
        return int(db.exec(select(func.count(BatchReceiptRecord.id))).one())


def receipt_snapshot(engine, key: str) -> dict | None:
    with Session(engine) as db:
        receipt = db.exec(select(BatchReceiptRecord).where(BatchReceiptRecord.batch_key == key)).first()
        if receipt is None:
            return None
        return {
            "agent_id": receipt.agent_id,
            "request_hash": receipt.request_hash,
            "event_ids": json.loads(receipt.event_ids_json) if receipt.event_ids_json else None,
            "status": receipt.status,
        }


def receipt_for(engine, key: str) -> BatchReceiptRecord | None:
    with Session(engine) as db:
        return db.exec(
            select(BatchReceiptRecord).where(BatchReceiptRecord.batch_key == key)
        ).first()


def task_started_count(context) -> int:
    stored = context.repository.list_events(project_path=context.project_path, limit=1000)
    return len([e for e in stored if e.type == "task_started"])


def test_keyed_batch_first_write_persists_events_and_receipt(tmp_path: Path):
    context = make_context(tmp_path)
    result = batch(context, [item("first"), item("second", agent_id="peer")], key="batch-1")

    assert result.ok
    assert result.data["count"] == 2
    assert result.data["batch_key"] == "batch-1"
    ids = [e["id"] for e in result.data["events"]]
    assert [e["payload"]["task"] for e in result.data["events"]] == ["first", "second"]
    assert ids[0] != ids[1]

    stored = context.repository.list_events(project_path=context.project_path, limit=100)
    assert [e.id for e in stored if e.type == "task_started"] == ids

    receipt = receipt_for(context.repository.engine, "batch-1")
    assert receipt is not None
    assert receipt.agent_id == "codex"
    assert receipt.request_hash is not None and len(receipt.request_hash) == 64
    assert json.loads(receipt.event_ids_json) == ids
    assert receipt.status == "completed"


def test_keyed_replay_same_key_same_request_no_duplicate_writes(tmp_path: Path):
    context = make_context(tmp_path)
    items = [item("first"), item("second")]

    first = batch(context, items, key="k1")
    assert first.ok
    first_ids = [e["id"] for e in first.data["events"]]
    before = context.repository.list_events(project_path=context.project_path, limit=1000)

    second = batch(context, items, key="k1")
    assert second.ok
    assert second.data["batch_key"] == "k1"
    assert [e["id"] for e in second.data["events"]] == first_ids

    after = context.repository.list_events(project_path=context.project_path, limit=1000)
    assert after == before
    assert receipt_count(context.repository.engine) == 1
    assert task_started_count(context) == 2


def test_keyed_conflict_same_key_different_request_no_writes(tmp_path: Path):
    context = make_context(tmp_path)
    assert batch(context, [item("first")], key="k1").ok
    before = context.repository.list_events(project_path=context.project_path, limit=1000)

    result = batch(context, [item("different")], key="k1")
    assert not result.ok
    assert result.error_code == "user_input_error"
    assert "different request" in str(result.error).lower()

    after = context.repository.list_events(project_path=context.project_path, limit=1000)
    assert after == before
    assert receipt_count(context.repository.engine) == 1


def test_keyed_conflict_same_key_reordered_request_no_writes(tmp_path: Path):
    context = make_context(tmp_path)
    assert batch(context, [item("a"), item("b")], key="k1").ok
    before = context.repository.list_events(project_path=context.project_path, limit=1000)

    result = batch(context, [item("b"), item("a")], key="k1")
    assert not result.ok
    assert result.error_code == "user_input_error"
    assert context.repository.list_events(project_path=context.project_path, limit=1000) == before


def test_keyed_same_key_different_session_id_replays(tmp_path: Path):
    """session_id is not part of the canonical request hash: retries across
    sessions with the same agent replay the original batch."""
    context = make_context(tmp_path)
    project_root = tmp_path / "project"
    other_session = context.repository.create_session(project_root, "codex")
    other_context = make_context_from_repo(context.repository, project_root, agent="codex")
    assert other_context.active_session_id != context.active_session_id

    items = [item("first"), item("second", session_id=other_session.id)]
    first = batch(context, items, key="k1")
    assert first.ok
    first_ids = [e["id"] for e in first.data["events"]]
    before = task_started_count(context)

    second = batch(other_context, items, key="k1")
    assert second.ok
    assert [e["id"] for e in second.data["events"]] == first_ids
    assert task_started_count(context) == before
    assert receipt_count(context.repository.engine) == 1


def test_unkeyed_batch_legacy_semantics_no_receipt(tmp_path: Path):
    context = make_context(tmp_path)

    result = events.save_events_impl(context, events=[item("first")])
    assert result.ok
    assert result.data["count"] == 1
    assert receipt_count(context.repository.engine) == 0

    # No key: repeating the same batch writes again (legacy non-idempotent).
    result2 = events.save_events_impl(context, events=[item("first")])
    assert result2.ok
    assert task_started_count(context) == 2


@pytest.mark.parametrize("key", ["", "   "])
def test_empty_batch_key_rejected(tmp_path: Path, key: str):
    context = make_context(tmp_path)
    result = batch(context, [item()], key=key)
    assert not result.ok
    assert result.error_code == "validation_error"
    assert receipt_count(context.repository.engine) == 0
    assert task_started_count(context) == 0


def test_batch_key_too_long_rejected(tmp_path: Path):
    context = make_context(tmp_path)
    result = batch(context, [item()], key="x" * 256)
    assert not result.ok
    assert result.error_code == "validation_error"
    assert receipt_count(context.repository.engine) == 0


def test_non_string_batch_key_rejected(tmp_path: Path):
    context = make_context(tmp_path)
    result = events.save_events_impl(context, events=[item()], batch_key=7)  # type: ignore[arg-type]
    assert not result.ok
    assert result.error_code == "validation_error"


def test_failed_batch_does_not_poison_key(tmp_path: Path):
    context = make_context(tmp_path)

    assert not batch(context, [item("bad", caused_by="missing-event")], key="k1").ok
    assert not batch(context, [item("also-bad", caused_by="missing-event")], key="k1").ok
    assert receipt_count(context.repository.engine) == 0
    assert task_started_count(context) == 0

    result = batch(context, [item("ok")], key="k1")
    assert result.ok
    assert task_started_count(context) == 1
    assert receipt_count(context.repository.engine) == 1


def test_rate_limited_keyed_batch_leaves_no_receipt(tmp_path: Path, monkeypatch):
    from allbrain.security.rate_limit import RateLimitError

    context = make_context(tmp_path)

    def reject(name):
        raise RateLimitError("test limit")

    monkeypatch.setattr(events, "check_tool_rate", reject)
    result = batch(context, [item()], key="k1")
    assert not result.ok
    assert receipt_count(context.repository.engine) == 0


def test_oversized_keyed_batch_rejected_before_receipt(tmp_path: Path):
    context = make_context(tmp_path)
    huge = item(payload={"blob": "x" * 5_000_000})
    result = batch(context, [huge], key="k1")
    assert not result.ok
    assert result.error_code in ("validation_error", "user_input_error")
    assert receipt_count(context.repository.engine) == 0

    result = batch(context, [item()], key="k1")
    assert result.ok


def test_receipt_omits_raw_request_payload(tmp_path: Path):
    context = make_context(tmp_path)
    batch(context, [item(payload={"secret": "do-not-store-anywhere"})], key="k1")

    receipt = receipt_for(context.repository.engine, "k1")
    assert receipt is not None
    assert len(receipt.request_hash) == 64
    assert json.loads(receipt.event_ids_json)
    assert "do-not-store-anywhere" not in receipt.event_ids_json
    assert receipt.request_hash != json.dumps({"secret": "do-not-store-anywhere"}, sort_keys=True)


def test_same_key_different_agent_independent_batches(tmp_path: Path):
    repo, project_root = make_repo(tmp_path)
    context_a = make_context_from_repo(repo, project_root, agent="alice")
    context_b = make_context_from_repo(repo, project_root, agent="bob")

    result_a = batch(context_a, [item("a")], key="k1")
    result_b = batch(context_b, [item("b")], key="k1")
    assert result_a.ok and result_b.ok
    assert result_a.data["events"][0]["id"] != result_b.data["events"][0]["id"]
    assert task_started_count(context_a) == 2

    with Session(repo.engine) as db:
        rows = db.exec(select(BatchReceiptRecord).where(BatchReceiptRecord.batch_key == "k1")).all()
        agents = {row.agent_id for row in rows}
    assert agents == {"alice", "bob"}
    assert receipt_count(repo.engine) == 2


def test_same_key_different_project_independent_batches(tmp_path: Path):
    context_a = make_context(tmp_path / "project-a")
    context_b = make_context(tmp_path / "project-b")

    result_a = batch(context_a, [item("a")], key="k1")
    result_b = batch(context_b, [item("b")], key="k1")
    assert result_a.ok and result_b.ok
    assert result_a.data["events"][0]["id"] != result_b.data["events"][0]["id"]
    assert receipt_count(context_a.repository.engine) == 1
    assert receipt_count(context_b.repository.engine) == 1


def test_concurrent_keyed_writers_single_batch_wins(tmp_path: Path):
    db_path = tmp_path / "shared.db"
    engine_a = create_engine_for_path(db_path)
    engine_b = create_engine_for_path(db_path)
    init_db(engine_a)
    init_db(engine_b)
    repo_a = BrainRepository(engine_a)
    repo_b = BrainRepository(engine_b)

    project_root = tmp_path / "project"
    project_root.mkdir()
    context_a = make_context_from_repo(repo_a, project_root, agent="codex")
    context_b = make_context_from_repo(repo_b, project_root, agent="codex")

    items = [item(f"e{n}") for n in range(6)]
    outcomes: list = []
    failures: list = []

    def worker(ctx):
        try:
            outcomes.append(batch(ctx, items, key="race-key"))
        except Exception as exc:  # noqa: BLE001 - surface any worker failure
            failures.append(exc)

    t1 = threading.Thread(target=worker, args=(context_a,))
    t2 = threading.Thread(target=worker, args=(context_b,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not failures, failures
    assert len(outcomes) == 2
    ids_a = [e["id"] for e in outcomes[0].data["events"]]
    ids_b = [e["id"] for e in outcomes[1].data["events"]]
    assert ids_a == ids_b
    assert len(ids_a) == 6

    stored = context_a.repository.list_events(project_path=context_a.project_path, limit=100)
    task_started = [e for e in stored if e.type == "task_started"]
    assert [e.id for e in task_started] == ids_a
    assert receipt_count(engine_a) == 1


def test_receipt_claim_unique_per_project_agent_key(tmp_path: Path):
    engine = create_engine_for_path(tmp_path / "claim.db")
    init_db(engine)
    repo = BrainRepository(engine)
    project_root = tmp_path / "project"
    project_root.mkdir()

    with Session(engine) as db:
        project = repo.projects.get_or_create_project(db, project_root)
    pid = project.id
    assert pid is not None

    with Session(engine) as db:
        project = repo.projects.get_or_create_project(db, project_root)
        receipt = repo.batch_receipts.insert_receipt(
            db, project_id=pid, agent_id="agent-a", batch_key="k-1", request_hash="hash-a"
        )
        assert receipt.status == "completed"
        db.commit()

    with Session(engine) as db:
        project = repo.projects.get_or_create_project(db, project_root)
        found = repo.batch_receipts.get_by_key(
            db, project_id=pid, agent_id="agent-a", batch_key="k-1"
        )
        assert found is not None
        assert found.request_hash == "hash-a"
        with pytest.raises(IntegrityError):
            repo.batch_receipts.insert_receipt(
                db, project_id=pid, agent_id="agent-a", batch_key="k-1", request_hash="hash-b"
            )

    # Different agent may claim the same key (agent-scoped idempotency).
    with Session(engine) as db:
        project = repo.projects.get_or_create_project(db, project_root)
        repo.batch_receipts.insert_receipt(
            db, project_id=pid, agent_id="agent-b", batch_key="k-1", request_hash="hash-c"
        )
        db.commit()
    assert receipt_count(engine) == 2


def test_fresh_migration_chain_creates_batch_receipt_table(tmp_path: Path):
    engine = create_engine_for_path(tmp_path / "fresh.db")
    init_db(engine)

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert "batchreceiptrecord" in tables
    columns = {column["name"] for column in inspector.get_columns("batchreceiptrecord")}
    expected = {
        "id",
        "project_id",
        "agent_id",
        "batch_key",
        "request_hash",
        "event_ids_json",
        "status",
        "created_at",
        "updated_at",
    }
    assert expected <= columns
    indexes = {index["name"] for index in inspector.get_indexes("batchreceiptrecord")}
    assert "uq_batchreceipt_project_agent_key" in indexes


def test_upgrade_from_previous_head_to_current_head(tmp_path: Path):
    from allbrain.storage import database as database_module

    migrations_dir = Path(database_module.__file__).with_name("migrations")
    config = Config()
    config.set_main_option("script_location", str(migrations_dir))

    engine = create_engine_for_path(tmp_path / "upgrade.db")
    config.attributes["connection"] = engine

    command.upgrade(config, "0005_agent_ux_primitives")
    tables_before = set(inspect(engine).get_table_names())
    assert "event" in tables_before
    assert "batchreceiptrecord" not in tables_before

    command.upgrade(config, "head")
    tables_after = set(inspect(engine).get_table_names())
    assert "batchreceiptrecord" in tables_after

    # End-to-end keyed write works on the upgraded database.
    repo = BrainRepository(engine)
    project_root = tmp_path / "project"
    project_root.mkdir()
    context = make_context_from_repo(repo, project_root, agent="codex")
    result = batch(context, [item()], key="upgrade-key")
    assert result.ok
    assert receipt_count(engine) == 1


@pytest.mark.anyio
async def test_keyed_batch_mcp_round_trip_idempotent(tmp_path: Path):
    from fastmcp import Client

    from allbrain.server import create_mcp_server

    context = make_context(tmp_path)
    async with Client(create_mcp_server(context)) as client:
        first = await client.call_tool(
            "save_events", {"events": [item("mcp-one"), item("mcp-two")], "batch_key": "mcp-key-1"}
        )
        assert first.data["ok"]
        assert first.data["data"]["count"] == 2
        ids = [e["id"] for e in first.data["data"]["events"]]

        second = await client.call_tool(
            "save_events", {"events": [item("mcp-one"), item("mcp-two")], "batch_key": "mcp-key-1"}
        )
        assert second.data["ok"]
        assert [e["id"] for e in second.data["data"]["events"]] == ids

        conflict = await client.call_tool(
            "save_events", {"events": [item("other")], "batch_key": "mcp-key-1"}
        )
        assert not conflict.data["ok"]
        assert conflict.data["error_code"] == "user_input_error"

    stored = context.repository.list_events(project_path=context.project_path, limit=100)
    assert len([e for e in stored if e.type == "task_started"]) == 2


@pytest.mark.anyio
async def test_keyed_batch_mcp_empty_key_rejected(tmp_path: Path):
    from fastmcp import Client

    from allbrain.server import create_mcp_server

    context = make_context(tmp_path)
    async with Client(create_mcp_server(context)) as client:
        result = await client.call_tool("save_events", {"events": [item()], "batch_key": ""})
    assert not result.data["ok"]
    assert result.data["error_code"] == "validation_error"


def _keyed_batch_worker(db_path: str, project_path: str, key: str, result_queue, barrier=None) -> None:
    engine = create_engine_for_path(db_path)
    repo = BrainRepository(engine)
    try:
        context = make_context_from_repo(repo, Path(project_path), agent="codex")
        if barrier is not None:
            barrier.wait(timeout=30)
        result = events.save_events_impl(
            context,
            events=[{"type": "task_started", "payload": {"task": f"e{n}"}} for n in range(4)],
            batch_key=key,
        )
        if result.ok:
            result_queue.put(("ok", [e["id"] for e in result.data["events"]], None))
        else:
            result_queue.put(("failed", None, result.error_code))
    except Exception as exc:  # noqa: BLE001 - asserted in the parent process
        result_queue.put(("raised", None, repr(exc)))
    finally:
        repo.close()
        engine.dispose()


def test_concurrent_keyed_writers_cross_process_single_batch(tmp_path: Path):
    """Two real OS processes race one batch key on one SQLite file: a barrier
    forces both writers to the claim at the same time, the unique constraint
    decides the winner, the loser replays, exactly one batch of events is
    stored.

    Barrier and Queue are both created from the spawn context so the
    synchronization primitives are portable across Windows (spawn-only) and
    Linux CI (fork default + explicit spawn processes).
    """
    db_path = tmp_path / "cross.db"
    engine = create_engine_for_path(db_path)
    init_db(engine)
    engine.dispose()

    project_root = tmp_path / "project"
    project_root.mkdir()
    process_context = multiprocessing.get_context("spawn")
    barrier = process_context.Barrier(2)
    results = process_context.Queue()
    processes = [
        process_context.Process(
            target=_keyed_batch_worker,
            args=(str(db_path), str(project_root), "cross-key", results),
            kwargs={"barrier": barrier},
        )
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=60)
        assert process.exitcode == 0

    outcomes = [results.get(timeout=5) for _ in processes]
    assert all(state == "ok" for state, _, _ in outcomes), outcomes
    ids_a, ids_b = outcomes[0][1], outcomes[1][1]
    assert ids_a == ids_b
    assert len(ids_a) == 4

    verify_engine = create_engine_for_path(db_path)
    repo = BrainRepository(verify_engine)
    try:
        stored = repo.list_events(project_path=project_root, limit=100)
        task_started = [e for e in stored if e.type == "task_started"]
        assert [e.id for e in task_started] == ids_a
        assert receipt_count(verify_engine) == 1
        snapshot = receipt_snapshot(verify_engine, "cross-key")
        assert snapshot is not None
        assert snapshot["status"] == "completed"
        assert snapshot["agent_id"] == "codex"
        assert snapshot["event_ids"] == ids_a
    finally:
        repo.close()
        verify_engine.dispose()
