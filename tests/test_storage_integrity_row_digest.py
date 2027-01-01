from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import text
from sqlmodel import Session as DbSession
from typer.testing import CliRunner

from allbrain.cli.main import app
from allbrain.events.integrity import (
    attach_integrity_hash,
    attach_row_digest,
    extract_integrity_hash,
    extract_row_digest,
    verify_hash_chain,
)
from allbrain.models.entities import Session as SessionRecord
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from allbrain.storage.history_repair import HistoryRepairer, export_project_jsonl, import_project_jsonl
from tests._helpers import make_context


def _append(ctx, **overrides):
    values = {
        "project_path": ctx.project_path,
        "session_id": ctx.active_session.id,
        "type": "task_updated",
        "source": "storage-regression",
        "payload": {"step": 1},
    }
    values.update(overrides)
    return ctx.repository.append_event(**values)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("type", "tampered_type"),
        ("source", "tampered_source"),
        ("agent_id", "tampered_agent"),
        ("file_path", "tampered.py"),
        ("task_hint", "tampered hint"),
        ("importance", 4),
        ("impact_score", 1.2),
        ("branch", "tampered_branch"),
        ("created_at", "2025-02-03 04:05:06.123456"),
        ("payload_version", 2),
    ],
)
def test_row_digest_detects_changes_to_stable_event_columns(tmp_path: Path, column: str, value: object) -> None:
    ctx = make_context(tmp_path)
    row = _append(ctx)
    payload = json.loads(row.payload_json)
    assert extract_row_digest(payload)

    with ctx.repository.engine.begin() as connection:
        connection.execute(text(f"UPDATE event SET {column}=:value WHERE id=:id"), {"value": value, "id": row.id})

    report = ctx.repository.verify_integrity(ctx.project_path)
    assert report["ok"] is False
    assert report["mismatches"] == []
    assert report["row_mismatches"] == [row.stream_position]


@pytest.mark.parametrize("impact_score", [0, 1, -0.0])
def test_row_digest_normalizes_numeric_zero_and_second_precision_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, impact_score: int | float
) -> None:
    fixed_time = datetime(2025, 2, 3, 4, 5, 6, tzinfo=UTC)
    monkeypatch.setattr("allbrain.storage.event_repository.utc_now", lambda: fixed_time)
    ctx = make_context(tmp_path)

    row = _append(ctx, impact_score=impact_score)

    assert row.created_at.microsecond == 0
    assert ctx.repository.verify_integrity(ctx.project_path)["ok"] is True


