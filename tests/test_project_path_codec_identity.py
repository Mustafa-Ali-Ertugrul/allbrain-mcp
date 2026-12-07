from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import text

from allbrain.storage import create_engine_for_path
from allbrain.storage.database import _alembic_config


def _head_revision(config) -> str:
    """Resolve the current Alembic head so later migrations cannot break these tests."""
    return ScriptDirectory.from_config(config).get_current_head()


def _database_at_0008(tmp_path: Path, name: str):
    engine = create_engine_for_path(tmp_path / name)
    config = _alembic_config(engine)
    command.upgrade(config, "0008_project_path_identity")
    import importlib.util
    import inspect
    import os
    import sys

    spec = importlib.util.spec_from_file_location(
        "_m0009_debug",
        r"C:\Users\Ali\AppData\Local\Temp\opencode\abmcp-garble\src\allbrain\storage\migrations\versions\0009_project_path_codec_identity.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.stderr.write(
        f"DEBUG m0009 file={module.__file__} mtime={os.path.getmtime(module.__file__):.0f} "
        f"diag={'DIAG _upgrade_merge running' in inspect.getsource(module._upgrade_merge)}\n"
    )
    for mod_name, mod in list(sys.modules.items()):
        obj = getattr(mod, "_upgrade_merge", None)
        if obj is not None:
            try:
                sys.stderr.write(
                    f"DEBUG loaded-upgrade module={mod_name} file={getattr(mod,'__file__',None)} "
                    f"src={'MIGRATION-DEBUG' in inspect.getsource(obj)}\n"
                )
            except Exception:
                pass
    return engine, config


def _add_project(connection, project_id: int, path: str, next_position: int = 1) -> None:
    connection.execute(
        text(
            "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
            "VALUES (:id, :path, :name, '2026-01-01', '2026-01-01', :next_position)"
        ),
        {"id": project_id, "path": path, "name": f"project-{project_id}", "next_position": next_position},
    )


def _add_event(connection, event_id: str, project_id: int, position: int) -> None:
    connection.execute(
        text(
            "INSERT INTO session (id, project_id, agent_name, started_at, status) "
            "VALUES (:session_id, :project_id, 'codex', '2026-01-01', 'active')"
        ),
        {"session_id": project_id * 100000 + position, "project_id": project_id},
    )
    connection.execute(
        text(
            "INSERT INTO event (id, project_id, session_id, type, source, payload_json, "
            "payload_version, created_at, stream_position) "
            "VALUES (:event_id, :project_id, :session_id, 'event_emitted', 'agent', '{}', 1, "
            "'2026-01-01', :position)"
        ),
        {
            "event_id": event_id,
            "project_id": project_id,
            "session_id": project_id,
            "position": position,
        },
    )


def _assert_head(connection, config) -> None:
    revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert revision == _head_revision(config)


def _projects(connection):
    return connection.execute(
        text("SELECT id, canonical_project_path, next_event_position FROM project ORDER BY id")
    ).fetchall()


def test_0009_merges_cp437_garbled_pair_and_remaps_events(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "cp437.db")
    project_root = tmp_path / "Masaüstü"
    project_root.mkdir()
    correct = str(project_root)
    garbled = correct.encode("utf-8").decode("cp437")
    assert "├╝" in garbled
    assert not Path(garbled).is_dir()

    with engine.begin() as connection:
        _add_project(connection, 1, correct, 100)
        _add_project(connection, 11, garbled, 2)
        _add_event(connection, "correct-1", 1, 1)
        _add_event(connection, "correct-4", 1, 4)
        _add_event(connection, "garbled-1", 11, 1)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        projects = _projects(connection)
        assert projects == [(1, correct, 100)]
        events = connection.execute(
            text("SELECT id, project_id, stream_position FROM event ORDER BY id")
        ).fetchall()
        assert len(events) == 3
        assert {event.project_id for event in events} == {1}
        positions = [event.stream_position for event in events]
        assert len(set(positions)) == 3
        assert projects[0][2] >= max(positions) + 1
        assert {row[0] for row in connection.execute(text("SELECT project_id FROM session"))} == {1}
        assert {row[0] for row in connection.execute(text("SELECT project_id FROM session"))} == {1}
        constraint = connection.execute(
            text(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' "
                "AND name = 'uq_event_project_stream_position'"
            )
        ).scalar_one()
        assert constraint == 1
    engine.dispose()


def test_0009_repairs_single_garbled_path_only_to_existing_directory(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "single.db")
    project_root = tmp_path / "Masaüstü"
    project_root.mkdir()
    correct = str(project_root)
    garbled = correct.encode("utf-8").decode("cp437")
    with engine.begin() as connection:
        _add_project(connection, 4, garbled, 3)
        _add_event(connection, "single-1", 4, 1)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        assert _projects(connection) == [(4, correct, 3)]
        assert connection.execute(text("SELECT COUNT(*) FROM event")).scalar_one() == 1
    engine.dispose()


