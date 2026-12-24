from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

VERSION = "agent-memory-pilot/3"
DEPENDENCIES = ("mcp", "fastmcp", "pydantic", "sqlalchemy")
REPO = Path(__file__).resolve().parents[1]
DEFAULT_TEMP_ROOT = Path(tempfile.gettempdir()) / "allbrain-pilot"
MANIFEST = REPO / "benchmarks" / "agent-memory-pilot-tasks.json"
MANIFEST_V2 = REPO / "benchmarks" / "agent-memory-pilot-tasks-v2.json"
RETRIEVAL_MODES = ("list_events", "retrieve_memory", "context_pack")
DISTRACTORS_PER_TASK = 2


def dependency_versions() -> dict[str, str]:
    versions: dict[str, str] = {}
    for name in DEPENDENCIES:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "not-installed"
    return versions


def environment_fingerprint() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "dependencies": dependency_versions(),
    }


def resolve_temp_root(temp_root: Path | None = None) -> Path:
    return Path(temp_root if temp_root is not None else DEFAULT_TEMP_ROOT).expanduser().resolve()


def guard_root(root: Path, temp_root: Path | None = None) -> Path:
    resolved = Path(root).resolve()
    approved = resolve_temp_root(temp_root)
    if not resolved.is_relative_to(approved) or resolved == approved:
        raise ValueError(f"Pilot root must be a child of approved temp root: {approved}")
    return resolved


def load_tasks(manifest: Path | None = None) -> list[dict[str, Any]]:
    path = Path(manifest) if manifest is not None else MANIFEST
    return json.loads(path.read_text(encoding="utf-8"))["tasks"]


def load_distractors(manifest: Path | None = None) -> list[dict[str, str]]:
    path = Path(manifest) if manifest is not None else MANIFEST_V2
    payload = json.loads(path.read_text(encoding="utf-8"))
    distractors = payload.get("distractors")
    if isinstance(distractors, list) and distractors:
        return [
            {"title": str(item["title"]), "decision": str(item["decision"])}
            for item in distractors
            if isinstance(item, dict) and "title" in item and "decision" in item
        ]
    fallback = json.loads(MANIFEST_V2.read_text(encoding="utf-8")).get("distractors", [])
    return [
        {"title": str(item["title"]), "decision": str(item["decision"])}
        for item in fallback
        if isinstance(item, dict) and "title" in item and "decision" in item
    ]


def _decision_title(decision: str) -> str:
    first_line = decision.strip().splitlines()[0] if decision.strip() else ""
    sentence = first_line.split(". ", 1)[0].strip().rstrip(".")
    if len(sentence) > 100:
        sentence = sentence[:97].rstrip() + "..."
    return sentence or "Project decision"


def default_query_for_goal(goal: str) -> str:
    return " ".join(goal.split()).strip()


def goal_from_brief(task_dir: Path) -> str | None:
    brief_path = task_dir / "BRIEF.md"
    if not brief_path.is_file():
        return None
    first_line = brief_path.read_text(encoding="utf-8").splitlines()[0] if brief_path.stat().st_size else ""
    marker = "Goal:"
    if marker not in first_line:
        return None
    extracted = first_line.split(marker, 1)[1].strip()
    return extracted or None


def _validate_retrieval_config(retrieval_mode: str, shared_db: bool, *, action: str) -> None:
    if retrieval_mode not in RETRIEVAL_MODES:
        raise ValueError(f"Unknown retrieval mode: {retrieval_mode}")
    if shared_db and retrieval_mode == "list_events" and action in {"prepare", "seed", "read"}:
        raise ValueError(
            "--shared-db cannot be combined with --retrieval-mode list_events "
            "(list_events dumps every decision without ranking); use retrieve_memory or context_pack"
        )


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


def task_hint_for(task_dir: Path) -> str:
    if task_dir.name in {"memory", "no_memory"} and task_dir.parent.name:
        return task_dir.parent.name
    return task_dir.name


def select_tool(
    action: str,
    *,
    retrieval_mode: str,
    query: str | None,
    payload: dict[str, Any] | None,
    task_hint: str,
    goal: str | None = None,
) -> tuple[str, dict[str, Any]]:
    if retrieval_mode not in RETRIEVAL_MODES:
        raise ValueError(f"Unknown retrieval mode: {retrieval_mode}")
    if action == "seed":
        data = payload or {}
        if retrieval_mode == "list_events":
            event_payload = {"decision": data["decision"]} if "decision" in data else dict(data)
            return "save_event", {
                "type": "decision_explained",
                "payload": event_payload,
                "source": "pilot",
                "task_hint": task_hint,
            }
        content = str(data.get("content") or data.get("decision") or "").strip()
        title = str(data.get("title") or _decision_title(content)).strip()
        return "remember", {
            "kind": "decision",
            "title": title,
            "content": content,
            "scope": "project",
        }
    if action != "read":
        return "save_event", {
            "type": "final_decision_recorded",
            "payload": payload or {},
            "source": "pilot",
            "task_hint": task_hint,
        }
    if retrieval_mode == "list_events":
        return "list_events", {"type": "decision_explained", "limit": 50}
    if query and query.strip():
        prompt = query.strip()
    elif goal and goal.strip():
        prompt = default_query_for_goal(goal)
    else:
        prompt = "project decision"
    if retrieval_mode == "retrieve_memory":
        return "retrieve_memory", {"query": prompt, "scope": "project", "top_k": 10}
    return "get_context_pack", {"query": prompt, "top_k": 10, "limit": 500, "include_global_memory": False}


