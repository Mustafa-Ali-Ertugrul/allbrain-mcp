from __future__ import annotations

from pathlib import Path
from typing import Any

from allbrain.domains.memory.runtime_core.contracts import RuntimeContext
from allbrain.models.schemas import EventRead


class RuntimeEventBus:
    def __init__(
        self, context: RuntimeContext, *, project_path: str | Path | None = None, session_id: int | None = None
    ) -> None:
        self.context = context
        self.project_path = str(project_path or context.project_path)
        if session_id is None and context.active_session_id is None:
            raise ValueError("No active session is available")
        self.session_id = session_id or context.active_session_id or 0

    def publish(
        self,
        *,
        type: str,
        payload: dict[str, Any],
        caused_by: str | None = None,
        importance: int | None = None,
        impact_score: float | None = None,
        agent_id: str | None = None,
        task_hint: str | None = None,
    ) -> EventRead:
        return self.context.repository.append_event_read(
            project_path=self.project_path,
            session_id=self.session_id,
            type=type,
            source="runtime_core",
            payload=payload,
            caused_by=caused_by,
            importance=importance,
            impact_score=impact_score,
            agent_id=agent_id,
            task_hint=task_hint,
        )
