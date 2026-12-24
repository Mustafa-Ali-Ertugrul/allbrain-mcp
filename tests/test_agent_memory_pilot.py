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
    for name in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.setenv(name, str(tmp_path / f"home-{name.lower()}"))
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)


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


def fake_memory_writer(module, calls=None, *, read_data_factory=None):
    calls = calls if calls is not None else []
    environment = module.environment_fingerprint()

    async def fake_batch(task_dir, requests, **_kwargs):
        records = []
        for request in requests:
            log_dir = Path(request["log_dir"])
            state = log_dir / ".memory"
            state.mkdir(parents=True, exist_ok=True)
            action, retrieval_mode = request["action"], request["retrieval_mode"]
            if action == "read" and read_data_factory is not None:
                data = read_data_factory(log_dir, retrieval_mode, request["arguments"])
            elif action == "read" and retrieval_mode == "list_events":
                data = {"events": []}
            elif action == "read" and retrieval_mode == "retrieve_memory":
                data = {"memories": [], "similar_workflows": [], "failure_patterns": []}
            elif action == "read":
                data = {"memory": {"memories": []}, "recent_events": []}
            else:
                data = {"id": f"mem-{len(calls) + 1}", "event_id": f"evt-{len(calls) + 1}"}
            record = {
                "action": action,
                "actor": request["actor"],
                "tool": request["tool"],
                "arguments": request["arguments"],
                "result": {"ok": True},
                "data": data,
                "initialized": {"serverInfo": {"name": "fake"}},
                "elapsed_seconds": 0.01,
                "at": "2026-01-01T00:00:00+00:00",
                "environment": environment,
                "retrieval_mode": retrieval_mode if action == "read" else None,
            }
            calls.append(record)
            records.append(record)
            with (state / "calls.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        return records

    return fake_batch, calls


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
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
    manifest = write_manifest(tmp_path / "manifest.json")
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=1,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="retrieve_memory",
            shared_db=True,
        )
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["shared_db"] == str((root / "shared" / "pilot.db").resolve())
    seed_calls = [call for call in calls if call["action"] == "seed"]
    assert len(seed_calls) == len(synthetic_tasks()) * (1 + module.DISTRACTORS_PER_TASK)
    assert all(call["tool"] == "remember" for call in seed_calls)
    assert all(call["arguments"]["kind"] == "decision" for call in seed_calls)
    task_ids = {task["id"] for task in synthetic_tasks()}
    seeded_contents = [call["arguments"]["content"] for call in seed_calls]
    seeded_titles = [call["arguments"]["title"] for call in seed_calls]
    for task in synthetic_tasks():
        assert task["decision"] in seeded_contents
    for text in [*seeded_contents, *seeded_titles]:
        lowered = text.lower()
        assert "noise distractor" not in lowered
        assert "ignore" not in lowered
        for task_id in task_ids:
            assert task_id not in text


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
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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


def test_v2_distractors_are_plausible_and_free_of_trivial_markers():
    manifest_path = Path(__file__).parents[1] / "benchmarks" / "agent-memory-pilot-tasks-v2.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tasks = manifest["tasks"]
    distractors = manifest.get("distractors")
    assert isinstance(distractors, list)
    assert len(distractors) >= len(tasks) * 2
    task_ids = [task["id"] for task in tasks]
    seen_decisions: set[str] = set()
    for item in distractors:
        assert isinstance(item, dict)
        title = item.get("title", "")
        decision = item.get("decision", "")
        assert isinstance(title, str) and title.strip()
        assert isinstance(decision, str) and len(decision.strip()) >= 20
        assert decision not in seen_decisions
        seen_decisions.add(decision)
        combined = f"{title} {decision}"
        lowered = combined.lower()
        assert "noise distractor" not in lowered
        assert "distractor" not in lowered
        assert "ignore" not in lowered
        for task_id in task_ids:
            assert task_id not in combined
            assert task_id.split("-", 1)[0] not in combined


def test_default_query_derived_from_goal_and_brief_documents_query_flag(tmp_path, monkeypatch):
    module = harness()
    recorded = []
    install_fake_mcp(monkeypatch, recorded)
    task = synthetic_tasks()[0]
    task["id"] = "P01-pagination"
    task["goal"] = "Fix solve(request) returning {items, next_cursor} for a cursor-paginated audit feed."
    memory_dir = tmp_path / "run" / "P01-pagination" / "memory"
    helper = module.helper_command(
        memory_dir,
        retrieval_mode="retrieve_memory",
        temp_root=tmp_path,
        shared_db=True,
    )
    memory_brief = module.build_brief(task, helper)
    no_memory_brief = module.build_brief(task, None)
    assert "--query" in memory_brief
    assert "--query" not in no_memory_brief
    assert "retrieval_hit" not in memory_brief
    assert task["decision"] not in memory_brief
    module._write_arm(task, memory_dir, memory_brief)
    record = asyncio.run(
        module.memory(
            memory_dir,
            "read",
            actor="agent",
            retrieval_mode="retrieve_memory",
            temp_root=tmp_path,
            shared_db=True,
        )
    )
    used_query = record["arguments"]["query"]
    assert "P01-pagination" not in used_query
    assert "P01" not in used_query
    assert "cursor-paginated audit feed" in used_query