def _find_decision_in_memories(memories: Any, target: str) -> tuple[bool, int | None]:
    if not isinstance(memories, list) or not target:
        return False, None
    for index, item in enumerate(memories, start=1):
        if isinstance(item, dict) and target in str(item.get("content") or ""):
            return True, index
    return False, None


def detect_recent_event_leak(
    data: Any,
    *,
    decision: str,
    seed_data: dict[str, Any] | None = None,
) -> bool:
    if not isinstance(data, dict):
        return False
    recent_events = data.get("recent_events")
    if not isinstance(recent_events, list):
        return False
    seed_event_id = seed_data.get("event_id") if isinstance(seed_data, dict) else None
    seed_memory_id = seed_data.get("id") if isinstance(seed_data, dict) else None
    decision_prefix = decision.strip()[:40]
    for event in recent_events:
        if not isinstance(event, dict):
            continue
        if isinstance(seed_event_id, str) and seed_event_id and event.get("id") == seed_event_id:
            return True
        preview = str(event.get("payload_preview") or "")
        if not preview:
            continue
        if isinstance(seed_memory_id, str) and seed_memory_id and seed_memory_id in preview:
            return True
        if decision_prefix and decision_prefix in preview:
            return True
    return False


def evaluate_retrieval_read(
    data: Any,
    *,
    retrieval_mode: str,
    decision: str,
    seed_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    target = decision.strip()
    hit = False
    rank: int | None = None
    if retrieval_mode == "list_events":
        events = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for event in events:
            if isinstance(event, dict):
                payload = event.get("payload")
                if isinstance(payload, dict) and target in str(payload.get("decision") or ""):
                    hit = True
                    break
    elif retrieval_mode == "retrieve_memory":
        memories = data.get("memories", []) if isinstance(data, dict) else []
        hit, rank = _find_decision_in_memories(memories, target)
    else:
        memory_section = data.get("memory") if isinstance(data, dict) else None
        memories = memory_section.get("memories", []) if isinstance(memory_section, dict) else []
        hit, rank = _find_decision_in_memories(memories, target)
    result: dict[str, Any] = {"retrieval_hit": hit, "retrieval_rank": rank}
    if retrieval_mode == "context_pack":
        result["recent_event_leak"] = detect_recent_event_leak(data, decision=decision, seed_data=seed_data)
    return result


def _run_root_for(task_dir: Path) -> Path:
    return task_dir.parents[1] if task_dir.name in {"memory", "no_memory"} else task_dir.parent


def shared_db_paths(task_dir: Path) -> tuple[Path, Path]:
    shared_root = _run_root_for(task_dir) / "shared"
    return shared_root / "pilot.db", shared_root


def _prepare_stdio_context(
    task_dir: Path,
    *,
    temp_root: Path | None,
    shared_db: bool,
    db_path: Path | None,
    project_dir: Path | None,
) -> tuple[Path, Path, Path, Path, Any]:
    from mcp import StdioServerParameters

    task_dir = guard_root(task_dir, temp_root)
    approved = resolve_temp_root(temp_root)
    state_dir = task_dir / ".memory"
    state_dir.mkdir(parents=True, exist_ok=True)
    if shared_db and db_path is None:
        default_db, shared_root = shared_db_paths(task_dir)
        resolved_db = default_db
        resolved_project = project_dir or shared_root
    else:
        resolved_db = db_path or (state_dir / "pilot.db")
        resolved_project = project_dir or task_dir
    resolved_db = Path(resolved_db).resolve()
    resolved_project = Path(resolved_project).resolve()
    if not resolved_db.is_relative_to(approved) or resolved_db == approved:
        raise ValueError("Pilot database must stay inside the approved temp root")
    if not resolved_project.is_relative_to(approved) or resolved_project == approved:
        raise ValueError("Pilot project must stay inside the approved temp root")
    resolved_project.mkdir(parents=True, exist_ok=True)
    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    separator = ";" if os.name == "nt" else ":"
    roots = sorted({str(task_dir), str(resolved_project)})
    env = dict(os.environ)
    env.pop("ALLBRAIN_DATABASE_URL", None)
    env["PYTHONPATH"] = str(REPO / "src")
    env["ALLBRAIN_ALLOWED_PROJECT_ROOTS"] = separator.join(roots)
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "allbrain.cli.main",
            "start",
            "--project",
            str(resolved_project),
            "--db-path",
            str(resolved_db),
            "--agent",
            "coding-pilot",
            "--tool-profile",
            "full",
        ],
        cwd=str(task_dir),
        env=env,
    )
    return task_dir, state_dir, resolved_db, resolved_project, params


def _build_call_record(
    *,
    action: str,
    actor: str,
    tool: str,
    arguments: dict[str, Any],
    result: Any,
    data: Any,
    initialized: Any,
    elapsed_seconds: float,
    resolved_db: Path,
    resolved_project: Path,
    retrieval_mode: str,
) -> dict[str, Any]:
    return {
        "action": action,
        "actor": actor,
        "tool": tool,
        "arguments": arguments,
        "result": result.model_dump(mode="json"),
        "data": data,
        "initialized": initialized.model_dump(mode="json"),
        "elapsed_seconds": elapsed_seconds,
        "at": datetime.now(UTC).isoformat(),
        "environment": environment_fingerprint(),
        "database": str(resolved_db),
        "project": str(resolved_project),
        "retrieval_mode": retrieval_mode if action == "read" else None,
    }


