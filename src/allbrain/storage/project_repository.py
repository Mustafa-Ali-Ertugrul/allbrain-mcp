from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import wintypes
from pathlib import Path
from typing import Any

from sqlalchemy import func, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DbSession
from sqlmodel import col, select

from allbrain.config import PathTraversalError, canonicalize_project_path
from allbrain.models.entities import Project, QueueItemRecord, SnapshotRecord, utc_now
from allbrain.storage.database import open_session, read_session


def _expand_short_path_names(path: str) -> str:
    """Expand Windows 8.3 short-path components (e.g. MASAST~1) to long names.

    Best-effort: on non-Windows, or when the API is unavailable, the path is
    returned unchanged.
    """
    if os.name != "nt":
        return path
    try:
        import ctypes

        get_long_path = ctypes.windll.kernel32.GetLongPathNameW
        get_long_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        get_long_path.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(4096)
        needed = get_long_path(path, buffer, 4096)
        if 0 < needed <= 4096:
            return buffer.value
    except (OSError, AttributeError):
        return path
    return path


# Classic UTF-8-decoded-as-windows-1252 mojibake markers (e.g. ü -> Ã¼).
_MOJIBAKE_MARKERS = ("Ã", "Â", "ï¿½")


def _looks_like_mojibake(path: str) -> bool:
    return any(marker in path for marker in _MOJIBAKE_MARKERS)


