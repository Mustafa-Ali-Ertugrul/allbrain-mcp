from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from allbrain.config import canonicalize_project_path
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from allbrain.storage.database import _alembic_config


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "db.sqlite3")
    init_db(engine)
    return BrainRepository(engine)


def test_project_dedup_resolves_alias_paths(tmp_path: Path) -> None:
    """Two differently-spelled paths for the same directory resolve to one project."""
    repo = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    engine = repo.engine
    with open_session(engine) as db:
        first = repo.get_or_create_project(db, project_root)
        second = repo.get_or_create_project(db, str(project_root).lower())
        third = repo.get_or_create_project(db, str(project_root / ".." / "proj"))
        db.commit()
        assert first.id == second.id == third.id
        assert len(repo.list_project_paths()) == 1
        assert canonicalize_project_path(project_root).lower() == first.canonical_project_path.lower()


def test_project_lookup_is_case_insensitive_for_preexisting_rows(tmp_path: Path) -> None:
    """A project row stored under a different case is found instead of duplicated."""
    repo = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    engine = repo.engine
    canonical = canonicalize_project_path(project_root)
    with open_session(engine) as db:
        # Drop the unique index to simulate pre-normalization history where a
        # differently-cased duplicate row already exists.
        connection = db.connection()
        connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
        connection.exec_driver_sql(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
            "VALUES (1, :upper, 'legacy', '2026-01-01', '2026-01-01', 10)",
            {"upper": canonical.upper()},
        )
        db.commit()
        before_count = len(repo.list_project_paths())
        found_id = None
        project = repo.get_or_create_project(db, project_root)
        if project is not None:
            found_id = project.id
        db.commit()
    after_count = len(repo.list_project_paths())
    assert before_count == 1
    assert after_count == 1, f"case-insensitive lookup created a duplicate: {after_count}"
    assert found_id == 1


def test_project_dedup_migration_merges_duplicates_and_repoints_events(tmp_path: Path) -> None:
    """0008 merges duplicate project rows, repoints all FKs, merges next_event_position, drops dupes."""
    engine = create_engine_for_path(tmp_path / "dup.db")
    config = _alembic_config(engine)
    # Migrate only up to 0007 (pre-0008): uniqueness index exists but normalization
    # never ran, so duplicate paths can exist in pre-normalization history.
    command.upgrade(config, "0007_queue_project_scope")
    connection = engine.connect()

    # The live schema enforces uniqueness, so duplicates can only exist from
    # pre-normalization history. Drop the unique index to seed them directly.
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (1, 'C:\\Users\\Ali\\OneDrive\\Masaüstü\\AllBrain MCP', 'legacy', '2026-01-01', '2026-01-01', 100)"
    )
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (2, 'C:\\USERS\\ALI\\ONEDRIVE\\MASAÜSTÜ\\ALLBRAIN MCP', 'duplicate', '2026-01-02', '2026-01-02', 50)"
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (1, 1, 'codex', '2026-01-01', 'active')"
    )
    connection.exec_driver_sql(
        "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
        "payload_version, created_at, stream_position) "
        "VALUES ('evt-1', 1, 1, 'session_started', 'agent', '{}', 1, '2026-01-01', 1)"
    )
    connection.exec_driver_sql(
        "INSERT INTO queueitemrecord (id, project_id, idempotency_key, workflow_id, "
        "task_id, node_id, agent_id, state, payload_json, attempts, created_at, "
        "updated_at) "
        "VALUES ('qi-1', 2, 'k-1', 'wf-1', 't-1', 'n-1', 'codex', 'queued', '{}', 0, "
        "'2026-01-01', '2026-01-01')"
    )
    connection.commit()

    # Now run 0008 (head).
    command.upgrade(config, "head")

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    with engine.connect() as conn:
        projects = conn.execute(
            text(
                "SELECT id, canonical_project_path, next_event_position FROM project ORDER BY id"
            )
        ).fetchall()
        assert len(projects) == 1, f"expected one surviving project, got {projects}"
        survivor = projects[0]
        assert survivor[2] == 100, f"next_event_position not merged: {survivor}"

        # No orphan FKs reference the deleted row.
        for table in tables:
            try:
                cols = {c["name"] for c in inspector.get_columns(table)}
            except Exception:
                continue
            if "project_id" in cols:
                orphan = conn.execute(
                    text(f"SELECT COUNT(*) FROM {table} WHERE project_id NOT IN (SELECT id FROM project)")
                ).scalar()
                assert orphan == 0, f"orphan project_id rows remain in {table}"

        # No duplicate path remains.
        dupes = conn.execute(
            text("SELECT COUNT(*) FROM project GROUP BY canonical_project_path COLLATE NOCASE HAVING COUNT(*) > 1")
        ).fetchall()
        assert dupes == []

    engine.dispose()


