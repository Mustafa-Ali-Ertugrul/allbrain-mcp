from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.models.entities import CLAUDE_HOOK_CLIENT_NAME, Session, utc_now
from allbrain.server.constants import CLAUDE_HOOK_STALE_AFTER_SECONDS, STALE_AFTER_SECONDS
from allbrain.server.lifecycle_session import reconcile_stale_sessions
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from tests._helpers import make_context_from_repo

runner = CliRunner()


def _repo(db_file: Path) -> BrainRepository:
    engine = create_engine_for_path(db_file)
    init_db(engine)
    return BrainRepository(engine)


def _seed(repo: BrainRepository, project: Path, *, client: str | None, age: timedelta, sid: str = "sid") -> int:
    """Create an active session row whose last heartbeat is *age* old; return its id."""
    session = repo.create_session(
        project,
        "claude-code",
        client_name=client,
        client_version=sid,
    )
    with open_session(repo.engine) as db:
        stored = db.get(Session, session.id)
        assert stored is not None
        stored.last_heartbeat_at = utc_now() - age
        db.add(stored)
        db.commit()
    return session.id or 0


def _status(repo: BrainRepository, session_id: int) -> tuple[str, str | None]:
    with open_session(repo.engine) as db:
        stored = db.get(Session, session_id)
        assert stored is not None
        return stored.status, stored.close_reason


def _hook(event: str, project: Path, db_file: Path, sid: str) -> dict[str, Any]:
    payload = {"session_id": sid, "cwd": str(project), "hook_event_name": event}
    result = runner.invoke(
        cli_main.app,
        ["hook", event, "--claude", "--db-path", str(db_file)],
        input=json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _projects(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "proj-a"
    other = tmp_path / "proj-b"
    project.mkdir()
    other.mkdir()
    return project, other


def test_stale_mcp_row_closed_on_reconcile_and_fresh_row_untouched(tmp_path: Path) -> None:
    db_file = tmp_path / "brain.db"
    project, _ = _projects(tmp_path)
    repo = _repo(db_file)
    try:
        context = make_context_from_repo(repo, project, agent="claude-code")
        stale_id = _seed(repo, project, client="claude-code", age=timedelta(seconds=STALE_AFTER_SECONDS + 60))
        fresh_id = _seed(repo, project, client="claude-code", age=timedelta(seconds=30), sid="fresh")

        reconciled = reconcile_stale_sessions(context)

        assert [s.id for s in reconciled] == [stale_id]
        assert _status(repo, stale_id) == ("empty", "heartbeat_expired")
        assert _status(repo, fresh_id) == ("active", None)
    finally:
        repo.close()


def test_stale_hook_row_closed_after_hook_ttl(tmp_path: Path) -> None:
    db_file = tmp_path / "brain.db"
    project, _ = _projects(tmp_path)
    repo = _repo(db_file)
    try:
        context = make_context_from_repo(repo, project, agent="claude-code")
        dead_id = _seed(
            repo,
            project,
            client=CLAUDE_HOOK_CLIENT_NAME,
            age=timedelta(seconds=CLAUDE_HOOK_STALE_AFTER_SECONDS + 60),
        )
        # Past the MCP TTL but inside the hook TTL: a live-but-quiet hook row must survive.
        young_id = _seed(
            repo,
            project,
            client=CLAUDE_HOOK_CLIENT_NAME,
            age=timedelta(seconds=STALE_AFTER_SECONDS + 60),
            sid="young",
        )

        reconcile_stale_sessions(context)

        assert _status(repo, dead_id) == ("empty", "heartbeat_expired")
        assert _status(repo, young_id) == ("active", None)
    finally:
        repo.close()


def test_hook_row_refreshed_by_hook_call_stays_active(tmp_path: Path) -> None:
    db_file = tmp_path / "brain.db"
    project, _ = _projects(tmp_path)
    repo = _repo(db_file)
    try:
        hook_id = _seed(
            repo,
            project,
            client=CLAUDE_HOOK_CLIENT_NAME,
            age=timedelta(seconds=CLAUDE_HOOK_STALE_AFTER_SECONDS + 600),
            sid="live",
        )
        context = make_context_from_repo(repo, project, agent="claude-code")

        # A Stop hook call (no transcript, so it allows the stop) refreshes the row.
        assert _hook("stop", project, db_file, "live") == {}
        reconcile_stale_sessions(context)

        assert _status(repo, hook_id) == ("active", None)
    finally:
        repo.close()


def test_session_start_claude_reconciles_its_project_only(tmp_path: Path) -> None:
    db_file = tmp_path / "brain.db"
    project, other = _projects(tmp_path)
    repo = _repo(db_file)
    try:
        crashed_mcp = _seed(repo, project, client="claude-code", age=timedelta(hours=1), sid="mcp")
        crashed_hook = _seed(repo, project, client=CLAUDE_HOOK_CLIENT_NAME, age=timedelta(hours=1), sid="hook")
        other_stale = _seed(repo, other, client="claude-code", age=timedelta(hours=1), sid="other")
    finally:
        repo.close()

    _hook("session-start", project, db_file, "new-session")

    repo = _repo(db_file)
    try:
        assert _status(repo, crashed_mcp) == ("empty", "heartbeat_expired")
        assert _status(repo, crashed_hook) == ("empty", "heartbeat_expired")
        # The other project's stale row is not touched by this project's session start.
        assert _status(repo, other_stale) == ("active", None)
    finally:
        repo.close()
