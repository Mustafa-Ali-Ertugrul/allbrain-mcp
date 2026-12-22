"""Bug C: an agent can approve its own request."""

from __future__ import annotations

from pathlib import Path

import pytest

from allbrain.models.schemas import UserInputError
from allbrain.storage import BrainRepository, create_engine_for_path, init_db


def _make_repo(tmp_path: Path) -> BrainRepository:
    engine = create_engine_for_path(tmp_path / "test.db")
    init_db(engine)
    return BrainRepository(engine)


def test_self_approval_is_rejected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        ap = repo.collab.create_approval(
            project,
            requested_by="agent-a",
            action="deploy",
            summary="Deploy to prod",
        )
        assert ap["status"] == "pending"

        with pytest.raises(UserInputError, match="cannot resolve their own"):
            repo.collab.resolve_approval(
                project,
                approval_id=ap["id"],
                decision="approved",
                decided_by="agent-a",
            )
    finally:
        repo.close()


def test_different_agent_can_approve(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        ap = repo.collab.create_approval(
            project,
            requested_by="agent-a",
            action="deploy",
            summary="Deploy to prod",
        )
        assert ap["status"] == "pending"

        resolved = repo.collab.resolve_approval(
            project,
            approval_id=ap["id"],
            decision="approved",
            decided_by="agent-b",
        )
        assert resolved is not None
        assert resolved["status"] == "approved"
        assert resolved["decided_by"] == "agent-b"
    finally:
        repo.close()


def test_repeated_resolution_still_rejected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        ap = repo.collab.create_approval(
            project,
            requested_by="agent-a",
            action="deploy",
            summary="Deploy to prod",
        )

        resolved = repo.collab.resolve_approval(
            project,
            approval_id=ap["id"],
            decision="approved",
            decided_by="agent-b",
        )
        assert resolved is not None
        assert resolved["status"] == "approved"

        with pytest.raises(UserInputError, match="already approved"):
            repo.collab.resolve_approval(
                project,
                approval_id=ap["id"],
                decision="rejected",
                decided_by="agent-c",
            )
    finally:
        repo.close()


def test_self_rejection_also_rejected(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        ap = repo.collab.create_approval(
            project,
            requested_by="agent-a",
            action="deploy",
            summary="Deploy to prod",
        )

        with pytest.raises(UserInputError, match="cannot resolve their own"):
            repo.collab.resolve_approval(
                project,
                approval_id=ap["id"],
                decision="rejected",
                decided_by="agent-a",
            )
    finally:
        repo.close()
