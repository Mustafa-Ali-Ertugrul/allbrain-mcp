from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def unpack(result, *, allow_error: bool = False):
    if result.isError and not allow_error:
        raise RuntimeError(str(result.content))
    data = getattr(result, "structuredContent", None)
    if data is None:
        data = json.loads(next(block.text for block in result.content if block.type == "text"))
    return data


async def run(args, root):
    db = root / "stress.db"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "ALLBRAIN_MEMORY_BACKEND": "lexical"}
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(root),
            "--agent",
            "bounded-stress",
            "--db-path",
            str(db),
        ],
        env=env,
    )
    latencies = []
    errors = []
    expected = {}
    with (root / "stderr.log").open("w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as streams:
            async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=30)) as session:
                initialized = await session.initialize()
                tools = await session.list_tools()
                gate = asyncio.Semaphore(args.concurrency)

                async def save(i):
                    async with gate:
                        payload = {"i": i, "blob": "x" * (args.payload_bytes if i == 0 else 32)}
                        started = time.perf_counter()
                        try:
                            result = unpack(
                                await session.call_tool(
                                    "save_event",
                                    {
                                        "type": "task_started",
                                        "payload": payload,
                                        "source": "bounded-stress",
                                    },
                                )
                            )
                            if not result.get("ok"):
                                raise RuntimeError(result.get("error"))
                            expected[result["data"]["id"]] = payload
                        except Exception as exc:
                            errors.append({"i": i, "error": str(exc)})
                        finally:
                            latencies.append(time.perf_counter() - started)

                started = time.perf_counter()
                await asyncio.gather(*(save(i) for i in range(args.events)))
                elapsed = time.perf_counter() - started
                invalid_result = await session.call_tool("save_event", {"type": "BOGUS", "payload": {}})
                invalid = unpack(invalid_result, allow_error=True)
                seen = []
                cursor = None
                for _ in range(args.events + 1):
                    arguments = {"type": "task_started", "order": "desc", "limit": 17}
                    if cursor:
                        arguments["cursor"] = cursor
                    page = unpack(await session.call_tool("list_events", arguments))
                    if not page.get("ok"):
                        raise RuntimeError(page.get("error"))
                    seen.extend(page["data"]["events"])
                    if not page["data"]["has_more"]:
                        break
                    cursor = page["data"]["next_cursor"]
                exact = all(
                    event["id"] in expected
                    and all(event["payload"].get(k) == v for k, v in expected[event["id"]].items())
                    for event in seen
                )
    with closing(sqlite3.connect(db)) as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    ordered = sorted(latencies)

    def percentile(p):
        return ordered[max(0, math.ceil(len(ordered) * p) - 1)]

    ids = [event["id"] for event in seen]
    return {
        "harness_version": 1,
        "mcp_sdk_version": importlib.metadata.version("mcp"),
        "server_info": initialized.serverInfo.model_dump(),
        "tools": len(tools.tools),
        "events": args.events,
        "concurrency": args.concurrency,
        "payload_bytes": args.payload_bytes,
        "success": len(expected),
        "errors": errors,
        "elapsed_s": elapsed,
        "throughput_per_s": len(expected) / elapsed,
        "p50_s": percentile(0.5),
        "p95_s": percentile(0.95),
        "p99_s": percentile(0.99),
        "read_count": len(ids),
        "unique_read_count": len(set(ids)),
        "payload_exact": exact,
        "invalid_rejected": invalid.get("ok") is False,
        "invalid_is_error": bool(invalid_result.isError),
        "sqlite_integrity": integrity,
        "passed": len(expected) == args.events
        and set(ids) == set(expected)
        and len(ids) == len(set(ids))
        and exact
        and invalid.get("ok") is False
        and integrity == "ok",
        "payload_sha256": hashlib.sha256(("x" * args.payload_bytes).encode()).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--events", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--payload-bytes", type=int, default=50000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.events <= 10000 or not 1 <= args.concurrency <= 32 or not 1 <= args.payload_bytes <= 200000:
        parser.error("dimensions outside safe bounds")
    directory = tempfile.mkdtemp(prefix="allbrain-bounded-", dir=args.output.parent)
    result = asyncio.run(asyncio.wait_for(run(args, Path(directory)), timeout=240))
    result["artifact_directory"] = directory
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