async def _run_stdio_batch(
    task_dir: Path,
    requests: list[dict[str, Any]],
    *,
    temp_root: Path | None = None,
    shared_db: bool = False,
    db_path: Path | None = None,
    project_dir: Path | None = None,
) -> list[dict[str, Any]]:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    _task_dir, state_dir, resolved_db, resolved_project, params = _prepare_stdio_context(
        task_dir,
        temp_root=temp_root,
        shared_db=shared_db,
        db_path=db_path,
        project_dir=project_dir,
    )
    records: list[dict[str, Any]] = []
    with (state_dir / "server.stderr.log").open("a", encoding="utf-8") as stderr:
        async with asyncio.timeout(120), stdio_client(params, errlog=stderr) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                initialized = await session.initialize()
                for req in requests:
                    log_dir = Path(req.get("log_dir", task_dir))
                    log_state = log_dir / ".memory"
                    log_state.mkdir(parents=True, exist_ok=True)
                    started = time.perf_counter()
                    result = await session.call_tool(req["tool"], req["arguments"])
                    data = parse_result(result)
                    record = _build_call_record(
                        action=req["action"],
                        actor=req["actor"],
                        tool=req["tool"],
                        arguments=req["arguments"],
                        result=result,
                        data=data,
                        initialized=initialized,
                        elapsed_seconds=time.perf_counter() - started,
                        resolved_db=resolved_db,
                        resolved_project=resolved_project,
                        retrieval_mode=req["retrieval_mode"],
                    )
                    with (log_state / "calls.jsonl").open("a", encoding="utf-8") as stream:
                        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                    records.append(record)
    return records


