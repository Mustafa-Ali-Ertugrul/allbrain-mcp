from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlmodel import Session as DbSession

from allbrain.models.schemas import UserInputError
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    return BrainRepository(engine)


def _make_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    return project


def _receipt_rows(repo: BrainRepository, message_id: str) -> list[dict[str, object]]:
    with repo.engine.connect() as connection:
        rows = (
            connection.execute(
                text(
                    "SELECT id, project_id, message_id, agent_id, read_at, acked_at, created_at "
                    "FROM agentmessagereceiptrecord WHERE message_id = :message_id ORDER BY agent_id"
                ),
                {"message_id": message_id},
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


def _shared_message_state(repo: BrainRepository, message_id: str) -> dict[str, object]:
    with repo.engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT read_at, acked_at FROM agentmessagerecord WHERE id = :message_id"),
                {"message_id": message_id},
            )
            .mappings()
            .one()
        )
    return dict(row)


def test_broadcast_read_receipts_are_per_agent_and_persistent(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Freeze main",
            channel="announce",
        )

        inbox_a = repo.collab.read_inbox(project, agent_id="agent-a", unread_only=True, mark_read=True)
        assert [item["id"] for item in inbox_a] == [message["id"]]
        assert inbox_a[0]["read_at"] is not None
        assert repo.collab.read_inbox(project, agent_id="agent-a", unread_only=True) == []

        inbox_b = repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True)
        assert [item["id"] for item in inbox_b] == [message["id"]]
        assert inbox_b[0]["read_at"] is None

        repo.collab.read_inbox(project, agent_id="agent-a", mark_read=True)
        assert len(_receipt_rows(repo, message["id"])) == 1

        repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True, mark_read=True)
        assert repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True) == []
        assert [item["id"] for item in repo.collab.read_inbox(project, agent_id="agent-c", unread_only=True)] == [
            message["id"]
        ]
        assert len(_receipt_rows(repo, message["id"])) == 2
        assert _shared_message_state(repo, message["id"]) == {"read_at": None, "acked_at": None}
    finally:
        repo.close()

    repo = _make_repo(tmp_path)
    try:
        assert repo.collab.read_inbox(project, agent_id="agent-a", unread_only=True) == []
        assert repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True) == []
        assert [item["id"] for item in repo.collab.read_inbox(project, agent_id="agent-c", unread_only=True)] == [
            message["id"]
        ]
    finally:
        repo.close()


def test_broadcast_acknowledgements_are_independent_and_idempotent(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Acknowledge the freeze",
            channel="announce",
            requires_ack=True,
        )

        acked_a = repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-a")
        assert acked_a is not None
        assert acked_a["read_at"] is not None
        assert acked_a["acked_at"] is not None
        repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-a")
        assert len(_receipt_rows(repo, message["id"])) == 1

        assert [item["id"] for item in repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True)] == [
            message["id"]
        ]
        acked_b = repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-b")
        assert acked_b is not None
        assert acked_b["acked_at"] is not None
        repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-b")

        receipts = _receipt_rows(repo, message["id"])
        assert len(receipts) == 2
        assert {row["agent_id"] for row in receipts} == {"agent-a", "agent-b"}
        assert len({row["id"] for row in receipts}) == 2
        assert all(row["read_at"] is not None and row["acked_at"] is not None for row in receipts)
        assert _shared_message_state(repo, message["id"]) == {"read_at": None, "acked_at": None}
    finally:
        repo.close()


def test_direct_messages_keep_shared_row_state_without_receipts(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="sender",
            to_agent="recipient",
            body="Review this",
            requires_ack=True,
        )

        inbox = repo.collab.read_inbox(project, agent_id="recipient", unread_only=True, mark_read=True)
        assert inbox[0]["read_at"] is not None
        assert repo.collab.read_inbox(project, agent_id="recipient", unread_only=True) == []
        assert repo.collab.ack_message(project, message_id=message["id"], agent_id="other") is None

        acked = repo.collab.ack_message(project, message_id=message["id"], agent_id="recipient")
        assert acked is not None
        assert acked["read_at"] is not None
        assert acked["acked_at"] is not None
        shared_state = _shared_message_state(repo, message["id"])
        assert shared_state["read_at"] is not None
        assert shared_state["acked_at"] is not None
        assert _receipt_rows(repo, message["id"]) == []
    finally:
        repo.close()


def test_legacy_broadcast_stamps_apply_until_agent_has_a_receipt(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Legacy announcement",
            channel="announce",
            requires_ack=True,
        )
        with repo.engine.begin() as connection:
            connection.execute(
                text("UPDATE agentmessagerecord SET read_at = :read_at, acked_at = :acked_at WHERE id = :message_id"),
                {
                    "read_at": "2026-01-02 00:00:00",
                    "acked_at": "2026-01-03 00:00:00",
                    "message_id": message["id"],
                },
            )

        legacy_inbox = repo.collab.read_inbox(project, agent_id="agent-a")
        assert legacy_inbox[0]["read_at"] is not None
        assert legacy_inbox[0]["acked_at"] is not None
        assert repo.collab.read_inbox(project, agent_id="agent-a", unread_only=True) == []
        assert repo.collab.read_inbox(project, agent_id="agent-b", unread_only=True) == []

        marked = repo.collab.read_inbox(project, agent_id="agent-a", mark_read=True)
        assert marked[0]["read_at"] is not None
        assert marked[0]["acked_at"] is None
        receipts = _receipt_rows(repo, message["id"])
        assert len(receipts) == 1
        assert receipts[0]["agent_id"] == "agent-a"
        assert receipts[0]["read_at"] is not None
        assert receipts[0]["acked_at"] is None

        agent_b = repo.collab.read_inbox(project, agent_id="agent-b")
        assert agent_b[0]["acked_at"] is not None
        assert len(_receipt_rows(repo, message["id"])) == 1
    finally:
        repo.close()


