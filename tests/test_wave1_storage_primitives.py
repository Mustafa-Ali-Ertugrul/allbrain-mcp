"""Comprehensive unit & integration tests for Wave 1 storage primitives."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command as alembic_command
from alembic.script import ScriptDirectory
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import inspect, text
from sqlmodel import SQLModel

from allbrain import config as config_module
from allbrain.events import EventType
from allbrain.models.entities import Event, MemoryRecord, PathLockRecord, utc_now
from allbrain.models.schemas import UserInputError
from allbrain.security.quarantine import mark_quarantined
from allbrain.storage import BrainRepository, create_engine_for_path, init_db, open_session
from allbrain.storage import database as database_module
from allbrain.storage import memory_repository as memory_repository_module
from allbrain.storage.history_repair import HistoryRepairer, export_project_jsonl, import_project_jsonl
from allbrain.storage.memory_repository import (
    VALID_MEMORY_KINDS,
    VALID_MEMORY_SCOPES,
    _matches_file_filter,
    tokenize_code_aware,
)
from allbrain.storage.project_repository import _resolve_worktree_project_path


def _make_repo(tmp_path: Path, name: str = "wave1.db") -> BrainRepository:
    engine = create_engine_for_path(tmp_path / name)
    init_db(engine)
    return BrainRepository(engine)


# ---------------------------------------------------------------------------
# 1. Entities & Idempotent Migration 0005
# ---------------------------------------------------------------------------


def test_migration_0005_creates_tables_indexes_fts5_and_is_idempotent(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "fresh.db")
    try:
        init_db(engine)
        # Re-running init_db must be a clean no-op
        init_db(engine)

        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "memoryrecord",
            "pathlockrecord",
            "agentmessagerecord",
            "approvalcheckpointrecord",
            "memory_fts",
        } <= tables

        event_indexes = {idx["name"] for idx in inspector.get_indexes("event")}
        assert "ix_event_project_file_path" in event_indexes

        with engine.connect() as conn:
            rev = conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
        cfg = database_module._alembic_config(engine)
        assert rev == ScriptDirectory.from_config(cfg).get_current_head()

        # Downgrade to 0004 and upgrade back to head cleanly.  0008_project_path_identity
        # is destructive and its downgrade is intentionally irreversible, so the walk
        # starts at 0007 and never invokes it.
        cfg = database_module._alembic_config(engine)
        alembic_command.stamp(cfg, "0007_queue_project_scope")
        alembic_command.downgrade(cfg, "0004_integrity_meta_columns")
        tables_after_down = set(inspect(engine).get_table_names())
        assert "memoryrecord" not in tables_after_down
        assert "pathlockrecord" not in tables_after_down
        assert "memory_fts" not in tables_after_down

        alembic_command.upgrade(cfg, "head")
        tables_after_up = set(inspect(engine).get_table_names())
        assert {"memoryrecord", "pathlockrecord", "agentmessagerecord", "approvalcheckpointrecord", "memory_fts"} <= (
            tables_after_up
        )
    finally:
        engine.dispose()


def test_migration_0005_upgrades_pre_existing_create_all_db_idempotently(tmp_path: Path) -> None:
    engine = create_engine_for_path(tmp_path / "legacy_create_all.db")
    try:
        SQLModel.metadata.create_all(engine)
        init_db(engine)
        tables = set(inspect(engine).get_table_names())
        assert {"memoryrecord", "pathlockrecord", "agentmessagerecord", "approvalcheckpointrecord", "memory_fts"} <= (
            tables
        )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. database.resolve_engine
# ---------------------------------------------------------------------------


def test_resolve_engine_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit_db = tmp_path / "explicit.db"
    env_db = tmp_path / "env.db"
    path_db = tmp_path / "path.db"
    default_db = tmp_path / "default.db"

    monkeypatch.setenv("ALLBRAIN_DATABASE_URL", f"sqlite:///{env_db.as_posix()}")
    eng_explicit = database_module.resolve_engine(
        db_path=path_db,
        database_url=f"sqlite:///{explicit_db.as_posix()}",
    )
    try:
        assert Path(str(eng_explicit.url.database)).name == "explicit.db"
    finally:
        eng_explicit.dispose()

    eng_env = database_module.resolve_engine(db_path=path_db)
    try:
        assert Path(str(eng_env.url.database)).name == "env.db"
    finally:
        eng_env.dispose()

    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    eng_path = database_module.resolve_engine(db_path=path_db)
    try:
        assert Path(str(eng_path.url.database)).name == "path.db"
    finally:
        eng_path.dispose()

    monkeypatch.setattr(database_module, "default_db_path", lambda: default_db)
    eng_default = database_module.resolve_engine()
    try:
        assert Path(str(eng_default.url.database)).name == "default.db"
    finally:
        eng_default.dispose()


# ---------------------------------------------------------------------------
# 3. Git Worktree Project Identity
# ---------------------------------------------------------------------------


def test_git_worktree_resolves_to_main_repo_while_subdirs_and_submodules_stay_isolated(tmp_path: Path) -> None:
    main_repo = tmp_path / "main_repo"
    (main_repo / ".git" / "worktrees" / "feat-auth").mkdir(parents=True)
    subdir = main_repo / "packages" / "sub"
    subdir.mkdir(parents=True)

    # Absolute gitdir worktree
    wt_abs = tmp_path / "wt_abs"
    wt_abs.mkdir()
    (wt_abs / ".git").write_text(
        f"gitdir: {(main_repo / '.git' / 'worktrees' / 'feat-auth').as_posix()}\n",
        encoding="utf-8",
    )

    (main_repo / ".git" / "worktrees" / "feat-auth" / "gitdir").write_text(str(wt_abs / ".git"), encoding="utf-8")

    # Relative gitdir worktree
    wt_rel = tmp_path / "wt_rel"
    wt_rel.mkdir()
    (wt_rel / ".git").write_text("gitdir: ../main_repo/.git/worktrees/rel\n", encoding="utf-8")
    (main_repo / ".git" / "worktrees" / "rel").mkdir()
    (main_repo / ".git" / "worktrees" / "rel" / "gitdir").write_text("../../../../wt_rel/.git\n", encoding="utf-8")

    # Submodule (.git/modules/...) must NOT collapse into parent
    submod = tmp_path / "submod"
    submod.mkdir()
    (main_repo / ".git" / "modules" / "submod").mkdir(parents=True)
    (submod / ".git").write_text(
        f"gitdir: {(main_repo / '.git' / 'modules' / 'submod').as_posix()}\n",
        encoding="utf-8",
    )

    repo = _make_repo(tmp_path)
    try:
        s_main = repo.create_session(main_repo, "agent-main")
        s_wt_abs = repo.create_session(wt_abs, "agent-wt-abs")
        s_wt_rel = repo.create_session(wt_rel, "agent-wt-rel")
        s_sub = repo.create_session(subdir, "agent-subdir")
        s_submod = repo.create_session(submod, "agent-submod")

        assert s_main.project_id == s_wt_abs.project_id == s_wt_rel.project_id
        assert s_sub.project_id != s_main.project_id
        assert s_submod.project_id != s_main.project_id

        repo.append_event(
            project_path=wt_abs,
            session_id=s_wt_abs.id or 0,
            type="goal_set",
            source="test",
            payload={"goal": "shared across worktrees"},
        )
        events_from_main = repo.list_events(project_path=main_repo)
        assert len(events_from_main) == 1
        assert events_from_main[0].payload["goal"] == "shared across worktrees"
    finally:
        repo.close()


def test_git_worktree_falls_back_when_main_repo_outside_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    (outside / ".git" / "worktrees" / "wt").mkdir(parents=True)
    wt = allowed / "wt"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {(outside / '.git' / 'worktrees' / 'wt').as_posix()}\n", encoding="utf-8")

    (outside / ".git" / "worktrees" / "wt" / "gitdir").write_text(str(wt / ".git"), encoding="utf-8")

    monkeypatch.setattr(config_module, "_ALLOWED_PROJECT_ROOTS", [allowed.resolve()])
    canonical_wt = config_module.canonicalize_project_path(wt)
    assert _resolve_worktree_project_path(canonical_wt) == canonical_wt


# ---------------------------------------------------------------------------
# 4. Rich Event Filtering
# ---------------------------------------------------------------------------


def test_event_filters_types_exclude_sql_not_in_file_path_and_text_query(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        session = repo.create_session(project, "coder")
        sid = session.id or 0
        e1 = repo.append_event(
            project_path=project,
            session_id=sid,
            type="file_modified",
            source="agent",
            file_path="src/auth/token.py",
            task_hint="Fix 100% coverage",
            payload={"note": "Updated foo_bar handler"},
        )
        e2 = repo.append_event(
            project_path=project,
            session_id=sid,
            type="file_modified",
            source="agent",
            file_path="src\\auth\\refresh.py",
            task_hint="Refresh token flow",
            payload={"note": "Score 1000 points, fooXbar"},
        )
        e3 = repo.append_event(
            project_path=project,
            session_id=sid,
            type="task_started",
            source="agent",
            file_path="src/authorize.py",
            task_hint="AuthZ middleware",
            payload={"task": "authz"},
        )
        e4 = repo.append_event(
            project_path=project,
            session_id=sid,
            type="tool_call",
            source="agent",
            payload={"tool_name": "save_event"},
        )
        e_quarantined = repo.append_event(
            project_path=project,
            session_id=sid,
            type="task_completed",
            source="agent",
            file_path="src/auth/token.py",
            payload=mark_quarantined({"task": "poisoned"}),
        )

        # types (canonicalized aliases)
        by_types = repo.list_events(project_path=project, types=["TASK_STARTED", "TOOL_CALLED"])
        assert [e.id for e in by_types] == [e3.id, e4.id]

        # exclude_types pushed to SQL NOT IN
        sql_log: list[str] = []

        def _capture(_conn, _cursor, stmt, *_args) -> None:
            sql_log.append(stmt)

        sqlalchemy_event.listen(repo.engine, "before_cursor_execute", _capture)
        try:
            excluded = repo.list_events(project_path=project, exclude_types={"TOOL_CALLED", "task_completed"})
        finally:
            sqlalchemy_event.remove(repo.engine, "before_cursor_execute", _capture)
        assert [e.id for e in excluded] == [e1.id, e2.id, e3.id]
        assert any("NOT IN" in stmt.upper() for stmt in sql_log)

        # file_path exact and directory prefix (no src/authorize.py false positive; handles Windows slashes)
        auth_dir = repo.list_events(project_path=project, file_path="src/auth/", exclude_types=["task_completed"])
        assert [e.id for e in auth_dir] == [e1.id, e2.id]
        exact_win = repo.list_events(project_path=project, file_path="src\\auth\\refresh.py")
        assert [e.id for e in exact_win] == [e2.id]

        # text_query case-insensitive + escapes % and _
        pct = repo.list_events(project_path=project, text_query="100%")
        assert [e.id for e in pct] == [e1.id]
        underscore = repo.list_events(project_path=project, text_query="FOO_BAR")
        assert [e.id for e in underscore] == [e1.id]
        by_file_text = repo.list_events(project_path=project, text_query="AUTHORIZE")
        assert [e.id for e in by_file_text] == [e3.id]

        # list_events_paginated preserves pagination contract with filters
        page1, has_more1 = repo.list_events_paginated(
            project_path=project,
            file_path="src/auth",
            exclude_types=["task_completed"],
            limit=1,
            order="asc",
        )
        assert [e.id for e in page1] == [e1.id]
        assert has_more1 is True
        page2, has_more2 = repo.list_events_paginated(
            project_path=project,
            file_path="src/auth",
            exclude_types=["task_completed"],
            cursor=page1[-1].id,
            limit=1,
            order="asc",
        )
        assert [e.id for e in page2] == [e2.id]
        assert has_more2 is False

        # list_visible_events excludes quarantined while applying filters
        visible = repo.list_visible_events(project_path=project, file_path="src/auth")
        assert [e.id for e in visible] == [e1.id, e2.id]
        assert e_quarantined.id not in [e.id for e in visible]
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 5. MemoryRepository
# ---------------------------------------------------------------------------


def test_tokenize_code_aware_splits_identifiers_paths_and_handles_extensions() -> None:
    assert tokenize_code_aware("src/auth/token_refresh.py") == ["src", "auth", "token", "refresh"]
    assert tokenize_code_aware("src\\api\\TokenRefreshManager.ts") == [
        "src",
        "api",
        "token",
        "refresh",
        "manager",
    ]
    assert tokenize_code_aware("getHTTPResponseCode") == ["get", "http", "response", "code"]
    assert tokenize_code_aware("README.md package.json") == ["readme", "package"]
    # Bare extension alone is preserved when no non-extension tokens exist
    assert tokenize_code_aware(".py") == ["py"]
    assert tokenize_code_aware("json") == ["json"]


def test_memory_repository_crud_isolation_supersede_pin_forget_and_search(tmp_path: Path) -> None:
    assert "decision" in VALID_MEMORY_KINDS
    assert VALID_MEMORY_SCOPES == frozenset({"project", "global"})

    repo = _make_repo(tmp_path)
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    try:
        secret = "sk-ant-api03-1234567890abcdefghijklmnop"
        m1 = repo.memories.create_memory(
            proj_a,
            kind="decision",
            title="Use TokenRefreshManager in src/auth/token_refresh.py",
            content=f"Rotate tokens cleanly; never embed {secret}",
            rationale="Prevents silent 401 failures",
            files=["src\\auth\\token_refresh.py"],
            tags=["auth", "security"],
            importance=4,
            agent_id="architect",
            embedding=[0.1, 0.2, 0.3],
        )
        assert secret not in m1["content"]
        assert m1["files"] == ["src/auth/token_refresh.py"]
        assert "embedding" not in m1

        # Ownership enforcement
        assert repo.memories.get_memory(m1["id"], project_path=proj_a) is not None
        assert repo.memories.get_memory(m1["id"], project_path=proj_b) is None

        # Global memory visible across projects
        mg = repo.memories.create_memory(
            proj_a,
            kind="preference",
            title="Global token preference",
            content="Prefer explicit UTC timestamps everywhere",
            scope="global",
            importance=2,
        )
        assert repo.memories.get_memory(mg["id"], project_path=proj_b) is not None
        assert len(repo.memories.list_memories(proj_b, scope="global")) == 1
        assert len(repo.memories.list_memories(proj_a, scope="all")) == 2
        assert repo.memories.count_memories_by_scope(proj_a, scope="all") == {"project": 1, "global": 1}
        assert repo.memories.count_memories_by_scope(proj_a, scope="global") == {"global": 1}

        # Expired memory excluded from list & search
        repo.memories.create_memory(
            proj_a,
            kind="fact",
            title="Expired token fact",
            content="Temporary token refresh fact",
            expires_at=utc_now() - timedelta(minutes=5),
        )

        # Pin boost & importance boost in FTS5 search
        m_unpinned = repo.memories.create_memory(
            proj_a,
            kind="gotcha",
            title="Token refresh retry gotcha",
            content="Token refresh must backoff on retry",
            importance=2,
            pinned=False,
        )
        m_pinned = repo.memories.create_memory(
            proj_a,
            kind="gotcha",
            title="Token refresh retry gotcha",
            content="Token refresh must backoff on retry",
            importance=2,
            pinned=True,
        )
        hits = repo.memories.search_memories(proj_a, "token_refresh.py retry", top_k=5)
        assert hits[0]["id"] == m_pinned["id"]
        assert "pinned_boost" in hits[0]["why_matched"]
        assert "fts5:bm25" in hits[0]["why_matched"]
        assert "embedding" not in hits[0]

        # include_embeddings=True returns embedding
        with_emb = repo.memories.search_memories(proj_a, "TokenRefreshManager", include_embeddings=True)
        matched_m1 = next(item for item in with_emb if item["id"] == m1["id"])
        assert matched_m1["embedding"] == [0.1, 0.2, 0.3]

        # Pin toggle
        unpinned = repo.memories.pin_memory(proj_a, m_pinned["id"], pinned=False)
        assert unpinned is not None and unpinned["pinned"] is False
        assert repo.memories.pin_memory(proj_b, m_unpinned["id"], pinned=True) is None

        # Supersede atomically
        m2 = repo.memories.supersede_memory(
            proj_a,
            old_memory_id=m1["id"],
            title="Use TokenRefreshManager v2",
            content="Use v2 rotation with jitter",
        )
        old_after = repo.memories.get_memory(m1["id"], project_path=proj_a)
        assert old_after is not None
        assert old_after["status"] == "superseded"
        assert old_after["superseded_by"] == m2["id"]
        assert m2["kind"] == "decision"

        # Superseded excluded by default, included when include_superseded=True
        default_search = repo.memories.search_memories(proj_a, "TokenRefreshManager", top_k=10)
        assert m1["id"] not in [item["id"] for item in default_search]
        assert m2["id"] in [item["id"] for item in default_search]
        with_sup = repo.memories.search_memories(
            proj_a,
            "TokenRefreshManager",
            top_k=10,
            include_superseded=True,
        )
        assert m1["id"] in [item["id"] for item in with_sup]

        # Cross-project supersede rejected
        with pytest.raises(UserInputError):
            repo.memories.supersede_memory(proj_b, old_memory_id=m2["id"], title="Hijack", content="No")

        # Forget removes from memory_fts and search
        forgotten = repo.memories.forget_memory(proj_a, m2["id"])
        assert forgotten is not None and forgotten["status"] == "forgotten"
        after_forget = repo.memories.search_memories(proj_a, "TokenRefreshManager", include_superseded=True)
        assert m2["id"] not in [item["id"] for item in after_forget]
        with open_session(repo.engine) as db:
            fts_count = db.execute(
                text("SELECT COUNT(*) FROM memory_fts WHERE memory_id = :mid"),
                {"mid": m2["id"]},
            ).scalar_one()
        assert fts_count == 0
    finally:
        repo.close()


def test_memory_search_falls_back_gracefully_without_fts5_table(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        m = repo.memories.create_memory(
            project,
            kind="bug_root_cause",
            title="Deadlock in SqliteWriteLock",
            content="Re-entrant lock prevented deadlock in open_write_session",
            files=["src/allbrain/storage/database.py"],
        )
        with repo.engine.begin() as conn:
            conn.exec_driver_sql("DROP TABLE memory_fts")

        results = repo.memories.search_memories(project, "sqlite_write_lock database.py")
        assert len(results) == 1
        assert results[0]["id"] == m["id"]
        assert any(reason.startswith("token_overlap:") for reason in results[0]["why_matched"])
    finally:
        repo.close()


@pytest.mark.parametrize(
    ("files", "file_filter", "expected"),
    [
        (["Src/File.py"], "src/file.py", True),
        (["Src/Auth/Login.py"], "src/auth", True),
        (["Masaüstü/Ä.py"], "mASAüstü/ä.py", True),
        (["Src/File.py"], "src/other.py", False),
        (["/"], "/", True),
        (["src/a.py"], "/", False),
    ],
)
def test_memory_file_filter_ignores_case_on_windows(
    monkeypatch: pytest.MonkeyPatch, files: list[str], file_filter: str, expected: bool
) -> None:
    monkeypatch.setattr(memory_repository_module, "os", SimpleNamespace(name="nt"), raising=False)

    assert _matches_file_filter(files, file_filter) is expected


@pytest.mark.parametrize(
    ("files", "file_filter", "expected"),
    [
        (["Src/File.py"], "Src/File.py", True),
        (["Src/File.py"], "src/file.py", False),
        (["Src/Auth/Login.py"], "src/auth", False),
        (["/"], "/", True),
        (["src/a.py"], "/", False),
    ],
)
def test_memory_file_filter_keeps_case_on_posix(
    monkeypatch: pytest.MonkeyPatch, files: list[str], file_filter: str, expected: bool
) -> None:
    monkeypatch.setattr(memory_repository_module, "os", SimpleNamespace(name="posix"), raising=False)

    assert _matches_file_filter(files, file_filter) is expected


def test_windows_memory_file_filter_keeps_stored_spelling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        memory = repo.memories.create_memory(
            project,
            kind="fact",
            title="Case note",
            content="Case note",
            files=["Src/File.py"],
        )
        monkeypatch.setattr(memory_repository_module, "os", SimpleNamespace(name="nt"), raising=False)
        listed = repo.memories.list_memories(project, scope="project", file_path="src/file.py")
        assert [item["id"] for item in listed] == [memory["id"]]
        assert listed[0]["files"] == ["Src/File.py"]
        searched = repo.memories.search_memories(project, "case", file_path="SRC/")
        assert [item["id"] for item in searched] == [memory["id"]]
        assert searched[0]["files"] == ["Src/File.py"]
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 6. CollabRepository
# ---------------------------------------------------------------------------


def test_collab_path_locks_overlap_refresh_expiry_and_release(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        # Agent A claims directory src/auth/
        claim_a = repo.collab.claim_paths(
            project,
            paths=["src\\auth\\"],
            owner_agent="agent-a",
            task_id="t1",
            reason="Refactor auth",
            ttl_seconds=300,
        )
        assert len(claim_a["acquired"]) == 1
        assert claim_a["acquired"][0]["path_pattern"] == "src/auth"
        assert claim_a["conflicts"] == []

        # Agent B conflicts on nested file src/auth/token.py, succeeds on sibling src/authorize.py
        claim_b = repo.collab.claim_paths(
            project,
            paths=["src/auth/token.py", "src/authorize.py"],
            owner_agent="agent-b",
            ttl_seconds=300,
        )
        assert [item["path_pattern"] for item in claim_b["acquired"]] == ["src/authorize.py"]
        assert len(claim_b["conflicts"]) == 1
        assert claim_b["conflicts"][0]["held_by"] == "agent-a"

        # Agent A re-claiming refreshes TTL instead of duplicating
        before_exp = claim_a["acquired"][0]["expires_at"]
        refreshed = repo.collab.claim_paths(
            project,
            paths=["src/auth"],
            owner_agent="agent-a",
            ttl_seconds=600,
        )
        assert len(refreshed["acquired"]) == 1
        assert refreshed["acquired"][0]["id"] == claim_a["acquired"][0]["id"]
        assert refreshed["acquired"][0]["expires_at"] > before_exp

        # Active locks filtered by path_prefix
        auth_locks = repo.collab.list_active_locks(project, path_prefix="src/auth/token.py")
        assert [lk["owner_agent"] for lk in auth_locks] == ["agent-a"]

        # Agent B cannot release Agent A's lock without force=True
        denied = repo.collab.release_paths(project, owner_agent="agent-b", paths=["src/auth"])
        assert denied["released_count"] == 0

        # Stale lock auto-expires so Agent B can acquire
        with open_session(repo.engine) as db:
            lock_row = db.get(PathLockRecord, claim_a["acquired"][0]["id"])
            assert lock_row is not None
            lock_row.expires_at = utc_now() - timedelta(seconds=10)
            db.add(lock_row)
            db.commit()

        after_expiry = repo.collab.claim_paths(project, paths=["src/auth/token.py"], owner_agent="agent-b")
        assert len(after_expiry["acquired"]) == 1
        assert after_expiry["conflicts"] == []

        # Force release works
        forced = repo.collab.release_paths(project, paths=["src/auth/token.py"], force=True)
        assert forced["released_count"] == 1
        assert repo.collab.list_active_locks(project, path_prefix="src/auth") == []
    finally:
        repo.close()


def _receipt_rows(repo: BrainRepository, message_id: str) -> list[dict[str, object]]:
    with repo.engine.connect() as connection:
        rows = (
            connection.execute(
                text(
                    "SELECT id, project_id, message_id, agent_id, read_at, acked_at, created_at "
                    "FROM agentmessagereceiptrecord WHERE message_id = :message_id ORDER BY agent_id"
                ),
                {"message_id": message_id},
            )
            .mappings()
            .all()
        )
    return [dict(row) for row in rows]


def _shared_message_state(repo: BrainRepository, message_id: str) -> dict[str, object]:
    with repo.engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT read_at, acked_at FROM agentmessagerecord WHERE id = :message_id"),
                {"message_id": message_id},
            )
            .mappings()
            .one()
        )
    return dict(row)


def test_collab_messages_inbox_and_approvals(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        m_direct = repo.collab.send_message(
            project,
            from_agent="worker-1",
            to_agent="reviewer",
            subject="PR Ready",
            body="Please check token ghp_123456789012345678901234567890123456",
            channel="review",
            thread_id="th-1",
            requires_ack=True,
        )
        assert "ghp_" not in m_direct["body"]
        m_bcast = repo.collab.send_message(
            project,
            from_agent="coordinator",
            to_agent="*",
            body="Freeze main branch",
            channel="announce",
        )

        inbox = repo.collab.read_inbox(project, agent_id="reviewer", unread_only=True, mark_read=True)
        assert [m["id"] for m in inbox] == [m_direct["id"], m_bcast["id"]]
        direct_row = next(m for m in inbox if m["id"] == m_direct["id"])
        broadcast_row = next(m for m in inbox if m["id"] == m_bcast["id"])
        # Direct messages are stamped read on the shared row. A broadcast surfaces this
        # agent's own receipt, so the reader sees it as read without the shared
        # announcement being consumed for everyone else.
        assert direct_row["read_at"] is not None
        assert broadcast_row["read_at"] is not None
        assert _shared_message_state(repo, m_bcast["id"]) == {"read_at": None, "acked_at": None}

        # Reviewer no longer sees either message unread; another agent still sees the
        # broadcast because read state is tracked per agent.
        assert repo.collab.read_inbox(project, agent_id="reviewer", unread_only=True) == []
        assert [m["id"] for m in repo.collab.read_inbox(project, agent_id="observer", unread_only=True)] == [
            m_bcast["id"]
        ]

        # Re-reading is idempotent: reviewer keeps a single receipt row.
        repo.collab.read_inbox(project, agent_id="reviewer", unread_only=True, mark_read=True)
        assert len(_receipt_rows(repo, m_bcast["id"])) == 1

        # Acks are per-agent: observer acks the broadcast independently, recording only
        # its own receipt while the shared broadcast row stays unread and un-acked.
        bcast_acked = repo.collab.ack_message(project, message_id=m_bcast["id"], agent_id="observer")
        assert bcast_acked is not None
        assert bcast_acked["read_at"] is not None
        assert bcast_acked["acked_at"] is not None
        assert _shared_message_state(repo, m_bcast["id"]) == {"read_at": None, "acked_at": None}
        assert {row["agent_id"] for row in _receipt_rows(repo, m_bcast["id"])} == {"reviewer", "observer"}

        # Re-acking is idempotent: no duplicate receipt rows.
        repo.collab.ack_message(project, message_id=m_bcast["id"], agent_id="observer")
        assert len(_receipt_rows(repo, m_bcast["id"])) == 2

        # Wrong recipient cannot ack direct message
        assert repo.collab.ack_message(project, message_id=m_direct["id"], agent_id="other") is None
        acked = repo.collab.ack_message(project, message_id=m_direct["id"], agent_id="reviewer")
        assert acked is not None and acked["acked_at"] is not None

        # A second agent can still read and ack its own direct message normally.
        m_direct_2 = repo.collab.send_message(
            project,
            from_agent="worker-2",
            to_agent="other",
            subject="Second review",
            body="Please check the migration",
            channel="review",
            requires_ack=True,
        )
        other_inbox = repo.collab.read_inbox(project, agent_id="other", unread_only=True, mark_read=True)
        assert [m["id"] for m in other_inbox] == [m_bcast["id"], m_direct_2["id"]]
        other_direct = next(m for m in other_inbox if m["id"] == m_direct_2["id"])
        assert other_direct["read_at"] is not None
        other_acked = repo.collab.ack_message(project, message_id=m_direct_2["id"], agent_id="other")
        assert other_acked is not None and other_acked["acked_at"] is not None

        # Human approvals
        ap = repo.collab.create_approval(
            project,
            requested_by="deployer",
            action="db_migrate",
            summary="Run migration 0005",
            task_id="task-9",
            details={"api_key": "super-secret-value", "target": "prod"},
        )
        assert ap["status"] == "pending"
        assert ap["details"]["api_key"] == "********"
        assert len(repo.collab.list_approvals(project, status="pending")) == 1

        resolved = repo.collab.resolve_approval(
            project,
            approval_id=ap["id"],
            decision="approved",
            decided_by="human-lead",
            comment="Looks safe",
        )
        assert resolved is not None and resolved["status"] == "approved"
        assert repo.collab.list_approvals(project, status="pending") == []
        assert len(repo.collab.list_approvals(project, status="approved")) == 1

        with pytest.raises(UserInputError):
            repo.collab.resolve_approval(
                project,
                approval_id=ap["id"],
                decision="rejected",
                decided_by="human-lead",
            )
    finally:
        repo.close()


def test_collab_wait_for_events_timeout_and_wakeup(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    try:
        session = repo.create_session(project, "worker")
        sid = session.id or 0
        e1 = repo.append_event(
            project_path=project,
            session_id=sid,
            type="task_started",
            source="agent",
            task_hint="task-1",
            payload={"task_id": "task-1"},
        )

        # Timeout when nothing new arrives
        timed_out = repo.collab.wait_for_events(
            project,
            since_position=e1.stream_position,
            timeout_seconds=0.05,
            poll_interval=0.02,
        )
        assert timed_out == {"events": [], "last_position": e1.stream_position, "timed_out": True}

        # Background thread appends a matching event while wait_for_events polls
        def _writer() -> None:
            time.sleep(0.05)
            repo.append_event(
                project_path=project,
                session_id=sid,
                type="task_completed",
                source="agent",
                task_hint="task-1",
                payload={"task_id": "task-1", "ok": True},
            )

        thread = threading.Thread(target=_writer)
        thread.start()
        try:
            res = repo.collab.wait_for_events(
                project,
                since_position=e1.stream_position,
                types=["task_completed"],
                task_id="task-1",
                timeout_seconds=2.0,
                poll_interval=0.02,
            )
        finally:
            thread.join()

        assert res["timed_out"] is False
        assert len(res["events"]) == 1
        assert res["events"][0]["type"] == "task_completed"
        assert res["last_position"] > e1.stream_position
    finally:
        repo.close()


# ---------------------------------------------------------------------------
# 7. HistoryRepairer integrity_hash/meta_json + JSONL Export/Import
# ---------------------------------------------------------------------------


def test_history_repair_merge_sources_preserves_integrity_hash_and_meta_json(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    src_path = tmp_path / "src.db"
    src_engine = create_engine_for_path(src_path)
    init_db(src_engine)
    src_repo = BrainRepository(src_engine)
    sess = src_repo.create_session(project, "agent-a")
    evt = src_repo.append_event(
        project_path=project,
        session_id=sess.id or 0,
        type=EventType.GOAL_SET.value,
        source="test",
        payload={"goal": "keep integrity"},
    )
    expected_hash = evt.integrity_hash
    expected_meta = evt.meta_json
    assert expected_hash is not None and expected_meta is not None
    src_repo.close()

    dst_path = tmp_path / "dst.db"
    dst_engine = create_engine_for_path(dst_path)
    init_db(dst_engine)
    try:
        repairer = HistoryRepairer(dst_engine, project_path=str(project.resolve()), target_path=dst_path)
        merged = repairer._merge_sources([src_path])
        assert merged["events"] == 1
        with open_session(dst_engine) as db:
            copied = db.get(Event, evt.id)
        assert copied is not None
        assert copied.integrity_hash == expected_hash
        assert copied.meta_json == expected_meta
    finally:
        dst_engine.dispose()


def test_export_and_import_project_jsonl_roundtrip_and_dedup(tmp_path: Path) -> None:
    src_proj = tmp_path / "src_proj"
    dst_proj = tmp_path / "dst_proj"
    src_proj.mkdir()
    dst_proj.mkdir()

    src_repo = _make_repo(tmp_path, "export_src.db")
    dst_repo = _make_repo(tmp_path, "import_dst.db")
    jsonl_path = tmp_path / "project_export.jsonl"
    try:
        sess = src_repo.create_session(src_proj, "exporter")
        e1 = src_repo.append_event(
            project_path=src_proj,
            session_id=sess.id or 0,
            type="goal_set",
            source="test",
            payload={"goal": "Port project cleanly"},
        )
        e2 = src_repo.append_event(
            project_path=src_proj,
            session_id=sess.id or 0,
            type="task_started",
            source="test",
            file_path="src/app.py",
            caused_by=e1.id,
            payload={"task": "migrate"},
        )
        mem = src_repo.memories.create_memory(
            src_proj,
            kind="decision",
            title="Portable JSONL schema",
            content="Include record_type discriminator for events and memories",
            files=["src/allbrain/storage/history_repair.py"],
        )

        exported = export_project_jsonl(src_repo.engine, src_proj, jsonl_path)
        assert exported["exported_sessions"] == 1
        assert exported["exported_events"] == 2
        assert exported["exported_memories"] == 1

        lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        record_types = {line["record_type"] for line in lines}
        assert record_types == {"session", "event", "memory"}

        # Import into remapped target_project_path
        first_import = import_project_jsonl(dst_repo.engine, jsonl_path, dst_proj)
        assert first_import["imported_sessions"] == 1
        assert first_import["imported_events"] == 2
        assert first_import["skipped_events"] == 0
        assert first_import["imported_memories"] == 1
        assert first_import["skipped_memories"] == 0

        # Idempotent re-import skips duplicates
        second_import = import_project_jsonl(dst_repo.engine, jsonl_path, dst_proj)
        assert second_import["imported_events"] == 0
        assert second_import["skipped_events"] == 2
        assert second_import["imported_memories"] == 0
        assert second_import["skipped_memories"] == 1

        # Integrity hash & meta preserved and chain verifies cleanly
        assert dst_repo.verify_integrity(dst_proj) == {
            "ok": True,
            "total_events": 2,
            "mismatches": [],
            "row_mismatches": [],
            "unhashed_events": 0,
            "unsealed_events": 0,
        }
        with open_session(dst_repo.engine) as db:
            imported_e2 = db.get(Event, e2.id)
            imported_mem = db.get(MemoryRecord, mem["id"])
        assert imported_e2 is not None
        assert imported_e2.integrity_hash == e2.integrity_hash
        assert imported_e2.meta_json == e2.meta_json
        assert imported_mem is not None

        # Imported memory is immediately searchable via FTS5 under dst_proj
        found = dst_repo.memories.search_memories(dst_proj, "discriminator history_repair.py")
        assert [item["id"] for item in found] == [mem["id"]]
    finally:
        src_repo.close()
        dst_repo.close()
