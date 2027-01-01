"""Failed best-effort memory side effects are logged as warnings."""

from __future__ import annotations

import logging
from pathlib import Path

from allbrain.server.tools.memory import _auto_assert_memory_relations, _emit_memory_side_effects
from tests._helpers import make_context


def test_failed_memory_side_effects_log_warnings(tmp_path: Path, monkeypatch, caplog) -> None:
    context = make_context(tmp_path)

    def fail(**kwargs):
        raise RuntimeError("database busy")

    monkeypatch.setattr(context.repository, "append_event", fail)
    with caplog.at_level(logging.WARNING, logger="allbrain.server.tools.memory"):
        event_id = _emit_memory_side_effects(
            context,
            record={"id": "m1", "kind": "fact", "title": "title", "files": ["src/app.py"]},
            session_id=context.active_session.id,
        )
        _auto_assert_memory_relations(
            context,
            record={"id": "m2", "kind": "decision", "title": "title"},
            session_id=context.active_session.id,
            now_iso="2026-01-01T00:00:00+00:00",
        )

    assert event_id is None
    messages = [record.message for record in caplog.records if record.levelno == logging.WARNING]
    assert "Lightweight memory event write failed" in messages
    assert "Best-effort KG relation assertion for memory failed" in messages
