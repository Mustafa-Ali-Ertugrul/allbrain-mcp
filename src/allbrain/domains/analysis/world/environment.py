from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import psutil
from pydantic import ConfigDict

from allbrain.domains.analysis.world.models import SimulationResult, WorldState
from allbrain.domains.memory.gitbrain.parser import safe_git_env

SimulationResult.model_config = ConfigDict(extra="ignore")
SimulationResult.model_rebuild(force=True)

_GIT_CONFIG_OVERRIDES: tuple[str, ...] = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.preloadindex=false",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "protocol.file.allow=never",
    "-c",
    "filter.lfs.required=false",
    "-c",
    "filter.lfs.smudge=",
    "-c",
    "filter.lfs.clean=",
)

# Watchdog deadline for a git subprocess.  ``proc.wait(timeout=...)`` does not
# reliably interrupt on Windows, so a watchdog timer kills the process after
# this deadline and the un-timed ``proc.wait()`` returns once the process is
# dead.
_GIT_COMMAND_TIMEOUT_S = 2.0


def _safe_git_command(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = safe_git_env()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
    )
    import tempfile

    out_path = err_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".out", delete=False) as out_f:
            out_path = out_f.name
        with tempfile.NamedTemporaryFile(mode="w+", suffix=".err", delete=False) as err_f:
            err_path = err_f.name
        with open(out_path, "r+") as out, open(err_path, "r+") as errf:
            proc = subprocess.Popen(  # noqa: S603
                ["git", *_GIT_CONFIG_OVERRIDES, *args],
                cwd=str(cwd),
                env=env,
                stdout=out,
                stderr=errf,
                text=True,
            )

            # ``proc.wait(timeout=...)`` does not reliably interrupt on Windows,
            # so a watchdog timer kills the process after the deadline.
            def _kill_watchdog() -> None:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()

            watchdog = threading.Timer(_GIT_COMMAND_TIMEOUT_S, _kill_watchdog)
            watchdog.start()
            try:
                return_code = proc.wait()
            finally:
                watchdog.cancel()
        stdout = Path(out_path).read_text(encoding="utf-8", errors="replace")
        stderr = Path(err_path).read_text(encoding="utf-8", errors="replace")
    finally:
        for path in (out_path, err_path):
            if path is not None:
                with contextlib.suppress(OSError):
                    Path(path).unlink()
    return subprocess.CompletedProcess(
        args=list(args), returncode=return_code, stdout=stdout or "", stderr=stderr or ""
    )


def _git_state(project_path: str | None = None) -> dict[str, str]:
    """Return git branch and dirty status scoped to project_path, or empty dict if not a repo."""
    try:
        target = Path(project_path).resolve() if project_path else Path(os.getcwd()).resolve()
        if not target.is_dir() or not (target / ".git").exists():
            return {}
        branch_proc = _safe_git_command(target, "symbolic-ref", "--quiet", "--short", "HEAD")
        if branch_proc.returncode == 0 and branch_proc.stdout.strip():
            branch = branch_proc.stdout.strip()
        else:
            head_proc = _safe_git_command(target, "rev-parse", "--verify", "--quiet", "HEAD")
            if head_proc.returncode != 0:
                return {}
            branch = "detached"
        status_proc = _safe_git_command(target, "status", "--porcelain")
        if status_proc.returncode != 0:
            return {}
        dirty = bool(status_proc.stdout.strip())
        return {"git_branch": branch, "git_dirty": str(dirty)}
    except Exception:
        return {}


def _disk_available(project_path: str | None = None) -> bool:
    """Return True if the project/working directory disk has >100 MB free."""
    try:
        target = project_path or os.getcwd()
        usage = psutil.disk_usage(target)
        return usage.free > 100 * 1024 * 1024
    except Exception:
        return True


def _internet_reachable() -> bool:
    """Quick check: can we connect to a well-known host using a per-socket timeout?"""
    try:
        with socket.create_connection(("github.com", 443), timeout=2):
            return True
    except Exception:
        return False


class EnvironmentTracker:
    def __init__(self, project_path: str | None = None) -> None:
        self.project_path = project_path

    def capture(self, project_path: str | None = None) -> WorldState:
        resolved_path = project_path if project_path is not None else self.project_path
        target_dir = resolved_path or os.getcwd()
        mem = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=0.0)
        try:
            disk_percent = round(psutil.disk_usage(target_dir).percent, 2)
        except Exception:
            disk_percent = 0.0

        return WorldState(
            timestamp=datetime.now(UTC),
            system_state={
                "cpu_usage": round(cpu, 2),
                "memory_usage": round(mem.percent, 2),
                "memory_available_mb": round(mem.available / (1024 * 1024), 1),
                "disk_usage": disk_percent,
            },
            environment_state=_git_state(resolved_path),
            resources={
                "internet": _internet_reachable(),
                "disk_available": _disk_available(resolved_path),
            },
        )
