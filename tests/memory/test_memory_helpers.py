from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from allbrain.domains.memory.foundations import current_payload_version
from allbrain.domains.memory.memory.memory_helpers import _agent
from allbrain.models.schemas import EventRead


def _event(*, payload: dict | None = None, agent_id: str | None = None) -> EventRead:
    return EventRead(
        id=str(uuid4()),
        project_id=1,
        session_id=1,
        type="task_assigned",
        source="test",
        file_path=None,
        payload=payload or {},
        task_hint=None,
        agent_id=agent_id,
        importance=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        payload_version=current_payload_version(),
    )


def test_agent_from_agent_id_payload() -> None:
    assert _agent(_event(payload={"agent_id": "agent1"})) == "agent1"


def test_agent_from_from_agent() -> None:
    assert _agent(_event(payload={"from_agent": "agent1", "to_agent": "agent2"})) == "agent1"


def test_agent_from_event_field() -> None:
    assert _agent(_event(agent_id="agent1")) == "agent1"


def test_agent_none() -> None:
    assert _agent(_event()) is None
