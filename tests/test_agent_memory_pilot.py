from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import importlib.util
import json
import platform
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


def harness():
    path = Path(__file__).parents[1] / "scripts" / "agent_memory_pilot.py"
    spec = importlib.util.spec_from_file_location("agent_memory_pilot", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(tmp_path / f"home-{name.lower()}"))


def test_parse_structured_result():
    result = SimpleNamespace(isError=False, structuredContent={"ok": True, "data": {"id": "event-1"}})
    assert harness().parse_result(result) == {"id": "event-1"}


@pytest.mark.parametrize("actual,expected", [(False, 0), (True, 1), ([False], [0]), ({"n": True}, {"n": 1})])
def test_grade_rejects_boolean_number_substitution(tmp_path, actual, expected):
    (tmp_path / "solution.py").write_text(f"def solve(request):\n    return {actual!r}\n", encoding="utf-8")
    task = {"id": "typed", "cases": [{"input": {}, "expected": expected}]}
    assert not harness().grade(task, tmp_path)["passed"]


def test_grade_accepts_equivalent_json_numbers(tmp_path):
    (tmp_path / "solution.py").write_text(
        "def solve(request):\n    return {'n': [1.0, True, None]}\n", encoding="utf-8"
    )
    task = {"id": "typed", "cases": [{"input": {}, "expected": {"n": [1, True, None]}}]}
    assert harness().grade(task, tmp_path)["passed"]


def test_parse_text_result():
    result = SimpleNamespace(
        isError=False,
        structuredContent=None,
        content=[SimpleNamespace(type="text", text=json.dumps({"ok": True, "data": {"events": []}}))],
    )
    assert harness().parse_result(result) == {"events": []}


@pytest.mark.parametrize("protocol_error,body", [(True, {"ok": True}), (False, {"ok": False})])
def test_parse_rejects_errors(protocol_error, body):
    with pytest.raises(ValueError):
        harness().parse_result(SimpleNamespace(isError=protocol_error, structuredContent=body))


def test_parse_rejects_missing_success():
    with pytest.raises(ValueError):
        harness().parse_result(SimpleNamespace(isError=False, structuredContent={"data": {}}))


def test_grade_independent_cases(tmp_path):
    solution = tmp_path / "solution.py"
    solution.write_text("def solve(value):\n    return value['n'] + 1\n", encoding="utf-8")
    task = {"id": "unit", "cases": [{"input": {"n": 2}, "expected": 3}, {"input": {"n": 0}, "expected": 1}]}
    result = harness().grade(task, tmp_path)
    assert result["passed"] is True
    assert result["case_count"] == 2
    solution.write_text("def solve(value):\n    return 3\n", encoding="utf-8")
    result = harness().grade(task, tmp_path)
    assert result["passed"] is False
    assert result["cases"][1]["passed"] is False


def test_grade_rejects_crash_and_timeout(tmp_path):
    task = {"id": "unit", "cases": [{"input": {}, "expected": 1}]}
    (tmp_path / "solution.py").write_text("raise RuntimeError('broken')\n", encoding="utf-8")
    assert harness().grade(task, tmp_path)["passed"] is False
    (tmp_path / "solution.py").write_text("while True: pass\n", encoding="utf-8")
    assert harness().grade(task, tmp_path, timeout=0.1)["passed"] is False


def test_temp_guard_rejects_repo(tmp_path):
    with pytest.raises(ValueError):
        harness().guard_root(Path(__file__).parents[1])


def test_grade_unicode_output(tmp_path):
    (tmp_path / "solution.py").write_text("def solve(value):\n    return value\n", encoding="utf-8")
    task = {"id": "unicode", "cases": [{"input": "é🙂", "expected": "é🙂"}]}
    assert harness().grade(task, tmp_path)["passed"] is True


def test_manifest_ten_distinct_tasks():
    tasks = harness().load_tasks()
    assert len(tasks) == len({task["id"] for task in tasks}) == 10
    assert all(len(task["cases"]) >= 3 and task["decision"] for task in tasks)


def test_dispatches_require_ten_unique_sessions():
    module = harness()
    tasks = module.load_tasks()
    with pytest.raises(ValueError):
        module.validate_dispatches(tasks, {})
    dispatches = {task["id"]: {"session_id": "ses_same", "elapsed_seconds": 1} for task in tasks}
    with pytest.raises(ValueError):
        module.validate_dispatches(tasks, dispatches)
    for index, dispatch in enumerate(dispatches.values()):
        dispatch["session_id"] = f"ses_{index}"
    module.validate_dispatches(tasks, dispatches)


def test_read_actor_distinguishes_controller():
    module = harness()
    calls = [
        {"action": "read", "actor": "controller"},
        {"action": "read", "actor": "agent"},
        {"action": "seed", "actor": "controller"},
    ]
    assert len(module.agent_reads(calls)) == 1