async def memory(
    task_dir: Path,
    action: str,
    payload: dict[str, Any] | None = None,
    actor: str = "controller",
    *,
    retrieval_mode: str = "list_events",
    query: str | None = None,
    goal: str | None = None,
    temp_root: Path | None = None,
    shared_db: bool = False,
    db_path: Path | None = None,
    project_dir: Path | None = None,
) -> dict[str, Any]:
    _validate_retrieval_config(retrieval_mode, shared_db, action=action)
    resolved_dir = guard_root(task_dir, temp_root)
    effective_goal = goal if goal is not None else goal_from_brief(resolved_dir)
    tool, arguments = select_tool(
        action,
        retrieval_mode=retrieval_mode,
        query=query,
        payload=payload,
        task_hint=task_hint_for(resolved_dir),
        goal=effective_goal,
    )
    records = await _run_stdio_batch(
        resolved_dir,
        [
            {
                "log_dir": resolved_dir,
                "action": action,
                "actor": actor,
                "retrieval_mode": retrieval_mode,
                "tool": tool,
                "arguments": arguments,
            }
        ],
        temp_root=temp_root,
        shared_db=shared_db,
        db_path=db_path,
        project_dir=project_dir,
    )
    return records[0]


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
                input=json.dumps(case["input"]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                cwd=task_dir,
            )
            actual = json.loads(process.stdout)
            passed = process.returncode == 0 and (
                actual.get("raises") == case["raises"]
                if "raises" in case
                else "value" in actual and json_equal(actual["value"], case["expected"])
            )
            cases.append(
                {
                    "passed": passed,
                    "actual": actual,
                    "expected_case": case,
                    "exit_code": process.returncode,
                    "stdout": process.stdout,
                    "stderr": process.stderr,
                    "elapsed_seconds": time.perf_counter() - started,
                }
            )
        except (subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            cases.append({"passed": False, "error": type(error).__name__, "detail": str(error)})
    return {
        "task_id": task["id"],
        "passed": bool(cases) and all(case["passed"] for case in cases),
        "case_count": len(cases),
        "cases": cases,
    }


def build_brief(task: dict[str, Any], helper: str | None) -> str:
    lines = [
        f"Task {task['id']}. FREE IMPLEMENTATION. Goal: {task['goal']}",
        "Work only in the current working directory; edit only solution.py in this directory.",
        "Do not inspect harness, benchmark manifest, other task directories, or hidden graders.",
        "Use standard library only. Maintain solve(request) JSON-compatible interface.",
    ]
    if helper is not None:
        lines.extend(
            [
                "Retrieve the project's prior decision over isolated real AllBrain MCP using this command:",
                helper,
                'You may pass --query "<search terms>" to override the default goal-based query.',
                "No global AllBrain tool calls: those point to a live DB.",
            ]
        )
    lines.extend(
        [
            "No config changes, no commits, no subagents. Fix the existing implementation.",
            "Run your own smoke checks without writing extra files.",
            "Final report: solution path and exact executed commands/results.",
        ]
    )
    return "\n".join(lines) + "\n"


def helper_command(task_dir: Path, *, retrieval_mode: str, temp_root: Path | None, shared_db: bool) -> str:
    parts = [
        f'"{sys.executable}"',
        f'"{Path(__file__).resolve()}"',
        "read",
        f'--task-dir "{task_dir}"',
        "--actor agent",
        "--retrieval-mode",
        retrieval_mode,
        f'--temp-root "{resolve_temp_root(temp_root)}"',
    ]
    if shared_db:
        parts.append("--shared-db")
    return " ".join(parts)


def _write_arm(task: dict[str, Any], directory: Path, brief: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "solution.py").write_text(task["starter"], encoding="utf-8")
    (directory / "BRIEF.md").write_text(brief, encoding="utf-8")


def _select_distractors(
    tasks: list[dict[str, Any]],
    manifest_path: Path,
) -> list[dict[str, str]]:
    needed = len(tasks) * DISTRACTORS_PER_TASK
    pool = load_distractors(manifest_path)
    if len(pool) < needed:
        raise ValueError(f"Manifest needs at least {needed} distractors, found {len(pool)}")
    return pool[:needed]


async def _seed_shared_db(
    tasks: list[dict[str, Any]],
    shared_root: Path,
    temp_root: Path | None,
    *,
    retrieval_mode: str,
    manifest_path: Path,
) -> dict[str, dict[str, Any]]:
    shared_root.mkdir(parents=True, exist_ok=True)
    db_path = shared_root / "pilot.db"
    distractors = _select_distractors(tasks, manifest_path)
    items: list[tuple[str | None, dict[str, str]]] = [
        (task["id"], {"title": _decision_title(task["decision"]), "decision": task["decision"]}) for task in tasks
    ]
    items.extend((None, distractor) for distractor in distractors)
    records: dict[str, dict[str, Any]] = {}
    requests = []
    for _task_id, payload in items:
        tool, arguments = select_tool(
            "seed",
            retrieval_mode=retrieval_mode,
            query=None,
            payload=payload,
            task_hint="shared",
        )
        requests.append(
            {
                "log_dir": shared_root,
                "action": "seed",
                "actor": "controller",
                "retrieval_mode": retrieval_mode,
                "tool": tool,
                "arguments": arguments,
            }
        )
    batch = await _run_stdio_batch(
        shared_root,
        requests,
        temp_root=temp_root,
        shared_db=True,
        db_path=db_path,
        project_dir=shared_root,
    )
    for (task_id, _payload), record in zip(items, batch, strict=True):
        if task_id is not None:
            records[task_id] = record
    return records


async def _probe_default_reads_shared(
    tasks: list[dict[str, Any]],
    arm_dirs: dict[str, Path],
    shared_root: Path,
    *,
    temp_root: Path | None,
    retrieval_mode: str,
) -> dict[str, dict[str, Any]]:
    db_path = shared_root / "pilot.db"
    requests = []
    for task in tasks:
        arm_dir = arm_dirs[task["id"]]
        tool, arguments = select_tool(
            "read",
            retrieval_mode=retrieval_mode,
            query=None,
            payload=None,
            task_hint=task_hint_for(arm_dir),
            goal=goal_from_brief(arm_dir) or task["goal"],
        )
        requests.append(
            {
                "log_dir": arm_dir,
                "action": "read",
                "actor": "controller",
                "retrieval_mode": retrieval_mode,
                "tool": tool,
                "arguments": arguments,
            }
        )
    batch = await _run_stdio_batch(
        shared_root,
        requests,
        temp_root=temp_root,
        shared_db=True,
        db_path=db_path,
        project_dir=shared_root,
    )
    return {task["id"]: record for task, record in zip(tasks, batch, strict=True)}


async def _seed_and_probe_isolated(
    task: dict[str, Any],
    arm_dir: Path,
    *,
    temp_root: Path | None,
    retrieval_mode: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = {"title": _decision_title(task["decision"]), "decision": task["decision"]}
    seed_tool, seed_args = select_tool(
        "seed",
        retrieval_mode=retrieval_mode,
        query=None,
        payload=payload,
        task_hint=task_hint_for(arm_dir),
    )
    read_tool, read_args = select_tool(
        "read",
        retrieval_mode=retrieval_mode,
        query=None,
        payload=None,
        task_hint=task_hint_for(arm_dir),
        goal=goal_from_brief(arm_dir) or task["goal"],
    )
    batch = await _run_stdio_batch(
        arm_dir,
        [
            {
                "log_dir": arm_dir,
                "action": "seed",
                "actor": "controller",
                "retrieval_mode": retrieval_mode,
                "tool": seed_tool,
                "arguments": seed_args,
            },
            {
                "log_dir": arm_dir,
                "action": "read",
                "actor": "controller",
                "retrieval_mode": retrieval_mode,
                "tool": read_tool,
                "arguments": read_args,
            },
        ],
        temp_root=temp_root,
        shared_db=False,
    )
    return batch[0], batch[1]


async def _prepare_paired_task(
    task: dict[str, Any],
    root: Path,
    *,
    order: list[str],
    temp_root: Path | None,
    retrieval_mode: str,
    shared_db: bool,
    shared_seeds: dict[str, dict[str, Any]],
    shared_reads: dict[str, dict[str, Any]],
    environment: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    task_root = root / task["id"]
    memory_dir = task_root / "memory"
    no_memory_dir = task_root / "no_memory"
    if shared_db:
        seed_record = shared_seeds[task["id"]]
        read_record = shared_reads[task["id"]]
    else:
        seed_record, read_record = await _seed_and_probe_isolated(
            task,
            memory_dir,
            temp_root=temp_root,
            retrieval_mode=retrieval_mode,
        )
    probe = evaluate_retrieval_read(
        read_record.get("data"),
        retrieval_mode=retrieval_mode,
        decision=task["decision"],
        seed_data=seed_record.get("data"),
    )
    baseline_memory = grade(task, memory_dir)
    baseline_no_memory = grade(task, no_memory_dir)
    metadata["tasks"].append(
        {
            "task_id": task["id"],
            "order": order,
            **probe,
            "memory": {
                "directory": str(memory_dir),
                "seed": seed_record,
                "default_read": read_record,
                **probe,
                "starter_grade": baseline_memory,
                "environment": environment,
            },
            "no_memory": {
                "directory": str(no_memory_dir),
                "starter_grade": baseline_no_memory,
                "environment": environment,
            },
        }
    )


async def _prepare_single_task(
    task: dict[str, Any],
    root: Path,
    *,
    temp_root: Path | None,
    retrieval_mode: str,
    shared_db: bool,
    shared_seeds: dict[str, dict[str, Any]],
    shared_reads: dict[str, dict[str, Any]],
    environment: dict[str, Any],
    metadata: dict[str, Any],
) -> None:
    task_dir = root / task["id"]
    if shared_db:
        seed_record = shared_seeds[task["id"]]
        read_record = shared_reads[task["id"]]
    else:
        seed_record, read_record = await _seed_and_probe_isolated(
            task,
            task_dir,
            temp_root=temp_root,
            retrieval_mode=retrieval_mode,
        )
    probe = evaluate_retrieval_read(
        read_record.get("data"),
        retrieval_mode=retrieval_mode,
        decision=task["decision"],
        seed_data=seed_record.get("data"),
    )
    baseline = grade(task, task_dir)
    metadata["tasks"].append(
        {
            "task_id": task["id"],
            "directory": str(task_dir),
            "seed": seed_record,
            "default_read": read_record,
            **probe,
            "starter_grade": baseline,
            "environment": environment,
        }
    )


def _write_task_workspaces(
    tasks: list[dict[str, Any]],
    root: Path,
    *,
    paired: bool,
    retrieval_mode: str,
    temp_root: Path | None,
    shared_db: bool,
) -> dict[str, Path]:
    arm_dirs: dict[str, Path] = {}
    for task in tasks:
        if paired:
            task_root = root / task["id"]
            memory_dir = task_root / "memory"
            no_memory_dir = task_root / "no_memory"
            helper = helper_command(memory_dir, retrieval_mode=retrieval_mode, temp_root=temp_root, shared_db=shared_db)
            _write_arm(task, memory_dir, build_brief(task, helper))
            _write_arm(task, no_memory_dir, build_brief(task, None))
            arm_dirs[task["id"]] = memory_dir
        else:
            task_dir = root / task["id"]
            helper = helper_command(task_dir, retrieval_mode=retrieval_mode, temp_root=temp_root, shared_db=shared_db)
            _write_arm(task, task_dir, build_brief(task, helper))
            arm_dirs[task["id"]] = task_dir
    return arm_dirs


def _report_prepare_hits(metadata: dict[str, Any], retrieval_mode: str) -> None:
    hits = sum(1 for entry in metadata["tasks"] if entry.get("retrieval_hit"))
    total = len(metadata["tasks"])
    metadata["retrieval_hit_count"] = hits
    metadata["retrieval_task_count"] = total
    if retrieval_mode == "context_pack":
        metadata["recent_event_leak_count"] = sum(1 for entry in metadata["tasks"] if entry.get("recent_event_leak"))
    print(f"Retrieval hits: {hits}/{total} (mode={retrieval_mode})", file=sys.stderr)
    if hits == 0 and total > 0:
        print(
            f"WARNING: 0/{total} tasks returned the seeded decision on the default read "
            f"(mode={retrieval_mode}). Check seeding and retrieval configuration.",
            file=sys.stderr,
        )


async def prepare(
    *,
    paired: bool = False,
    seed: int | None = None,
    temp_root: Path | None = None,
    model: str | None = None,
    manifest: Path | None = None,
    retrieval_mode: str = "list_events",
    shared_db: bool = False,
) -> Path:
    _validate_retrieval_config(retrieval_mode, shared_db, action="prepare")
    manifest_path = Path(manifest).resolve() if manifest is not None else MANIFEST
    tasks = load_tasks(manifest_path)
    approved = resolve_temp_root(temp_root)
    approved.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="agent-pilot-", dir=approved)).resolve()
    environment = environment_fingerprint()
    effective_seed = (seed if seed is not None else 0) if paired else None
    metadata: dict[str, Any] = {
        "harness_version": VERSION,
        "python": environment["python"],
        "platform": environment["platform"],
        "dependencies": environment["dependencies"],
        "environment": environment,
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "manifest": str(manifest_path),
        "model": model or "unspecified",
        "condition": "paired" if paired else "memory-only",
        "paired": paired,
        "seed": effective_seed,
        "retrieval_mode": retrieval_mode,
        "shared_db": None,
        "tasks": [],
    }
    arm_dirs = _write_task_workspaces(
        tasks,
        root,
        paired=paired,
        retrieval_mode=retrieval_mode,
        temp_root=temp_root,
        shared_db=shared_db,
    )
    shared_seeds: dict[str, dict[str, Any]] = {}
    shared_reads: dict[str, dict[str, Any]] = {}
    if shared_db:
        shared_root = root / "shared"
        shared_seeds = await _seed_shared_db(
            tasks,
            shared_root,
            temp_root,
            retrieval_mode=retrieval_mode,
            manifest_path=manifest_path,
        )
        shared_reads = await _probe_default_reads_shared(
            tasks,
            arm_dirs,
            shared_root,
            temp_root=temp_root,
            retrieval_mode=retrieval_mode,
        )
        metadata["shared_db"] = str((shared_root / "pilot.db").resolve())
        metadata["shared_project"] = str(shared_root.resolve())
        metadata["shared_seed_count"] = len(tasks) * (1 + DISTRACTORS_PER_TASK)
    if paired:
        rng = random.Random(effective_seed)
        orders: dict[str, list[str]] = {}
        for task in tasks:
            order = ["memory", "no_memory"]
            rng.shuffle(order)
            orders[task["id"]] = order
        for task in tasks:
            await _prepare_paired_task(
                task,
                root,
                order=orders[task["id"]],
                temp_root=temp_root,
                retrieval_mode=retrieval_mode,
                shared_db=shared_db,
                shared_seeds=shared_seeds,
                shared_reads=shared_reads,
                environment=environment,
                metadata=metadata,
            )
    else:
        for task in tasks:
            await _prepare_single_task(
                task,
                root,
                temp_root=temp_root,
                retrieval_mode=retrieval_mode,
                shared_db=shared_db,
                shared_seeds=shared_seeds,
                shared_reads=shared_reads,
                environment=environment,
                metadata=metadata,
            )
    _report_prepare_hits(metadata, retrieval_mode)
    write_json(root / "prepared.json", metadata)
    return root


def _elapsed_seconds(entry: dict[str, Any]) -> float:
    elapsed = entry.get("elapsed_seconds")
    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or elapsed < 0:
        raise ValueError("Measured nonnegative elapsed_seconds required")
    return float(elapsed)


def _validate_dispatch(entry: Any, label: str) -> str:
    if not isinstance(entry, dict):
        raise ValueError(f"Dispatch for {label} must be an object")
    session = entry.get("session_id")
    if not isinstance(session, str) or not session.strip():
        raise ValueError("Non-empty unique session_id required for every dispatch")
    elapsed = entry.get("elapsed_seconds")
    if not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool) or elapsed < 0:
        raise ValueError("Measured nonnegative elapsed_seconds required")
    return session


