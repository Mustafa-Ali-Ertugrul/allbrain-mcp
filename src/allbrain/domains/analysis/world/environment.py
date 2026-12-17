from __future__ import annotations

import os
import socket
import subprocess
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
    return subprocess.run(  # noqa: S603
        ["git", *_GIT_CONFIG_OVERRIDES, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=2,
        check=False,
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
