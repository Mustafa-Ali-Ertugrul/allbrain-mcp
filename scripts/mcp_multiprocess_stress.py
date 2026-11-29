from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HARNESS_VERSION = "1.1.0"
RESULT_SCHEMA_VERSION = "1.1.0"
MCP_SDK_VERSION = "1.28.1"
DATABASE_SCHEMA_REVISION = "0004_integrity_meta_columns"
EVENT_PAYLOAD_SCHEMA_VERSION = 1
HEARTBEAT_INTERVAL_SECONDS = 30
STDERR_FAILURE_PATTERNS = (
    "Session heartbeat failed",
    "database is locked",
    "OperationalError",
    "DatabaseError",
    "Traceback (most recent call last)",
)


def source_manifest(root: Path, script: Path) -> dict[str, str]:
    paths = set((root / "src" / "allbrain").rglob("*.py"))
    paths.update((script, root / "pyproject.toml", root / "uv.lock"))
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
        if path.is_file()
    }


def verify_fresh_database(connection: sqlite3.Connection, repository: Any, project: Path) -> dict[str, Any]:
    rows = connection.execute("SELECT id, payload_json, payload_version FROM event ORDER BY id").fetchall()
    invalid_hash_ids = []
    invalid_version_ids = []
    versions = set()
    for event_id, raw, version in rows:
        versions.add(version)
        if version != EVENT_PAYLOAD_SCHEMA_VERSION:
            invalid_version_ids.append(event_id)
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            payload = None
        meta = payload.get("_meta") if isinstance(payload, dict) else None
        digest = meta.get("integrity_hash") if isinstance(meta, dict) else None
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            invalid_hash_ids.append(event_id)
    chain = repository.verify_integrity(project)
    return {
        "ok": bool(rows)
        and not invalid_hash_ids
        and not invalid_version_ids
        and chain["ok"]
        and chain["total_events"] == len(rows),
        "total_events": len(rows),
        "invalid_hash_event_ids": invalid_hash_ids,
        "expected_payload_schema_version": EVENT_PAYLOAD_SCHEMA_VERSION,
        "payload_schema_versions": sorted(versions, key=lambda value: (value is not None, str(value))),
        "invalid_payload_version_event_ids": invalid_version_ids,
        "repository_verification": chain,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bounded isolated multiprocess MCP write verification")
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--events", type=int, default=250, help="Events per server process")
    parser.add_argument("--concurrency", type=int, default=4, help="In-flight calls per server")
    parser.add_argument("--payload-bytes", type=int, default=32, help="ASCII blob bytes per event")
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument(
        "--heartbeat-wait",
        type=float,
        default=90,
        help="Seconds allowed for every session heartbeat to prove one tick (minimum 30)",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    total = args.processes * args.events
    if not (
        4 <= args.processes <= 16
        and 100 <= args.events <= 10000
        and 1000 <= total <= 20000
        and 1 <= args.concurrency <= 16
        and 1 <= args.payload_bytes <= 200000
        and total * args.payload_bytes <= 50_000_000
        and 1 <= args.batch_size <= 100
        and args.batch_size * (args.payload_bytes + 1024) <= 1_000_000
        and math.isfinite(args.timeout)
        and 0 < args.timeout <= 3600
        and math.isfinite(args.heartbeat_wait)
        and HEARTBEAT_INTERVAL_SECONDS <= args.heartbeat_wait <= 600
    ):
        parser.error("dimensions outside safe bounds or fewer than 1000 total events")
    return args


def require_sdk_version() -> str:
    actual = importlib.metadata.version("mcp")
    if actual != MCP_SDK_VERSION:
        raise RuntimeError(f"MCP SDK must be {MCP_SDK_VERSION}, found {actual}")
    return actual


def unpack(result: Any) -> dict[str, Any]:
    if result.isError:
        raise RuntimeError(str(result.content))
    data = result.structuredContent
    if data is None:
        data = json.loads(next(block.text for block in result.content if block.type == "text"))
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise RuntimeError(f"Invalid or failed tool result: {data}")
    return data


def latency_summary(values: list[float]) -> dict[str, float | None]:
    ordered = sorted(values)
    return {
        name: ordered[max(0, math.ceil(len(ordered) * quantile) - 1)] if ordered else None
        for name, quantile in (("p50_s", 0.5), ("p95_s", 0.95), ("p99_s", 0.99))
    }


def scan_stderr(path: Path) -> dict[str, Any]:
    """Detect background failures that the task readback gate cannot see."""
    if not path.is_file():
        return {
            "present": False,
            "counts": {},
            "matched_lines": [],
            "line_count": 0,
            "passed": False,
            "reason": "stderr log missing",
        }
    text = path.read_text(encoding="utf-8", errors="replace")
    counts = {pattern: text.count(pattern) for pattern in STDERR_FAILURE_PATTERNS}
    matched = [
        line.strip() for line in text.splitlines() if any(pattern in line for pattern in STDERR_FAILURE_PATTERNS)
    ]
    return {
        "present": True,
        "counts": {name: count for name, count in counts.items() if count},
        "matched_lines": matched[:20],
        "line_count": len(text.splitlines()),
        "passed": not any(counts.values()),
    }


def parse_stored_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def heartbeat_advanced(started_at: Any, last_heartbeat_at: Any) -> bool:
    started = parse_stored_timestamp(started_at)
    heartbeat = parse_stored_timestamp(last_heartbeat_at)
    if started is None or heartbeat is None:
        return False
    if started.tzinfo is not None:
        started = started.replace(tzinfo=None)
    if heartbeat.tzinfo is not None:
        heartbeat = heartbeat.replace(tzinfo=None)
    return heartbeat > started


def heartbeat_gap_s(started_at: Any, last_heartbeat_at: Any) -> float | None:
    started = parse_stored_timestamp(started_at)
    heartbeat = parse_stored_timestamp(last_heartbeat_at)
    if started is None or heartbeat is None:
        return None
    if started.tzinfo is not None:
        started = started.replace(tzinfo=None)
    if heartbeat.tzinfo is not None:
        heartbeat = heartbeat.replace(tzinfo=None)
    return (heartbeat - started).total_seconds()


def heartbeat_verified(started_at: Any, last_heartbeat_at: Any) -> bool:
    """A session creation timestamp alone cannot prove the heartbeat loop ran.

    ``create_session`` seeds ``last_heartbeat_at`` alongside ``started_at``, so
    a mere ``last > started`` is satisfied before the first tick.  Requiring a
    heartbeat interval of movement proves at least one loop iteration wrote a
    fresh value.  The one-second slack absorbs storage timestamp granularity;
    anything shorter is a seeded value, not a tick.
    """
    gap = heartbeat_gap_s(started_at, last_heartbeat_at)
    if gap is None:
        return False
    return heartbeat_advanced(started_at, last_heartbeat_at) and gap >= HEARTBEAT_INTERVAL_SECONDS - 1


def heartbeat_fresh(last_heartbeat_at: Any, read_at: Any) -> bool:
    """A single early tick is not enough: the value must be recent when read.

    Without this, a session that ticked once and whose loop then died silently
    would still look healthy on a long run.  One and a half intervals of slack
    covers scheduling jitter between ticks.
    """
    heartbeat = parse_stored_timestamp(last_heartbeat_at)
    observed = parse_stored_timestamp(read_at)
    if heartbeat is None or observed is None:
        return False
    if heartbeat.tzinfo is not None:
        heartbeat = heartbeat.replace(tzinfo=None)
    if observed.tzinfo is not None:
        observed = observed.replace(tzinfo=None)
    age = (observed - heartbeat).total_seconds()
    return -1 <= age <= HEARTBEAT_INTERVAL_SECONDS * 1.5


def assess_background_health(
    stderr_paths: dict[int, Path],
    heartbeats: dict[int, dict[str, Any]],
    *,
    observation_window_s: float,
    minimum_window_s: float = float(HEARTBEAT_INTERVAL_SECONDS),
    read_error: str | None = None,
    heartbeat_checked: bool = True,
) -> dict[str, Any]:
    """Judge server health separately from task readback correctness.

    A run that completes its writes proves nothing about the heartbeat or
    cleanup loops: the authoritative 1.0.0 run passed readback while two
    servers logged ``Session heartbeat failed`` / ``database is locked``.

    Tick evidence comes from the stored session timestamps: ``last_heartbeat_at``
    must sit at least one interval past ``started_at`` (only a completed
    ``_heartbeat_loop`` iteration can produce that) and must still be within one
    and a half intervals of the moment it was read (so a loop that ticked once
    and then died is caught).  ``observation_window_s`` is reported for context,
    and a session must still be ``active`` because ``close_session`` and
    ``reconcile_stale_sessions`` set ``last_heartbeat_at = ended_at`` — a closed
    or reconciled row can show a large gap with no successful tick.
    """
    stderr = {worker: scan_stderr(path) for worker, path in sorted(stderr_paths.items())}
    stderr_present = bool(stderr) and all(report["present"] for report in stderr.values())
    stderr_clean = stderr_present and all(report["passed"] for report in stderr.values())
    statuses = {worker: evidence.get("status") for worker, evidence in sorted(heartbeats.items())}
    active = {worker: status == "active" for worker, status in statuses.items()}
    advanced = {
        worker: active[worker] and heartbeat_verified(evidence.get("started_at"), evidence.get("last_heartbeat_at"))
        for worker, evidence in sorted(heartbeats.items())
    }
    fresh = {
        worker: active[worker] and heartbeat_fresh(evidence.get("last_heartbeat_at"), evidence.get("read_at"))
        for worker, evidence in sorted(heartbeats.items())
    }
    gaps = {
        worker: heartbeat_gap_s(evidence.get("started_at"), evidence.get("last_heartbeat_at"))
        for worker, evidence in sorted(heartbeats.items())
    }
    all_advanced = bool(advanced) and all(advanced.values()) and all(fresh.values())
    if not stderr_present:
        status = "stderr_missing"
    elif not stderr_clean:
        status = "background_errors"
    elif read_error is not None:
        status = "heartbeat_unreadable"
    elif not heartbeat_checked:
        status = "heartbeat_unobserved"
    elif not all_advanced:
        status = "heartbeat_not_advanced"
    else:
        status = "healthy"
    return {
        "status": status,
        "observed_window_s": observation_window_s,
        "minimum_window_s": minimum_window_s,
        "observation_window_meets_minimum": observation_window_s >= minimum_window_s,
        "read_error": read_error,
        "heartbeat_checked": heartbeat_checked,
        "stderr": stderr,
        "heartbeat_status": statuses,
        "heartbeat_advanced": advanced,
        "heartbeat_fresh": fresh,
        "heartbeat_gap_s": gaps,
        "gate_applied": True,
        "passed": status == "healthy",
    }


def heartbeat_evidence_complete(heartbeats: dict[int, dict[str, Any]]) -> bool:
    return bool(heartbeats) and all(
        evidence.get("status") == "active"
        and heartbeat_verified(evidence.get("started_at"), evidence.get("last_heartbeat_at"))
        and heartbeat_fresh(evidence.get("last_heartbeat_at"), evidence.get("read_at"))
        for evidence in heartbeats.values()
    )


def read_session_heartbeats(db: Path, workers: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    read_at = datetime.now(UTC).isoformat()
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        rows = connection.execute("SELECT id, started_at, last_heartbeat_at, status FROM session").fetchall()
    by_id = {row[0]: row for row in rows}
    evidence: dict[int, dict[str, Any]] = {}
    for worker in workers:
        row = by_id.get(worker.get("session_id"))
        evidence[worker["worker"]] = {
            "session_id": worker.get("session_id"),
            "started_at": row[1] if row else None,
            "last_heartbeat_at": row[2] if row else None,
            "status": row[3] if row else None,
            "read_at": read_at,
        }
    return evidence


def validate_readback(
    expected: dict[int, dict[str, Any]],
    seen: list[dict[str, Any]],
    requested: int,
) -> dict[str, Any]:
    ids = [event["id"] for event in seen]
    actual_ids = set(ids)
    expected_ids = set(expected)
    fields = ("project_id", "session_id", "agent_id", "source", "type")
    payload_exact = all(
        event["id"] in expected and event.get("payload") == expected[event["id"]].get("payload") for event in seen
    )
    attribution_exact = all(
        event["id"] in expected and all(event.get(key) == expected[event["id"]].get(key) for key in fields)
        for event in seen
    )
    return {
        "read_count": len(ids),
        "unique_read_count": len(actual_ids),
        "missing_ids": sorted(expected_ids - actual_ids),
        "unexpected_ids": sorted(actual_ids - expected_ids),
        "duplicate_read_count": len(ids) - len(actual_ids),
        "payload_exact": payload_exact,
        "attribution_exact": attribution_exact,
        "passed": len(expected) == requested == len(ids) == len(actual_ids)
        and actual_ids == expected_ids
        and payload_exact
        and attribution_exact,
    }


def process_evidence(agent: str, db: Path) -> dict[str, Any]:
    matches = []
    for process in psutil.Process().children(recursive=True):
        try:
            command = process.cmdline()
            if (
                "allbrain.cli.main" in command
                and "start" in command
                and "--agent" in command
                and command[command.index("--agent") + 1] == agent
                and "--db-path" in command
                and command[command.index("--db-path") + 1] == str(db)
                and process.is_running()
            ):
                matches.append(
                    {
                        "pid": process.pid,
                        "parent_pid": process.ppid(),
                        "command": command,
                        "created_at": process.create_time(),
                    }
                )
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    parents = {match["parent_pid"] for match in matches}
    servers = [match for match in matches if match["pid"] not in parents]
    if len(servers) != 1:
        raise RuntimeError(f"Expected one live MCP server process for {agent}; found {len(servers)}")
    evidence = servers[0]
    evidence["launcher_pids"] = [match["pid"] for match in matches if match is not evidence]
    return evidence


async def read_events(session: ClientSession, requested: int) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    cursor = None
    cursors: set[str] = set()
    for _ in range(requested + 1):
        arguments: dict[str, Any] = {"type": "task_started", "order": "asc", "limit": 100}
        if cursor is not None:
            arguments["cursor"] = cursor
        page = unpack(await session.call_tool("list_events", arguments))["data"]
        seen.extend(page["events"])
        if not page["has_more"]:
            return seen
        cursor = page["next_cursor"]
        if not cursor or cursor in cursors:
            raise RuntimeError("Pagination failed to advance")
        cursors.add(cursor)
    raise RuntimeError("Pagination exceeded bounded page count")


async def run(args: argparse.Namespace, root: Path, report: dict[str, Any]) -> dict[str, Any]:
    from allbrain.storage.database import create_engine_for_path, init_db
    from allbrain.storage.repository import BrainRepository

    db = root / "stress.db"
    project = root / "project"
    project.mkdir()
    engine = create_engine_for_path(db)
    try:
        init_db(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    report["database_schema_revision"] = revision
    if revision != DATABASE_SCHEMA_REVISION:
        raise RuntimeError(f"Database schema must be {DATABASE_SCHEMA_REVISION}, found {revision}")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "ALLBRAIN_MEMORY_BACKEND": "lexical",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }
    env.pop("ALLBRAIN_DATABASE_URL", None)
    release = asyncio.Event()
    finished = asyncio.Event()
    ready: asyncio.Queue[int] = asyncio.Queue()
    completed: asyncio.Queue[int] = asyncio.Queue()
    workers: list[dict[str, Any]] = []
    sessions: dict[int, ClientSession] = {}
    expected: dict[int, dict[str, Any]] = {}
    latency_samples: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    run_started = time.perf_counter()
    report.update(
        {
            "workers": workers,
            "errors": errors,
            "project": str(project),
            "database": str(db),
            "latency_samples": latency_samples,
        }
    )

    async def worker(index: int) -> None:
        agent = f"multiprocess-stress-{index}"
        source = agent
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "allbrain.cli.main",
                "start",
                "--project",
                str(project),
                "--agent",
                agent,
                "--db-path",
                str(db),
            ],
            env=env,
            cwd=project,
        )
        state: dict[str, Any] = {"worker": index, "agent": agent, "success": 0, "calls": 0}
        workers.append(state)
        with (root / f"stderr-{index}.log").open("w", encoding="utf-8") as errlog:
            async with (
                stdio_client(params, errlog=errlog) as streams,
                ClientSession(*streams, read_timeout_seconds=timedelta(seconds=min(60, args.timeout))) as session,
            ):
                initialized = await session.initialize()
                tools = await session.list_tools()
                names = {tool.name for tool in tools.tools}
                if not {"save_event", "list_events"}.issubset(names):
                    raise RuntimeError("Required tools missing")
                if args.batch_size > 1 and "save_events" not in names:
                    raise RuntimeError("save_events tool required for batch mode")
                state.update(process_evidence(agent, db))
                state["server_info"] = initialized.serverInfo.model_dump()
                sessions[index] = session
                await ready.put(index)
                await release.wait()
                state["first_write_offset_s"] = time.perf_counter() - report["write_start_perf_counter"]
                semaphore = asyncio.Semaphore(args.concurrency)

                async def save(start: int) -> None:
                    items = [
                        {
                            "type": "task_started",
                            "source": source,
                            "agent_id": agent,
                            "payload": {"worker": index, "index": i, "blob": "x" * args.payload_bytes},
                        }
                        for i in range(start, min(start + args.batch_size, args.events))
                    ]
                    async with semaphore:
                        state["calls"] += 1
                        call_index = state["calls"]
                        started = time.perf_counter()
                        ok = False
                        try:
                            tool = "save_event" if args.batch_size == 1 else "save_events"
                            arguments = items[0] if args.batch_size == 1 else {"events": items}
                            data = unpack(await session.call_tool(tool, arguments))["data"]
                            saved = [data] if args.batch_size == 1 else data["events"]
                            if len(saved) != len(items):
                                raise RuntimeError("Write response count mismatch")
                            for event, item in zip(saved, items, strict=True):
                                if event["id"] in expected:
                                    raise RuntimeError("Duplicate acknowledged event ID")
                                if any(event.get(key) != value for key, value in item.items()):
                                    raise RuntimeError("Write response payload or attribution mismatch")
                                session_id = state.setdefault("session_id", event["session_id"])
                                project_id = state.setdefault("project_id", event["project_id"])
                                if not session_id or event["session_id"] != session_id:
                                    raise RuntimeError("Write response session attribution mismatch")
                                if not project_id or event["project_id"] != project_id:
                                    raise RuntimeError("Write response project attribution mismatch")
                                expected[event["id"]] = event
                                state["success"] += 1
                            ok = True
                        except Exception as exc:
                            errors.append({"worker": index, "index": start, "error": str(exc)})
                        finally:
                            duration = time.perf_counter() - started
                            latency_samples.append(
                                {
                                    "worker": index,
                                    "call": call_index,
                                    "events": len(items),
                                    "ok": ok,
                                    "duration_s": round(duration, 6),
                                }
                            )

                await asyncio.gather(*(save(start) for start in range(0, args.events, args.batch_size)))
                state.update(
                    latency_summary([sample["duration_s"] for sample in latency_samples if sample["worker"] == index])
                )
                state["last_write_offset_s"] = time.perf_counter() - report["write_start_perf_counter"]
                await completed.put(index)
                await finished.wait()

    async with asyncio.TaskGroup() as group:
        for index in range(args.processes):
            group.create_task(worker(index))
            await ready.get()
        pids = [worker["pid"] for worker in workers]
        if len(set(pids)) != args.processes:
            raise RuntimeError("Server PIDs are not independent")
        report["barrier_ready_processes"] = len(workers)
        report["write_start_perf_counter"] = time.perf_counter()
        release.set()
        for _ in workers:
            await completed.get()
        elapsed = time.perf_counter() - report["write_start_perf_counter"]
        report.update(
            {
                "elapsed_s": elapsed,
                "success": len(expected),
                "throughput_per_s": len(expected) / elapsed,
                "latency_unit": "MCP write call (batch latency when batch-size > 1)",
                **latency_summary([sample["duration_s"] for sample in latency_samples]),
            }
        )
        requested = args.processes * args.events
        readback = validate_readback(expected, await read_events(sessions[0], requested), requested)
        report["readback"] = readback
        heartbeat_evidence: dict[int, dict[str, Any]] = {}
        heartbeat_read_error: str | None = None
        heartbeat_observe_started = time.perf_counter()
        # Keep the observation loop inside the caller's overall timeout budget:
        # it runs under asyncio.wait_for(run(...), timeout=args.timeout).  The
        # reserve also has to cover the tail (integrity, chain verification of
        # every event) and never drops below a slice of the total budget.
        reserve = max(30.0, 0.1 * args.timeout)
        remaining = args.timeout - (time.perf_counter() - run_started) - reserve
        wait_budget = max(0.0, min(args.heartbeat_wait, remaining))
        heartbeat_checked = wait_budget > 0
        deadline = heartbeat_observe_started + wait_budget
        while wait_budget > 0:
            try:
                heartbeat_evidence = read_session_heartbeats(db, workers)
            except Exception as exc:  # pragma: no cover - defensive read path
                heartbeat_read_error = repr(exc)
                break
            if heartbeat_evidence_complete(heartbeat_evidence):
                break
            if time.perf_counter() >= deadline:
                break
            await asyncio.sleep(1.0)
        report["heartbeats"] = heartbeat_evidence
        report["heartbeat_read_error"] = heartbeat_read_error
        report["heartbeat_checked"] = heartbeat_checked
        report["heartbeat_observation_s"] = round(time.perf_counter() - heartbeat_observe_started, 6)
        report["heartbeat_wait_budget_s"] = round(wait_budget, 6)
        finished.set()

    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        session_rows = connection.execute("SELECT id, project_id, agent_name FROM session").fetchall()
        stored = connection.execute("SELECT COUNT(*) FROM event WHERE type='task_started'").fetchone()[0]
    session_agents = {row[0]: (row[1], row[2]) for row in session_rows}
    session_attribution = all(
        session_agents.get(worker.get("session_id")) == (worker.get("project_id"), worker["agent"])
        for worker in workers
    )
    engine = create_engine_for_path(db)
    repository = BrainRepository(engine)
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as connection:
            chain = verify_fresh_database(connection, repository, project)
    finally:
        repository.close()
    background_health = assess_background_health(
        {worker["worker"]: root / f"stderr-{worker['worker']}.log" for worker in workers},
        heartbeat_evidence,
        observation_window_s=float(report.get("heartbeat_observation_s", 0.0)),
        read_error=heartbeat_read_error,
        heartbeat_checked=heartbeat_checked,
    )
    report.update(
        {
            "sqlite_integrity": integrity,
            "hash_chain": chain,
            "stored_task_events": stored,
            "session_attribution_exact": session_attribution,
            "latency_samples_count": len(latency_samples),
            "latency_summary_recomputed_from_samples": latency_summary(
                [sample["duration_s"] for sample in latency_samples]
            ),
            "background_health": background_health,
            "passed": not errors
            and readback["passed"]
            and integrity == ["ok"]
            and chain["ok"]
            and chain["total_events"] >= requested
            and stored == requested
            and session_attribution
            and len({worker.get("session_id") for worker in workers}) == args.processes
            and background_health["passed"],
        }
    )
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    require_sdk_version()
    root = Path(tempfile.mkdtemp(prefix="allbrain-multiprocess-", dir=args.output.resolve().parent))
    script = Path(__file__).resolve()
    source_root = script.parents[1]
    report: dict[str, Any] = {
        "harness_version": HARNESS_VERSION,
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "mcp_sdk_version": MCP_SDK_VERSION,
        "expected_database_schema_revision": DATABASE_SCHEMA_REVISION,
        "expected_event_payload_schema_version": EVENT_PAYLOAD_SCHEMA_VERSION,
        "processes": args.processes,
        "events_per_process": args.events,
        "requested_events": args.processes * args.events,
        "concurrency_per_process": args.concurrency,
        "batch_size": args.batch_size,
        "payload_bytes": args.payload_bytes,
        "timeout_s": args.timeout,
        "heartbeat_wait_s": args.heartbeat_wait,
        "retries": 0,
        "startup_excluded": True,
        "artifact_directory": str(root),
        "scope": "Observed bounded workload only; not a capacity ceiling",
        "passed": False,
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "logical_cpus": os.cpu_count(),
            "cpu_percent_snapshot": psutil.cpu_percent(interval=None),
            "timing_limitations": [
                "Shared host; other semantic benchmarks may contend for CPU",
                "No host isolation, CPU affinity, saturation measurement, or capacity inference",
                "Single measured run per mode; cold caches and run order may affect timing",
                "Server initialization excluded; audit, snapshot checks, SQLite lock waits included",
            ],
        },
        "source_sha256_start": source_manifest(source_root, script),
    }
    try:
        asyncio.run(asyncio.wait_for(run(args, root, report), timeout=args.timeout))
    except Exception as exc:
        report["fatal_error"] = repr(exc)
    report["source_sha256_end"] = source_manifest(source_root, script)
    before, after = report["source_sha256_start"], report["source_sha256_end"]
    report["source_changed_files"] = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    report["source_changed_during_run"] = bool(report["source_changed_files"])
    if report["source_changed_during_run"]:
        report["passed"] = False
    output = json.dumps(report, indent=2)
    (root / "result.json").write_text(output, encoding="utf-8")
    args.output.write_text(output, encoding="utf-8")
    summary = {
        key: value for key, value in report.items() if key not in {"source_sha256_start", "source_sha256_end", "errors"}
    }
    summary["error_count"] = len(report.get("errors", []))
    summary["first_errors"] = report.get("errors", [])[:3]
    print(json.dumps(summary, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
