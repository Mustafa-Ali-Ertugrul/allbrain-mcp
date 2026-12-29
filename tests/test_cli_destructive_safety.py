"""Destructive-safety regression tests for uninstall --delete-data and import."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from allbrain.cli import main
from allbrain.storage import create_engine_for_path, init_db
from allbrain.storage.history_repair import backup_sqlite as real_backup_sqlite

VALID_EVENT_JSONL = (
    '{"record_type":"event","id":"evt-safety-1","type":"task_started",'
    '"created_at":"2026-12-10T00:00:00Z","source":"test","payload_json":"{}",'
    '"task_hint":"safety-test","agent_id":"safety-test","file_path":null,'
    '"payload_version":1,"integrity_hash":null,"meta_json":null}\n'
)


def _write_database(db_path: Path) -> None:
    engine = create_engine_for_path(db_path)
    init_db(engine)
    engine.dispose()


def _invoke(args: list[str], input_text: str | None = None):
    return CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"}).invoke(main.app, args, input=input_text)


def test_uninstall_delete_data_requires_confirmation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    calls: list[str] = []

    def fake_uninstall_client(name: str, *args, **kwargs) -> None:
        calls.append(name)

    monkeypatch.setattr("allbrain.install.uninstall_client", fake_uninstall_client)

    result = _invoke(
        ["uninstall", "--codex", "--delete-data", "--db-path", str(db_path)],
        input_text="n\n",
    )

    assert result.exit_code == 0
    assert calls == []
    assert str(db_path.resolve()) in result.output
    assert "nothing was changed" in result.output
    assert "Deleted database" not in result.output
    assert db_path.exists()


def test_uninstall_delete_data_closed_stdin_aborts_cleanly(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    calls: list[str] = []

    def fake_uninstall_client(name: str, *args, **kwargs) -> None:
        calls.append(name)

    monkeypatch.setattr("allbrain.install.uninstall_client", fake_uninstall_client)

    result = _invoke(["uninstall", "--codex", "--delete-data", "--db-path", str(db_path)])

    assert result.exit_code == 1
    assert calls == []
    assert "Deletion cancelled" in result.output
    assert "nothing was changed" in result.output
    assert "Aborted" not in result.output
    assert db_path.exists()


def test_uninstall_delete_data_with_yes_processes_clients_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    calls: list[str] = []

    def fake_uninstall_client(name: str, *args, **kwargs) -> None:
        calls.append(name)

    monkeypatch.setattr("allbrain.install.uninstall_client", fake_uninstall_client)

    result = _invoke(
        ["uninstall", "codex", "claude", "--delete-data", "--db-path", str(db_path), "--yes"],
    )

    assert result.exit_code == 0
    assert calls == ["codex", "claude"]
    assert str(db_path.resolve()) in result.output
    assert "Deleted database" in result.output
    assert not db_path.exists()


def test_uninstall_delete_data_after_affirmative_confirm(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    calls: list[str] = []

    def fake_uninstall_client(name: str, *args, **kwargs) -> None:
        calls.append(name)

    monkeypatch.setattr("allbrain.install.uninstall_client", fake_uninstall_client)

    result = _invoke(
        ["uninstall", "--codex", "--delete-data", "--db-path", str(db_path)],
        input_text="y\n",
    )

    assert result.exit_code == 0
    assert calls == ["codex"]
    assert str(db_path.resolve()) in result.output
    assert "Delete" in result.output
    assert "Deleted database" in result.output
    assert not db_path.exists()


def test_uninstall_delete_data_dry_run_deletes_nothing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)

    monkeypatch.setattr("allbrain.install.uninstall_client", lambda *args, **kwargs: None)

    result = _invoke(
        ["uninstall", "--codex", "--delete-data", "--dry-run", "--db-path", str(db_path)],
    )

    assert result.exit_code == 0
    assert str(db_path.resolve()) in result.output
    assert "Would delete database" in result.output
    assert "Delete" not in result.output
    assert db_path.exists()


def test_uninstall_delete_data_removes_the_startup_log(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    log = Path(f"{db_path}.startup.log")
    log.write_text("failed", encoding="utf-8")
    monkeypatch.setattr("allbrain.install.uninstall_client", lambda *args, **kwargs: None)

    result = _invoke(["uninstall", "--codex", "--delete-data", "--db-path", str(db_path), "--yes"])

    assert result.exit_code == 0
    assert not log.exists()


def test_uninstall_delete_data_removes_sqlite_sidecars(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")
    wal_path.write_bytes(b"wal")
    shm_path.write_bytes(b"shm")

    monkeypatch.setattr("allbrain.install.uninstall_client", lambda *args, **kwargs: None)

    result = _invoke(
        ["uninstall", "--codex", "--delete-data", "--yes", "--db-path", str(db_path)],
    )

    assert result.exit_code == 0
    assert not db_path.exists()
    assert not wal_path.exists()
    assert not shm_path.exists()


def test_uninstall_delete_data_oserror_tells_user_to_retry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "brain.db"
    _write_database(db_path)
    original_unlink = Path.unlink

    def failing_unlink(path: Path, *args, **kwargs) -> None:
        if path == db_path:
            raise OSError("database is locked")
        original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    monkeypatch.setattr("allbrain.install.uninstall_client", lambda *args, **kwargs: None)

    result = _invoke(
        ["uninstall", "--codex", "--delete-data", "--yes", "--db-path", str(db_path)],
    )

    assert result.exit_code == 1
    assert "allbrain processes --kill" in result.output
    assert "database is locked" in result.output
    assert db_path.exists()


def test_import_dry_run_counts_known_and_ignored_records(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    jsonl_path = tmp_path / "input.jsonl"
    records = [
        {
            "record_type": "event",
            "id": "evt-dry-run-1",
            "type": "task_started",
            "created_at": "2026-12-10T00:00:00Z",
            "payload_json": "{}",
        },
        {
            "record_type": "session",
            "agent_name": "dry-run-agent",
            "started_at": "2026-12-10T00:00:00Z",
            "status": "closed",
        },
        {
            "record_type": "memory",
            "id": "mem-dry-run-1",
            "title": "dry-run memory",
            "content": "dry-run content",
        },
        {"record_type": "unknown"},
    ]
    jsonl_path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
    db_path = tmp_path / "not-created.db"

    result = _invoke(
        ["import", str(jsonl_path), "--project", str(tmp_path), "--db-path", str(db_path), "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert not db_path.exists()
    data = json.loads(result.output or result.stderr)
    assert data["mode"] == "dry-run"
    assert data["would_import_events"] == 1
    assert data["would_import_sessions"] == 1
    assert data["would_import_memories"] == 1
    assert data["ignored_records"] == 1
    assert "already present" in data["note"]
    assert "not reflected" in data["note"]


def test_import_dry_run_rejects_invalid_input_without_writing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    jsonl_path = tmp_path / "invalid.jsonl"
    jsonl_path.write_text("{not valid json\n", encoding="utf-8")
    db_path = tmp_path / "not-created.db"

    result = _invoke(
        ["import", str(jsonl_path), "--project", str(tmp_path), "--db-path", str(db_path), "--dry-run"],
    )

    assert result.exit_code != 0
    assert not db_path.exists()


def test_import_takes_backup_before_writing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "target.db"
    _write_database(db_path)

    jsonl_path = tmp_path / "input.jsonl"
    jsonl_path.write_text(VALID_EVENT_JSONL, encoding="utf-8")

    backup_calls: list[Path] = []
    order: list[str] = []

    def spy_backup_sqlite(path: Path) -> Path:
        backup_calls.append(Path(path).resolve())
        order.append("backup")
        return real_backup_sqlite(path)

    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", spy_backup_sqlite)

    fake_engine = SimpleNamespace(
        dialect=SimpleNamespace(name="sqlite"),
        url=SimpleNamespace(database=str(db_path)),
        dispose=lambda: None,
    )
    init_calls: list[object] = []
    import_calls: list[tuple[object, Path, str]] = []

    def fake_resolve_engine(db_path=None, database_url=None):
        return fake_engine

    def fake_init_db(engine: object) -> None:
        order.append("init")
        init_calls.append(engine)

    def fake_import(
        engine: object, input_path: Path, target_project_path: str | Path, *, records: object = None
    ) -> dict[str, int]:
        order.append("import")
        import_calls.append((engine, Path(input_path), str(target_project_path)))
        return {"imported_sessions": 0, "imported_events": 0}

    monkeypatch.setattr(main, "resolve_engine", fake_resolve_engine)
    monkeypatch.setattr(main, "init_db", fake_init_db)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", fake_import)

    result = _invoke(
        ["import", str(jsonl_path), "--project", str(tmp_path), "--db-path", str(db_path)],
    )

    assert result.exit_code == 0, result.output
    assert len(backup_calls) == 1
    assert backup_calls[0] == db_path.resolve()
    assert order == ["backup", "init", "import"]
    assert len(import_calls) == 1
    data = json.loads(result.output or result.stderr)
    assert data["backup"].startswith(str(db_path.resolve()))
    assert data["imported_events"] == 0


def test_import_sqlite_url_takes_backup_before_writing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "url-target.db"
    _write_database(db_path)
    database_url = f"sqlite:///{db_path.as_posix()}"
    jsonl_path = tmp_path / "input.jsonl"
    jsonl_path.write_text(VALID_EVENT_JSONL, encoding="utf-8")
    backup_calls: list[Path] = []
    order: list[str] = []

    def spy_backup_sqlite(path: Path) -> Path:
        backup_calls.append(Path(path).resolve())
        order.append("backup")
        return real_backup_sqlite(path)

    def fake_init_db(engine: object) -> None:
        order.append("init")

    def fake_import(
        engine: object, input_path: Path, target_project_path: str | Path, *, records: object = None
    ) -> dict[str, int]:
        order.append("import")
        return {"imported_sessions": 0, "imported_events": 0}

    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", spy_backup_sqlite)
    monkeypatch.setattr(main, "init_db", fake_init_db)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", fake_import)

    result = _invoke(
        ["import", str(jsonl_path), "--project", str(tmp_path), "--database-url", database_url],
    )

    assert result.exit_code == 0, result.output
    assert backup_calls == [db_path.resolve()]
    assert order == ["backup", "init", "import"]


def test_import_backup_failure_aborts_without_writing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    db_path = tmp_path / "target.db"
    _write_database(db_path)
    jsonl_path = tmp_path / "input.jsonl"
    jsonl_path.write_text(VALID_EVENT_JSONL, encoding="utf-8")
    writes: list[str] = []

    def failing_backup(path: Path) -> Path:
        raise RuntimeError("disk full")

    def fake_init_db(engine: object) -> None:
        writes.append("init")

    def fake_import(engine: object, input_path: Path, target_project_path: str | Path) -> dict[str, int]:
        writes.append("import")
        return {"imported_sessions": 0, "imported_events": 0}

    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", failing_backup)
    monkeypatch.setattr(main, "init_db", fake_init_db)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", fake_import)

    result = _invoke(
        ["import", str(jsonl_path), "--project", str(tmp_path), "--db-path", str(db_path)],
    )

    assert result.exit_code == 1
    assert "Backup failed" in result.output
    assert "import aborted" in result.output
    assert "disk full" in result.output
    assert writes == []
    assert db_path.exists()