def _dispatch_entries(tasks: list[dict[str, Any]], dispatches: dict[str, Any], paired: bool) -> list[tuple[str, Any]]:
    entries: list[tuple[str, Any]] = []
    if paired:
        for task in tasks:
            record = dispatches[task["id"]]
            if not isinstance(record, dict) or set(record) != {"memory", "no_memory"}:
                raise ValueError("Paired dispatches require memory and no_memory entries for each task")
            entries.append((f"{task['id']}/memory", record["memory"]))
            entries.append((f"{task['id']}/no_memory", record["no_memory"]))
    else:
        for task in tasks:
            entries.append((task["id"], dispatches[task["id"]]))
    return entries


def validate_dispatches(tasks: list[dict[str, Any]], dispatches: dict[str, Any], *, paired: bool | None = None) -> None:
    task_ids = {task["id"] for task in tasks}
    if set(dispatches) != task_ids:
        raise ValueError("Exactly one dispatch record per task is required")
    if paired is None:
        paired = any(
            isinstance(value, dict) and ("memory" in value or "no_memory" in value) for value in dispatches.values()
        )
    entries = _dispatch_entries(tasks, dispatches, paired)
    sessions = [_validate_dispatch(entry, label) for label, entry in entries]
    if len(set(sessions)) != len(sessions):
        raise ValueError("Each run requires a separate subagent session")