def synthetic_tasks():
    return [
        {
            "id": "T1",
            "goal": "Return the sum of two integers.",
            "decision": "Return a + b.",
            "starter": "def solve(request):\n    return 0\n",
            "cases": [{"input": {"a": 2, "b": 3}, "expected": 5}],
        },
        {
            "id": "T2",
            "goal": "Return the product of two integers.",
            "decision": "Return a * b.",
            "starter": "def solve(request):\n    return 0\n",
            "cases": [{"input": {"a": 2, "b": 3}, "expected": 6}],
        },
        {
            "id": "T3",
            "goal": "Return the difference of two integers.",
            "decision": "Return a - b.",
            "starter": "def solve(request):\n    return 0\n",
            "cases": [{"input": {"a": 5, "b": 3}, "expected": 2}],
        },
    ]


def write_manifest(path: Path, tasks=None):
    payload = {"schema_version": 1, "tasks": tasks if tasks is not None else synthetic_tasks()}
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def fake_memory_writer(module, calls=None):
    calls = calls if calls is not None else []
    environment = module.environment_fingerprint()

    async def fake_memory(task_dir, action, payload=None, actor="controller", **kwargs):
        task_dir = Path(task_dir)
        state = task_dir / ".memory"
        state.mkdir(parents=True, exist_ok=True)
        record = {
            "action": action,
            "actor": actor,
            "payload": payload or {},
            "tool": "save_event" if action != "read" else "fake_read",
            "arguments": {},
            "result": {"ok": True},
            "data": {"event_id": f"evt-{len(calls) + 1}"},
            "initialized": {"serverInfo": {"name": "fake"}},
            "elapsed_seconds": 0.01,
            "at": "2026-01-01T00:00:00+00:00",
            "environment": environment,
        }
        calls.append(record)
        with (state / "calls.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
        return record

    return fake_memory, calls


def install_fake_mcp(monkeypatch, recorded):
    class FakeResult:
        def __init__(self):
            self.isError = False
            self.structuredContent = {"ok": True, "data": {"events": []}}
            self.content: list[object] = []

        def model_dump(self, mode="json"):
            return {"isError": False, "structuredContent": self.structuredContent}

    class FakeSession:
        def __init__(self, reader, writer):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def initialize(self):
            return SimpleNamespace(model_dump=lambda mode="json": {"serverInfo": {"name": "fake"}})

        async def call_tool(self, tool, arguments):
            recorded.append((tool, arguments))
            return FakeResult()

    @contextlib.asynccontextmanager
    async def fake_stdio_client(params, errlog=None):
        yield (object(), object())

    mcp: Any = types.ModuleType("mcp")
    mcp.ClientSession = FakeSession
    mcp.StdioServerParameters = lambda **kwargs: SimpleNamespace(**kwargs)
    client: Any = types.ModuleType("mcp.client")
    stdio: Any = types.ModuleType("mcp.client.stdio")
    stdio.stdio_client = fake_stdio_client
    client.stdio = stdio
    mcp.client = client
    monkeypatch.setitem(sys.modules, "mcp", mcp)
    monkeypatch.setitem(sys.modules, "mcp.client", client)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", stdio)


def test_prepare_runs_with_current_venv_dependencies(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "memory", fake)
    manifest = write_manifest(tmp_path / "manifest.json", synthetic_tasks()[:1])
    root = asyncio.run(module.prepare(temp_root=tmp_path, manifest=manifest, model="test-model"))
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["dependencies"]["mcp"] == importlib.metadata.version("mcp")
    assert prepared["dependencies"]["fastmcp"] == importlib.metadata.version("fastmcp")
    assert prepared["python"] == platform.python_version()
    assert prepared["environment"]["dependencies"] == prepared["dependencies"]
    assert prepared["model"] == "test-model"
    assert prepared["manifest"] == str(manifest.resolve())
    assert prepared["paired"] is False


def test_paired_prepare_creates_isolated_arms_and_deterministic_random_order(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "memory", fake)
    manifest = write_manifest(tmp_path / "manifest.json")
    root_a = asyncio.run(module.prepare(paired=True, seed=11, temp_root=tmp_path, manifest=manifest))
    root_b = asyncio.run(module.prepare(paired=True, seed=11, temp_root=tmp_path, manifest=manifest))
    root_c = asyncio.run(module.prepare(paired=True, seed=99, temp_root=tmp_path, manifest=manifest))
    prepared_a = json.loads((root_a / "prepared.json").read_text(encoding="utf-8"))
    prepared_b = json.loads((root_b / "prepared.json").read_text(encoding="utf-8"))
    prepared_c = json.loads((root_c / "prepared.json").read_text(encoding="utf-8"))
    orders_a = [task["order"] for task in prepared_a["tasks"]]
    orders_b = [task["order"] for task in prepared_b["tasks"]]
    orders_c = [task["order"] for task in prepared_c["tasks"]]
    assert orders_a == orders_b
    assert orders_a != orders_c
    for task in prepared_a["tasks"]:
        task_root = root_a / task["task_id"]
        memory_dir = task_root / "memory"
        no_memory_dir = task_root / "no_memory"
        assert memory_dir.is_dir() and no_memory_dir.is_dir()
        assert (memory_dir / "solution.py").read_text(encoding="utf-8") == (no_memory_dir / "solution.py").read_text(
            encoding="utf-8"
        )
        memory_brief = (memory_dir / "BRIEF.md").read_text(encoding="utf-8")
        no_memory_brief = (no_memory_dir / "BRIEF.md").read_text(encoding="utf-8")
        assert "Retrieve the project's prior decision" in memory_brief
        lowered = no_memory_brief.lower()
        for forbidden in ("decision", "memory", "allbrain"):
            assert forbidden not in lowered
        assert set(task["order"]) == {"memory", "no_memory"}


def test_prepare_shared_db_seeds_decisions_and_distractors(tmp_path, monkeypatch):
    module = harness()
    fake, calls = fake_memory_writer(module)
    monkeypatch.setattr(module, "memory", fake)
    manifest = write_manifest(tmp_path / "manifest.json")
    root = asyncio.run(module.prepare(paired=True, seed=1, temp_root=tmp_path, manifest=manifest, shared_db=True))
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["shared_db"] == str((root / "shared" / "pilot.db").resolve())
    shared_seeds = [
        call for call in calls if call["action"] == "seed" and call["payload"].get("task_id") in {"T1", "T2", "T3"}
    ]
    noise_seeds = [
        call for call in calls if call["action"] == "seed" and str(call["payload"].get("task_id")).startswith("noise-")
    ]
    assert {call["payload"]["task_id"] for call in shared_seeds} == {"T1", "T2", "T3"}
    assert len(shared_seeds) == 3
    assert len(noise_seeds) == len(synthetic_tasks()) * module.DISTRACTORS_PER_TASK


@pytest.mark.parametrize(
    ("b", "c", "expected"),
    [(0, 0, 1.0), (5, 0, 0.0625), (6, 0, 0.03125), (7, 1, 0.0703125)],
)
def test_mcnemar_exact_p_known_values(b, c, expected):
    module = harness()
    assert module.mcnemar_exact_p(b, c) == pytest.approx(expected)


def test_paired_summary_guards_significance_claims():
    module = harness()
    rows = [
        {
            "task_id": f"T{index}",
            "memory_passed": True,
            "no_memory_passed": False,
            "paired_status": "memory_only",
            "elapsed_delta_seconds": 1.0,
        }
        for index in range(6)
    ]
    summary = module.paired_summary(rows)
    assert summary["memory_only"] == 6
    assert summary["mcnemar_exact_p"] == pytest.approx(0.03125)
    assert "no significance" in summary["interpretation"].lower()

    large = [
        {
            "task_id": f"L{index}",
            "memory_passed": True,
            "no_memory_passed": False,
            "paired_status": "memory_only",
            "elapsed_delta_seconds": 1.0,
        }
        for index in range(20)
    ]
    large_summary = module.paired_summary(large)
    assert large_summary["mcnemar_exact_p"] < 0.05
    assert "no significance" not in large_summary["interpretation"].lower()


def assert_paired_finalize_summary(artifact):
    assert artifact["paired"] is True
    assert artifact["task_count"] == 3
    assert artifact["memory_passed"] == 2
    assert artifact["no_memory_passed"] == 2
    assert artifact["paired_diff"] == pytest.approx(0.0)
    assert artifact["both_pass"] == 1
    assert artifact["memory_only"] == 1
    assert artifact["no_memory_only"] == 1
    assert artifact["both_fail"] == 0
    assert artifact["mcnemar_exact_p"] == pytest.approx(1.0)
    assert artifact["elapsed_delta_seconds"] == pytest.approx(5.0)
    assert "no significance" in artifact["interpretation"].lower()


def assert_paired_finalize_rows(artifact):
    statuses = {row["task_id"]: row["paired_status"] for row in artifact["results"]}
    assert statuses == {"T1": "memory_only", "T2": "both_pass", "T3": "no_memory_only"}
    first = artifact["results"][0]
    assert first["memory"]["cases"][0]["passed"] is True
    assert first["memory"]["tokens"] is None and first["memory"]["cost_usd"] is None


def test_paired_finalize_computes_diff_mcnemar_and_rejects_duplicate_sessions(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "memory", fake)
    manifest = write_manifest(tmp_path / "manifest.json")
    root = asyncio.run(module.prepare(paired=True, seed=5, temp_root=tmp_path, manifest=manifest))
    passing = {
        "T1": "def solve(request):\n    return request['a'] + request['b']\n",
        "T2": "def solve(request):\n    return request['a'] * request['b']\n",
        "T3": "def solve(request):\n    return request['a'] - request['b']\n",
    }
    failing = "def solve(request):\n    return 0\n"
    (root / "T1" / "memory" / "solution.py").write_text(passing["T1"], encoding="utf-8")
    (root / "T1" / "no_memory" / "solution.py").write_text(failing, encoding="utf-8")
    (root / "T2" / "memory" / "solution.py").write_text(passing["T2"], encoding="utf-8")
    (root / "T2" / "no_memory" / "solution.py").write_text(passing["T2"], encoding="utf-8")
    (root / "T3" / "memory" / "solution.py").write_text(failing, encoding="utf-8")
    (root / "T3" / "no_memory" / "solution.py").write_text(passing["T3"], encoding="utf-8")
    dispatches = {
        task_id: {
            "memory": {"session_id": f"agent-memory-{index}", "elapsed_seconds": 10.0 + index, "response": "ok"},
            "no_memory": {"session_id": f"agent-control-{index}", "elapsed_seconds": 5.0 + index, "response": "ok"},
        }
        for index, task_id in enumerate(("T1", "T2", "T3"))
    }
    (root / "dispatches.json").write_text(json.dumps(dispatches), encoding="utf-8")
    artifact = asyncio.run(module.finalize(root, temp_root=tmp_path))
    assert_paired_finalize_summary(artifact)
    assert_paired_finalize_rows(artifact)
    assert (root / "results.json").exists()
    duplicate = json.loads(json.dumps(dispatches))
    duplicate["T2"]["memory"]["session_id"] = duplicate["T1"]["memory"]["session_id"]
    (root / "dispatches.json").write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(ValueError):
        asyncio.run(module.finalize(root, temp_root=tmp_path))


def test_paired_finalize_rejects_environment_mismatch(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "memory", fake)
    manifest = write_manifest(tmp_path / "manifest.json", synthetic_tasks()[:1])
    root = asyncio.run(module.prepare(paired=True, seed=1, temp_root=tmp_path, manifest=manifest))
    (root / "dispatches.json").write_text(
        json.dumps(
            {
                "T1": {
                    "memory": {"session_id": "m1", "elapsed_seconds": 1.0},
                    "no_memory": {"session_id": "n1", "elapsed_seconds": 1.0},
                }
            }
        ),
        encoding="utf-8",
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    prepared["environment"]["dependencies"]["mcp"] = "0.0.0"
    (root / "prepared.json").write_text(json.dumps(prepared), encoding="utf-8")
    with pytest.raises(ValueError):
        asyncio.run(module.finalize(root, temp_root=tmp_path))


def test_v2_manifest_p07_clarification_is_unambiguous():
    module = harness()
    manifest = Path(__file__).parents[1] / "benchmarks" / "agent-memory-pilot-tasks-v2.json"
    tasks = module.load_tasks(manifest)
    assert len(tasks) == len({task["id"] for task in tasks}) == 10
    p07 = next(task for task in tasks if task["id"] == "P07-config-overlay")
    decision = p07["decision"]
    lowered = decision.lower()
    assert "absent" in lowered
    assert "not a dictionary" in lowered
    assert "null" in lowered
    assert "yields" in lowered


def test_retrieval_mode_retrieve_memory_and_context_pack_wire_arguments(tmp_path, monkeypatch):
    module = harness()
    recorded = []
    install_fake_mcp(monkeypatch, recorded)
    task_dir = tmp_path / "run" / "P01-pagination" / "memory"
    task_dir.mkdir(parents=True)
    for mode, expected_tool in (("retrieve_memory", "retrieve_memory"), ("context_pack", "get_context_pack")):
        record = asyncio.run(
            module.memory(
                task_dir,
                "read",
                actor="agent",
                retrieval_mode=mode,
                query="pagination cursor",
                temp_root=tmp_path,
            )
        )
        assert record["tool"] == expected_tool
        tool, arguments = recorded[-1]
        assert tool == expected_tool
        assert arguments["query"] == "pagination cursor"
        assert record["arguments"] == arguments
    record = asyncio.run(
        module.memory(task_dir, "read", actor="agent", retrieval_mode="list_events", temp_root=tmp_path)
    )
    assert record["tool"] == "list_events"
    assert recorded[-1][1] == {"type": "decision_explained", "limit": 50}
