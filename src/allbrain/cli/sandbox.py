"""Sandbox mode helpers for ``allbrain start --sandbox``.

Creates an isolated, temporary SQLite database with the normal schema,
seeds a small, explicitly-labeled sample task + event, and cleans up
(on error or shutdown) by closing the repository, disposing the engine,
then removing the DB file, its WAL/SHM sidecars, and the generated
temporary directory.

This is DB isolation only, not an OS sandbox. No network and no live DB
writes are performed.
"""

from __future__ import annotations

import logging
import sys
import tempfile
from pathlib import Path

from sqlalchemy.engine import Engine

from allbrain.config import SANDBOX_AGENT_ID, SANDBOX_EVENT_TYPE, SANDBOX_SOURCE
from allbrain.security.redaction import sanitize_text
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

logger = logging.getLogger(__name__)


def create_sandbox_db_path() -> Path:
    """Return a fresh, temporary SQLite file path for a sandbox session."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="allbrain-sandbox-"))
    return tmp_dir / "allbrain.db"


def seed_sandbox(repository: BrainRepository, project_path: str | Path) -> None:
    """Seed a small, explicitly-labeled sample task + event."""
    session = repository.create_session(project_path, SANDBOX_AGENT_ID)
    repository.append_event(
        project_path=project_path,
        session_id=session.id or 0,
        type=SANDBOX_EVENT_TYPE,
        source=SANDBOX_SOURCE,
        payload={"task": "sandbox sample task", "label": SANDBOX_SOURCE, "synthetic": True},
        agent_id=SANDBOX_AGENT_ID,
        task_hint="sandbox sample task",
    )


def create_sandbox_engine(project_path: str | Path) -> tuple[Engine, BrainRepository, Path]:
    """Create an isolated sandbox engine, init the normal schema, and seed data.

    Returns ``(engine, repository, db_path)``. On any setup failure the
    engine is disposed and the generated temporary DB dir removed before
    the original error is re-raised. The caller owns cleanup via
    :func:`cleanup_sandbox` once setup succeeds.
    """
    db_path = create_sandbox_db_path()
    engine: Engine | None = None
    repository: BrainRepository | None = None
    try:
        engine = create_engine_for_path(db_path)
        init_db(engine)
        repository = BrainRepository(engine)
        seed_sandbox(repository, project_path)
    except BaseException:
        _shutdown(engine, repository, db_path)
        raise
    return engine, repository, db_path


def cleanup_sandbox(engine: Engine, repository: BrainRepository, db_path: Path) -> None:
    """Close the repository, dispose the engine, then remove the DB dir.

    Each step is best-effort: a failure in one step cannot skip the
    remaining steps and cannot mask an in-flight primary exception.
    """
    _shutdown(engine, repository, db_path)


def _shutdown(engine: Engine | None, repository: BrainRepository | None, db_path: Path) -> None:
    errors: list[BaseException] = []
    if repository is not None:
        try:
            repository.close()
        except BaseException as exc:
            errors.append(exc)
    if engine is not None:
        try:
            engine.dispose()
        except BaseException as exc:
            errors.append(exc)
    _remove_db_files(db_path, errors)
    if errors:
        for exc in errors:
            message = sanitize_text(f"sandbox cleanup step failed: {exc!r}")
            logger.warning(message)
            print(message, file=sys.stderr)


def _remove_db_files(db_path: Path, errors: list[BaseException]) -> None:
    for suffix in ("", "-wal", "-shm", ".init-lock"):
        target = Path(str(db_path) + suffix)
        try:
            if target.exists():
                target.unlink()
        except OSError as exc:
            errors.append(exc)
    try:
        db_path.parent.rmdir()
    except OSError as exc:
        errors.append(exc)