def agent_reads(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [call for call in calls if call["action"] == "read" and call.get("actor") == "agent"]


def mcnemar_exact_p(b: int, c: int) -> float:
    for value in (b, c):
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("Discordant pair counts must be nonnegative integers")
    n = b + c
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, k) for k in range(min(b, c) + 1))
    return min(1.0, (2 * tail) / (2**n))


def _interpret_paired(n: int, p: float) -> str:
    if n < 20:
        return (
            f"Directional smoke check only: n={n} paired tasks is below the 20-task guard; "
            f"supports no significance claim (exact two-sided McNemar p={p:.6g})."
        )
    if p >= 0.05:
        return f"exact two-sided McNemar p={p:.6g} is at or above 0.05; supports no significance claim."
    return (
        f"exact two-sided McNemar p={p:.6g} is below 0.05 with n={n} paired tasks; "
        "result applies only to this task set."
    )


def paired_status(memory_passed: bool, no_memory_passed: bool) -> str:
    if memory_passed and no_memory_passed:
        return "both_pass"
    if memory_passed:
        return "memory_only"
    if no_memory_passed:
        return "no_memory_only"
    return "both_fail"


def _row_delta(row: dict[str, Any]) -> float | None:
    delta = row.get("elapsed_delta_seconds")
    if isinstance(delta, (int, float)) and not isinstance(delta, bool):
        return float(delta)
    memory_arm = row.get("memory")
    no_memory_arm = row.get("no_memory")
    if not isinstance(memory_arm, dict) or not isinstance(no_memory_arm, dict):
        return None
    memory_elapsed = memory_arm.get("elapsed_seconds")
    no_memory_elapsed = no_memory_arm.get("elapsed_seconds")
    if not isinstance(memory_elapsed, (int, float)) or isinstance(memory_elapsed, bool):
        return None
    if not isinstance(no_memory_elapsed, (int, float)) or isinstance(no_memory_elapsed, bool):
        return None
    return float(memory_elapsed) - float(no_memory_elapsed)


