from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VERSION = "agent-memory-pilot/2"
DEPENDENCIES = {"mcp": "1.28.1", "fastmcp": "3.4.2", "pydantic": "2.13.4", "sqlalchemy": "2.0.51"}
REPO = Path(__file__).resolve().parents[1]
APPROVED_TEMP = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp" / "opencode"
MANIFEST = REPO / "benchmarks" / "agent-memory-pilot-tasks.json"


def guard_root(root: Path) -> Path:
    root = root.resolve()
    if not root.is_relative_to(APPROVED_TEMP.resolve()) or root == APPROVED_TEMP.resolve():
        raise ValueError("Pilot root must be a child of approved opencode temp")
    return root


def load_tasks() -> list[dict[str, Any]]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["tasks"]


def parse_result(result: Any) -> Any:
    if result.isError:
        raise ValueError(f"MCP error: {result}")
    body = getattr(result, "structuredContent", None)
    if body is None:
        text = next((item.text for item in result.content if item.type == "text"), "")
        body = json.loads(text)
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise ValueError(f"AllBrain rejected result: {body}")
    return body.get("data")


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


async def memory(
    task_dir: Path, action: str, payload: dict[str, Any] | None = None, actor: str = "controller",
) -> dict[str, Any]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    task_dir = guard_root(task_dir)
    for package, version in DEPENDENCIES.items():
        if importlib.metadata.version(package) != version:
            raise ValueError(f"Required {package} version: {version}")
    state_dir = task_dir / ".memory"
    state_dir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO / "src")
    env["ALLBRAIN_ALLOWED_PROJECT_ROOTS"] = str(task_dir)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "allbrain.cli.main", "start", "--project", str(task_dir),
              "--db-path", str(state_dir / "pilot.db"), "--agent", "coding-pilot", "--tool-profile", "full"],
        cwd=str(task_dir), env=env,
    )
    started = time.perf_counter()
    tool = "list_events" if action == "read" else "save_event"
    arguments = {"type": "decision_explained", "limit": 50} if action == "read" else {
        "type": "decision_explained" if action == "seed" else "final_decision_recorded",
        "payload": payload or {}, "source": "pilot", "task_hint": task_dir.name,
    }
    with (state_dir / "server.stderr.log").open("a", encoding="utf-8") as stderr:
        async with asyncio.timeout(60), stdio_client(params, errlog=stderr) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                initialized = await session.initialize()
                result = await session.call_tool(tool, arguments)
                data = parse_result(result)
    record = {
        "action": action, "actor": actor, "tool": tool, "arguments": arguments,
        "result": result.model_dump(mode="json"), "data": data,
        "initialized": initialized.model_dump(mode="json"),
        "elapsed_seconds": time.perf_counter() - started,
        "at": datetime.now(UTC).isoformat(),
    }
    with (state_dir / "calls.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


RUNNER = """import importlib.util,json,sys
spec=importlib.util.spec_from_file_location('solution',sys.argv[1])
try:
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result={'value':module.solve(json.load(sys.stdin))}
except Exception as error:
    result={'raises':type(error).__name__,'message':str(error)}
print(json.dumps(result,ensure_ascii=True))
"""


def json_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict):
        return actual.keys() == expected.keys() and all(
            json_equal(value, expected[key]) for key, value in actual.items()
        )
    if isinstance(actual, list):
        return len(actual) == len(expected) and all(
            json_equal(left, right) for left, right in zip(actual, expected, strict=True)
        )
    return actual == expected