def test_abort_does_not_change_row_digest(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    row = _append(ctx)

    assert ctx.repository.events.abort_events(project_path=ctx.project_path, event_ids=[row.id]) == 1

    report = ctx.repository.verify_integrity(ctx.project_path)
    assert report["ok"] is True
    assert report["row_mismatches"] == []


def test_verify_counts_legacy_rows_without_failing(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    row = _append(ctx)
    legacy_payload = attach_integrity_hash({"legacy": True}, None)
    with ctx.repository.engine.begin() as connection:
        connection.execute(
            text("UPDATE event SET payload_json=:payload, integrity_hash=:hash, meta_json=NULL WHERE id=:id"),
            {
                "payload": json.dumps(legacy_payload),
                "hash": extract_integrity_hash(legacy_payload),
                "id": row.id,
            },
        )

    report = ctx.repository.verify_integrity(ctx.project_path)

    assert report["ok"] is True
    assert report["mismatches"] == []
    assert report["row_mismatches"] == []
    assert report["unhashed_events"] == 0
    assert report["unsealed_events"] == 1

    with ctx.repository.engine.begin() as connection:
        connection.execute(
            text("UPDATE event SET payload_json=:payload, integrity_hash=NULL WHERE id=:id"),
            {"payload": json.dumps({"legacy": True}), "id": row.id},
        )
    report = ctx.repository.verify_integrity(ctx.project_path)
    assert report["ok"] is True
    assert report["unhashed_events"] == 1
    assert report["unsealed_events"] == 1
    doctor = CliRunner().invoke(
        app,
        [
            "doctor",
            "--db-path",
            str(ctx.repository.engine.url.database),
            "--project",
            ctx.project_path,
            "--verify-integrity",
        ],
    )
    assert doctor.exit_code == 0, doctor.output
    assert "row_mismatches=0" in doctor.output
    assert "unhashed_events=1" in doctor.output
    assert "unsealed_events=1" in doctor.output


def test_verify_pages_events_and_public_reads_hide_row_digest(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    rows = [_append(ctx, payload={"step": index}) for index in range(501)]

    pages: list[str] = []

    def count_pages(_conn, _cursor, statement, *_args) -> None:
        if "payload_json" in statement and statement.lstrip().startswith("SELECT"):
            pages.append(statement)

    sqlalchemy_event.listen(ctx.repository.engine, "before_cursor_execute", count_pages)
    try:
        report = ctx.repository.verify_integrity(ctx.project_path)
    finally:
        sqlalchemy_event.remove(ctx.repository.engine, "before_cursor_execute", count_pages)
    assert len(pages) >= 2
    public_list = ctx.repository.list_events(project_path=ctx.project_path, limit=1)[0]
    public_event = ctx.repository.get_event(rows[-1].id)

    assert report["total_events"] == 501
    assert report["ok"] is True
    assert report["unhashed_events"] == 0
    assert report["unsealed_events"] == 0
    assert "row_digest" not in json.dumps(public_list.payload)
    assert public_event is not None
    assert "row_digest" not in json.dumps(public_event.payload)


def test_jsonl_export_import_keeps_rows_sealed(tmp_path: Path) -> None:
    ctx = make_context(tmp_path / "source")
    _append(ctx)
    export_path = tmp_path / "events.jsonl"
    export_project_jsonl(ctx.repository.engine, ctx.project_path, export_path)

    target_path = tmp_path / "target.db"
    target_project = tmp_path / "target-project"
    target_project.mkdir()
    target_engine = create_engine_for_path(target_path)
    init_db(target_engine)
    try:
        result = import_project_jsonl(target_engine, export_path, target_project)
        report = BrainRepository(target_engine).verify_integrity(target_project)
    finally:
        target_engine.dispose()

    assert result["imported_events"] == 1
    assert report["ok"] is True
    assert report["row_mismatches"] == []
    assert report["unsealed_events"] == 0


def test_import_reseals_digest_when_screening_redacts_a_text_column(tmp_path: Path) -> None:
    ctx = make_context(tmp_path / "source")
    _append(ctx)
    export_path = tmp_path / "events.jsonl"
    export_project_jsonl(ctx.repository.engine, ctx.project_path, export_path)
    event_record = next(
        record
        for line in export_path.read_text(encoding="utf-8").splitlines()
        if (record := json.loads(line)).get("record_type") == "event"
    )
    event_record["file_path"] = "Authorization: Bearer hFj9s2kL8mN3pQ7r"
    payload = attach_row_digest(json.loads(event_record["payload_json"]), event_record)
    payload = attach_integrity_hash(payload, None)
    event_record["payload_json"] = json.dumps(payload)
    event_record["integrity_hash"] = extract_integrity_hash(payload)
    event_record["meta_json"] = json.dumps(payload["_meta"])

    target_path = tmp_path / "target.db"
    target_project = tmp_path / "target-project"
    target_project.mkdir()
    target_engine = create_engine_for_path(target_path)
    init_db(target_engine)
    try:
        import_project_jsonl(target_engine, export_path, target_project, records=[event_record])
        repository = BrainRepository(target_engine)
        report = repository.verify_integrity(target_project)
        imported = repository.list_events(project_path=target_project, limit=1)[0]
    finally:
        target_engine.dispose()

    assert "hFj9s2kL8mN3pQ7r" not in str(imported.file_path)
    assert report["ok"] is True
    assert report["row_mismatches"] == []
    assert report["unsealed_events"] == 0


def test_import_does_not_reseal_an_invalid_digest_after_redaction(tmp_path: Path) -> None:
    ctx = make_context(tmp_path / "source")
    _append(ctx)
    export_path = tmp_path / "events.jsonl"
    export_project_jsonl(ctx.repository.engine, ctx.project_path, export_path)
    event_record = next(
        record
        for line in export_path.read_text(encoding="utf-8").splitlines()
        if (record := json.loads(line)).get("record_type") == "event"
    )
    event_record["file_path"] = "Authorization: Bearer hFj9s2kL8mN3pQ7r"

    target_path = tmp_path / "target.db"
    target_project = tmp_path / "target-project"
    target_project.mkdir()
    target_engine = create_engine_for_path(target_path)
    init_db(target_engine)
    try:
        import_project_jsonl(target_engine, export_path, target_project, records=[event_record])
        report = BrainRepository(target_engine).verify_integrity(target_project)
    finally:
        target_engine.dispose()

    assert report["ok"] is False
    assert report["row_mismatches"] == [1]
    assert report["unsealed_events"] == 0


def test_history_merge_and_repair_keep_row_digests_valid(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source_path = tmp_path / "source.db"
    source_engine = create_engine_for_path(source_path)
    init_db(source_engine)
    source_repository = BrainRepository(source_engine)
    session = source_repository.create_session(project, "codex")
    source_repository.append_event(
        project_path=project,
        session_id=session.id or 0,
        type="task_updated",
        source="repair-regression",
        payload={"step": 1},
    )
    with open_session(source_engine) as db:
        stored_session = db.get(SessionRecord, session.id)
        assert stored_session is not None
        stored_session.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=10)
        db.add(stored_session)
        db.commit()
    source_engine.dispose()

    target_path = tmp_path / "target.db"
    target_engine = create_engine_for_path(target_path)
    init_db(target_engine)
    repairer = HistoryRepairer(target_engine, project_path=str(project), target_path=target_path)
    try:
        result = repairer.apply([source_path])
        report = repairer.repository.verify_integrity(project)
    finally:
        target_engine.dispose()

    assert result["merged"]["events"] == 1
    assert result["repaired"]["summaries"] == 1
    assert report["ok"] is True
    assert report["total_events"] == 2
    assert report["row_mismatches"] == []
    assert report["unsealed_events"] == 0


def _hash_as_1_2_1(prev_hash: str, payload: dict) -> str:
    """The chain hash as release 1.2.1 computes it, kept here so a change to the formula fails."""
    body = {key: value for key, value in payload.items() if key not in ("_meta", "integrity_hash")}
    meta = {key: value for key, value in payload.get("_meta", {}).items() if key != "integrity_hash"}
    if meta:
        body["_meta"] = meta
    canonical = json.dumps(body, ensure_ascii=True, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(f"{prev_hash}{canonical}".encode()).hexdigest()


def test_1_2_1_and_current_code_verify_each_others_chains(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    previous = "genesis"
    for step in range(3):
        payload = json.loads(_append(ctx, payload={"step": step}).payload_json)
        assert extract_row_digest(payload)
        assert extract_integrity_hash(payload) == _hash_as_1_2_1(previous, payload)
        previous = str(extract_integrity_hash(payload))

    written_by_1_2_1 = [
        {
            "legacy": 1,
            "_meta": {"integrity_hash": "95de4d9c9837915eb48c7d2becc211c6550b873e97b6b91385e4e6947380cb9f"},
        },
        {
            "legacy": 2,
            "_meta": {
                "note": "\u015f",
                "integrity_hash": "4ce86adffdf3b41e094aaecbe7d06318c0b2620fcb7868523aba6577a212e5e0",
            },
        },
    ]
    assert verify_hash_chain(written_by_1_2_1) == []


def test_append_commits_once_in_the_write_session(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    commits: list[int] = []

    def after_commit(_session: DbSession) -> None:
        commits.append(1)

    sqlalchemy_event.listen(DbSession, "after_commit", after_commit)
    try:
        _append(ctx)
    finally:
        sqlalchemy_event.remove(DbSession, "after_commit", after_commit)

    assert len(commits) == 1


def test_doctor_warns_about_foreign_key_violations_without_failing(tmp_path: Path) -> None:
    ctx = make_context(tmp_path)
    row = _append(ctx)
    with ctx.repository.engine.begin() as connection:
        connection.execute(text("UPDATE event SET caused_by='missing-parent' WHERE id=:id"), {"id": row.id})

    result = CliRunner().invoke(
        app,
        ["doctor", "--db-path", str(ctx.repository.engine.url.database), "--project", ctx.project_path],
    )

    assert result.exit_code == 0, result.output
    assert "warning foreign key: event: 1 violation(s)" in result.output.lower()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("created_at", "not-a-timestamp"),
        ("importance", "high"),
        ("impact_score", "not-a-float"),
        ("payload_version", "v2"),
    ],
)
def test_damaged_column_is_reported_instead_of_stopping_the_check(tmp_path: Path, column: str, value: str) -> None:
    ctx = make_context(tmp_path)
    row = _append(ctx)
    _append(ctx)
    with ctx.repository.engine.begin() as connection:
        connection.execute(text(f"UPDATE event SET {column}=:value WHERE id=:id"), {"value": value, "id": row.id})

    report = ctx.repository.verify_integrity(ctx.project_path)

    assert report["ok"] is False
    assert report["row_mismatches"] == [row.stream_position]
    assert report["total_events"] == 2


def test_moved_history_stays_sealed_with_other_time_zone_and_empty_source(tmp_path: Path) -> None:
    ctx = make_context(tmp_path / "source")
    row = _append(ctx, source="")
    shifted = row.created_at.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=3)))
    with ctx.repository.engine.begin() as connection:
        connection.execute(
            text("UPDATE event SET created_at=:at WHERE id=:id"),
            {"at": shifted.isoformat(timespec="microseconds"), "id": row.id},
        )
    assert ctx.repository.verify_integrity(ctx.project_path)["ok"] is True

    merged = create_engine_for_path(tmp_path / "merged.db")
    imported = create_engine_for_path(tmp_path / "imported.db")
    try:
        init_db(merged)
        source_path = Path(str(ctx.repository.engine.url.database))
        HistoryRepairer(merged, project_path=ctx.project_path, target_path=tmp_path / "merged.db").apply([source_path])
        report = BrainRepository(merged).verify_integrity(ctx.project_path)
        assert report["total_events"] == 1 and report["ok"] is True

        init_db(imported)
        export_project_jsonl(merged, ctx.project_path, tmp_path / "events.jsonl")
        import_project_jsonl(imported, tmp_path / "events.jsonl", ctx.project_path)
        report = BrainRepository(imported).verify_integrity(ctx.project_path)
        assert report["total_events"] == 1 and report["ok"] is True
    finally:
        merged.dispose()
        imported.dispose()
