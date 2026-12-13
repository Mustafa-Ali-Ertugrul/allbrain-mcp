from __future__ import annotations

import os
import unicodedata
from ctypes import wintypes
from pathlib import Path

from sqlalchemy import ColumnElement, func
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DbSession
from sqlmodel import col, select

from allbrain.config import PathTraversalError, canonicalize_project_path
from allbrain.models.entities import Project, QueueItemRecord, SnapshotRecord
from allbrain.storage.database import open_session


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
    back to matching a stored project row's key (_alias_key_for) so a repair
    still resolves when neither the raw nor the repaired path resolves on disk.
    """
    path = Path(project_path).expanduser()
    canonical = os.path.realpath(str(path))
    canonical = unicodedata.normalize("NFC", canonical)
    repaired = _repair_mojibake_path(canonical)
    if repaired is not None:
        canonical = repaired
    return _expand_short_path_names(canonical)


def _case_insensitive_path_eq(column: ColumnElement[str], value: str, dialect_name: str) -> ColumnElement[bool]:
    if dialect_name == "sqlite":
        return column.collate("NOCASE") == value
    return func.lower(column) == func.lower(value)


def _alias_key_for(db: DbSession, project_path: str | Path) -> str | None:
    """Guard rule 3b: mojibake repair that matches a stored project row key.

    When neither the raw path nor its repaired form resolves on disk, the
    repair still applies if a stored project row's normalized key equals
    the repaired key (e.g. the directory was deleted after the row was
    stored).  Returns the stored row's canonical path or None.
    """
    raw = canonicalize_project_path(project_path)
    if not _looks_like_mojibake(raw):
        return None
    repaired = _decode_mojibake_path(raw)
    if repaired is None:
        return None
    repaired_key = _normalize_project_key(repaired)
    dialect_name = db.bind.dialect.name if db.bind is not None else "sqlite"
    row = db.exec(
        select(Project.canonical_project_path).where(
            _case_insensitive_path_eq(Project.canonical_project_path, repaired_key, dialect_name)
        )
    ).first()
    return row if row is not None else None


def _resolve_worktree_project_path(canonical_path: str) -> str:
    """Resolve a linked git worktree checkout back to its main repository root.

    Only activates when ``<canonical_path>/.git`` is a regular file starting
    with ``gitdir:`` pointing to ``.../.git/worktrees/<name>``. Normal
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

    main_root = gitdir_resolved.parent.parent.parent
    if main_root == gitdir_resolved.parent.parent:
        return canonical_path

    try:
        return canonicalize_project_path(main_root)
    except (PathTraversalError, OSError, ValueError):
        return canonical_path


class ProjectRepository:
    """Project-scoped storage: lookup/create projects and project-wide counts."""

    def __init__(self, engine: Engine, *, owns_engine: bool = False):
        self.engine = engine
        self.owns_engine = owns_engine

    def close(self) -> None:
        if self.owns_engine:
            self.engine.dispose()

    def resolve_project_path(self, project_path: str | Path | None) -> str:
        """Canonicalize *project_path* and map linked git worktrees to their main repo."""
        canonical = canonicalize_project_path(project_path)
        return _resolve_worktree_project_path(_normalize_project_key(canonical))

    def get_or_create_project(self, db: DbSession, project_path: str | Path | None) -> Project:
        """Get existing project or create new one for the given path.

        Canonicalizes project path for consistent lookups.  Handles the
        project-creation race between concurrent writers by retrying the
        lookup if the insert collides on the unique canonical path.
        """
        canonical_path = self.resolve_project_path(project_path)
        dialect_name = self.engine.dialect.name
        lookup_key = _alias_key_for(db, project_path) or canonical_path
        path_lookup = _case_insensitive_path_eq(Project.canonical_project_path, lookup_key, dialect_name)
        project = db.exec(select(Project).where(path_lookup)).first()
        if project is not None:
            return project

        project = Project(
            canonical_project_path=canonical_path,
            name=Path(canonical_path).name or canonical_path,
        )
        db.add(project)
        try:
            # Keep project creation inside the caller's transaction.  A nested
            # savepoint preserves the race-safe lookup without committing an
            # outer event/session write prematurely.
            with db.begin_nested():
                db.flush()
        except IntegrityError:
            # Another writer created the project between our lookup and insert.
            stale = project
            project = db.exec(select(Project).where(path_lookup)).first()
            if project is None:
                raise
            # A nested rollback does not necessarily remove the transient
            # object from ``session.new``.  Expunge it so the enclosing commit
            # cannot retry the duplicate INSERT.
            if stale in db:
                db.expunge(stale)
        db.refresh(project)
        return project

    def get_project_by_path(self, project_path: str | Path | None) -> Project | None:
        canonical_path = self.resolve_project_path(project_path)
        with open_session(self.engine) as db:
            lookup_key = _alias_key_for(db, project_path) or canonical_path
            return db.exec(select(Project).where(Project.canonical_project_path == lookup_key)).first()

    def list_project_paths(self) -> list[str]:
        with open_session(self.engine) as db:
            return list(db.exec(select(Project.canonical_project_path).order_by(col(Project.id))).all())

    def count_snapshots(self, *, project_path: str | Path | None) -> int:
        project = self.get_project_by_path(project_path)
        if project is None:
            return 0
        with open_session(self.engine) as db:
            statement = (
                select(func.count(SnapshotRecord.id))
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
