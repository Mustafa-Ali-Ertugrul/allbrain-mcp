from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import threading
import time
from pathlib import Path


class DbLock:
    """A second SQLite connection holding the writer lock until released or its fallback expires."""

    def __init__(self, db_path: str, *, fallback: float = 3.0) -> None:
        self.db_path = db_path
        self.fallback = fallback
        self.held = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            self.held.set()
            self.release.wait(self.fallback)
            conn.execute("ROLLBACK")
        finally:
            conn.close()
            self.done.set()

    def join(self, timeout: float = 30.0) -> None:
        self.thread.join(timeout)


async def ticker(stop: asyncio.Event, ticks: list[float], ready: asyncio.Event, interval: float = 0.01) -> None:
    ready.set()
    while not stop.is_set():
        await asyncio.sleep(interval)
        ticks.append(time.perf_counter())


def max_gap(points: list[float]) -> float:
    ordered = sorted(points)
    return max((b - a for a, b in zip(ordered, ordered[1:], strict=False)), default=0.0)


def init_git_repo(path: Path, *, dirty_file: bool = False) -> None:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True, capture_output=True)
    tracked = path / "a.txt"
    tracked.write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "a.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"], check=True, capture_output=True)
    if dirty_file:
        tracked.write_text("two\n", encoding="utf-8")
