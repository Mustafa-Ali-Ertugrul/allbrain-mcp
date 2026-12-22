from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

import allbrain.storage.collab_repository as collab_module
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    return BrainRepository(engine)


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project


def _reject_write_session(*_args, **_kwargs):
    raise AssertionError("read_inbox opened a write session")


def test_read_inbox_skips_write_when_returned_rows_are_already_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        repo.collab.send_message(project, from_agent="sender", to_agent="agent-a", body="Direct")
        repo.collab.send_message(project, from_agent="coordinator", to_agent="*", body="Broadcast")
        repo.collab.read_inbox(project, agent_id="agent-a", mark_read=True)
        expected = repo.collab.read_inbox(project, agent_id="agent-a")

        monkeypatch.setattr(collab_module, "open_write_session", _reject_write_session)
        actual = repo.collab.read_inbox(project, agent_id="agent-a", mark_read=True)

        assert actual == expected
    finally:
        repo.close()


def test_read_inbox_limit_marks_only_returned_rows(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        messages = [
            repo.collab.send_message(
                project,
                from_agent="sender",
                to_agent="agent-a",
                body=f"Message {index}",
            )
            for index in range(3)
        ]

        returned = repo.collab.read_inbox(project, agent_id="agent-a", limit=2, mark_read=True)

        assert [message["id"] for message in returned] == [messages[1]["id"], messages[2]["id"]]
        inbox = repo.collab.read_inbox(project, agent_id="agent-a")
        by_id = {message["id"]: message for message in inbox}
        assert by_id[messages[0]["id"]]["read_at"] is None
        assert by_id[messages[1]["id"]]["read_at"] is not None
        assert by_id[messages[2]["id"]]["read_at"] is not None
    finally:
        repo.close()


def test_unknown_project_with_mark_read_creates_no_receipt_or_write_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_repo(tmp_path)
    unknown_project = tmp_path / "unknown"
    monkeypatch.setattr(collab_module, "open_write_session", _reject_write_session)
    try:
        assert repo.collab.read_inbox(unknown_project, agent_id="agent-a", mark_read=True) == []
        with repo.engine.connect() as connection:
            receipt_count = connection.execute(text("SELECT COUNT(*) FROM agentmessagereceiptrecord")).scalar_one()
        assert receipt_count == 0
    finally:
        repo.close()
