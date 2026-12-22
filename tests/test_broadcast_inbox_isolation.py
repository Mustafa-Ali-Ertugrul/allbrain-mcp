"""Bug B: one agent's read or ack consumes a broadcast for everyone."""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.models.schemas import UserInputError
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    return BrainRepository(engine)


def test_broadcast_read_does_not_hide_from_other_agents(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        bcast = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Freeze main branch",
            channel="announce",
            requires_ack=True,
        )
        assert bcast["to_agent"] == "*"
        assert bcast["read_at"] is None
        assert bcast["acked_at"] is None

        inbox_a = repo.collab.read_inbox(project, agent_id="agent-a", unread_only=True, mark_read=True)
        assert len(inbox_a) == 1
        assert inbox_a[0]["id"] == bcast["id"]

        inbox_b_unread = repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True)
        assert len(inbox_b_unread) == 1
        assert inbox_b_unread[0]["id"] == bcast["id"]

        acked_b = repo.collab.ack_message(project, message_id=bcast["id"], agent_id="agent-b")
        assert acked_b is not None
        assert acked_b["id"] == bcast["id"]

        inbox_c_unread = repo.collab.read_inbox(project, agent_id="agent-c", unread_only=True)
        assert len(inbox_c_unread) == 1
        assert inbox_c_unread[0]["id"] == bcast["id"]

        acked_c = repo.collab.ack_message(project, message_id=bcast["id"], agent_id="agent-c")
        assert acked_c is not None
        assert acked_c["id"] == bcast["id"]
    finally:
        repo.close()


def test_direct_message_read_still_hides_from_unread(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        dm = repo.collab.send_message(
            project,
            from_agent="worker-1",
            to_agent="reviewer",
            body="Please review",
            channel="review",
            requires_ack=True,
        )
        assert dm["to_agent"] == "reviewer"

        inbox = repo.collab.read_inbox(project, agent_id="reviewer", unread_only=True, mark_read=True)
        assert len(inbox) == 1
        assert inbox[0]["id"] == dm["id"]
        assert inbox[0]["read_at"] is not None

        assert repo.collab.read_inbox(project, agent_id="reviewer", unread_only=True) == []

        assert repo.collab.ack_message(project, message_id=dm["id"], agent_id="other") is None
        acked = repo.collab.ack_message(project, message_id=dm["id"], agent_id="reviewer")
        assert acked is not None
        assert acked["acked_at"] is not None
    finally:
        repo.close()


def test_broadcast_ack_does_not_hide_from_other_agents(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        bcast = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Acknowledge this",
            channel="announce",
            requires_ack=True,
        )

        acked_a = repo.collab.ack_message(project, message_id=bcast["id"], agent_id="agent-a")
        assert acked_a is not None

        inbox_b_unread = repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True)
        assert len(inbox_b_unread) == 1
        assert inbox_b_unread[0]["id"] == bcast["id"]

        acked_b = repo.collab.ack_message(project, message_id=bcast["id"], agent_id="agent-b")
        assert acked_b is not None
    finally:
        repo.close()
