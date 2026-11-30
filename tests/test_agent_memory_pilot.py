from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def harness():
    path = Path(__file__).parents[1] / "scripts" / "agent_memory_pilot.py"
    spec = importlib.util.spec_from_file_location("agent_memory_pilot", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
