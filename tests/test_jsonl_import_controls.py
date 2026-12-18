"""Validation and dry-run controls for JSONL import (PR #71 remediation)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from allbrain.cli import main
from allbrain.storage import jsonl_controls
from allbrain.storage.history_repair import import_project_jsonl, load_validated_jsonl_records
from allbrain.storage.jsonl_controls import JsonlValidationError

_SESSION = {
    "record_type": "session",
    "agent_name": "agent-a",
    "started_at": "2026-12-10T00:00:00Z",
    "status": "closed",
}
_EVENT = {
    "record_type": "event",
    "id": "evt-1",
    "type": "task_started",
    "created_at": "2026-12-10T00:00:00Z",
    "source": "test",
    "payload_json": "{}",
    "payload_version": 1,
    "importance": 3,
    "impact_score": 0.5,
}
_MEMORY = {
    "record_type": "memory",
    "id": "mem-1",
    "title": "portable schema",
    "content": "record_type discriminator",
    "files_json": "[]",
    "tags_json": "[]",
    "importance": 3,
}


def _invoke(args: list[str]) -> Any:
    return CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"}).invoke(main.app, args)


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


def test_valid_records_are_returned_parsed(tmp_path: Path) -> None:
    path = tmp_path / "valid.jsonl"
    _write_jsonl(path, [_SESSION, _EVENT, _MEMORY])

    records = load_validated_jsonl_records(path)

    assert len(records) == 3
    assert records[0]["record_type"] == "session"
    assert records[1]["id"] == "evt-1"
    assert records[2]["title"] == "portable schema"


def test_unknown_record_types_are_ignored_without_required_fields(tmp_path: Path) -> None:
    path = tmp_path / "mixed.jsonl"
    _write_jsonl(path, [_SESSION, _EVENT, _MEMORY, {"record_type": "unknown"}, {"record_type": "unknown"}])

    records = load_validated_jsonl_records(path)

    assert len(records) == 5
    assert records[3] == {"record_type": "unknown"}
    assert records[4] == {"record_type": "unknown"}


def test_dry_run_counts_known_and_ignored_records(tmp_path: Path) -> None:
    path = tmp_path / "input.jsonl"
    _write_jsonl(path, [_SESSION, _EVENT, _MEMORY, {"record_type": "unknown"}])
    db_path = tmp_path / "not-created.db"

    result = _invoke(["import", str(path), "--project", str(tmp_path), "--db-path", str(db_path), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert not db_path.exists()
    data = json.loads(result.output)
    assert data["mode"] == "dry-run"
    assert data["would_import_events"] == 1
    assert data["would_import_sessions"] == 1
    assert data["would_import_memories"] == 1
    assert data["ignored_records"] == 1


def test_dry_run_rejects_invalid_known_record_without_writing(tmp_path: Path) -> None:
    path = tmp_path / "invalid.jsonl"
    bad_event = dict(_EVENT)
    del bad_event["type"]
    _write_jsonl(path, [bad_event])
    db_path = tmp_path / "not-created.db"

    resolve_calls: list[None] = []

    def failing_resolve_engine(*args, **kwargs):
        resolve_calls.append(None)
        raise AssertionError("resolve_engine must not be called before JSONL validation")

    import_calls: list[object] = []

    def failing_import(*args, **kwargs):
        import_calls.append(args)
        raise AssertionError("import_project_jsonl must not be called before JSONL validation")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(main, "resolve_engine", failing_resolve_engine)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", failing_import)
    try:
        result = _invoke(["import", str(path), "--project", str(tmp_path), "--db-path", str(db_path)])
    finally:
        monkeypatch.undo()

    assert result.exit_code != 0, result.output
    assert not db_path.exists()
    assert resolve_calls == []
    assert import_calls == []


def test_invalid_event_missing_required_fields_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for field in ("id", "type", "created_at"):
        bad_event = dict(_EVENT)
        del bad_event[field]
        path.write_text(json.dumps(bad_event) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(bad_event) not in str(exc.value)


def test_invalid_session_missing_required_fields_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for field in ("agent_name", "started_at"):
        bad_session = dict(_SESSION)
        del bad_session[field]
        path.write_text(json.dumps(bad_session) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(bad_session) not in str(exc.value)


def test_invalid_memory_missing_required_fields_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for field in ("id", "title", "content"):
        bad_memory = dict(_MEMORY)
        del bad_memory[field]
        path.write_text(json.dumps(bad_memory) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(bad_memory) not in str(exc.value)


def test_field_type_and_range_violations_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    cases = [
        (dict(_EVENT, payload_version="1"), "payload_version"),
        (dict(_EVENT, importance=0), "importance"),
        (dict(_EVENT, importance=6), "importance"),
        (dict(_EVENT, impact_score=1.5), "impact_score"),
        (dict(_EVENT, impact_score=-0.1), "impact_score"),
        (dict(_EVENT, source_session_id="1"), "source_session_id"),
        (dict(_SESSION, source_session_id="1"), "source_session_id"),
        (dict(_MEMORY, importance=0), "importance"),
        (dict(_MEMORY, pinned="yes"), "pinned"),
    ]
    for record, _field in cases:
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(record) not in str(exc.value)


def test_non_finite_numbers_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for raw in (
        '{"id":"x","type":"t","created_at":"2026-12-10T00:00:00Z","payload_json":"{}","score": NaN}',
        '{"id":"x","type":"t","created_at":"2026-12-10T00:00:00Z","payload_json":"{}","score": Infinity}',
        '{"id":"x","type":"t","created_at":"2026-12-10T00:00:00Z","payload_json":"{}","score": 1e999}',
    ):
        path.write_text(raw + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert raw not in str(exc.value)


def test_integer_range_violation_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for value in (2**64, -(2**64)):
        record = dict(_EVENT, payload_json=json.dumps({"n": value}))
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(record) not in str(exc.value)


def test_null_byte_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_bytes(
        b'{"record_type":"event","id":"x","type":"t","created_at":"2026-12-10T00:00:00Z","payload_json":"{}"}\x00\n'
    )
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    raw = path.read_bytes()
    assert raw not in str(exc.value).encode("utf-8")


def test_lone_surrogate_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    record = dict(_EVENT, id="\ud800")
    path.write_text(json.dumps(record, ensure_ascii=True) + "\n", encoding="ascii")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    raw = path.read_text(encoding="utf-8")
    assert raw not in str(exc.value)


def test_invalid_embedded_json_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    record = dict(_EVENT, payload_json="not-json")
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    assert json.dumps(record) not in str(exc.value)


def test_meta_json_and_memory_embedded_json_validated(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    for field in ("files_json", "tags_json", "embedding_json"):
        record = dict(_MEMORY, **{field: "not-json"})
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with pytest.raises(JsonlValidationError) as exc:
            load_validated_jsonl_records(path)
        assert json.dumps(record) not in str(exc.value)

    path.write_text(json.dumps(dict(_EVENT, meta_json="not-json")) + "\n", encoding="utf-8")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    assert "not-json" not in str(exc.value)


def test_invalid_timestamp_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    record = dict(_EVENT, created_at="not-a-timestamp")
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    assert json.dumps(record) not in str(exc.value)


def test_depth_limit_rejected(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    deep: list = []
    current = deep
    for _ in range(jsonl_controls._MAX_JSON_DEPTH + 1):
        current.append([])
        current = current[0]
    record = dict(_EVENT, payload_json=json.dumps(deep))
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    assert json.dumps(record) not in str(exc.value)


def test_record_count_cap_rejected(tmp_path: Path) -> None:
    path = tmp_path / "cap.jsonl"
    _write_jsonl(path, [_SESSION, _SESSION, _SESSION])
    with pytest.raises(JsonlValidationError):
        load_validated_jsonl_records(path, max_records=2)


def test_total_byte_cap_rejected(tmp_path: Path) -> None:
    path = tmp_path / "size.jsonl"
    _write_jsonl(path, [_SESSION])
    size = path.stat().st_size
    with pytest.raises(JsonlValidationError):
        load_validated_jsonl_records(path, max_total_bytes=size - 1)


def test_line_byte_cap_rejected(tmp_path: Path) -> None:
    path = tmp_path / "line.jsonl"
    record = dict(_EVENT, id="a" * (jsonl_controls._MAX_JSONL_LINE_BYTES + 1))
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    with pytest.raises(JsonlValidationError):
        load_validated_jsonl_records(path)


def test_invalid_jsonl_rejected_without_content(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text("{not valid json\n", encoding="utf-8")
    raw = path.read_text(encoding="utf-8")
    with pytest.raises(JsonlValidationError) as exc:
        load_validated_jsonl_records(path)
    assert raw not in str(exc.value)


def test_real_import_validates_before_open_write_session(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "target.db"
    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="sqlite"),
        url=SimpleNamespace(database=str(db_path)),
        dispose=lambda: None,
    )
    resolve_calls: list[object] = []
    import_calls: list[tuple[Any, ...]] = []

    def fake_resolve_engine(db_path=None, database_url=None):
        resolve_calls.append((db_path, database_url))
        return engine

    def fake_init_db(engine_obj):
        pass

    def fake_backup(path):
        return Path(path)

    def fake_import(engine_obj, input_path, target_project_path, *, records=None):
        import_calls.append((engine_obj, Path(input_path), str(target_project_path), records))
        return {"imported_sessions": 0, "imported_events": 0}

    monkeypatch.setattr(main, "resolve_engine", fake_resolve_engine)
    monkeypatch.setattr(main, "init_db", fake_init_db)
    monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", fake_backup)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", fake_import)

    path = tmp_path / "input.jsonl"
    _write_jsonl(path, [_SESSION, _EVENT, _MEMORY])
    expected_records = load_validated_jsonl_records(path)

    result = _invoke(["import", str(path), "--project", str(tmp_path), "--db-path", str(db_path)])

    assert result.exit_code == 0, result.output
    assert len(import_calls) == 1
    assert import_calls[0][1] == path
    assert import_calls[0][3] == expected_records
    data = json.loads(result.output)
    assert data["imported_events"] == 0


def test_real_import_invalid_record_does_not_resolve_engine_or_import(tmp_path: Path) -> None:
    db_path = tmp_path / "target.db"
    path = tmp_path / "invalid.jsonl"
    bad_event = dict(_EVENT)
    del bad_event["type"]
    path.write_text(json.dumps(bad_event) + "\n", encoding="utf-8")

    def failing_resolve_engine(*args, **kwargs):
        raise AssertionError("resolve_engine must not be called before JSONL validation")

    def failing_import(*args, **kwargs):
        raise AssertionError("import_project_jsonl must not be called before JSONL validation")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(main, "resolve_engine", failing_resolve_engine)
    monkeypatch.setattr("allbrain.storage.history_repair.import_project_jsonl", failing_import)
    try:
        result = _invoke(["import", str(path), "--project", str(tmp_path), "--db-path", str(db_path)])
    finally:
        monkeypatch.undo()

    assert result.exit_code != 0, result.output
    assert not db_path.exists()
