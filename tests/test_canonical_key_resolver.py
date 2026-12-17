"""Centralized project key resolver: exact key -> alias -> mojibake alias -> legacy, fail closed.

Lookup order:
  1. exact    — binary (case-sensitive) match on ``project.key``
  2. alias    — case-insensitive match on ``project.key`` (case variants)
  3. mojibake — deleted-directory alias: repaired mojibake spelling matches a
                stored row's key or normalized canonical path
  4. legacy   — normalized match on ``project.canonical_project_path``:
                identifier and stored path are both normalized with the same
                pure key rules (NFC, separators, trailing), compared
                case-insensitively
  5. ambiguous / not found — fail closed: raise on ambiguity, return None when absent
"""

from __future__ import annotations

import os

import pytest
from alembic import command
from sqlalchemy import inspect, text

from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from allbrain.storage import project_repository as project_repository_module
from allbrain.storage.database import _alembic_config
from allbrain.storage.project_repository import (
    AmbiguousProjectKeyError,
    _compute_project_key,
    resolve_project_by_key,
)


def _make_repo(tmp_path):
    engine = create_engine_for_path(tmp_path / "db.sqlite3")
    init_db(engine)
    return BrainRepository(engine), engine


def _add_project_raw(engine, pid, path, name, key=None, next_position=1):
    if key is None:
        key = path
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, canonical_project_path, name, key, "
                "created_at, updated_at, next_event_position) "
                "VALUES (:id, :path, :name, :key, '2026-01-01 00:00:00', '2026-01-01 00:00:00', :next_position)"
            ),
            {"id": pid, "path": path, "name": name, "key": key, "next_position": next_position},
        )


def test_resolve_exact_key(tmp_path):
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "one", key="C:/Users/Ali/Project")
        db.commit()
        found = resolve_project_by_key(db, "C:/Users/Ali/Project")
        assert found is not None
        assert found.id == 1


def test_resolve_alias_case_variant(tmp_path):
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "one", key="C:/Users/Ali/Project")
        db.commit()
        found = resolve_project_by_key(db, "c:/users/ali/project")
        assert found is not None
        assert found.id == 1


def test_resolve_legacy_path(tmp_path):
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        # Row whose key differs from the path spelling: legacy lookup by path.
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "one", key="legacy-key-1")
        db.commit()
        found = resolve_project_by_key(db, "C:/Users/Ali/Project")
        assert found is not None
        assert found.id == 1


def test_resolve_not_found_returns_none(tmp_path):
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "one", key="C:/Users/Ali/Project")
        db.commit()
        assert resolve_project_by_key(db, "C:/Users/Ali/NoSuch") is None
        assert resolve_project_by_key(db, "") is None


def test_resolve_ambiguous_fails_closed(tmp_path):
    repo, engine = _make_repo(tmp_path)
    # The NOCASE unique index on canonical_project_path normally blocks
    # case-variant project rows; drop it to simulate the ambiguous state the
    # resolver must reject rather than guess.
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP INDEX IF EXISTS ix_project_canonical_project_path_nocase")
    with open_session(engine) as db:
        # Two distinct binary keys that share a case-insensitive alias.
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "one", key="C:/Users/Ali/Project")
        _add_project_raw(engine, 2, "C:/Users/Ali/project", "two", key="C:/Users/Ali/project")
        db.commit()
        with pytest.raises(AmbiguousProjectKeyError):
            resolve_project_by_key(db, "C:/USERS/ALI/PROJECT")


def test_resolve_exact_wins_over_alias(tmp_path):
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        _add_project_raw(engine, 1, "C:/Users/Ali/Project", "exact", key="C:/Users/Ali/Project")
        db.commit()
        found = resolve_project_by_key(db, "C:/Users/Ali/Project")
        assert found is not None
        assert found.name == "exact"


def test_resolve_project_method_integration(tmp_path):
    repo, engine = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    with open_session(engine) as db:
        project = repo.get_or_create_project(db, project_root)
        db.commit()
        found = resolve_project_by_key(db, str(project_root.resolve()))
        assert found is not None
        assert found.id == project.id


