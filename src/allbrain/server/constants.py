"""Server-level constants for session lifecycle, queue management, and snapshots."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    """Read a whole number of at least *minimum*; a wrong value must neither stop the server nor delete data."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        logger.warning("%s must be a whole number of at least %d; using %d", name, minimum, default)
        return default
    return value


# Session lifecycle
HEARTBEAT_INTERVAL_SECONDS = 30
"""Interval for session heartbeat checks."""

STALE_AFTER_SECONDS = 600
"""Session marked as stale if no heartbeat for this duration.

600 s is 20 heartbeat intervals: long enough to ride out GC pauses, host
sleep and slow disks, short enough that a hard-killed MCP server row is closed
on the next server start in its project.
"""

CLAUDE_HOOK_STALE_AFTER_SECONDS = 1800
"""Claude hook rows are heartbeated by every Claude hook call (Stop, PreToolUse,
PostToolUse, SessionStart). A row with no hook call for this long belongs to a
dead or idle-for-good session; 30 min leaves room for one long tool call."""

SESSION_CLEANUP_INTERVAL_SECONDS = _env_int("ALLBRAIN_SESSION_CLEANUP_INTERVAL_SECONDS", 1800)
"""How often the background cleanup loop runs (default 30 minutes).
Set to ``3600`` (1 hour) for lower-traffic deployments."""

EMPTY_SESSION_TTL_HOURS = _env_int("ALLBRAIN_EMPTY_SESSION_TTL_HOURS", 12)
"""Empty sessions older than this are physically deleted (default 12 hours).
Empty sessions carry no semantic data — a shorter TTL reduces table bloat
without history loss.  Set to ``24``+ for audit-heavy deployments."""

STALE_SESSION_CLOSE_TTL_SECONDS = _env_int("ALLBRAIN_STALE_SESSION_CLOSE_TTL_SECONDS", 604800)
"""Long-stale sessions (status=stale beyond this TTL) are transitioned to closed
by the proactive reaper (default 7 days)."""

# Queue management
DEFAULT_LEASE_TTL_SECONDS = 120
"""Default time-to-live for queue item leases."""

LEASE_RECOVER_BATCH_SIZE = 100
"""Number of expired leases to recover in a single batch."""

LEASE_EXPIRY_GRACE_SECONDS = _env_int("ALLBRAIN_LEASE_EXPIRY_GRACE_SECONDS", 60, minimum=0)
"""Grace buffer before the reaper reclaims an expired lease/lock.

A lease past its TTL is reclaimed only after this buffer has elapsed, so clock
skew or a still-live worker does not lose its lease (and its item) mid-write.
"""

WORKER_LIVENESS_SECONDS = _env_int("ALLBRAIN_WORKER_LIVENESS_SECONDS", 300, minimum=0)
"""A worker with a heartbeat record newer than this is considered live.

Leases of live workers are fenced from reclamation even after expiry; the
heartbeat must go stale before the reaper reclaims the lease.
"""

# Snapshot trigger
DEFAULT_AUTO_SNAPSHOT_THRESHOLD = 50
"""Default snapshot weight threshold before auto-snapshot is triggered.
Lower threshold (50 vs 100) ensures snapshots are created more frequently,
improving observability and reducing snapshot-build latency."""

DEFAULT_SNAPSHOT_CHECK_INTERVAL = _env_int("ALLBRAIN_SNAPSHOT_CHECK_INTERVAL", 10)
"""How often (event count) to evaluate auto-snapshot eligibility.

Independent of ``DEFAULT_AUTO_SNAPSHOT_THRESHOLD`` (weight gate). Override with
``ALLBRAIN_SNAPSHOT_CHECK_INTERVAL``."""

DEFAULT_SNAPSHOT_MIN_INTERVAL_SECONDS = 5.0
"""Minimum delay between automatic snapshots for the same project."""

MIN_SNAPSHOT_EVENT_COUNT = 10
"""Minimum semantic events required before considering snapshot."""