def test_paired_prepare_records_effective_seed_when_none(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
    manifest = write_manifest(tmp_path / "manifest.json")
    root_default = asyncio.run(module.prepare(paired=True, seed=None, temp_root=tmp_path, manifest=manifest))
    root_zero = asyncio.run(module.prepare(paired=True, seed=0, temp_root=tmp_path, manifest=manifest))
    prepared_default = json.loads((root_default / "prepared.json").read_text(encoding="utf-8"))
    prepared_zero = json.loads((root_zero / "prepared.json").read_text(encoding="utf-8"))
    assert prepared_default["seed"] == 0
    assert [t["order"] for t in prepared_default["tasks"]] == [t["order"] for t in prepared_zero["tasks"]]


def test_prepare_records_retrieval_hit_prints_summary_and_warns_on_zero_hits(tmp_path, monkeypatch, capsys):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
    manifest = write_manifest(tmp_path / "manifest.json", synthetic_tasks()[:2])
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=2,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="retrieve_memory",
            shared_db=True,
        )
    )
    captured = capsys.readouterr()
    combined = f"{captured.out}\n{captured.err}"
    assert "0/2" in combined
    assert "warning" in combined.lower()
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["retrieval_hit_count"] == 0
    assert prepared["retrieval_task_count"] == 2
    for task_entry in prepared["tasks"]:
        assert task_entry["retrieval_hit"] is False
        assert task_entry["retrieval_rank"] is None
        brief = (Path(task_entry["memory"]["directory"]) / "BRIEF.md").read_text(encoding="utf-8")
        assert "retrieval_hit" not in brief
        assert "retrieval_rank" not in brief


def test_context_pack_retrieval_hit_ignores_recent_events_and_records_leak(tmp_path, monkeypatch):
    module = harness()
    tasks = synthetic_tasks()[:1]
    decision = tasks[0]["decision"]

    def fake_read(_task_dir, _mode, _arguments):
        return {
            "memory": {"memories": []},
            "recent_events": [
                {
                    "id": "evt-1",
                    "type": "final_decision_recorded",
                    "payload_preview": f"kind=decision; summary={decision}",
                }
            ],
        }

    fake, _ = fake_memory_writer(module, read_data_factory=fake_read)
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
    manifest = write_manifest(tmp_path / "manifest.json", tasks)
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=1,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="context_pack",
            shared_db=True,
        )
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    task_entry = prepared["tasks"][0]
    assert task_entry["retrieval_hit"] is False
    assert task_entry["retrieval_rank"] is None
    assert task_entry["recent_event_leak"] is True


def test_shared_db_refuses_list_events(tmp_path):
    module = harness()
    manifest = write_manifest(tmp_path / "manifest.json", synthetic_tasks()[:1])
    with pytest.raises(ValueError, match="list_events"):
        asyncio.run(
            module.prepare(
                paired=True,
                seed=1,
                temp_root=tmp_path,
                manifest=manifest,
                retrieval_mode="list_events",
                shared_db=True,
            )
        )
    task_dir = tmp_path / "run" / "T1" / "memory"
    task_dir.mkdir(parents=True)
    with pytest.raises(ValueError, match="list_events"):
        asyncio.run(
            module.memory(
                task_dir,
                "read",
                actor="agent",
                retrieval_mode="list_events",
                temp_root=tmp_path,
                shared_db=True,
            )
        )