def _decode_mojibake_path(path: str) -> str | None:
    """Best-effort repair of UTF-8-as-windows-1252 mojibake.

    Returns the repaired path, or None when it cannot be decoded or decodes
    to itself.  Callers apply the guard rules before trusting the result.
    """
    if not _looks_like_mojibake(path):
        return None
    try:
        repaired = path.encode("windows-1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        try:
            repaired = path.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return None
    return repaired if repaired != path else None


def _repair_mojibake_path(canonical: str) -> str | None:
    """Repair a mojibake path only when every guard rule passes.

    Guard rules:
      * the raw path contains classic mojibake markers (Ã, Â, ï¿½);
      * the raw path does NOT resolve to an existing directory;
      * the repaired path resolves to an existing directory.

    A path that resolves to a live directory is never silently rewritten,
    and mojibake markers alone are never enough to rewrite a path.
    """
    if not _looks_like_mojibake(canonical):
        return None
    if os.path.exists(canonical):
        return None
    repaired = _decode_mojibake_path(canonical)
    if repaired is None or not os.path.exists(repaired):
        return None
    return repaired


def _normalize_project_key(project_path: str | Path) -> str:
    """Single canonical key for a project directory.

    Applies Unicode NFC, realpath (symlink/junction resolution), and Windows
    8.3 short-name expansion. Case is preserved; lookups use COLLATE NOCASE so
    that case variants of the same directory resolve to one project.  Classic
    mojibake markers are repaired before grouping when the guard rules in
    _repair_mojibake_path pass; callers holding a session additionally fall
    back to matching a stored project row's key (_mojibake_alias_project) so a repair
    still resolves when neither the raw nor the repaired path resolves on disk.
    """
    path = Path(project_path).expanduser()
    canonical = os.path.realpath(str(path))
    canonical = unicodedata.normalize("NFC", canonical)
    repaired = _repair_mojibake_path(canonical)
    if repaired is not None:
        canonical = repaired
    return _expand_short_path_names(canonical)


def _compute_project_key(project_path: str | Path) -> str:
    """Pure canonical project key matching migration 0013.

    Derived solely from the path string: Unicode NFC, forward-slash separators,
    no trailing separators, case preserved.  No host OS, environment or
    filesystem access, so the result is stable across SQLite, PostgreSQL and
    platforms and identical whether produced by the migration or the app.
    """
    if project_path is None:
        return ""
    normalized = unicodedata.normalize("NFC", str(project_path)).replace("\\", "/")
    while len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized[:-1]
    return normalized


class AmbiguousProjectKeyError(LookupError):
    """Raised when a project key resolves to more than one project; fail closed."""

    def __init__(self, identifier: str, candidate_ids: list[int]) -> None:
        super().__init__(f"project key {identifier!r} is ambiguous: candidates {sorted(candidate_ids)}")
        self.identifier = identifier
        self.candidate_ids = sorted(candidate_ids)


def _unique_project(candidates: list[Project], identifier: str) -> Project | None:
    """Return the single candidate, None when empty; fail closed when ambiguous."""
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise AmbiguousProjectKeyError(identifier, [p.id for p in candidates if p.id is not None])
    return None


def _project_key_column_available(db) -> bool:
    """The ``key`` column exists only after Alembic 0013.

    Pre-0013 schemas must never select ``Project.key`` (the column is absent,
    so the query raises ``OperationalError`` instead of falling back to the
    legacy path).  Introspection failure (missing ``project`` table) reads as
    "not available", mirroring ``_status_column_available`` for the event
    table: the legacy query then surfaces the real error for a table-less DB.
    """
    try:
        columns = inspect(db.connection()).get_columns("project")
    except Exception:
        return False
    return "key" in {column["name"] for column in columns}


# Columns present since Alembic 0002 (project identity before 0013).  Selecting
# only these never references ``project.key``, so it is safe on pre-0013 DBs.
_LEGACY_PROJECT_COLUMNS = (
    "id",
    "canonical_project_path",
    "name",
    "created_at",
    "updated_at",
    "next_event_position",
)


def _legacy_project_rows(db) -> list[Project]:
    """All project rows read without selecting ``project.key``.

    Each row gets the pure canonical key derived from its stored path, which
    is exactly what migration 0013 backfills, so a pre-0013 row behaves
    identically before and after the migration.
    """
    available = {column["name"] for column in inspect(db.connection()).get_columns("project")}
    columns = [(name, getattr(Project, name)) for name in _LEGACY_PROJECT_COLUMNS if name in available]
    rows = db.exec(select(*[column for _, column in columns])).all()
    projects: list[Project] = []
    for row in rows:
        values = dict(row._mapping)
        canonical_path = str(values.get("canonical_project_path") or "")
        projects.append(
            Project.model_construct(
                id=values.get("id"),
                canonical_project_path=canonical_path,
                key=_compute_project_key(canonical_path),
                name=str(values.get("name") or Path(canonical_path).name or canonical_path),
                created_at=values.get("created_at") or utc_now(),
                updated_at=values.get("updated_at") or utc_now(),
                next_event_position=values.get("next_event_position") or 1,
            )
        )
    return projects


def _legacy_candidates_from_rows(rows: list[Project], normalized_key: str) -> list[Project]:
    """Rows whose stored canonical path normalizes to *normalized_key*.

    Both sides go through the same pure key rules as the stored ``key``
    (Unicode NFC, forward-slash separators, no trailing separators), compared
    case-insensitively, so a pre-0013 row is found regardless of which
    separator / trailing / normalization spelling was stored or requested.
    Normalizing in Python (rather than SQL) is what makes the NFC rule and
    the slash rule apply identically to the stored value on every dialect.
    """
    target = normalized_key.lower()
    return [project for project in rows if _compute_project_key(project.canonical_project_path).lower() == target]


def _legacy_candidates(db, normalized_key: str) -> list[Project]:
    """Legacy (normalized-path) candidates from a post-0013 schema."""
    return _legacy_candidates_from_rows(list(db.exec(select(Project)).all()), normalized_key)


def resolve_project_by_key(db, identifier: str | Path) -> Project | None:
    """Centralized project lookup: exact -> alias -> mojibake alias -> legacy.

    1. exact    - binary (case-sensitive) match on ``project.key``
    2. alias    - case-insensitive match on ``project.key`` (case variants)
    3. mojibake - deleted-directory alias: the repaired mojibake spelling
                  matches a stored row's key or normalized canonical path
    4. legacy   - normalized match on ``project.canonical_project_path``:
                  identifier and stored path are both normalized with the
                  same pure key rules (NFC, separators, trailing), then
                  compared case-insensitively
    5. absent   - return None (fail closed, never guess)

    More than one candidate at any step raises ``AmbiguousProjectKeyError``;
    a caller must never fall back to picking the first row.
    """
    key = _compute_project_key(identifier)
    if not key:
        return None

    if not _project_key_column_available(db):
        # Pre-0013 schema: there is no ``key`` column to query, so the exact
        # and alias steps are skipped entirely.  The mojibake alias and the
        # legacy normalized-path match run over rows read column-by-column
        # without selecting ``project.key`` (see _legacy_project_rows).
        rows = _legacy_project_rows(db)
        project = _mojibake_alias_project(db, identifier, rows)
        if project is not None:
            return project
        return _unique_project(_legacy_candidates_from_rows(rows, key), str(identifier))

    # 1. exact: binary key match (at most one row due to the binary unique index).
    exact = db.exec(select(Project).where(Project.key == key)).all()
    project = _unique_project(exact, str(identifier))
    if project is not None:
        return project

    # 2. alias: case-insensitive key match for case-variant spellings.
    alias = db.exec(select(Project).where(func.lower(Project.key) == func.lower(key))).all()
    alias = [candidate for candidate in alias if candidate.key != key and _may_be_same_directory(key, candidate)]
    project = _unique_project(alias, str(identifier))
    if project is not None:
        return project

    # 3. deleted-directory mojibake alias (see _mojibake_alias_project).
    project = _mojibake_alias_project(db, identifier)
    if project is not None:
        return project

    # 4. legacy: normalized identifier vs normalized stored canonical path.
    legacy = [candidate for candidate in _legacy_candidates(db, key) if _may_be_same_directory(key, candidate)]
    return _unique_project(legacy, str(identifier))


def _may_be_same_directory(key: str, candidate: Project) -> bool:
    """False only when both folders exist and differ, as ``App`` and ``app`` can on a case-sensitive disk."""
    try:
        return os.path.samefile(key, candidate.canonical_project_path)
    except (OSError, ValueError):
        return True


def _mojibake_alias_project(
    db: DbSession, project_path: str | Path, rows: list[Project] | None = None
) -> Project | None:
    """B5: mojibake alias fallback for deleted directories.

    When neither the raw path nor its repaired form resolves on disk, the
    repair still resolves if a stored project row's key (or normalized
    canonical path) equals the repaired key (e.g. the directory was deleted
    after the row was stored).  Returns the matching project or None.
    Fail closed: never guesses; ambiguity raises via ``_unique_project``.
    """
    if not _looks_like_mojibake(str(project_path)):
        return None
    try:
        raw = canonicalize_project_path(project_path)
    except (PathTraversalError, OSError, ValueError):
        return None
    if not _looks_like_mojibake(raw):
        return None
    repaired = _decode_mojibake_path(raw)
    if repaired is None:
        return None
    repaired_key = _compute_project_key(repaired)
    if not repaired_key:
        return None
    target = repaired_key.lower()
    if rows is None:
        rows = list(db.exec(select(Project)).all())
    candidates = [
        project
        for project in rows
        if _compute_project_key(project.key).lower() == target
        or _compute_project_key(project.canonical_project_path).lower() == target
    ]
    return _unique_project(candidates, repaired_key)


def _resolve_worktree_project_path(canonical_path: str) -> str:
    """Resolve a linked git worktree checkout back to its main repository root.

    Only activates when ``<canonical_path>/.git`` is a regular file starting
    with ``gitdir:`` pointing to ``.../.git/worktrees/<name>``, and only when that
    folder names this checkout as its worktree: a downloaded folder with a forged
    ``.git`` file must not read or write another project's history. Normal
    non-worktree directories, submodules, and unreadable or out-of-root targets
    fall back to *canonical_path*.
    """
    git_marker = Path(canonical_path) / ".git"
    try:
        if not git_marker.is_file():
            return canonical_path
        with git_marker.open("r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read(4096)
    except OSError:
        return canonical_path

    lines = raw.splitlines()
    first_line = lines[0].strip() if lines else ""
    if not first_line.startswith("gitdir:"):
        return canonical_path

    raw_gitdir = first_line[len("gitdir:") :].strip()
    if not raw_gitdir:
        return canonical_path

    gitdir_path = Path(raw_gitdir)
    if not gitdir_path.is_absolute():
        gitdir_path = Path(canonical_path) / gitdir_path
    try:
        gitdir_resolved = Path(os.path.realpath(str(gitdir_path.resolve(strict=False))))
    except OSError:
        return canonical_path

    if gitdir_resolved.parent.name != "worktrees" or gitdir_resolved.parent.parent.name != ".git":
        return canonical_path

    if not _is_registered_worktree(gitdir_resolved, git_marker):
        return canonical_path

    main_root = gitdir_resolved.parent.parent.parent
    if main_root == gitdir_resolved.parent.parent:
        return canonical_path

    try:
        return canonicalize_project_path(main_root)
    except (PathTraversalError, OSError, ValueError):
        return canonical_path


def _is_registered_worktree(gitdir: Path, git_marker: Path) -> bool:
    """Git keeps the path of each worktree's ``.git`` file in ``worktrees/<name>/gitdir``."""
    try:
        registered = Path((gitdir / "gitdir").read_text(encoding="utf-8", errors="replace").strip())
        return os.path.samefile(gitdir / registered, git_marker)  # an absolute path replaces gitdir
    except (OSError, ValueError):
        return False


def _create_legacy_project(db: DbSession, canonical_path: str, key: str) -> Project:
    """Create a project on a pre-0013 schema (no ``key`` column) via raw INSERT.

    The ORM insert would reference the absent ``key`` column and fail, so the
    row is inserted with only the legacy columns that exist, inside a
    savepoint.  A concurrent writer winning the race surfaces as
    ``IntegrityError`` on the unique canonical path; the savepoint rolls back
    and the centralized resolver returns the competitor (fail closed on
    ambiguity), exactly like the post-0013 path.  The returned object carries
    the derived key in memory; migration 0013 backfills the same value.
    """
    name = Path(canonical_path).name or canonical_path
    now = utc_now()
    timestamp = now.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")
    available = {column["name"] for column in inspect(db.connection()).get_columns("project")}
    insert_columns = [column for column in _LEGACY_PROJECT_COLUMNS if column != "id" and column in available]
    if "canonical_project_path" not in insert_columns:
        insert_columns.insert(0, "canonical_project_path")
    if "name" not in insert_columns:
        insert_columns.append("name")
    values: dict[str, object] = {
        "canonical_project_path": canonical_path,
        "name": name,
        "created_at": timestamp,
        "updated_at": timestamp,
        "next_event_position": 1,
    }
    params = {column: values[column] for column in insert_columns}
    columns_sql = ", ".join(insert_columns)
    placeholders_sql = ", ".join(f":{column}" for column in insert_columns)
    connection = db.connection()
    try:
        with connection.begin_nested():
            connection.execute(text(f"INSERT INTO project ({columns_sql}) VALUES ({placeholders_sql})"), params)  # nosec B608
            new_id = connection.execute(
                text("SELECT id FROM project WHERE canonical_project_path = :path"),
                {"path": canonical_path},
            ).scalar_one()
    except IntegrityError:
        project = resolve_project_by_key(db, canonical_path)
        if project is None:
            raise
        return project
    return Project.model_construct(
        id=new_id,
        canonical_project_path=canonical_path,
        key=key,
        name=name,
        created_at=now,
        updated_at=now,
        next_event_position=1,
    )


_CALL_CACHE: ContextVar[dict[tuple[int, str, str], Any] | None] = ContextVar(
    "allbrain_project_call_cache", default=None
)


@contextmanager
def project_lookup_cache() -> Iterator[None]:
    """Share project path and row lookups inside one tool call; the cache dies with the call."""
    if _CALL_CACHE.get() is not None:
        yield
        return
    token = _CALL_CACHE.set({})
    try:
        yield
    finally:
        _CALL_CACHE.reset(token)


def _call_cache_key(project_path: str | Path | None) -> str | None:
    if isinstance(project_path, str):
        return project_path
    if isinstance(project_path, Path):
        return os.fspath(project_path)
    return None


class ProjectRepository:
    """Project-scoped storage: lookup/create projects and project-wide counts."""

    def __init__(self, engine: Engine, *, owns_engine: bool = False):
        self.engine = engine
        self.owns_engine = owns_engine
        self._worktree_roots: dict[str, str] = {}

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def resolve_project_path(self, project_path: str | Path | None) -> str:
        """Canonicalize *project_path* and map linked git worktrees to their main repo."""
        cache = _CALL_CACHE.get()
        raw = _call_cache_key(project_path)
        cache_key = (id(self), "path", raw) if cache is not None and raw is not None else None
        if cache is not None and cache_key is not None and cache_key in cache:
            return cache[cache_key]
        canonical = _normalize_project_key(canonicalize_project_path(project_path))
        resolved = _resolve_worktree_project_path(canonical)
        if resolved != canonical:
            self._worktree_roots[canonical] = resolved
        elif canonical in self._worktree_roots and not os.path.lexists(os.path.join(canonical, ".git")):
            # The worktree was removed while this server still runs; its events stay with the main repository.
            resolved = self._worktree_roots[canonical]
        if cache is not None and cache_key is not None:
            cache[cache_key] = resolved
        return resolved

    def get_or_create_project(self, db: DbSession, project_path: str | Path | None) -> Project:
        """Get existing project or create new one for the given path.

        Canonicalizes project path for consistent lookups and derives the
        migration-0013 canonical key from it.  Lookup goes through the
        centralized resolver (exact key -> case alias -> deleted-directory
        mojibake alias -> normalized legacy, fail closed), so both the
        initial lookup and the race retry share one resolution order.
        Handles the project-creation race between concurrent writers by
        retrying the resolver on IntegrityError; ambiguity fails closed
        (never a legacy ``.first()`` fallback).

        On a pre-0013 schema (no ``key`` column) creation uses a raw INSERT
        without the column, so legacy databases keep working until
        ``init_db`` migrates them; migration 0013 backfills the key from the
        stored path.  The post-0013 path is unchanged and still enforces the
        NOT NULL / binary-unique ``key``.
        """
        canonical_path = self.resolve_project_path(project_path)
        key = _compute_project_key(canonical_path)
        if not key:
            raise ValueError(f"cannot derive a canonical project key for {project_path!r}")

        project = resolve_project_by_key(db, canonical_path)
        if project is not None:
            return project

        if not _project_key_column_available(db):
            return _create_legacy_project(db, canonical_path, key)

        project = Project(
            canonical_project_path=canonical_path,
            key=key,
            name=Path(canonical_path).name or canonical_path,
        )
        # Keep project creation inside the caller's transaction.  The
        # savepoint must begin BEFORE the pending row is added: begin_nested
        # autoflushes pending objects while taking its snapshot, so entering
        # it after db.add() would raise the race IntegrityError at context
        # entry and leave the session deactivated (PendingRollbackError).
        nested = db.begin_nested()
        db.add(project)
        try:
            db.flush()
        except IntegrityError:
            # Another writer created the project between our lookup and insert.
            # Rolling back to the savepoint restores the session (the stale
            # pending row leaves session.new); expunge defensively so the
            # retry query's autoflush can never retry the duplicate INSERT.
            nested.rollback()
            if project in db:
                db.expunge(project)
            # B6: retry through the centralized resolver; fail closed on
            # ambiguity, never fall back to a legacy canonical-path .first().
            project = resolve_project_by_key(db, canonical_path)
            if project is None:
                raise
        else:
            nested.commit()
        db.refresh(project)
        return project

    def get_project_by_path(
        self, project_path: str | Path | None, *, _session: DbSession | None = None
    ) -> Project | None:
        cache = _CALL_CACHE.get()
        raw = _call_cache_key(project_path)
        cache_key = (id(self), "project", raw) if cache is not None and raw is not None and _session is None else None
        if cache is not None and cache_key is not None:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        canonical_path = self.resolve_project_path(project_path)
        with read_session(self.engine, _session) as db:
            project = resolve_project_by_key(db, canonical_path)
        if cache is not None and cache_key is not None and project is not None:
            cache[cache_key] = project
        return project

    def list_project_paths(self) -> list[str]:
        with open_session(self.engine) as db:
            return list(db.exec(select(Project.canonical_project_path).order_by(col(Project.id))).all())

    def count_snapshots(self, *, project_path: str | Path | None) -> int:
        project = self.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_session(self.engine) as db:
            statement = (
                select(func.count(col(SnapshotRecord.id)))
                .select_from(SnapshotRecord)
                .where(SnapshotRecord.project_id == project.id)
            )
            return int(db.exec(statement).one())

    def queue_state_counts(self, project_path: str | Path | None = None) -> dict[str, int]:
        project_id = None
        if project_path is not None:
            project = self.get_project_by_path(project_path)
            if project is None:
                return {}
            project_id = project.id
        with open_session(self.engine) as db:
            statement = select(QueueItemRecord.state, func.count())
            if project_path is not None:
                statement = statement.where(QueueItemRecord.project_id == project_id)
            rows = db.exec(statement.group_by(QueueItemRecord.state)).all()
        return dict(sorted((str(state), int(count)) for state, count in rows))