def test_mojibake_alias_fallback_resolves_deleted_directory(tmp_path):
    """B5: a mojibake path whose repaired form matches a stored row key resolves
    to that row even when neither the raw nor the repaired path resolves on disk
    (directory deleted after the row was stored)."""
    repo, engine = _make_repo(tmp_path)
    mojibake = str(tmp_path / "caf\u00c3\u00a9")  # "cafÃ©": contains U+00C3 mojibake marker
    repaired = str(tmp_path / "caf\u00e9")  # "café": windows-1252 -> utf-8 decode
    assert not os.path.exists(mojibake)
    assert not os.path.exists(repaired)
    assert mojibake.encode("windows-1252").decode("utf-8") == repaired

    with open_session(engine) as db:
        stored = repo.get_or_create_project(db, repaired)
        db.commit()
        assert stored.key == _compute_project_key(repaired)
        # The mojibake spelling is not an exact/alias/legacy match; the alias
        # fallback must still resolve it to the stored row.
        found = repo.get_or_create_project(db, mojibake)
        db.commit()
        assert found.id == stored.id
        assert found.canonical_project_path == repaired


def test_resolve_legacy_normalizes_both_sides_like_the_stored_key(tmp_path):
    """Legacy fallback applies the pure key rules (NFC, slash, trailing) to the
    identifier AND to the stored canonical path, case-insensitively."""
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        # Stored with forward slashes; looked up with backslashes + trailing.
        _add_project_raw(engine, 1, "C:/Users/Ali/LegacySlash", "one", key="legacy-1")
        # Stored with backslashes; looked up with forward slashes + trailing.
        _add_project_raw(engine, 2, "C:\\Users\\Ali\\LegacyBack", "two", key="legacy-2")
        # Stored NFC; looked up NFD (combining acute) + trailing slash.
        _add_project_raw(engine, 3, "C:/Users/Ali/caf\u00e9", "three", key="legacy-3")
        # Stored with a trailing slash; looked up lower-cased without one.
        _add_project_raw(engine, 4, "C:/Users/Ali/LegacyTrail/", "four", key="legacy-4")
        db.commit()

        by_backslashes = resolve_project_by_key(db, "C:\\Users\\Ali\\LegacySlash\\")
        assert by_backslashes is not None and by_backslashes.id == 1

        by_slashes = resolve_project_by_key(db, "C:/Users/Ali/LegacyBack/")
        assert by_slashes is not None and by_slashes.id == 2

        by_nfd = resolve_project_by_key(db, "C:/Users/Ali/cafe\u0301/")
        assert by_nfd is not None and by_nfd.id == 3

        by_case_and_trailing = resolve_project_by_key(db, "c:/users/ali/legacytrail")
        assert by_case_and_trailing is not None and by_case_and_trailing.id == 4


def test_resolve_legacy_ambiguous_normalized_paths_fail_closed(tmp_path):
    """Two stored paths that normalize to the same legacy key are ambiguous:
    the resolver must raise instead of silently returning the first row."""
    repo, engine = _make_repo(tmp_path)
    with open_session(engine) as db:
        _add_project_raw(engine, 1, "C:/Users/Ali/Ambiguous", "one", key="legacy-a")
        _add_project_raw(engine, 2, "C:\\Users\\Ali\\Ambiguous\\", "two", key="legacy-b")
        db.commit()
        with pytest.raises(AmbiguousProjectKeyError):
            resolve_project_by_key(db, "c:/users/ali/ambiguous/")


def test_get_or_create_legacy_row_with_slash_variant_path(tmp_path):
    """A pre-0013 row stored with the slash spelling is found, not duplicated,
    when the OS-canonical (backslash) spelling is requested."""
    repo, engine = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    canonical = repo.projects.resolve_project_path(project_root)
    _add_project_raw(
        engine,
        1,
        canonical.replace("\\", "/"),
        "legacy",
        key="legacy-slash-key",
    )
    with open_session(engine) as db:
        found = repo.get_or_create_project(db, project_root)
        db.commit()
        assert found.id == 1
        assert len(repo.list_project_paths()) == 1


