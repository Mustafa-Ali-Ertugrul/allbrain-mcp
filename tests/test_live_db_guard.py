"""Regression tests for the live/developer database guard in ``init_db``.

Incident this prevents: a test/migration run implicitly applied alembic
``0007 -> 0008 -> 0009`` against the real live database
``C:\\ABMCP\\.allbrain.db``. ``allbrain.storage.database.init_db`` now refuses
to migrate a known live runtime database path or a ``*.db`` file inside the
repository working tree unless ``ALLBRAIN_ALLOW_LIVE_MIGRATION`` is set.
"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

import allbrain.storage.database as database_module
from allbrain.config import APP_DIR_NAME, DB_FILE_NAME
from allbrain.storage.database import (
    LiveDatabaseError,
    _protected_db_reason,
    _refuse_protected_db,
)

# The session-scoped autouse conftest fixture wraps init_db /
# create_engine_for_path after test modules are imported. These are the
# original, unwrapped functions, captured at import time so the guard tests
# exercise the real code path directly.
_ORIGINAL_INIT_DB = database_module.init_db
_ORIGINAL_CREATE_ENGINE_FOR_PATH = database_module.create_engine_for_path
_ORIGINAL_DEFAULT_DB_PATH = database_module.default_db_path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LIVE_DB = r"C:\ABMCP\.allbrain.db"


def test_protected_db_reason_detects_live_path_case_insensitively() -> None:
    assert _protected_db_reason(_LIVE_DB) is not None
    assert _protected_db_reason(_LIVE_DB.lower()) is not None
    assert _protected_db_reason(_LIVE_DB.upper()) is not None
    assert _protected_db_reason("c:\\abmcp\\.allbrain.db") is not None


def test_protected_db_reason_detects_repo_db_but_not_temp_db(tmp_path: Path) -> None:
    assert _protected_db_reason(str(_REPO_ROOT / ".allbrain.db")) is not None
    assert _protected_db_reason(str(_REPO_ROOT / "allbrain.db")) is not None
    assert _protected_db_reason(str(_REPO_ROOT / "notes.txt")) is None  # not a *.db file
    assert _protected_db_reason(str(tmp_path / "allbrain.db")) is None  # outside repo root


def test_protected_db_reason_skips_non_file_targets() -> None:
    assert _protected_db_reason(None) is None
    assert _protected_db_reason("") is None
    assert _protected_db_reason(":memory:") is None
    assert _protected_db_reason("file:memdb1?mode=memory&cache=shared&uri=true") is None


def _layout_module(root: Path, relative: str = "allbrain/storage/database.py") -> Path:
    module = root / relative
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("", encoding="utf-8")
    return module


def test_copied_package_layout_is_not_a_source_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = tmp_path / "app"
    module = _layout_module(app)
    monkeypatch.setattr(database_module, "__file__", str(module))

    assert database_module._find_repo_root() is None

    monkeypatch.setattr(database_module, "_REPO_ROOT", None)
    monkeypatch.setattr(database_module, "_REPO_ROOT_NORMALIZED", None)
    assert _protected_db_reason(str(app / "user.db")) is None
    assert _protected_db_reason(str(module.parent / "user.db")) is None
    assert _protected_db_reason(_LIVE_DB) is not None


def test_foreign_src_checkout_is_not_a_source_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other-repo"
    (other / "src").mkdir(parents=True)
    (other / "pyproject.toml").write_text('[project]\nname = "other-package"\n', encoding="utf-8")
    module = _layout_module(other / "src")
    monkeypatch.setattr(database_module, "__file__", str(module))

    assert database_module._find_repo_root() is None


def test_unreadable_pyproject_means_no_source_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = tmp_path / "repo"
    (checkout / "src").mkdir(parents=True)
    (checkout / "pyproject.toml").write_bytes(b"\xff\xfe\x00")
    module = _layout_module(checkout / "src")
    monkeypatch.setattr(database_module, "__file__", str(module))

    assert database_module._find_repo_root() is None


def test_database_path_with_few_parents_has_no_repo_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database_module, "__file__", "/allbrain/storage/database.py")

    assert database_module._find_repo_root() is None


def test_source_checkout_layout_is_detected_and_protects_repo_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "repo"
    (checkout / "src").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text('[project]\nname = "allbrain-agent-runtime"\n', encoding="utf-8")
    module = _layout_module(checkout / "src")
    monkeypatch.setattr(database_module, "__file__", str(module))

    root = database_module._find_repo_root()
    assert root == checkout
    monkeypatch.setattr(database_module, "_REPO_ROOT", root)
    monkeypatch.setattr(
        database_module,
        "_REPO_ROOT_NORMALIZED",
        database_module._normalize_db_path(root),
    )
    assert _protected_db_reason(str(checkout / "user.db")) is not None
    assert _protected_db_reason(str(tmp_path / "elsewhere.db")) is None


def test_init_db_raises_live_database_error_on_repo_db(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
    # A throwaway fake repository root keeps the test deterministic: it does not
    # depend on whether the real working tree already contains a `.allbrain.db`
    # (the live repo at C:\ABMCP does), and it cannot resolve to the known live
    # runtime database path, so the repository-working-tree branch of the guard
    # is always the one exercised.
    fake_repo_root = tmp_path / "repo"
    fake_repo_root.mkdir()
    monkeypatch.setattr(database_module, "_REPO_ROOT", fake_repo_root)
    monkeypatch.setattr(
        database_module,
        "_REPO_ROOT_NORMALIZED",
        database_module._normalize_db_path(fake_repo_root),
    )
    protected = fake_repo_root / ".allbrain.db"
    engine = create_engine(f"sqlite:///{protected.as_posix()}")
    try:
        with pytest.raises(LiveDatabaseError) as exc_info:
            _ORIGINAL_INIT_DB(engine)
        message = str(exc_info.value)
        assert "repository working tree" in message
        assert database_module.LIVE_MIGRATION_ENV_VAR in message
    finally:
        engine.dispose()
        assert not protected.exists()  # guard refused before creating/touching the file


def _mark_as_live(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setattr(
        database_module,
        "_KNOWN_LIVE_NORMALIZED",
        frozenset({database_module._normalize_db_path(path)}),
    )


def test_init_db_refuses_stale_live_runtime_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A temp file stands in for the live DB, so the real C:\\ABMCP\\.allbrain.db
    # is never opened. It is behind the Alembic head, so init_db would migrate it.
    monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
    live_db = tmp_path / "live.allbrain.db"
    with closing(sqlite3.connect(live_db)) as conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        conn.execute("INSERT INTO alembic_version VALUES ('0001_initial')")
        conn.commit()
    _mark_as_live(monkeypatch, live_db)
    before_mtime = live_db.stat().st_mtime_ns
    engine = create_engine(f"sqlite:///{live_db.as_posix()}")
    try:
        with pytest.raises(LiveDatabaseError) as exc_info:
            _ORIGINAL_INIT_DB(engine)
        message = str(exc_info.value)
        assert "live runtime database" in message
        assert database_module.LIVE_MIGRATION_ENV_VAR in message
    finally:
        engine.dispose()
    assert live_db.stat().st_mtime_ns == before_mtime


def test_init_db_opens_up_to_date_live_runtime_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # The live server must still start: a protected DB already at head needs no
    # migration, so the guard lets init_db through without changing the file.
    monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
    live_db = tmp_path / "live.allbrain.db"
    engine = create_engine(f"sqlite:///{live_db.as_posix()}")
    try:
        _ORIGINAL_INIT_DB(engine)  # not protected yet: build an at-head DB
    finally:
        engine.dispose()
    _mark_as_live(monkeypatch, live_db)
    assert database_module._sqlite_at_head(str(live_db))
    engine = create_engine(f"sqlite:///{live_db.as_posix()}")
    try:
        _ORIGINAL_INIT_DB(engine)
    finally:
        engine.dispose()


def test_allow_live_migration_env_var_bypasses_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine("sqlite:///C:\\ABMCP\\.allbrain.db")
    # Simulate a pending migration so the real file is never read.
    monkeypatch.setattr(database_module, "_sqlite_at_head", lambda _path: False)
    try:
        monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
        with pytest.raises(LiveDatabaseError):
            _refuse_protected_db(engine)

        monkeypatch.setenv(database_module.LIVE_MIGRATION_ENV_VAR, "1")
        _refuse_protected_db(engine)  # must not raise: override honored
    finally:
        engine.dispose()


def test_allow_live_migration_env_var_bypasses_repo_db_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    protected = _REPO_ROOT / ".allbrain.db"
    engine = create_engine(f"sqlite:///{protected.as_posix()}")
    # Simulate a pending migration so the real file is never read.
    monkeypatch.setattr(database_module, "_sqlite_at_head", lambda _path: False)
    try:
        monkeypatch.delenv(database_module.LIVE_MIGRATION_ENV_VAR, raising=False)
        with pytest.raises(LiveDatabaseError):
            _refuse_protected_db(engine)

        monkeypatch.setenv(database_module.LIVE_MIGRATION_ENV_VAR, "1")
        _refuse_protected_db(engine)  # must not raise: override honored
    finally:
        engine.dispose()


def test_init_db_with_env_override_migrates_repo_lookalike_temp_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the override set, a throwaway *.db crafted under the repo root
    (same shape as the repo's own database) migrates normally. It is a test
    artifact created and deleted by this test -- never the live database."""
    monkeypatch.setenv(database_module.LIVE_MIGRATION_ENV_VAR, "1")
    protected = _REPO_ROOT / ".allbrain-guard-test.db"
    if protected.exists():
        protected.unlink()
    engine = _ORIGINAL_CREATE_ENGINE_FOR_PATH(protected)
    try:
        _ORIGINAL_INIT_DB(engine)
        assert "alembic_version" in inspect(engine).get_table_names()
    finally:
        engine.dispose()
        protected.unlink(missing_ok=True)


