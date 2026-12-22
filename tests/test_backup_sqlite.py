"""Hygiene tests for ``backup_sqlite``: never overwrite, atomic publish, cleanup."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

import allbrain.storage.history_repair as history_repair_module
from allbrain.storage.history_repair import backup_sqlite

_FIXED_NOW = datetime(2026, 12, 14, 21, 37, 0, tzinfo=UTC)
_FIXED_STAMP = "20261214T213700Z"
_NAME_RE = re.compile(r"^(?P<base>.+)\.bak-(?P<stamp>\d{8}T\d{6}Z)$")


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("allbrain.storage.history_repair.utc_now", lambda: _FIXED_NOW)


def _write_table_db(path: Path) -> None:
    with sqlite3.connect(str(path)) as connection:
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO items (name) VALUES ('keep-me')")
        connection.commit()


def _read_items(path: Path) -> list[tuple[int, str]]:
    with sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True) as connection:
        return connection.execute("SELECT id, name FROM items ORDER BY id").fetchall()


def test_backup_creates_timestamped_copy_and_preserves_rows(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    _write_table_db(source)

    backup = backup_sqlite(source)

    assert backup.name == f"{source.name}.bak-{_FIXED_STAMP}"
    assert backup.parent == source.parent
    assert backup.exists()
    assert _NAME_RE.match(backup.name) is not None
    assert _read_items(backup) == [(1, "keep-me")]
    assert _read_items(source) == [(1, "keep-me")]
    # No stray temporary files remain after a successful backup.
    assert not list(tmp_path.glob(f".{source.name}.bak-*"))
    assert not list(tmp_path.glob(f".{source.name}.bak-*.tmp*"))


def test_backup_captures_committed_wal_rows(tmp_path: Path) -> None:
    source = tmp_path / "wal.db"
    connection = sqlite3.connect(str(source))
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].upper() == "WAL"
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO items (name) VALUES ('in-wal')")
        connection.commit()
        assert Path(f"{source}-wal").exists(), "wal sidecar must be present"
        backup = backup_sqlite(source)
    finally:
        connection.close()

    assert backup.exists()
    assert _read_items(backup) == [(1, "in-wal")]
    # The published copy is in rollback-journal mode: reading it must not
    # create sidecars, and none were published next to it.
    assert not Path(f"{backup}-wal").exists()
    assert not Path(f"{backup}-shm").exists()
    assert not Path(f"{backup}-shm").exists()


def test_backup_never_overwrites_existing_backup(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    _write_table_db(source)

    base = tmp_path / f"{source.name}.bak-{_FIXED_STAMP}"
    base.write_text("sentinel", encoding="utf-8")

    backup = backup_sqlite(source)

    assert backup != base
    assert backup.name == f"{base.name}-1"
    assert backup.exists()
    # The pre-existing backup keeps its original content untouched.
    assert base.read_text(encoding="utf-8") == "sentinel"
    assert _read_items(backup) == [(1, "keep-me")]
    assert base.exists()


def test_backup_same_second_second_call_gets_suffix(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    _write_table_db(source)

    first = backup_sqlite(source)
    second = backup_sqlite(source)

    assert first.name == f"{source.name}.bak-{_FIXED_STAMP}"
    assert second.name == f"{source.name}.bak-{_FIXED_STAMP}-1"
    assert first.exists()
    assert second.exists()
    assert first != second


def test_backup_invalid_source_raises_and_leaves_no_artifacts(tmp_path: Path) -> None:
    source = tmp_path / "not-a-db.db"
    source.write_text("this is not a sqlite database", encoding="utf-8")

    with pytest.raises(sqlite3.DatabaseError):
        backup_sqlite(source)

    assert source.exists()
    assert source.read_text(encoding="utf-8") == "this is not a sqlite database"
    assert not list(tmp_path.glob(f"{source.name}.bak-*"))
    assert not list(tmp_path.glob(f".{source.name}.bak-*"))


def test_backup_publish_failure_removes_temp_and_sidecars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.db"
    _write_table_db(source)

    created: dict[str, Path] = {}
    real_mkstemp = tempfile.mkstemp

    def spy_mkstemp(
        suffix: str | None = None,
        prefix: str | None = None,
        dir: str | Path | None = None,
        text: bool = False,
    ) -> tuple[int, str]:
        fd, name = real_mkstemp(suffix=suffix, prefix=prefix, dir=dir, text=text)
        temp_path = Path(name)
        created["temp"] = temp_path
        Path(f"{temp_path}-wal").write_bytes(b"sidecar-wal")
        Path(f"{temp_path}-shm").write_bytes(b"sidecar-shm")
        return fd, name

    monkeypatch.setattr(history_repair_module.tempfile, "mkstemp", spy_mkstemp)
    monkeypatch.setattr(
        history_repair_module,
        "_create_hard_link",
        lambda *args: (_ for _ in ()).throw(OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        backup_sqlite(source)

    temp_path = created.get("temp")
    assert temp_path is not None
    assert not temp_path.exists()
    assert not Path(f"{temp_path}-wal").exists()
    assert not Path(f"{temp_path}-shm").exists()
    assert not list(tmp_path.glob(f"{source.name}.bak-*"))
    assert not list(tmp_path.glob(f".{source.name}.bak-*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode is not a Windows ACL mechanism")
def test_backup_uses_owner_only_mode_on_posix(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    _write_table_db(source)

    backup = backup_sqlite(source)

    mode = stat.S_IMODE(backup.stat().st_mode)
    assert mode == 0o600, f"expected owner-only 0o600, got {oct(mode)}"