def paired_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"both_pass": 0, "memory_only": 0, "no_memory_only": 0, "both_fail": 0}
    memory_passed = 0
    no_memory_passed = 0
    deltas: list[float] = []
    for row in rows:
        memory = bool(row.get("memory_passed"))
        control = bool(row.get("no_memory_passed"))
        memory_passed += int(memory)
        no_memory_passed += int(control)
        status = row.get("paired_status")
        if status not in counts:
            status = paired_status(memory, control)
        counts[status] += 1
        delta = _row_delta(row)
        if delta is not None:
            deltas.append(delta)
    n = len(rows)
    p_value = mcnemar_exact_p(counts["memory_only"], counts["no_memory_only"])
    return {
        "task_count": n,
        "memory_passed": memory_passed,
        "no_memory_passed": no_memory_passed,
        "memory_pass_rate": memory_passed / n if n else 0.0,
        "no_memory_pass_rate": no_memory_passed / n if n else 0.0,
        "paired_diff": (memory_passed - no_memory_passed) / n if n else 0.0,
        **counts,
        "mcnemar_exact_p": p_value,
        "elapsed_delta_seconds": sum(deltas) / len(deltas) if deltas else None,
        "interpretation": _interpret_paired(n, p_value),
    }


def _load_calls(directory: Path) -> list[dict[str, Any]]:
    path = directory / ".memory" / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _environment_matches(environment: dict[str, Any], reference: dict[str, Any]) -> bool:
    return (
        environment.get("python") == reference.get("python")
        and environment.get("platform") == reference.get("platform")
        and environment.get("dependencies") == reference.get("dependencies")
    )


def _collect_environments(calls: list[dict[str, Any]], outcome: dict[str, Any]) -> list[dict[str, Any]]:
    environments = [call["environment"] for call in calls if isinstance(call.get("environment"), dict)]
    if isinstance(outcome.get("environment"), dict):
        environments.append(outcome["environment"])
    return environments


def verify_same_environment(prepared: dict[str, Any], environments: list[dict[str, Any]]) -> None:
    reference = prepared.get("environment")
    if not isinstance(reference, dict):
        reference = environment_fingerprint()
    if not _environment_matches(environment_fingerprint(), reference):
        raise ValueError("Current environment differs from prepared.json environment")
    for environment in environments:
        if not _environment_matches(environment, reference):
            raise ValueError("memory and no_memory arms must run under the same environment")


def _prepared_directories(prepared: dict[str, Any], root: Path) -> dict[str, dict[str, Path]]:
    directories: dict[str, dict[str, Path]] = {}
    for entry in prepared.get("tasks", []):
        task_id = entry.get("task_id")
        if not isinstance(task_id, str):
            continue
        directories[task_id] = {}
        for arm in ("memory", "no_memory"):
            arm_entry = entry.get(arm)
            if isinstance(arm_entry, dict) and isinstance(arm_entry.get("directory"), str):
                directories[task_id][arm] = Path(arm_entry["directory"])
            else:
                directories[task_id][arm] = root / task_id / arm
    return directories


