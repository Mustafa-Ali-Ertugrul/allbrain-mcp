"""Cross-history tests: data preserved across 0011 -> 0012 -> 0013 -> 0014 -> rollback.

Exercises the full migration lifecycle (including the intermediate 0012
stop in both directions) with events, sessions and project rows surviving
each transition.  Head is the 0014 merge-preflight guard (no schema change;
its downgrade is a no-op), so ``HEAD_REVISION`` upgrades pass through the
0013 canonical-key step.
"""

from __future__ import annotations

from alembic import command
from sqlalchemy import inspect, text

from allbrain.storage.database import _alembic_config, create_engine_for_path

ROLLBACK_REVISION = "0011_message_receipts"
INTERMEDIATE_REVISION = "0012_receipt_schema_validation"
HEAD_REVISION = "0014_merge_preflight_guard"


def _seed_history(engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, canonical_project_path, name, created_at, updated_at, next_event_position) "
                "VALUES (1, 'C:/Users/Ali/History', 'history', '2026-01-01 00:00:00', '2026-01-01 00:00:00', 5)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO agentmessagerecord (id, project_id, from_agent, to_agent, channel, "
                "thread_id, task_id, subject, body, requires_ack, read_at, acked_at, created_at) "
                "VALUES ('msg-1', 1, 'agent-a', 'agent-b', 'direct', NULL, NULL, NULL, 'hello', 0, "
                "NULL, NULL, '2026-01-01 00:00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO agentmessagereceiptrecord (id, project_id, message_id, agent_id, "
                "read_at, acked_at, created_at) VALUES ('receipt-msg-1', 1, 'msg-1', 'agent-b', "
                "NULL, NULL, '2026-01-01 00:00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO session (id, project_id, agent_name, started_at, status) "
                "VALUES (1, 1, 'codex', '2026-01-01 00:00:00', 'active')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO event (id, project_id, session_id, type, source, payload_json, payload_version, "
                "created_at, stream_position) VALUES ('evt-1', 1, 1, 'file_modified', 'agent', '{}', 1, "
                "'2026-01-01 00:00:00', 1)"
            )
        )


def _receipt_state(engine):
    """Receipt-table columns + rows; 0012 must leave this identical."""
    with engine.connect() as connection:
        rows = [
            tuple(row)
            for row in connection.execute(text("SELECT * FROM agentmessagereceiptrecord ORDER BY id")).fetchall()
        ]
    columns = tuple(column["name"] for column in inspect(engine).get_columns("agentmessagereceiptrecord"))
    return columns, rows


def _counts(engine):
    with engine.connect() as connection:
        return {
            "project": connection.execute(text("SELECT COUNT(*) FROM project")).scalar_one(),
            "session": connection.execute(text("SELECT COUNT(*) FROM session")).scalar_one(),
            "event": connection.execute(text("SELECT COUNT(*) FROM event")).scalar_one(),
        }


def test_0011_to_0013_to_0011_to_0013_preserves_all_data(tmp_path) -> None:
    engine = create_engine_for_path(tmp_path / "history.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, ROLLBACK_REVISION)
        _seed_history(engine)
        before = _counts(engine)
        receipt_before = _receipt_state(engine)

        # Forward to 0013: keys backfilled.
        command.upgrade(config, HEAD_REVISION)
        mid = _counts(engine)
        assert mid == before
        with engine.connect() as connection:
            key = connection.execute(text("SELECT key FROM project WHERE id = 1")).scalar_one()
        assert key == "C:/Users/Ali/History"

        # Intermediate stop at 0012: key column removed, data intact, and
        # the receipt table identical (0012 validation changed nothing).
        command.downgrade(config, INTERMEDIATE_REVISION)
        assert _counts(engine) == before
        assert _receipt_state(engine) == receipt_before
        with engine.connect() as connection:
            columns = {c["name"] for c in inspect(engine).get_columns("project")}
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert "key" not in columns
        assert revision == INTERMEDIATE_REVISION

        # Forward to 0013 again, then full rollback to 0011 through 0012.
        command.upgrade(config, HEAD_REVISION)
        assert _counts(engine) == before
        command.downgrade(config, ROLLBACK_REVISION)
        after_rollback = _counts(engine)
        assert after_rollback == before
        with engine.connect() as connection:
            columns = {c["name"] for c in inspect(engine).get_columns("project")}
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert "key" not in columns
        assert revision == ROLLBACK_REVISION
        assert _receipt_state(engine) == receipt_before

        # Forward again to 0013: keys regenerated, data intact.
        command.upgrade(config, HEAD_REVISION)
        assert _counts(engine) == before
        assert _receipt_state(engine) == receipt_before
    finally:
        engine.dispose()


def test_history_key_stable_across_round_trip(tmp_path) -> None:
    engine = create_engine_for_path(tmp_path / "stable.db")
    try:
        config = _alembic_config(engine)
        command.upgrade(config, HEAD_REVISION)
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO project (id, canonical_project_path, name, key, "
                    "created_at, updated_at, next_event_position) "
                    "VALUES (1, 'C:/Users/Ali/Stable', 'stable', 'C:/Users/Ali/Stable', '2026-01-01 00:00:00', "
                    "'2026-01-01 00:00:00', 1)"
                )
            )
        command.downgrade(config, ROLLBACK_REVISION)
        command.upgrade(config, HEAD_REVISION)
        with engine.connect() as connection:
            key = connection.execute(text("SELECT key FROM project WHERE id = 1")).scalar_one()
        assert key == "C:/Users/Ali/Stable"
    finally:
        engine.dispose()