def test_get_project_by_path_mojibake_alias_deleted_directory(tmp_path):
    """Read-only lookup restores the deleted-directory mojibake alias fallback:
    neither spelling resolves on disk, yet the stored row is found."""
    repo, engine = _make_repo(tmp_path)
    mojibake = str(tmp_path / "caf\u00c3\u00a9")
    repaired = str(tmp_path / "caf\u00e9")
    assert not os.path.exists(mojibake)
    assert not os.path.exists(repaired)

    with open_session(engine) as db:
        stored = repo.get_or_create_project(db, repaired)
        db.commit()
        stored_id = stored.id

    found = repo.get_project_by_path(mojibake)
    assert found is not None
    assert found.id == stored_id

    with open_session(engine) as db:
        central = resolve_project_by_key(db, mojibake)
        assert central is not None
        assert central.id == stored_id


def _install_competitor_after_first_lookup(monkeypatch, engine, seed) -> None:
    """Simulate a concurrent writer: after the first (missing) resolver lookup,
    seed a competing row through a separate connection."""
    real_resolver = project_repository_module.resolve_project_by_key
    calls = {"count": 0}

    def racing_resolver(db, identifier):
        calls["count"] += 1
        result = real_resolver(db, identifier)
        if calls["count"] == 1:
            assert result is None
            seed()
            return None
        return result

    monkeypatch.setattr(project_repository_module, "resolve_project_by_key", racing_resolver)


def test_get_or_create_race_retry_returns_competitor(tmp_path, monkeypatch):
    """IntegrityError on insert retries through the central resolver and
    returns the competing row instead of raising."""
    repo, engine = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    canonical = repo.projects.resolve_project_path(project_root)

    def seed() -> None:
        _add_project_raw(engine, 1, canonical, "competitor", key=_compute_project_key(canonical))

    _install_competitor_after_first_lookup(monkeypatch, engine, seed)
    with open_session(engine) as db:
        found = repo.get_or_create_project(db, project_root)
        db.commit()
        assert found.id == 1
        assert found.name == "competitor"
        assert len(repo.list_project_paths()) == 1


# --- Pre-0013 schemas (no project.key column) --------------------------------
# A database migrated only to 0012 has no ``key`` column.  The resolver must
# never select ``project.key`` there (that raised OperationalError); instead
# it falls back to the legacy/alias path lookup, and creation inserts a
# legacy-compatible row that migration 0013 later backfills.


def _make_pre0013_repo(tmp_path):
    engine = create_engine_for_path(tmp_path / "pre0013.db")
    command.upgrade(_alembic_config(engine), "0012_receipt_schema_validation")
    columns = {column["name"] for column in inspect(engine).get_columns("project")}
    assert "key" not in columns
    return BrainRepository(engine), engine


def _add_project_raw_pre0013(engine, pid, path, name):
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, canonical_project_path, name, "
                "created_at, updated_at, next_event_position) "
                "VALUES (:id, :path, :name, '2026-01-01 00:00:00', '2026-01-01 00:00:00', 1)"
            ),
            {"id": pid, "path": path, "name": name},
        )


def test_pre0013_resolver_legacy_and_alias_without_key_column(tmp_path):
    """Pre-0013: exact/case/backslash spellings resolve via the legacy path
    without ever selecting the absent ``key`` column."""
    repo, engine = _make_pre0013_repo(tmp_path)
    legacy_root = tmp_path / "Legacy"
    legacy_root.mkdir()
    # Forward-slash stored spelling of a real directory under tmp_path, so the
    # path is inside every platform's allowed roots (get_project_by_path
    # canonicalizes and enforces containment) while still exercising the
    # legacy slash/backslash/case normalization.
    stored_path = repo.projects.resolve_project_path(legacy_root).replace("\\", "/")
    _add_project_raw_pre0013(engine, 1, stored_path, "one")
    try:
        with open_session(engine) as db:
            found = resolve_project_by_key(db, stored_path)
            assert found is not None and found.id == 1
            # The derived in-memory key matches what 0013 will backfill.
            assert found.key == _compute_project_key(stored_path)
            by_case = resolve_project_by_key(db, stored_path.lower())
            assert by_case is not None and by_case.id == 1
            by_backslashes = resolve_project_by_key(db, stored_path.replace("/", "\\") + "\\")
            assert by_backslashes is not None and by_backslashes.id == 1
            missing_path = repo.projects.resolve_project_path(tmp_path / "NoSuch").replace("\\", "/")
            assert resolve_project_by_key(db, missing_path) is None
            assert repo.get_project_by_path(legacy_root) is not None
    finally:
        engine.dispose()