async def _finalize_arm(
    task: dict[str, Any],
    directory: Path,
    dispatch: dict[str, Any],
    *,
    temp_root: Path | None,
    shared_db: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    judged = grade(task, directory)
    calls = _load_calls(directory)
    reads = agent_reads(calls)
    outcome = await memory(
        directory,
        "record",
        {
            "task_id": task["id"],
            "subagent_session_id": dispatch["session_id"],
            "passed": judged["passed"],
        },
        temp_root=temp_root,
        shared_db=shared_db,
    )
    result = {
        **dispatch,
        **judged,
        "tokens": None,
        "cost_usd": None,
        "memory_read_count": len(reads),
        "memory_reads": reads,
        "outcome_record": outcome,
        "solution_sha256": hashlib.sha256((directory / "solution.py").read_bytes()).hexdigest(),
    }
    return result, calls, outcome


async def _finalize_single(
    root: Path,
    tasks: list[dict[str, Any]],
    prepared: dict[str, Any],
    dispatches: dict[str, Any],
    temp_root: Path | None,
) -> dict[str, Any]:
    results = []
    shared_db = bool(prepared.get("shared_db"))
    for task in tasks:
        directory = guard_root(root / task["id"], temp_root)
        dispatch = dispatches[task["id"]]
        result, _calls, _outcome = await _finalize_arm(
            task, directory, dispatch, temp_root=temp_root, shared_db=shared_db
        )
        results.append(result)
    artifact = {
        "prepared": prepared,
        "results": results,
        "passed": sum(row["passed"] for row in results),
        "task_count": len(results),
        "interpretation": "Single-condition pilot; no comparative benefit claim.",
    }
    write_json(root / "results.json", artifact)
    return artifact


async def _finalize_paired(
    root: Path,
    tasks: list[dict[str, Any]],
    prepared: dict[str, Any],
    dispatches: dict[str, Any],
    temp_root: Path | None,
) -> dict[str, Any]:
    directories = _prepared_directories(prepared, root)
    shared_db = bool(prepared.get("shared_db"))
    environments: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    for task in tasks:
        task_id = task["id"]
        task_directories = directories.get(task_id, {})
        arms: dict[str, dict[str, Any]] = {}
        for arm in ("memory", "no_memory"):
            arm_directory = task_directories.get(arm)
            directory = guard_root(arm_directory if arm_directory is not None else root / task_id / arm, temp_root)
            if not directory.is_relative_to(root):
                raise ValueError("Prepared arm directory must stay inside the run root")
            dispatch = dispatches[task_id][arm]
            result, calls, outcome = await _finalize_arm(
                task, directory, dispatch, temp_root=temp_root, shared_db=shared_db
            )
            arms[arm] = result
            environments.extend(_collect_environments(calls, outcome))
        memory_passed = bool(arms["memory"]["passed"])
        no_memory_passed = bool(arms["no_memory"]["passed"])
        elapsed_delta = _elapsed_seconds(dispatches[task_id]["memory"]) - _elapsed_seconds(
            dispatches[task_id]["no_memory"]
        )
        rows.append(
            {
                "task_id": task_id,
                "memory_passed": memory_passed,
                "no_memory_passed": no_memory_passed,
                "paired_status": paired_status(memory_passed, no_memory_passed),
                "elapsed_delta_seconds": elapsed_delta,
                "memory": arms["memory"],
                "no_memory": arms["no_memory"],
            }
        )
    verify_same_environment(prepared, environments)
    summary = paired_summary(rows)
    artifact = {
        "prepared": prepared,
        "paired": True,
        "results": rows,
        **summary,
    }
    write_json(root / "results.json", artifact)
    return artifact


def verify_manifest_sha256(prepared: dict[str, Any], manifest_path: Path) -> None:
    expected = prepared.get("manifest_sha256")
    if not isinstance(expected, str) or not expected:
        raise ValueError("prepared.json is missing manifest_sha256")
    actual = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError(f"Manifest SHA-256 mismatch for {manifest_path}: actual {actual}, expected {expected}")


async def finalize(root: Path, *, temp_root: Path | None = None, manifest: Path | None = None) -> dict[str, Any]:
    root = guard_root(root, temp_root)
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    dispatches = json.loads((root / "dispatches.json").read_text(encoding="utf-8"))
    manifest_path = Path(manifest) if manifest is not None else Path(prepared.get("manifest") or MANIFEST)
    verify_manifest_sha256(prepared, manifest_path)
    tasks = load_tasks(manifest_path)
    paired = bool(prepared.get("paired"))
    validate_dispatches(tasks, dispatches, paired=paired)
    if paired:
        return await _finalize_paired(root, tasks, prepared, dispatches, temp_root)
    return await _finalize_single(root, tasks, prepared, dispatches, temp_root)


def _print_finalize_result(result: dict[str, Any], artifact: str) -> None:
    if result.get("paired"):
        keys = (
            "task_count",
            "memory_passed",
            "no_memory_passed",
            "paired_diff",
            "both_pass",
            "memory_only",
            "no_memory_only",
            "both_fail",
            "mcnemar_exact_p",
            "elapsed_delta_seconds",
            "interpretation",
        )
        print(json.dumps({**{key: result[key] for key in keys}, "artifact": artifact}))
        return
    print(json.dumps({"passed": result["passed"], "task_count": result["task_count"], "artifact": artifact}))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "read", "finalize"])
    parser.add_argument("--task-dir", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--actor", choices=["controller", "agent"], default="controller")
    parser.add_argument("--temp-root", type=Path, default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--paired", action="store_true")
    parser.add_argument("--retrieval-mode", choices=RETRIEVAL_MODES, default="list_events")
    parser.add_argument("--shared-db", action="store_true")
    parser.add_argument("--query", default=None)
    args = parser.parse_args()
    if args.action == "prepare":
        print(
            asyncio.run(
                prepare(
                    paired=args.paired,
                    seed=args.seed,
                    temp_root=args.temp_root,
                    model=args.model,
                    manifest=args.manifest,
                    retrieval_mode=args.retrieval_mode,
                    shared_db=args.shared_db,
                )
            )
        )
    elif args.action == "read":
        if args.task_dir is None:
            parser.error("--task-dir is required for read")
        print(
            json.dumps(
                asyncio.run(
                    memory(
                        args.task_dir,
                        "read",
                        actor=args.actor,
                        retrieval_mode=args.retrieval_mode,
                        query=args.query,
                        temp_root=args.temp_root,
                        shared_db=args.shared_db,
                    )
                ),
                ensure_ascii=True,
                indent=2,
            )
        )
    else:
        if args.root is None:
            parser.error("--root is required for finalize")
        result = asyncio.run(finalize(args.root, temp_root=args.temp_root, manifest=args.manifest))
        _print_finalize_result(result, str(args.root / "results.json"))


if __name__ == "__main__":
    main()