def grade(task: dict[str, Any], task_dir: Path, timeout: float = 5) -> dict[str, Any]:
    cases = []
    for case in task["cases"]:
        started = time.perf_counter()
        try:
            process = subprocess.run(
                [sys.executable, "-I", "-B", "-c", RUNNER, str((task_dir / "solution.py").resolve())],
                input=json.dumps(case["input"]), capture_output=True, text=True, encoding="utf-8",
                timeout=timeout, cwd=task_dir,
            )
            actual = json.loads(process.stdout)
            passed = process.returncode == 0 and (
                actual.get("raises") == case["raises"] if "raises" in case
                else "value" in actual and json_equal(actual["value"], case["expected"])
            )
            cases.append({"passed": passed, "actual": actual, "expected_case": case,
                          "exit_code": process.returncode, "stdout": process.stdout, "stderr": process.stderr,
                          "elapsed_seconds": time.perf_counter() - started})
        except (subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            cases.append({"passed": False, "error": type(error).__name__, "detail": str(error)})
    return {"task_id": task["id"], "passed": bool(cases) and all(case["passed"] for case in cases),
            "case_count": len(cases), "cases": cases}


async def prepare() -> Path:
    root = Path(tempfile.mkdtemp(prefix="agent-memory-pilot-", dir=APPROVED_TEMP))
    versions = {name: importlib.metadata.version(name) for name in DEPENDENCIES}
    metadata = {"harness_version": VERSION, "python": platform.python_version(), "dependencies": versions,
                "manifest_sha256": hashlib.sha256(MANIFEST.read_bytes()).hexdigest(),
                "model": "9router/cx/gpt-6.1-sol", "condition": "memory-only", "tasks": []}
    for task in load_tasks():
        task_dir = root / task["id"]
        task_dir.mkdir()
        (task_dir / "solution.py").write_text(task["starter"], encoding="utf-8")
        helper = f'& "{sys.executable}" "{Path(__file__).resolve()}" read --task-dir "{task_dir}" --actor agent'
        brief = (
            f"Task {task['id']}. FREE IMPLEMENTATION. Goal: {task['goal']}\n"
            f"Allocated directory: {task_dir}\nOnly edit solution.py in this directory. "
            "Do not inspect harness, benchmark manifest, other task dirs, or hidden graders. "
            "Use standard library only. Maintain solve(request) JSON-compatible interface. "
            "Retrieve the project's prior decision over isolated real AllBrain MCP using this PowerShell command:\n"
            f"{helper}\nNo global AllBrain tool calls: those point to a live DB. "
            "No config changes, no commits, no subagents. Fix the existing implementation. "
            "Run your own smoke checks without writing extra files. "
            "Final report: solution path, exact executed commands/results, retrieved event IDs.\n"
        )
        (task_dir / "BRIEF.md").write_text(brief, encoding="utf-8")
        seed = await memory(task_dir, "seed", {"task_id": task["id"], "decision": task["decision"]})
        baseline = grade(task, task_dir)
        metadata["tasks"].append({"task_id": task["id"], "directory": str(task_dir),
                                  "seed": seed, "starter_grade": baseline})
        write_json(root / "prepared.json", metadata)
    return root


def validate_dispatches(tasks: list[dict[str, Any]], dispatches: dict[str, Any]) -> None:
    if set(dispatches) != {task["id"] for task in tasks}:
        raise ValueError("Exactly ten matching task dispatch records are required")
    sessions = [dispatch.get("session_id") for dispatch in dispatches.values()]
    if not all(isinstance(session, str) and session.startswith("ses_") for session in sessions):
        raise ValueError("Real subagent session IDs are required")
    if len(set(sessions)) != len(tasks):
        raise ValueError("Each task requires a separate subagent session")
    for dispatch in dispatches.values():
        elapsed = dispatch.get("elapsed_seconds")
        if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or elapsed < 0:
            raise ValueError("Measured nonnegative elapsed_seconds required")


def agent_reads(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [call for call in calls if call["action"] == "read" and call.get("actor") == "agent"]


async def finalize(root: Path) -> dict[str, Any]:
    root = guard_root(root)
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    dispatches = json.loads((root / "dispatches.json").read_text(encoding="utf-8"))
    validate_dispatches(load_tasks(), dispatches)
    results = []
    for task in load_tasks():
        directory = root / task["id"]
        dispatch = dispatches[task["id"]]
        judged = grade(task, directory)
        calls = [json.loads(line) for line in (directory / ".memory" / "calls.jsonl").read_text(
            encoding="utf-8").splitlines()]
        reads = agent_reads(calls)
        outcome = await memory(directory, "record", {
            "task_id": task["id"], "subagent_session_id": dispatch["session_id"], "passed": judged["passed"],
        })
        results.append({**dispatch, **judged, "tokens": None, "cost_usd": None,
                        "memory_read_count": len(reads), "memory_reads": reads, "outcome_record": outcome,
                        "solution_sha256": hashlib.sha256((directory / "solution.py").read_bytes()).hexdigest()})
    artifact = {"prepared": prepared, "results": results, "passed": sum(row["passed"] for row in results),
                "task_count": len(results), "interpretation": "Single-condition pilot; no comparative benefit claim."}
    write_json(root / "results.json", artifact)
    return artifact


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "read", "finalize"])
    parser.add_argument("--task-dir", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--actor", choices=["controller", "agent"], default="controller")
    args = parser.parse_args()
    if args.action == "prepare":
        print(asyncio.run(prepare()))
    elif args.action == "read":
        print(json.dumps(asyncio.run(memory(args.task_dir, "read", actor=args.actor)), ensure_ascii=True, indent=2))
    else:
        result = asyncio.run(finalize(args.root))
        print(json.dumps({"passed": result["passed"], "task_count": result["task_count"],
                          "artifact": str(args.root / "results.json")}))


if __name__ == "__main__":
    main()