def test_read_inbox_recovers_when_receipt_insert_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Concurrent announcement",
        )
        with repo.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO agentmessagereceiptrecord "
                    "(id, project_id, message_id, agent_id, read_at, acked_at, created_at) VALUES "
                    "('existing-receipt', :project_id, :message_id, 'agent-a', NULL, NULL, '2026-01-01 00:00:00')"
                ),
                {"project_id": message["project_id"], "message_id": message["id"]},
            )

        original_exec = DbSession.exec
        hidden_joins = 0

        def hide_receipt_from_join(self, statement, *args, **kwargs):
            nonlocal hidden_joins
            result = original_exec(self, statement, *args, **kwargs)
            if hidden_joins < 2 and "LEFT OUTER JOIN agentmessagereceiptrecord" in str(statement):
                rows = result.all()
                hidden_joins += 1

                class HiddenJoinResult:
                    @staticmethod
                    def all():
                        return [(row[0], None) for row in rows]

                return HiddenJoinResult()
            return result

        monkeypatch.setattr(DbSession, "exec", hide_receipt_from_join)
        inbox = repo.collab.read_inbox(project, agent_id="agent-a", mark_read=True)

        assert inbox[0]["read_at"] is not None
        receipts = _receipt_rows(repo, message["id"])
        assert len(receipts) == 1
        assert receipts[0]["id"] == "existing-receipt"
        assert receipts[0]["read_at"] is not None
    finally:
        repo.close()


def test_ack_recovers_when_receipt_insert_conflicts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Concurrent acknowledgement",
            requires_ack=True,
        )
        with repo.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO agentmessagereceiptrecord "
                    "(id, project_id, message_id, agent_id, read_at, acked_at, created_at) VALUES "
                    "('existing-receipt', :project_id, :message_id, 'agent-a', NULL, NULL, '2026-01-01 00:00:00')"
                ),
                {"project_id": message["project_id"], "message_id": message["id"]},
            )

        original_exec = DbSession.exec
        receipt_hidden = False

        def hide_receipt_once(self, statement, *args, **kwargs):
            nonlocal receipt_hidden
            result = original_exec(self, statement, *args, **kwargs)
            if not receipt_hidden and "FROM agentmessagereceiptrecord" in str(statement):
                receipt_hidden = True

                class HiddenReceiptResult:
                    @staticmethod
                    def one_or_none():
                        return None

                return HiddenReceiptResult()
            return result

        monkeypatch.setattr(DbSession, "exec", hide_receipt_once)
        acked = repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-a")

        assert acked is not None
        assert acked["read_at"] is not None
        assert acked["acked_at"] is not None
        receipts = _receipt_rows(repo, message["id"])
        assert len(receipts) == 1
        assert receipts[0]["id"] == "existing-receipt"
        assert receipts[0]["read_at"] is not None
        assert receipts[0]["acked_at"] is not None
    finally:
        repo.close()


def test_receipt_lookup_is_scoped_to_the_message_project(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    statements: list[str] = []

    def capture_statement(_connection, _cursor, statement, _parameters, _context, _executemany):
        normalized = statement.replace('"', "")
        if statement.lstrip().upper().startswith("SELECT") and "FROM agentmessagereceiptrecord" in normalized:
            statements.append(normalized)

    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Project-scoped receipt",
        )
        event.listen(repo.engine, "before_cursor_execute", capture_statement)
        acked = repo.collab.ack_message(project, message_id=message["id"], agent_id="agent-a")
        assert acked is not None
        assert any("agentmessagereceiptrecord.project_id =" in statement for statement in statements)
    finally:
        event.remove(repo.engine, "before_cursor_execute", capture_statement)
        repo.close()


def test_broadcast_agent_id_is_sanitised_consistently_for_read_and_ack(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Sanitised agent",
            requires_ack=True,
        )
        agent_id = " ghp_123456789012345678901234567890123456 "

        repo.collab.read_inbox(project, agent_id=agent_id, mark_read=True)
        acked = repo.collab.ack_message(project, message_id=message["id"], agent_id=agent_id.strip())

        assert acked is not None
        receipts = _receipt_rows(repo, message["id"])
        assert len(receipts) == 1
        assert receipts[0]["agent_id"] == "********"
        assert receipts[0]["read_at"] is not None
        assert receipts[0]["acked_at"] is not None
    finally:
        repo.close()


@pytest.mark.parametrize("operation", ["read_inbox", "ack_message"])
def test_broadcast_agent_id_is_bounded(tmp_path: Path, operation: str) -> None:
    repo = _make_repo(tmp_path)
    project = _make_project(tmp_path)
    try:
        message = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Bounded agent",
        )
        with pytest.raises(UserInputError, match="255"):
            if operation == "read_inbox":
                repo.collab.read_inbox(project, agent_id="a" * 256, mark_read=True)
            else:
                repo.collab.ack_message(project, message_id=message["id"], agent_id="a" * 256)
        assert _receipt_rows(repo, message["id"]) == []
    finally:
        repo.close()
