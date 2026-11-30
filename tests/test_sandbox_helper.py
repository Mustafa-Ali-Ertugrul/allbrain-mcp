"""Tests for the sandbox mode helper (isolated temporary SQLite).

Proof: isolated CLI + real temp DB, no network/live DB writes.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import inspect as sa_inspect

import allbrain.cli.sandbox as sandbox_mod
from allbrain.cli.sandbox import (
    SANDBOX_AGENT_ID,
    SANDBOX_EVENT_TYPE,
    SANDBOX_SOURCE,
    cleanup_sandbox,
    create_sandbox_engine,
)


def _track_created_engine(monkeypatch, captured: dict) -> None:
    real_create = sandbox_mod.create_engine_for_path

    def tracking_create(db_path):
        captured["db_path"] = Path(db_path)
        engine = real_create(db_path)
        captured["engine"] = engine
        captured["pool"] = engine.pool
        return engine

    monkeypatch.setattr(sandbox_mod, "create_engine_for_path", tracking_create)


def _assert_only_generated_dir_removed(captured: dict, tmp_path: Path) -> None:
    db_path: Path = captured["db_path"]
    assert db_path.parent.name.startswith("allbrain-sandbox-")
    assert db_path.parent != tmp_path
    assert not db_path.exists()
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    assert not db_path.parent.exists()
    assert tmp_path.exists()


def test_create_sandbox_engine_uses_temp_sqlite_with_normal_schema(tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    try:
        assert db_path.exists()
        assert db_path.suffix == ".db"
        assert Path(tempfile.gettempdir()) in db_path.parents

        tables = set(sa_inspect(engine).get_table_names())
        for required in {"project", "session", "event", "alembic_version"}:
            assert required in tables, f"missing table {required}"

        events = repository.list_events(project_path=tmp_path, limit=10)
        assert any(e.type == SANDBOX_EVENT_TYPE for e in events), events
        assert any(e.source == SANDBOX_SOURCE for e in events), events
        assert any(e.agent_id == SANDBOX_AGENT_ID for e in events), events
    finally:
        cleanup_sandbox(engine, repository, db_path)


def test_cleanup_sandbox_disposes_engine_and_removes_files(tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    wal = Path(str(db_path) + "-wal")
    shm = Path(str(db_path) + "-shm")

    cleanup_sandbox(engine, repository, db_path)

    assert not db_path.exists(), f"db file still present: {db_path}"
    assert not wal.exists(), f"wal still present: {wal}"
    assert not shm.exists(), f"shm still present: {shm}"
    assert not db_path.parent.exists(), f"temp dir still present: {db_path.parent}"


def test_create_sandbox_engine_ignores_env_database_url(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ALLBRAIN_DATABASE_URL", "postgresql://user:pass@live.example.com:5432/live")

    engine, repository, db_path = create_sandbox_engine(tmp_path)
    try:
        assert engine.dialect.name == "sqlite"
        assert str(db_path).endswith(".db")

        events = repository.list_events(project_path=tmp_path, limit=10)
        assert any(e.source == SANDBOX_SOURCE for e in events)
    finally:
        cleanup_sandbox(engine, repository, db_path)


def test_seed_event_is_explicitly_labeled_sandbox(tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    try:
        events = repository.list_events(project_path=tmp_path, limit=10)
        seed = [e for e in events if e.source == SANDBOX_SOURCE]
        assert len(seed) >= 1
        assert all("sandbox" in e.type for e in seed)
    finally:
        cleanup_sandbox(engine, repository, db_path)


def test_database_contains_only_small_seed(tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    try:
        events = repository.list_events(project_path=tmp_path, limit=100)
        seed = [e for e in events if e.source == SANDBOX_SOURCE]
        assert 1 <= len(seed) <= 3
    finally:
        cleanup_sandbox(engine, repository, db_path)


def test_init_db_failure_disposes_and_deletes_only_generated_dir(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}
    _track_created_engine(monkeypatch, captured)

    def failing_init_db(engine) -> None:
        raise RuntimeError("init boom")

    monkeypatch.setattr(sandbox_mod, "init_db", failing_init_db)

    with pytest.raises(RuntimeError, match="init boom"):
        create_sandbox_engine(tmp_path)

    _assert_only_generated_dir_removed(captured, tmp_path)
    assert captured["engine"].pool is not captured["pool"]


def test_repository_failure_disposes_and_deletes_only_generated_dir(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}
    _track_created_engine(monkeypatch, captured)

    def failing_repository(engine) -> None:
        raise RuntimeError("repository boom")

    monkeypatch.setattr(sandbox_mod, "BrainRepository", failing_repository)

    with pytest.raises(RuntimeError, match="repository boom"):
        create_sandbox_engine(tmp_path)

    _assert_only_generated_dir_removed(captured, tmp_path)
    assert captured["engine"].pool is not captured["pool"]


def test_seed_failure_cleans_up_and_close_failure_does_not_mask(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}
    _track_created_engine(monkeypatch, captured)

    class _RepoCloseRaises:
        def close(self) -> None:
            raise RuntimeError("close boom")

    monkeypatch.setattr(sandbox_mod, "BrainRepository", lambda engine: _RepoCloseRaises())

    def failing_seed(repository, project_path) -> None:
        raise RuntimeError("seed boom")

    monkeypatch.setattr(sandbox_mod, "seed_sandbox", failing_seed)

    with pytest.raises(RuntimeError, match="seed boom"):
        create_sandbox_engine(tmp_path)

    _assert_only_generated_dir_removed(captured, tmp_path)
    assert captured["engine"].pool is not captured["pool"]


def test_cleanup_close_failure_still_disposes_and_removes_files(monkeypatch, tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    pool_before = engine.pool

    def failing_close() -> None:
        raise RuntimeError("close boom")

    monkeypatch.setattr(repository, "close", failing_close)

    cleanup_sandbox(engine, repository, db_path)

    assert not db_path.exists()
    assert not db_path.parent.exists()
    assert engine.pool is not pool_before


def test_cleanup_dispose_error_after_closing_still_removes_files(monkeypatch, tmp_path: Path) -> None:
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    real_dispose = engine.dispose

    def dispose_then_raise() -> None:
        real_dispose()
        raise RuntimeError("dispose boom")

    monkeypatch.setattr(engine, "dispose", dispose_then_raise)

    cleanup_sandbox(engine, repository, db_path)

    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_engine_creation_failure_removes_temp_db_and_dir(monkeypatch, tmp_path: Path) -> None:
    """Regression: create_engine_for_path failure leaked the temp DB file and dir."""
    trap_dir = tmp_path / "trap"
    trap_dir.mkdir()
    db_path = trap_dir / "allbrain.db"
    monkeypatch.setattr(sandbox_mod, "create_sandbox_db_path", lambda: db_path)

    def failing_create_engine_for_url(url: str) -> None:
        raise RuntimeError("engine creation boom")

    monkeypatch.setattr("allbrain.storage.database.create_engine_for_url", failing_create_engine_for_url)

    with pytest.raises(RuntimeError, match="engine creation boom"):
        create_sandbox_engine(tmp_path)

    assert not db_path.exists(), f"db file leaked after engine creation failure: {db_path}"
    assert not trap_dir.exists(), f"temp dir leaked after engine creation failure: {trap_dir}"


def test_cleanup_base_exception_does_not_mask_primary_error(monkeypatch, tmp_path: Path) -> None:
    """Regression: a BaseException during cleanup must not mask the primary error,
    and remaining cleanup steps must still run."""
    engine, repository, db_path = create_sandbox_engine(tmp_path)
    pool_before = engine.pool

    class CleanupBoom(BaseException):
        pass

    def failing_close() -> None:
        raise CleanupBoom("close base exception")

    monkeypatch.setattr(repository, "close", failing_close)

    try:
        raise RuntimeError("primary boom")
    except RuntimeError:
        cleanup_sandbox(engine, repository, db_path)

    assert not db_path.exists(), f"db file still present: {db_path}"
    assert not Path(str(db_path) + "-wal").exists(), f"wal still present: {db_path}-wal"
    assert not Path(str(db_path) + "-shm").exists(), f"shm still present: {db_path}-shm"
    assert not db_path.parent.exists(), f"temp dir still present: {db_path.parent}"
    assert engine.pool is not pool_before


def test_undeletable_db_file_warns_stderr_and_log_stdout_clean(
    monkeypatch, tmp_path: Path, capsys, caplog
) -> None:
    """Regression: an undeletable file emits a stderr/logger warning while stdout stays clean."""
    engine, repository, db_path = create_sandbox_engine(tmp_path)

    real_unlink = Path.unlink

    def unlink_guard(self, missing_ok: bool = False):
        if str(self) == str(db_path):
            raise OSError("cannot unlink: db file in use")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink_guard)

    caplog.set_level(logging.WARNING, logger="allbrain.cli.sandbox")

    cleanup_sandbox(engine, repository, db_path)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "sandbox cleanup" in captured.err
    assert any(
        record.name == "allbrain.cli.sandbox" and record.levelno == logging.WARNING
        for record in caplog.records
    ), caplog.records
    # best-effort: sidecars still removed although the db file is undeletable
    assert not Path(str(db_path) + "-wal").exists()
    assert not Path(str(db_path) + "-shm").exists()
    # teardown: db file was intentionally undeletable during cleanup; remove the
    # generated temp dir now using the original unlink captured above.
    real_unlink(db_path, missing_ok=True)
    db_path.parent.rmdir()
