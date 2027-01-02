"""Failed best-effort memory side effects are counted and logged first and every hundredth time."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from allbrain.server.tools.memory import _emit_memory_side_effects
from allbrain.server.tools.observability import get_reliability_status_impl
from allbrain.storage.database import create_engine_for_path
from tests._helpers import make_context


def test_failed_memory_side_effects_log_first_and_every_hundredth(tmp_path: Path, monkeypatch, caplog) -> None:
    context = make_context(tmp_path)

    def fail(**kwargs):
        raise RuntimeError("database busy")

    with caplog.at_level(logging.WARNING, logger="allbrain.server.tools.memory"):
        with monkeypatch.context() as patch:
            patch.setattr(context.repository, "append_event", fail)
            event_ids = [
                _emit_memory_side_effects(
                    context,
                    record={"id": f"m{index}", "kind": "fact", "title": "title", "files": ["src/app.py"]},
                    session_id=context.active_session.id,
                )
                for index in range(100)
            ]

    assert event_ids == [None] * 100
    messages = [record.message for record in caplog.records if record.levelno == logging.WARNING]
    event_messages = [message for message in messages if "Lightweight memory event write failed" in message]
    relation_messages = [
        message for message in messages if "Best-effort KG relation assertion for memory failed" in message
    ]
    assert event_messages == [
        "Lightweight memory event write failed, failures=1",
        "Lightweight memory event write failed, failures=100",
    ]
    assert relation_messages == [
        "Best-effort KG relation assertion for memory failed, failures=1",
        "Best-effort KG relation assertion for memory failed, failures=100",
    ]
    status = get_reliability_status_impl(context)
    assert status.ok and status.data is not None
    assert status.data["middleware_failure_counts"] == {"memory_event_write": 100, "memory_kg_relation": 100}


def test_database_errors_do_not_show_the_stored_text(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "allbrain.db")
    try:
        with engine.connect() as db, pytest.raises(OperationalError) as caught:
            db.execute(text("INSERT INTO missing_table VALUES (:note)"), {"note": "private note text"})
    finally:
        engine.dispose()
    assert "missing_table" in str(caught.value)
    assert "private note text" not in str(caught.value)