def test_project_dedup_migration_is_idempotent(tmp_path: Path) -> None:
    """Running the migration twice never fails or loses rows after a clean merge."""
    engine = create_engine_for_path(tmp_path / "idem.db")
    init_db(engine)
    config = _alembic_config(engine)
    command.upgrade(config, "head")
    with engine.connect() as conn:
        first_rows = conn.execute(text("SELECT COUNT(*) FROM project")).scalar()
    command.upgrade(config, "head")
    with engine.connect() as conn:
        second_rows = conn.execute(text("SELECT COUNT(*) FROM project")).scalar()
    assert first_rows == second_rows
    engine.dispose()


def test_project_dedup_migration_merges_mojibake_live_pair(tmp_path: Path) -> None:
    """The live duplicate pair: mojibake id 1 (5932 events) + correct id 11 (1 event).

    0008 repairs the mojibake path *before* grouping, repoints every event of
    the deleted row onto the surviving row, remaps colliding stream_position
    values past the survivor's current max (uq_event_project_stream_position),
    merges next_event_position, and deletes the duplicate.  A path that
    resolves to a live directory is never rewritten, so the surviving path is
    the correct UTF-8 form.
    """
    engine = create_engine_for_path(tmp_path / "livepair.db")
    config = _alembic_config(engine)
    # Pre-0008 state: no case-insensitive identity index, duplicates insertable.
    command.upgrade(config, "0007_queue_project_scope")
    connection = engine.connect()

    # The exact live pair.  The mojibake path itself does not resolve on disk;
    # its repaired form (correct UTF-8) is the live project directory.
    mojibake = "C:\\Users\\Ali\\OneDrive\\MasaÃ¼stÃ¼\\AllBrain MCP"
    correct = "C:\\Users\\Ali\\OneDrive\\Masaüstü\\AllBrain MCP"

    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (1, :p, 'legacy-mojibake', '2026-01-01', '2026-01-01', 5933)",
        {"p": mojibake},
    )
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (11, :p, 'correct', '2026-01-01', '2026-01-01', 2)",
        {"p": correct},
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (1, 1, 'codex', '2026-01-01', 'active')"
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (11, 11, 'codex', '2026-01-01', 'active')"
    )
    # id 1's events include stream_position 1: once repointed onto id 11 it
    # collides with id 11's own event at position 1.
    for position, event_id in ((1, "evt-moj-1"), (2, "evt-moj-2"), (5932, "evt-moj-5932")):
        connection.exec_driver_sql(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
            "payload_version, created_at, stream_position) "
            "VALUES (:eid, 1, 1, 'event_emitted', 'agent', '{}', 1, '2026-01-01', :pos)",
            {"eid": event_id, "pos": position},
        )
    connection.exec_driver_sql(
        "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
        "payload_version, created_at, stream_position) "
        "VALUES ('evt-11', 11, 11, 'event_emitted', 'agent', '{}', 1, '2026-01-01', 1)"
    )
    connection.commit()
    connection.close()

    command.upgrade(config, "head")

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.connect() as conn:
        projects = conn.execute(
            text(
                "SELECT id, canonical_project_path, next_event_position FROM project ORDER BY id"
            )
        ).fetchall()
        assert len(projects) == 1, f"expected one surviving project, got {projects}"
        survivor = projects[0]
        assert survivor[0] == 11, f"survivor must be the correct UTF-8 row: {survivor}"
        assert survivor[1] == correct, f"live directory path must not be rewritten: {survivor[1]!r}"
        # next_event_position consistent: at least max(stream_position) + 1.
        assert survivor[2] == 5933, f"next_event_position not merged: {survivor}"

        positions = [
            row[0]
            for row in conn.execute(
                text("SELECT stream_position FROM event WHERE project_id = :id ORDER BY stream_position"),
                {"id": survivor[0]},
            ).fetchall()
        ]
        # ALL events survive, repointed onto the survivor.
        assert len(positions) == 4, f"events lost during repoint: {positions}"
        # No stream_position collisions (this raised IntegrityError before the fix).
        assert len(set(positions)) == len(positions), f"colliding stream_position values: {positions}"
        assert max(positions) + 1 <= survivor[2], "next_event_position below max stream_position + 1"

        # No orphan FKs reference the deleted row.
        for table in tables:
            try:
                cols = {c["name"] for c in inspector.get_columns(table)}
            except Exception:
                continue
            if "project_id" in cols:
                orphan = conn.execute(
                    text(f"SELECT COUNT(*) FROM {table} WHERE project_id NOT IN (SELECT id FROM project)")
                ).scalar()
                assert orphan == 0, f"orphan project_id rows remain in {table}"

        # No duplicate path remains.
        dupes = conn.execute(
            text("SELECT COUNT(*) FROM project GROUP BY canonical_project_path COLLATE NOCASE HAVING COUNT(*) > 1")
        ).fetchall()
        assert dupes == []

    engine.dispose()


