"""Moving, repairing and upgrading a database must not damage or lose history."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import event as sa_event
from sqlalchemy import text
from typer.testing import CliRunner

from allbrain.cli import main
from allbrain.ops import clients as ops_clients
from allbrain.storage import database as database_module
from allbrain.storage.database import _alembic_config, create_engine_for_path, init_db
from allbrain.storage.history_repair import HistoryRepairer, export_project_jsonl, import_project_jsonl
from allbrain.storage.jsonl_controls import JsonlValidationError, load_validated_jsonl_records
from allbrain.storage.merge_preflight import run_merge_preflight
from allbrain.storage.repository import BrainRepository


def _repo(path: Path) -> BrainRepository:
    engine = create_engine_for_path(path)
    init_db(engine)
    return BrainRepository(engine)


def _seed(repo: BrainRepository, project: Path, label: str, count: int = 3, sessions: int = 1) -> list[str]:
    project.mkdir(exist_ok=True)
    for _ in range(sessions):
        session = repo.create_session(project, f"agent-{label}")
    return [
        repo.append_event(
            project_path=project,
            session_id=session.id or 0,
            type="task_started",
            source="test",
            payload={"task_id": f"{label}-{index}", "goal": f"{label} {index}", "session_id": session.id},
        ).id
        for index in range(count)
    ]


# --- hash chain -------------------------------------------------------------


def test_import_into_a_project_with_history_keeps_the_chain_valid(tmp_path: Path) -> None:
    source, target = _repo(tmp_path / "a.db"), _repo(tmp_path / "b.db")
    first, second = tmp_path / "first", tmp_path / "second"
    try:
        _seed(source, first, "src")
        _seed(target, second, "dst")
        export_project_jsonl(source.engine, first, tmp_path / "x.jsonl")
        original = json.loads((tmp_path / "x.jsonl").read_text(encoding="utf-8").splitlines()[1])["integrity_hash"]

        import_project_jsonl(target.engine, tmp_path / "x.jsonl", second)

        assert target.verify_integrity(second) == {
            "ok": True,
            "total_events": 6,
            "mismatches": [],
            "row_mismatches": [],
            "unhashed_events": 0,
            "unsealed_events": 0,
        }
        moved = target.list_events(project_path=second)[3]
        with target.engine.connect() as connection:
            row = connection.execute(
                text("SELECT payload_json, integrity_hash, meta_json FROM event WHERE id = :id"), {"id": moved.id}
            ).one()
        meta = json.loads(row.payload_json)["_meta"]
        assert meta["source_integrity_hash"] == original
        assert row.integrity_hash == meta["integrity_hash"]
        assert json.loads(row.meta_json) == meta

        _seed(target, second, "later", count=1)
        assert target.verify_integrity(second)["ok"] is True
    finally:
        source.close()
        target.close()


@pytest.mark.parametrize("target_events", [0, 3])
def test_repair_merge_keeps_the_chain_valid(tmp_path: Path, target_events: int) -> None:
    project = tmp_path / "proj"
    source = _repo(tmp_path / "src.db")
    _seed(source, project, "src", sessions=2)  # another session id than in the target
    source.close()
    target = _repo(tmp_path / "dst.db")
    try:
        _seed(target, project, "dst", count=target_events)
        HistoryRepairer(target.engine, project_path=str(project), target_path=tmp_path / "dst.db")._merge_sources(
            [tmp_path / "src.db"]
        )
        assert target.verify_integrity(project) == {
            "ok": True,
            "total_events": target_events + 3,
            "mismatches": [],
            "row_mismatches": [],
            "unhashed_events": 0,
            "unsealed_events": 0,
        }
    finally:
        target.close()


def test_aborted_events_stay_aborted_after_export_import_and_repair(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    source = _repo(tmp_path / "src.db")
    ids = _seed(source, project, "src")
    with source.engine.begin() as connection:
        connection.execute(text("UPDATE event SET status = 'aborted' WHERE id = :id"), {"id": ids[1]})
    export_project_jsonl(source.engine, project, tmp_path / "x.jsonl")
    source.close()

    imported, repaired = _repo(tmp_path / "imported.db"), _repo(tmp_path / "repaired.db")
    try:
        import_project_jsonl(imported.engine, tmp_path / "x.jsonl", project)
        HistoryRepairer(
            repaired.engine, project_path=str(project), target_path=tmp_path / "repaired.db"
        )._merge_sources([tmp_path / "src.db"])
        for repo in (imported, repaired):
            assert [event.id for event in repo.list_events(project_path=project)] == [ids[0], ids[2]]
    finally:
        imported.close()
        repaired.close()


# --- export and import ------------------------------------------------------


def _event_line(**overrides) -> str:
    row = {"record_type": "event", "id": "evt-1", "type": "task_started", "created_at": "2026-12-10T00:00:00Z"}
    return json.dumps(row | overrides) + "\n"


def test_an_export_larger_than_50_mb_can_be_imported(tmp_path: Path) -> None:
    path = tmp_path / "big.jsonl"
    payload = json.dumps({"text": "x" * 900_000})
    with path.open("w", encoding="utf-8") as handle:
        for index in range(60):
            handle.write(_event_line(id=f"evt-{index}", payload_json=payload))

    assert len(load_validated_jsonl_records(path)) == 60


def test_the_largest_accepted_payload_fits_on_an_import_line(tmp_path: Path) -> None:
    path = tmp_path / "wide.jsonl"
    path.write_text(_event_line(payload_json=json.dumps({"text": "ş" * 500_000})), encoding="utf-8")

    assert len(load_validated_jsonl_records(path)) == 1


def test_stored_nul_text_can_be_imported_but_other_fields_reject_it(tmp_path: Path) -> None:
    path = tmp_path / "nul.jsonl"
    path.write_text(_event_line(payload_json=json.dumps({"text": "a\x00b"})), encoding="utf-8")
    assert len(load_validated_jsonl_records(path)) == 1

    path.write_text(_event_line(task_hint="a\x00b"), encoding="utf-8")
    with pytest.raises(JsonlValidationError):
        load_validated_jsonl_records(path)


@pytest.mark.parametrize(
    "line", [_event_line(payload_json="[1, 2]"), _event_line(payload_json="null"), _event_line(status="gone")]
)
def test_import_rejects_rows_that_would_break_event_reads(tmp_path: Path, line: str) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(line, encoding="utf-8")
    with pytest.raises(JsonlValidationError):
        load_validated_jsonl_records(path)


def test_import_accepts_a_utf8_bom(tmp_path: Path) -> None:
    path = tmp_path / "bom.jsonl"
    path.write_text(_event_line(), encoding="utf-8-sig")
    assert len(load_validated_jsonl_records(path)) == 1


def test_export_of_an_unknown_project_fails_and_keeps_the_old_file(tmp_path: Path) -> None:
    _repo(tmp_path / "a.db").close()
    unknown = tmp_path / "unknown"
    unknown.mkdir()
    output = tmp_path / "good.jsonl"
    output.write_text("precious\n", encoding="utf-8")

    result = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"}).invoke(
        main.app, ["export", "-o", str(output), "--project", str(unknown), "--db-path", str(tmp_path / "a.db")]
    )

    assert result.exit_code == 1, result.output
    assert "No history" in result.output
    assert output.read_text(encoding="utf-8") == "precious\n"


def test_import_of_a_bad_file_prints_one_line(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text("{not json\n", encoding="utf-8")

    result = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"}).invoke(
        main.app, ["import", str(path), "--project", str(tmp_path), "--db-path", str(tmp_path / "a.db")]
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "invalid JSON on line 1" in result.output


# --- repair-history ---------------------------------------------------------


def test_repair_skips_projects_outside_the_allowed_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "a.db")
    try:
        _seed(repo, tmp_path / "ok", "ok")
        _seed(repo, tmp_path / "far", "far")
        with repo.engine.begin() as connection:
            connection.execute(text("UPDATE session SET last_heartbeat_at = '2026-01-01 00:00:00'"))
        real = BrainRepository.append_event

        def refuse_far(self, *args, **kwargs):
            from allbrain.config import PathTraversalError

            if "far" in str(kwargs["project_path"]):
                raise PathTraversalError("outside allowed roots")
            return real(self, *args, **kwargs)

        monkeypatch.setattr(BrainRepository, "append_event", refuse_far)
        result = HistoryRepairer(repo.engine, project_path=str(tmp_path / "ok"), target_path=tmp_path / "a.db").apply(
            []
        )
        assert result["repaired"]["stale"] == 1
        assert result["repaired"]["skipped_outside_allowed_roots"] == 1
    finally:
        repo.close()


# --- upgrades ---------------------------------------------------------------


@pytest.mark.parametrize("start", [None, "0001_initial", "0012_receipt_schema_validation"])
def test_a_killed_upgrade_can_always_be_started_again(tmp_path: Path, start: str | None) -> None:
    source = tmp_path / "x.db"
    engine = create_engine_for_path(source)
    if start:
        command.upgrade(_alembic_config(engine), start)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project (canonical_project_path, name, created_at, updated_at) "
                    "VALUES ('C:/p', 'p', '2026-01-01', '2026-01-01')"
                )
            )
    copies: list[Path] = []

    @sa_event.listens_for(engine, "before_cursor_execute")
    def _copy(_conn, _cursor, statement, _params, _context, _many) -> None:
        if statement.lstrip().upper().startswith(("SELECT", "PRAGMA")):
            return
        copy = tmp_path / f"k{len(copies):03d}.db"
        shutil.copyfile(source, copy)
        wal = Path(f"{source}-wal")
        if wal.exists():
            shutil.copyfile(wal, f"{copy}-wal")
        copies.append(copy)

    init_db(engine)
    engine.dispose()

    assert copies
    for copy in copies[:: max(1, len(copies) // 12)] + copies[-1:]:
        retry = create_engine_for_path(copy)
        init_db(retry)
        with retry.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == (1 if start else 0)
        retry.dispose()


def test_upgrade_does_not_change_the_connection_for_later_work(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "x.db")
    try:
        init_db(engine)
        with engine.connect() as connection:
            driver = connection.connection.driver_connection
            assert isinstance(driver, sqlite3.Connection)
            assert driver.isolation_level == ""
            connection.execute(text("SELECT 1"))
            assert driver.in_transaction is False
    finally:
        engine.dispose()


def test_separate_folders_with_equal_casefold_do_not_block_0014(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "a.db")
    try:
        _seed(repo, tmp_path / "Strasse", "ss")
        _seed(repo, tmp_path / "Straße", "eszett")
        with repo.engine.connect() as connection:
            assert connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one() == 2
            run_merge_preflight(connection)
    finally:
        repo.close()


# --- developer database guard and process list ------------------------------


def test_an_installed_package_does_not_protect_the_users_own_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    module = tmp_path / ".venv" / "Lib" / "site-packages" / "allbrain" / "storage" / "database.py"
    monkeypatch.setattr(database_module, "__file__", str(module))

    root = database_module._find_repo_root()

    assert root is None


def test_only_real_server_processes_are_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    servers = [
        ["C:\\bin\\allbrain.exe", "start", "--project", "."],
        ["python.exe", "C:\\bin\\allbrain.exe", "start"],
        ["uv", "run", "allbrain-mcp", "start"],
        ["python", "-m", "allbrain.cli.main", "start", "--agent", "a"],
        ["python", "C:/x/src/allbrain/cli/main.py", "start"],
    ]
    others = [
        ["claude", "-p", "run allbrain start and tell me what happens"],
        ["bash", "-c", "echo allbrain start"],
        ["git", "commit", "-m", "fix allbrain.cli.main", "start"],
        ["allbrain", "restart"],
        ["other-tool", "start"],
    ]
    processes = [
        SimpleNamespace(info={"pid": pid, "name": "x", "cmdline": cmdline, "create_time": 0})
        for pid, cmdline in enumerate(servers + others)
    ]
    monkeypatch.setattr("psutil.process_iter", lambda _attrs: processes)

    assert [item["pid"] for item in ops_clients.list_allbrain_processes()] == list(range(len(servers)))
