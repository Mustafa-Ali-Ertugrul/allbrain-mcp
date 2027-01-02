from __future__ import annotations

from pathlib import Path
from typing import Any

from allbrain.models.schemas import EventRead


class ContextBuilder:
    def build(
        self,
        *,
        events: list[EventRead],
        project_path: str | Path,
        include_git: bool = True,
    ) -> dict[str, Any]:
        if include_git:
            from allbrain.domains.memory.gitbrain import GitBrain

            git_context = GitBrain(project_path).build_git_context()
        else:
            git_context = {}
        return {"events": events, "git": git_context}