def test_project_dedup_migration_remaps_colliding_stream_positions(tmp_path: Path) -> None:
    """Reprojecting events at duplicate stream_position values must not raise."""
    engine = create_engine_for_path(tmp_path / "collision.db")
    config = _alembic_config(engine)
    command.upgrade(config, "0007_queue_project_scope")
    connection = engine.connect()

    project_root = tmp_path / "proj"
    project_root.mkdir()
    path = str(project_root)
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (1, :p, 'first', '2026-01-01', '2026-01-01', 10)",
        {"p": path},
    )
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (2, :p, 'second', '2026-01-01', '2026-01-01', 10)",
        {"p": path.upper()},
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (1, 1, 'codex', '2026-01-01', 'active')"
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (2, 2, 'codex', '2026-01-01', 'active')"
    )
    # Both projects own stream_position 1: plain repointing raises IntegrityError.
    connection.exec_driver_sql(
        "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
        "payload_version, created_at, stream_position) "
        "VALUES ('evt-1', 1, 1, 'event_emitted', 'agent', '{}', 1, '2026-01-01', 1)"
    )
    connection.exec_driver_sql(
        "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
        "payload_version, created_at, stream_position) "
        "VALUES ('evt-2', 2, 2, 'event_emitted', 'agent', '{}', 1, '2026-01-01', 1)"
    )
    connection.commit()
    connection.close()

    command.upgrade(config, "head")

    with engine.connect() as conn:
        projects = conn.execute(text("SELECT id FROM project ORDER BY id")).fetchall()
        assert len(projects) == 1
        positions = [
            row[0]
            for row in conn.execute(
                text("SELECT stream_position FROM event ORDER BY stream_position")
            ).fetchall()
        ]
        assert len(positions) == 2
        assert len(set(positions)) == 2
    engine.dispose()


def test_project_dedup_migration_never_rewrites_live_directory(tmp_path: Path) -> None:
    """A path resolving to an existing directory is never repaired or merged."""
    moj_dir = tmp_path / "MasaÃ¼stÃ¼"  # raw path with mojibake markers, exists on disk
    dec_dir = tmp_path / "Masaüstü"   # decoded form, does not exist on disk
    moj_dir.mkdir()

    engine = create_engine_for_path(tmp_path / "livedir.db")
    config = _alembic_config(engine)
    command.upgrade(config, "0007_queue_project_scope")
    connection = engine.connect()
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (1, :p, 'raw-mojibake-live', '2026-01-01', '2026-01-01', 1)",
        {"p": str(moj_dir)},
    )
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (2, :p, 'decoded-not-live', '2026-01-01', '2026-01-01', 1)",
        {"p": str(dec_dir)},
    )
    connection.commit()
    connection.close()

    command.upgrade(config, "head")

    with engine.connect() as conn:
        projects = conn.execute(
            text("SELECT id, canonical_project_path FROM project ORDER BY id")
        ).fetchall()
        assert len(projects) == 2, f"live directory path was rewritten: {projects}"
    assert projects[0][1] == str(moj_dir)
    assert projects[1][1] == str(dec_dir)
    engine.dispose()


def test_0008_batch_receipt_collision_deduplicated_before_project_delete(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "receipts-0008.db")
    config = _alembic_config(engine)
    command.upgrade(config, "0007_queue_project_scope")
    project_root = tmp_path / "proj"
    project_root.mkdir()
    path = str(project_root)
    connection = engine.connect()
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path")
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (1, :p, 'first', '2026-01-01', '2026-01-01', 10)",
        {"p": path},
    )
    connection.exec_driver_sql(
        "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
        "VALUES (2, :p, 'second', '2026-01-01', '2026-01-01', 10)",
        {"p": path.lower()},
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (1, 1, 'codex', '2026-01-01', 'active')"
    )
    connection.exec_driver_sql(
        "INSERT INTO session (id, project_id, agent_name, started_at, status) "
        "VALUES (2, 2, 'codex', '2026-01-01', 'active')"
    )
    connection.exec_driver_sql(
        "INSERT INTO batchreceiptrecord (id, project_id, agent_id, batch_key, request_hash, status, "
        "created_at, updated_at) "
        "VALUES ('receipt-01', 1, 'agent-a', 'k-1', 'hash-01', 'claimed', '2026-01-01', '2026-01-01')"
    )
    connection.exec_driver_sql(
        "INSERT INTO batchreceiptrecord (id, project_id, agent_id, batch_key, request_hash, status, "
        "created_at, updated_at) "
        "VALUES ('receipt-02', 2, 'agent-a', 'k-1', 'hash-02', 'claimed', '2026-01-01', '2026-01-01')"
    )
    connection.commit()
    connection.close()

    command.upgrade(config, "0008_project_path_identity")

    with engine.connect() as conn:
        receipts = conn.execute(
            text("SELECT id, project_id FROM batchreceiptrecord ORDER BY id")
        ).fetchall()
        assert len(receipts) == 1, f"expected exactly one collapsed receipt, got {receipts}"
        assert receipts[0][0] == "receipt-02", f"newest receipt must survive: {receipts}"
        assert receipts[0][1] == 1, f"surviving receipt must repoint to survivor: {receipts}"
    engine.dispose()