def test_init_db_still_works_on_memory_and_temp_db(tmp_path: Path) -> None:
    mem = create_engine("sqlite:///:memory:")
    try:
        _ORIGINAL_INIT_DB(mem)
    finally:
        mem.dispose()

    engine = _ORIGINAL_CREATE_ENGINE_FOR_PATH(tmp_path / "session.db")
    try:
        _ORIGINAL_INIT_DB(engine)
    finally:
        engine.dispose()


def test_default_db_path_redirected_to_session_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove the session fixture redirects the *real* default database path.

    ``real`` comes from the function object saved at import time, before the
    autouse conftest fixture replaces the module attribute. If the fixture is
    removed, ``database_module.default_db_path`` *is* that saved function, both
    calls return the user's real home database, and every assertion below
    fails -- so this comparison cannot pass against the un-redirected default.
    """
    real_home = Path.home()

    # (a) The saved original resolves the real home database location.
    real = _ORIGINAL_DEFAULT_DB_PATH()
    assert real == real_home / APP_DIR_NAME / DB_FILE_NAME
    assert real.is_absolute()
    assert not real.is_relative_to(Path(tempfile.gettempdir()))

    # The saved original is a live function, not a frozen constant: relocating
    # the home directory relocates the path it computes.
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    followed = _ORIGINAL_DEFAULT_DB_PATH()
    assert followed == fake_home / APP_DIR_NAME / DB_FILE_NAME
    assert followed != real

    # (b) The fixture replaced the module attribute, and the wrapped callable
    # returns a throwaway file under the per-session temp directory.
    assert database_module.default_db_path is not _ORIGINAL_DEFAULT_DB_PATH
    redirected = database_module.default_db_path()
    assert redirected.name == DB_FILE_NAME
    assert redirected.is_relative_to(Path(tempfile.gettempdir()))
    assert redirected.parent.name.startswith("allbrain-pytest-session-")
    assert not redirected.is_relative_to(_REPO_ROOT)
    assert not redirected.is_relative_to(real.parent)

    # (c) The redirected path is genuinely different from the real default.
    assert redirected != real
    print(f"real_default={real}")
    print(f"redirected={redirected}")
