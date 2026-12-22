from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from allbrain.storage.database import _alembic_config, create_engine_for_path, init_db

_RECEIPT_TABLE = "agentmessagereceiptrecord"


def _message_rows(engine) -> list[dict[str, object]]:
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT * FROM agentmessagerecord ORDER BY id")).mappings().all()
    return [dict(row) for row in rows]


def _insert_existing_messages(engine) -> None:
    with engine.begin() as connection:
        inspector = inspect(engine)
        project_cols = {column["name"] for column in inspector.get_columns("project")}
        key_column = ", key" if "key" in project_cols else ""
        key_value = ", :key" if "key" in project_cols else ""
        params = {"path": "/tmp/receipt-migration-project"}
        if "key" in project_cols:
            params["key"] = "/tmp/receipt-migration-project"
        connection.execute(
            text(
                "INSERT INTO project "
                f"(id, canonical_project_path, name{key_column}, created_at, updated_at, next_event_position) "
                f"VALUES (1, :path, 'project'{key_value}, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1)"
            ),
            params,
        )
        connection.execute(
            text(
                "INSERT INTO agentmessagerecord "
                "(id, project_id, from_agent, to_agent, channel, thread_id, task_id, subject, body, "
                "requires_ack, read_at, acked_at, created_at) VALUES "
                "('direct', 1, 'sender', 'recipient', 'direct', NULL, NULL, NULL, 'Direct body', 1, "
                "'2026-01-02 00:00:00', '2026-01-03 00:00:00', '2026-01-01 00:00:00'), "
                "('broadcast', 1, 'sender', '*', 'announce', NULL, NULL, NULL, 'Broadcast body', 1, "
                "NULL, NULL, '2026-01-01 00:00:00')"
            )
        )


def test_fresh_init_db_creates_message_receipt_table_and_uniqueness(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "fresh.db")
    try:
        init_db(engine)
        inspector = inspect(engine)
        assert _RECEIPT_TABLE in inspector.get_table_names()
        assert {column["name"] for column in inspector.get_columns(_RECEIPT_TABLE)} == {
            "id",
            "project_id",
            "message_id",
            "agent_id",
            "read_at",
            "acked_at",
            "created_at",
        }
        assert any(
            set(constraint["column_names"]) == {"message_id", "agent_id"}
            for constraint in inspector.get_unique_constraints(_RECEIPT_TABLE)
        )
        with engine.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        # Head has since advanced to the 0014 preflight guard (no schema change).
        assert revision == "0014_merge_preflight_guard"
    finally:
        engine.dispose()


def test_upgrade_from_0010_preserves_messages_and_is_idempotent(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "upgrade.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, "0010_event_aborted_status")
        _insert_existing_messages(engine)
        before = _message_rows(engine)
        assert len(before) == 2
        assert _RECEIPT_TABLE not in inspect(engine).get_table_names()

        init_db(engine)
        assert _RECEIPT_TABLE in inspect(engine).get_table_names()
        assert _message_rows(engine) == before

        init_db(engine)
        command.upgrade(config, "head")
        assert _message_rows(engine) == before
        with engine.connect() as connection:
            revisions = connection.execute(text("SELECT version_num FROM alembic_version")).all()
        assert revisions == [("0014_merge_preflight_guard",)]

        command.downgrade(config, "0010_event_aborted_status")
        assert _RECEIPT_TABLE not in inspect(engine).get_table_names()
        assert _message_rows(engine) == before
    finally:
        engine.dispose()


def test_upgrade_recreates_a_missing_receipt_index_when_table_exists(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "missing-index.db")
    index_name = "ix_agentmessagereceiptrecord_agent_id"
    try:
        init_db(engine)
        with engine.begin() as connection:
            connection.execute(text(f"DROP INDEX {index_name}"))
            connection.execute(text("UPDATE alembic_version SET version_num = '0010_event_aborted_status'"))
        assert index_name not in {index["name"] for index in inspect(engine).get_indexes(_RECEIPT_TABLE)}

        init_db(engine)

        assert index_name in {index["name"] for index in inspect(engine).get_indexes(_RECEIPT_TABLE)}
    finally:
        engine.dispose()


def test_receipt_unique_constraint_rejects_duplicate_message_and_agent(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "unique.db")
    try:
        init_db(engine)
        _insert_existing_messages(engine)
        receipt_values = {
            "project_id": 1,
            "message_id": "broadcast",
            "agent_id": "agent-a",
            "created_at": "2026-01-04 00:00:00",
        }
        insert_receipt = text(
            "INSERT INTO agentmessagereceiptrecord "
            "(id, project_id, message_id, agent_id, read_at, acked_at, created_at) VALUES "
            "(:id, :project_id, :message_id, :agent_id, NULL, NULL, :created_at)"
        )
        with engine.begin() as connection:
            connection.execute(insert_receipt, {"id": "receipt-1", **receipt_values})

        with pytest.raises(IntegrityError), engine.begin() as connection:
            connection.execute(insert_receipt, {"id": "receipt-2", **receipt_values})

        with engine.connect() as connection:
            count = connection.execute(
                text("SELECT COUNT(*) FROM agentmessagereceiptrecord WHERE message_id = 'broadcast'")
            ).scalar_one()
        assert count == 1
    finally:
        engine.dispose()