def test_pre0013_get_or_create_existing_and_new(tmp_path):
    """Pre-0013: an existing row is found (not duplicated); a new project is
    created legacy-compatibly and sessions/events work on the old schema."""
    repo, engine = _make_pre0013_repo(tmp_path)
    try:
        existing_root = tmp_path / "existing"
        existing_root.mkdir()
        canonical = repo.projects.resolve_project_path(existing_root)
        _add_project_raw_pre0013(engine, 1, canonical.replace("\\", "/"), "legacy")
        new_root = tmp_path / "brand-new"
        new_root.mkdir()
        with open_session(engine) as db:
            found = repo.get_or_create_project(db, existing_root)
            db.commit()
            assert found.id == 1
            created = repo.get_or_create_project(db, new_root)
            db.commit()
            assert created.id == 2
            assert created.key == _compute_project_key(created.canonical_project_path)
        # Still no key column: creation stayed legacy-compatible.
        columns = {column["name"] for column in inspect(engine).get_columns("project")}
        assert "key" not in columns
        assert repo.get_project_by_path(new_root) is not None
        assert len(repo.list_project_paths()) == 2
        session = repo.create_session(new_root, "codex")
        repo.append_event(
            project_path=new_root,
            session_id=session.id or 0,
            type="file_modified",
            source="test",
            payload={"n": 1},
        )
        assert [event.type for event in repo.list_events(project_path=new_root)] == ["file_modified"]
    finally:
        engine.dispose()


def test_pre0013_resolver_ambiguous_normalized_paths_fail_closed(tmp_path):
    repo, engine = _make_pre0013_repo(tmp_path)
    try:
        _add_project_raw_pre0013(engine, 1, "C:/Users/Ali/Ambiguous", "one")
        _add_project_raw_pre0013(engine, 2, "C:\\Users\\Ali\\Ambiguous\\", "two")
        with open_session(engine) as db:
            with pytest.raises(AmbiguousProjectKeyError):
                resolve_project_by_key(db, "c:/users/ali/ambiguous/")
    finally:
        engine.dispose()


def test_pre0013_mojibake_alias_deleted_directory(tmp_path):
    """Pre-0013: the deleted-directory mojibake alias resolves over legacy
    rows (derived key from the stored path) without selecting ``key``."""
    repo, engine = _make_pre0013_repo(tmp_path)
    try:
        mojibake = str(tmp_path / "caf\u00c3\u00a9")
        repaired = str(tmp_path / "caf\u00e9")
        assert not os.path.exists(mojibake)
        assert not os.path.exists(repaired)
        _add_project_raw_pre0013(engine, 1, repaired, "one")
        with open_session(engine) as db:
            found = repo.get_or_create_project(db, mojibake)
            db.commit()
            assert found.id == 1
        assert len(repo.list_project_paths()) == 1
    finally:
        engine.dispose()


def test_get_or_create_race_retry_ambiguous_legacy_fails_closed(tmp_path, monkeypatch):
    """On the race-retry path, an ambiguous normalized legacy match must fail
    closed (AmbiguousProjectKeyError), never silently pick the first row."""
    repo, engine = _make_repo(tmp_path)
    project_root = tmp_path / "proj"
    project_root.mkdir()
    canonical = repo.projects.resolve_project_path(project_root)

    def seed() -> None:
        _add_project_raw(engine, 1, canonical, "one", key="legacy-race-1")
        _add_project_raw(engine, 2, canonical + "/", "two", key="legacy-race-2")

    _install_competitor_after_first_lookup(monkeypatch, engine, seed)
    with open_session(engine) as db:
        with pytest.raises(AmbiguousProjectKeyError):
            repo.get_or_create_project(db, project_root)