def test_finalize_refuses_manifest_sha256_mismatch(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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
    altered = synthetic_tasks()[:1]
    altered[0]["decision"] = "Changed decision after prepare."
    write_manifest(manifest, altered)
    with pytest.raises(ValueError, match="SHA-256|sha256|manifest"):
        asyncio.run(module.finalize(root, temp_root=tmp_path))


def test_paired_finalize_rejects_platform_mismatch(tmp_path, monkeypatch):
    module = harness()
    fake, _ = fake_memory_writer(module)
    monkeypatch.setattr(module, "_run_stdio_batch", fake)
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
    prepared["environment"]["platform"] = "DifferentOS-0.0"
    (root / "prepared.json").write_text(json.dumps(prepared), encoding="utf-8")
    with pytest.raises(ValueError, match="environment"):
        asyncio.run(module.finalize(root, temp_root=tmp_path))


def _write_v2_subset_manifest(path: Path, task_ids: tuple[str, ...]) -> tuple[Path, list[dict[str, Any]]]:
    v2_path = Path(__file__).parents[1] / "benchmarks" / "agent-memory-pilot-tasks-v2.json"
    raw = json.loads(v2_path.read_text(encoding="utf-8"))
    selected = [task for task in raw["tasks"] if task["id"] in task_ids]
    payload: dict[str, Any] = {"schema_version": 2, "tasks": selected}
    if "distractors" in raw:
        payload["distractors"] = raw["distractors"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path, selected


def test_real_stdio_list_events_stores_and_retrieves_full_decision(tmp_path):
    module = harness()
    manifest, selected = _write_v2_subset_manifest(
        tmp_path / "v2-subset.json", ("P01-pagination", "P07-config-overlay")
    )
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=3,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="list_events",
            shared_db=False,
        )
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    assert prepared["retrieval_hit_count"] == 2
    by_id = {task["id"]: task for task in selected}
    for task_entry in prepared["tasks"]:
        assert task_entry["retrieval_hit"] is True
        memory_dir = Path(task_entry["memory"]["directory"])
        no_memory_dir = Path(task_entry["no_memory"]["directory"])
        assert not (no_memory_dir / ".memory").exists()
        read_record = asyncio.run(
            module.memory(
                memory_dir,
                "read",
                actor="agent",
                retrieval_mode="list_events",
                temp_root=tmp_path,
                shared_db=False,
            )
        )
        events = read_record["data"].get("events", [])
        decisions = [event.get("payload", {}).get("decision", "") for event in events]
        assert by_id[task_entry["task_id"]]["decision"] in decisions


def test_real_stdio_retrieve_memory_shared_db_stores_and_searches_decisions(tmp_path):
    module = harness()
    manifest, selected = _write_v2_subset_manifest(
        tmp_path / "v2-subset.json", ("P01-pagination", "P07-config-overlay")
    )
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=3,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="retrieve_memory",
            shared_db=True,
        )
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    by_id = {task["id"]: task for task in selected}
    assert prepared["shared_seed_count"] == len(selected) * (1 + module.DISTRACTORS_PER_TASK)
    for task_entry in prepared["tasks"]:
        memory_dir = Path(task_entry["memory"]["directory"])
        read_record = asyncio.run(
            module.memory(
                memory_dir,
                "read",
                actor="agent",
                retrieval_mode="retrieve_memory",
                temp_root=tmp_path,
                shared_db=True,
            )
        )
        assert read_record["tool"] == "retrieve_memory"
        assert task_entry["task_id"] not in read_record["arguments"]["query"]
        stored_active = read_record["data"]["search"]["stored_active"]["project"]
        assert stored_active == len(selected) * (1 + module.DISTRACTORS_PER_TASK)
        memories = read_record["data"]["memories"]
        expected = by_id[task_entry["task_id"]]["decision"]
        assert any(expected in str(item.get("content") or "") for item in memories)
        assert task_entry["retrieval_hit"] is True
        assert isinstance(task_entry["retrieval_rank"], int) and task_entry["retrieval_rank"] >= 1


def test_real_stdio_context_pack_shared_db_stores_and_tracks_recent_event_leak(tmp_path):
    module = harness()
    manifest, selected = _write_v2_subset_manifest(
        tmp_path / "v2-subset.json", ("P01-pagination", "P07-config-overlay")
    )
    root = asyncio.run(
        module.prepare(
            paired=True,
            seed=3,
            temp_root=tmp_path,
            manifest=manifest,
            retrieval_mode="context_pack",
            shared_db=True,
        )
    )
    prepared = json.loads((root / "prepared.json").read_text(encoding="utf-8"))
    by_id = {task["id"]: task for task in selected}
    for task_entry in prepared["tasks"]:
        memory_dir = Path(task_entry["memory"]["directory"])
        read_record = asyncio.run(
            module.memory(
                memory_dir,
                "read",
                actor="agent",
                retrieval_mode="context_pack",
                temp_root=tmp_path,
                shared_db=True,
            )
        )
        assert read_record["tool"] == "get_context_pack"
        assert task_entry["task_id"] not in read_record["arguments"]["query"]
        memory_section = read_record["data"]["memory"]
        assert memory_section["search"]["stored_active"]["project"] == len(selected) * (1 + module.DISTRACTORS_PER_TASK)
        expected = by_id[task_entry["task_id"]]["decision"]
        assert any(expected in str(item.get("content") or "") for item in memory_section["memories"])
        assert task_entry["retrieval_hit"] is True
        assert isinstance(task_entry["retrieval_rank"], int) and task_entry["retrieval_rank"] >= 1
        assert isinstance(task_entry["recent_event_leak"], bool)