def test_0009_leaves_unmatched_garbled_path_untouched(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "unmatched.db")
    garbled = str(tmp_path / "missing" / "Masaüstü").encode("utf-8").decode("cp437")
    with engine.begin() as connection:
        _add_project(connection, 3, garbled, 8)
        _add_event(connection, "unmatched-1", 3, 1)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        assert _projects(connection) == [(3, garbled, 8)]
        assert connection.execute(text("SELECT project_id FROM event")).scalar_one() == 3
    engine.dispose()


def test_0009_never_rewrites_or_merges_toward_live_mojibake_directory(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "live-guard.db")
    live_mojibake = tmp_path / "MasaÃ¼stÃ¼"
    live_mojibake.mkdir()
    decoded = str(tmp_path / "Masaüstü")
    assert not Path(decoded).is_dir()
    with engine.begin() as connection:
        _add_project(connection, 1, str(live_mojibake), 2)
        _add_project(connection, 2, decoded, 2)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        assert _projects(connection) == [(1, str(live_mojibake), 2), (2, decoded, 2)]
    engine.dispose()


def test_0009_merges_case_only_duplicate_and_restores_nocase_index(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "case.db")
    path = str(tmp_path / "missing" / "Project")
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX ix_project_canonical_project_path_nocase")
        _add_project(connection, 1, path, 7)
        _add_project(connection, 2, path.upper(), 3)
        _add_event(connection, "case-1", 1, 1)
        _add_event(connection, "case-2", 2, 1)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        projects = _projects(connection)
        assert projects == [(1, path, 7)]
        positions = connection.execute(
            text("SELECT stream_position FROM event WHERE project_id = 1 ORDER BY stream_position")
        ).scalars().all()
        assert positions == [1, 2]
        index_count = connection.execute(
            text(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' "
                "AND name = 'ix_project_canonical_project_path_nocase'"
            )
        ).scalar_one()
        assert index_count == 1
    engine.dispose()


def test_0009_still_merges_classic_mojibake_pair(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "classic.db")
    project_root = tmp_path / "Masaüstü"
    project_root.mkdir()
    correct = str(project_root)
    mojibake = correct.encode("utf-8").decode("cp1252")
    assert "Ã¼" in mojibake
    with engine.begin() as connection:
        _add_project(connection, 2, mojibake, 12)
        _add_project(connection, 7, correct, 4)
        _add_event(connection, "classic-1", 2, 1)
        _add_event(connection, "classic-2", 7, 1)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        projects = _projects(connection)
        assert projects == [(7, correct, 12)]
        positions = connection.execute(text("SELECT stream_position FROM event ORDER BY id")).scalars().all()
        assert len(positions) == len(set(positions)) == 2
        assert projects[0][2] >= max(positions) + 1
    engine.dispose()


def test_0009_upgrade_head_twice_loses_no_rows(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "idempotent.db")
    project_root = tmp_path / "Masaüstü"
    project_root.mkdir()
    correct = str(project_root)
    garbled = correct.encode("utf-8").decode("cp437")
    with engine.begin() as connection:
        _add_project(connection, 1, correct, 5)
        _add_project(connection, 11, garbled, 2)
        _add_event(connection, "idempotent-1", 1, 1)
        _add_event(connection, "idempotent-2", 11, 1)

    command.upgrade(config, "head")
    with engine.connect() as connection:
        _assert_head(connection, config)
        before_projects = _projects(connection)
        before_events = connection.execute(
            text("SELECT id, project_id, stream_position FROM event ORDER BY id")
        ).fetchall()
        before_sessions = connection.execute(text("SELECT id, project_id FROM session ORDER BY id")).fetchall()

    command.upgrade(config, "head")

    with engine.connect() as connection:
        _assert_head(connection, config)
        assert _projects(connection) == before_projects
        assert connection.execute(
            text("SELECT id, project_id, stream_position FROM event ORDER BY id")
        ).fetchall() == before_events
        assert connection.execute(text("SELECT id, project_id FROM session ORDER BY id")).fetchall() == before_sessions
    engine.dispose()


def test_0009_downgrade_is_explicitly_irreversible(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "downgrade.db")
    command.upgrade(config, _head_revision(config))
    with engine.connect() as connection:
        _assert_head(connection, config)
    with pytest.raises(NotImplementedError, match="irreversible"):
        command.downgrade(config, "0008_project_path_identity")
    engine.dispose()


def test_0009_batch_receipt_collision_deduplicated_before_project_delete(tmp_path: Path) -> None:
    engine, config = _database_at_0008(tmp_path, "receipts-0009.db")
    path = str(tmp_path / "missing" / "Project")
    connection = engine.connect()
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path_nocase")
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

    command.upgrade(config, "head")

    with engine.connect() as conn:
        _assert_head(conn, config)
        receipts = conn.execute(
            text("SELECT id, project_id FROM batchreceiptrecord ORDER BY id")
        ).fetchall()
        assert len(receipts) == 1, f"expected exactly one collapsed receipt, got {receipts}"
        assert receipts[0][0] == "receipt-02", f"newest receipt must survive: {receipts}"
        assert receipts[0][1] == 1, f"surviving receipt must repoint to survivor: {receipts}"
    engine.dispose()
