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
from datetime import timedelta
from pathlib import Path
from typing import Any

import psutil
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HARNESS_VERSION = "1.0.0"
RESULT_SCHEMA_VERSION = "1.0.0"
MCP_SDK_VERSION = "1.28.1"
DATABASE_SCHEMA_REVISION = "0004_integrity_meta_columns"
EVENT_PAYLOAD_SCHEMA_VERSION = 1


def source_manifest(root: Path, script: Path) -> dict[str, str]:
    paths = set((root / "src" / "allbrain").rglob("*.py"))
    paths.update((script, root / "pyproject.toml", root / "uv.lock"))
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths) if path.is_file()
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
        "ok": bool(rows) and not invalid_hash_ids and not invalid_version_ids
        and chain["ok"] and chain["total_events"] == len(rows),
        "total_events": len(rows), "invalid_hash_event_ids": invalid_hash_ids,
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
        for name, quantile in (("p50_s", .5), ("p95_s", .95), ("p99_s", .99))
    }


def validate_readback(
    expected: dict[int, dict[str, Any]], seen: list[dict[str, Any]], requested: int,
) -> dict[str, Any]:
    ids = [event["id"] for event in seen]
    actual_ids = set(ids)
    expected_ids = set(expected)
    fields = ("project_id", "session_id", "agent_id", "source", "type")
    payload_exact = all(
        event["id"] in expected and event.get("payload") == expected[event["id"]].get("payload")
        for event in seen
    )
    attribution_exact = all(
        event["id"] in expected
        and all(event.get(key) == expected[event["id"]].get(key) for key in fields)
        for event in seen
    )
    return {
        "read_count": len(ids), "unique_read_count": len(actual_ids),
        "missing_ids": sorted(expected_ids - actual_ids), "unexpected_ids": sorted(actual_ids - expected_ids),
        "duplicate_read_count": len(ids) - len(actual_ids),
        "payload_exact": payload_exact, "attribution_exact": attribution_exact,
        "passed": len(expected) == requested == len(ids) == len(actual_ids)
        and actual_ids == expected_ids and payload_exact and attribution_exact,
    }


def process_evidence(agent: str, db: Path) -> dict[str, Any]:
    matches = []
    for process in psutil.Process().children(recursive=True):
        try:
            command = process.cmdline()
            if (
                "allbrain.cli.main" in command and "start" in command
                and "--agent" in command and command[command.index("--agent") + 1] == agent
                and "--db-path" in command and command[command.index("--db-path") + 1] == str(db)
                and process.is_running()
            ):
                matches.append({"pid": process.pid, "parent_pid": process.ppid(),
                                "command": command, "created_at": process.create_time()})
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
        **os.environ, "PYTHONIOENCODING": "utf-8", "ALLBRAIN_MEMORY_BACKEND": "lexical",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    }
    env.pop("ALLBRAIN_DATABASE_URL", None)
    release = asyncio.Event()
    finished = asyncio.Event()
    ready: asyncio.Queue[int] = asyncio.Queue()
    completed: asyncio.Queue[int] = asyncio.Queue()
    workers: list[dict[str, Any]] = []
    sessions: dict[int, ClientSession] = {}
    expected: dict[int, dict[str, Any]] = {}
    latencies: list[float] = []
    errors: list[dict[str, Any]] = []
    report.update({"workers": workers, "errors": errors, "project": str(project), "database": str(db)})

    async def worker(index: int) -> None:
        agent = f"multiprocess-stress-{index}"
        source = agent
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "allbrain.cli.main", "start", "--project", str(project),
                  "--agent", agent, "--db-path", str(db)],
            env=env, cwd=project,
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
                worker_latencies: list[float] = []

                async def save(start: int) -> None:
                    items = [
                        {"type": "task_started", "source": source, "agent_id": agent,
                         "payload": {"worker": index, "index": i, "blob": "x" * args.payload_bytes}}
                        for i in range(start, min(start + args.batch_size, args.events))
                    ]
                    async with semaphore:
                        state["calls"] += 1
                        started = time.perf_counter()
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
                        except Exception as exc:
                            errors.append({"worker": index, "index": start, "error": str(exc)})
                        finally:
                            duration = time.perf_counter() - started
                            latencies.append(duration)
                            worker_latencies.append(duration)

                await asyncio.gather(*(save(start) for start in range(0, args.events, args.batch_size)))
                state.update(latency_summary(worker_latencies))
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
        report.update({
            "elapsed_s": elapsed, "success": len(expected), "throughput_per_s": len(expected) / elapsed,
            "latency_unit": "MCP write call (batch latency when batch-size > 1)", **latency_summary(latencies),
        })
        requested = args.processes * args.events
        readback = validate_readback(expected, await read_events(sessions[0], requested), requested)
        report["readback"] = readback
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
    report.update({
        "sqlite_integrity": integrity, "hash_chain": chain, "stored_task_events": stored,
        "session_attribution_exact": session_attribution,
        "passed": not errors and readback["passed"] and integrity == ["ok"]
        and chain["ok"] and chain["total_events"] >= requested and stored == requested
        and session_attribution and len({worker.get("session_id") for worker in workers}) == args.processes,
    })
    return report


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    require_sdk_version()
    root = Path(tempfile.mkdtemp(prefix="allbrain-multiprocess-", dir=args.output.resolve().parent))
    script = Path(__file__).resolve()
    source_root = script.parents[1]
    report: dict[str, Any] = {
        "harness_version": HARNESS_VERSION, "result_schema_version": RESULT_SCHEMA_VERSION,
        "mcp_sdk_version": MCP_SDK_VERSION, "expected_database_schema_revision": DATABASE_SCHEMA_REVISION,
        "expected_event_payload_schema_version": EVENT_PAYLOAD_SCHEMA_VERSION,
        "processes": args.processes, "events_per_process": args.events,
        "requested_events": args.processes * args.events, "concurrency_per_process": args.concurrency,
        "batch_size": args.batch_size, "payload_bytes": args.payload_bytes, "timeout_s": args.timeout,
        "retries": 0, "startup_excluded": True, "artifact_directory": str(root),
        "scope": "Observed bounded workload only; not a capacity ceiling", "passed": False,
        "environment": {
            "platform": platform.platform(), "python": platform.python_version(),
            "logical_cpus": os.cpu_count(), "cpu_percent_snapshot": psutil.cpu_percent(interval=None),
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
        key: value for key, value in report.items()
        if key not in {"source_sha256_start", "source_sha256_end", "errors"}
    }
    summary["error_count"] = len(report.get("errors", []))
    summary["first_errors"] = report.get("errors", [])[:3]
    print(json.dumps(summary, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
