"""Shared test fixtures and configuration for AllBrain MCP tests.

``allbrain.config.canonicalize_project_path`` restricts project paths to
``ALLOWED_PROJECT_ROOTS`` (default: the user's home directory). pytest's
``tmp_path`` fixture creates directories under the OS temp dir, which is
*not* nested under the home directory on most Linux systems (and in most
CI runners / containers running as root). Without this, a large fraction
of the suite fails with ``PathTraversalError`` purely as an artifact of
where pytest happens to put its temp files -- not a real test failure.

We set this once, before any test imports ``allbrain.config``, so the
module-level cache in ``allowed_project_roots()`` picks it up correctly.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

_extra_roots = {str(Path.home()), tempfile.gettempdir()}
os.environ.setdefault(
    "ALLBRAIN_ALLOWED_PROJECT_ROOTS",
    (";" if os.name == "nt" else ":").join(sorted(_extra_roots)),
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Default anyio backend for async tests."""
    return "asyncio"


# ---------------------------------------------------------------------------
# Live/developer database guard (runtime guard lives in
# allbrain.storage.database.init_db).
# ---------------------------------------------------------------------------

# Known live runtime database path (mirrors _KNOWN_LIVE_DB_PATHS in database.py).
_KNOWN_LIVE_DB_PATHS = (r"C:\ABMCP\.allbrain.db",)

# Repository working tree (this conftest lives at <root>/tests/conftest.py).
_REPO_ROOT = Path(__file__).resolve().parents[1]

# Environment variable that overrides the runtime guard. It is deliberately NOT
# set here: resolve_engine gives ALLBRAIN_DATABASE_URL precedence over an
# explicit db_path, so setting it globally would redirect subprocess servers
# away from their intended --db-path. Subprocess servers spawned by the suite
# already pass an explicit --db-path under a temp directory (see
# tests/wave1a_support.py and tests/test_wave1a_init_db.py), so they never
# read the default path. Individual tests may set it per-test if needed.


@pytest.fixture(scope="session", autouse=True)
def _keep_tests_off_live_databases(tmp_path_factory: pytest.TempPathFactory):
    """Keep every test off live and repo-root databases.

    - ``allbrain.storage.database.default_db_path()`` is pointed at a throwaway
      SQLite file inside a per-session temp directory, so in-process code that
      resolves the default path never touches a real database.
    - ``create_engine_for_path``, ``resolve_engine`` and ``init_db`` are wrapped
      to fail the test with a clear message if a SQLite path resolves to the
      live runtime database or to a ``*.db`` file inside the repo working tree.
    """
    import allbrain.storage.database as db_module

    mp = pytest.MonkeyPatch()
    session_dir = Path(tempfile.mkdtemp(prefix="allbrain-pytest-session-"))
    default_db = session_dir / "allbrain.db"
    mp.setattr(db_module, "default_db_path", lambda: default_db)

    live_paths = db_module._KNOWN_LIVE_NORMALIZED
    repo_root = db_module._normalize_db_path(_REPO_ROOT)

    def _fail_if_protected(db_path: object, where: str) -> None:
        if db_path is None:
            return
        db_str = str(db_path)
        if not db_str or db_str == ":memory:" or db_str.startswith("file:"):
            return
        try:
            normalized = db_module._normalize_db_path(db_str)
        except (OSError, ValueError):
            return
        if normalized in live_paths:
            pytest.fail(
                f"{where} resolved to the protected live runtime database {db_str!r}. "
                f"Tests must use a throwaway DB path under the OS temp directory, "
                f"never the live database (override: {db_module.LIVE_MIGRATION_ENV_VAR})."
            )
        if Path(db_str).suffix.lower() == ".db" and normalized.is_relative_to(repo_root):
            pytest.fail(
                f"{where} resolved to a *.db file inside the repo working tree ({db_str!r}). "
                f"Tests must use a throwaway DB path under the OS temp directory."
            )

    real_init_db = db_module.init_db
    real_create_engine_for_path = db_module.create_engine_for_path
    real_resolve_engine = db_module.resolve_engine

    def init_db_guarded(engine):
        if engine.dialect.name == "sqlite":
            _fail_if_protected(engine.url.database, "init_db")
        return real_init_db(engine)

    def create_engine_for_path_guarded(db_path):
        _fail_if_protected(db_path, "create_engine_for_path")
        return real_create_engine_for_path(db_path)

    def resolve_engine_guarded(db_path=None, database_url=None):
        _fail_if_protected(db_path, "resolve_engine")
        url = (database_url or "").strip() or os.environ.get("ALLBRAIN_DATABASE_URL", "").strip()
        if url:
            from sqlalchemy.engine import make_url
            from sqlalchemy.exc import ArgumentError

            try:
                parsed = make_url(url)
            except (ArgumentError, ValueError, TypeError):
                parsed = None
            if parsed is not None and parsed.get_backend_name() == "sqlite":
                _fail_if_protected(parsed.database, "resolve_engine (ALLBRAIN_DATABASE_URL)")
        return real_resolve_engine(db_path=db_path, database_url=database_url)

    mp.setattr(db_module, "init_db", init_db_guarded)
    mp.setattr(db_module, "create_engine_for_path", create_engine_for_path_guarded)
    mp.setattr(db_module, "resolve_engine", resolve_engine_guarded)

    try:
        yield
    finally:
        mp.undo()


# Future shared fixtures (DB session, test client, etc.) go here.
