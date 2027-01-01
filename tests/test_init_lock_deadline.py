"""The cross-process init lock honours the caller's deadline instead of blocking for seconds."""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

from allbrain.storage.database import _serialize_db_init

_HOLDER = """
import os, sys, time
path = sys.argv[1]
hold = float(sys.argv[2])
fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
if os.name == "nt":
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX)
print("LOCKED", flush=True)
time.sleep(hold)
if os.name == "nt":
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
"""


@contextlib.contextmanager
def _lock_holder(lock_path: Path, hold: float = 30.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock_path), str(hold)], stdout=subprocess.PIPE, text=True
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"
        yield
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_init_lock_wait_returns_at_the_deadline(tmp_path: Path) -> None:
    db_path = tmp_path / "deadline.db"
    with _lock_holder(Path(f"{db_path}.init-lock")):
        started = time.monotonic()
        with pytest.raises(OSError):
            with _serialize_db_init(db_path, wait_seconds=0.5):
                pass
        elapsed = time.monotonic() - started
    assert 0.3 <= elapsed < 3.0


def test_init_lock_without_deadline_still_waits_for_the_holder(tmp_path: Path) -> None:
    db_path = tmp_path / "no-deadline.db"
    with _lock_holder(Path(f"{db_path}.init-lock"), hold=0.4):
        entered = False
        with _serialize_db_init(db_path):
            entered = True
    assert entered
