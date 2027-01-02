"""Regression tests for the clean-up of the domain layer."""

from __future__ import annotations

import ast
import importlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers import make_context

ROOT = Path(__file__).resolve().parents[1]


def _seed_task_events(context, n: int = 4, kind: str = "implementation") -> None:
    for i in range(n):
        context.repository.append_event(
            project_path=context.project_path,
            session_id=context.active_session.id,
            type="task_created",
            source="test",
            payload={"task_id": f"t{i}", "kind": kind, "goal": "write code"},
        )
        context.repository.append_event(
            project_path=context.project_path,
            session_id=context.active_session.id,
            type="task_completed",
            source="test",
            payload={"task_id": f"t{i}", "kind": kind, "summary": "done"},
        )


def _tool_docstring(module_name: str, tool_name: str) -> str:
    captured: dict[str, str] = {}

    class _M:
        def tool(self, fn=None, **kwargs):
            def reg(candidate):
                captured[str(kwargs.get("name") or candidate.__name__)] = candidate.__doc__ or ""
                return candidate

            return reg if fn is None else reg(fn)

        def __getattr__(self, name):
            return lambda *a, **k: lambda fn: fn

    module = importlib.import_module(f"allbrain.server.tools.{module_name}")
    module.register_tools(_M(), object())
    return captured[tool_name]


# ---------------------------------------------------------------------------
# G1: fixed formulas must be labelled honestly (basis field)
# ---------------------------------------------------------------------------
def test_g1_domain_answers_declare_basis(tmp_path) -> None:
    from allbrain.server.tools.counterfactual import generate_counterfactual_impl, rank_alternatives_impl
    from allbrain.server.tools.foresight import evaluate_plan_impl, generate_future_plans_impl
    from allbrain.server.tools.knowledge import estimate_information_gain_impl
    from allbrain.server.tools.scenarios import evaluate_scenarios_impl, generate_scenarios_impl
    from allbrain.server.tools.world import simulate_action_impl

    context = make_context(tmp_path)
    _seed_task_events(context)
    action = "refactor parser"

    answers = {
        "simulate_action": simulate_action_impl(context, action=action, limit=100).data,
        "generate_counterfactual": generate_counterfactual_impl(
            context, action="deploy", limit=100, counterfactual_limit=3
        ).data,
        "rank_alternatives": rank_alternatives_impl(context, actions=["deploy", action], limit=100).data,
        "evaluate_plan": evaluate_plan_impl(context, actions=["run_tests", "deploy"], limit=100, max_horizon=5).data,
        "generate_future_plans": generate_future_plans_impl(
            context, action="deploy", limit=100, foresight_limit=5, max_horizon=5
        ).data,
        "generate_scenarios": generate_scenarios_impl(context, action="deploy", limit=100, scenarios_limit=4).data,
        "evaluate_scenarios": evaluate_scenarios_impl(
            context, action="deploy", scenarios=[{"name": "custom"}], limit=100
        ).data,
        "estimate_information_gain": estimate_information_gain_impl(context, action="collect_history", limit=100).data,
    }
    for name, data in answers.items():
        assert data.get("basis") in {"history", "default_formula"}, f"{name} has no honest basis label"
    # Task-only history says nothing about "refactor parser" or "deploy": these must not claim history.
    assert answers["simulate_action"]["basis"] == "default_formula"
    assert answers["generate_counterfactual"]["basis"] == "default_formula"
    assert answers["evaluate_plan"]["basis"] == "default_formula"
    assert answers["generate_future_plans"]["basis"] == "default_formula"
    assert answers["generate_scenarios"]["basis"] == "default_formula"
    assert answers["evaluate_scenarios"]["basis"] == "default_formula"
    assert answers["rank_alternatives"]["basis"] == "default_formula"
    assert answers["estimate_information_gain"]["basis"] == "default_formula"


def test_g1_pipeline_economic_answer_declares_default_formula(tmp_path) -> None:
    from allbrain.domains.memory.runtime_core import SystemDecisionPipeline

    context = make_context(tmp_path)
    result = SystemDecisionPipeline().run(
        context,
        {"objective_id": "o1", "task_id": "t1", "goal": "g", "kind": "implementation", "expected_value": 50},
        execute_mode="event_only",
    )
    assert result["economic"].get("basis") == "default_formula"


# ---------------------------------------------------------------------------
# G1b: fuzzy matching must not turn task-only history into a deployment prediction
# ---------------------------------------------------------------------------
def test_g1b_pipeline_does_not_fuzzy_match_deploy_to_implementation(tmp_path) -> None:
    from allbrain.domains.memory.runtime_core import SystemDecisionPipeline

    context = make_context(tmp_path)
    _seed_task_events(context)
    result = SystemDecisionPipeline().run(
        context,
        {"objective_id": "o1", "task_id": "t1", "goal": "g", "kind": "deploy", "expected_value": 50},
        execute_mode="event_only",
        simulate_before_execute=True,
        risk_threshold=0.5,
    )
    simulation = result["world_simulation"]
    assert simulation["prediction"]["success_probability"] == pytest.approx(0.35)
    assert simulation["prediction"]["risk"] == pytest.approx(0.8)
    assert "Beta-predicted implementation" not in simulation["prediction"]["explanation"]
    assert "Tests missing" in simulation["prediction"]["explanation"]
    assert result["status"] == "BLOCKED"


def test_g1b_similarity_threshold_rejects_deploy_against_implementation() -> None:
    from allbrain.domains.analysis.world.prediction_learner import BetaPredictor
    from allbrain.domains.analysis.world.transition_learner import TransitionLearner

    predictor = BetaPredictor()
    predictor.update("implementation", success_weight=1.0, failure_weight=0.0)
    assert predictor.find_similar_action("deploy") is None

    learner = TransitionLearner()
    learner._record_transition({"tests": "passed"}, {"deployment": "running"}, "implementation")
    assert learner.find_similar_action("deploy") is None


# ---------------------------------------------------------------------------
# G2: honest docs and dead expression
# ---------------------------------------------------------------------------
def test_g2_unused_limit_is_documented_as_noop() -> None:
    honest = ("compatibility", "no effect", "no-op", "not used", "not read")
    for module_name, tool_name in [
        ("scenarios", "generate_scenarios"),
        ("scenarios", "evaluate_scenarios"),
        ("knowledge", "estimate_information_gain"),
    ]:
        doc = _tool_docstring(module_name, tool_name)
        limit_lines = [line for line in doc.splitlines() if line.strip().startswith("limit:")]
        assert limit_lines, f"{tool_name} documents limit"
        assert any(any(word in line for word in honest) for line in limit_lines), (
            f"{tool_name} claims limit does something while it is ignored: {limit_lines}"
        )


def test_g2_evaluate_plan_docstring_matches_actual_fields() -> None:
    from allbrain.domains.reasoning.foresight.models import FuturePlan

    doc = _tool_docstring("foresight", "evaluate_plan")
    assert "recommended modifications" not in doc
    for field in FuturePlan.model_fields:
        assert field in doc, f"evaluate_plan docstring omits {field}"


def test_g2_world_manager_has_no_unshipped_v041_promise() -> None:
    from allbrain.domains.analysis.world.manager import WorldModel

    doc = WorldModel.from_events.__doc__ or ""
    assert "v0.4.1" not in doc
    assert "ships in" not in doc


def test_g2_knowledge_v2_has_no_dead_voi_lookup() -> None:
    source = (ROOT / "src" / "allbrain" / "server" / "tools" / "knowledge.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "estimate_information_gain_v2_impl":
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            func = stmt.value.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "get"
                and isinstance(func.value, ast.Name)
                and func.value.id == "ACTION_VOI_TABLE"
            ):
                pytest.fail("dead ACTION_VOI_TABLE.get expression is still present")


# ---------------------------------------------------------------------------
# G3: docs promise the 2.0 removals
# ---------------------------------------------------------------------------
def test_g3_docs_list_2_0_removals_and_drop_deleted_packages() -> None:
    maturity = (ROOT / "docs" / "package-maturity.md").read_text(encoding="utf-8")
    architecture = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "| `reducers` |" not in maturity
    assert "| `utils` |" not in maturity
    for module in (
        "engine_state",
        "event_classifiers",
        "diff_utils",
        "coevolution",
        "simulation_steps",
        "context_builder",
        "queues",
        "mock",
    ):
        assert module in architecture


# ---------------------------------------------------------------------------
# G5: ordering in core, honest rule, checked-in baseline ratchet
# ---------------------------------------------------------------------------
def test_g5_ordering_lives_in_core_and_old_path_reexports() -> None:
    import allbrain.core.ordering as core_ordering
    import allbrain.domains.memory.foundations.ordering as old_ordering

    assert old_ordering.canonical_event_sort is core_ordering.canonical_event_sort
    assert old_ordering.canonical_event_keys is core_ordering.canonical_event_keys


def test_g5_non_memory_contexts_import_core_ordering() -> None:
    domains = ROOT / "src" / "allbrain" / "domains"
    for context in ("analysis", "collaboration", "governance", "learning", "reasoning"):
        for path in (domains / context).rglob("*.py"):
            if "collaboration" in path.parts and "conflict" in path.parts:
                continue
            text = path.read_text(encoding="utf-8-sig")
            assert "allbrain.domains.memory.foundations.ordering" not in text, path


def _copy_checker(root: Path) -> Path:
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts" / "check_architecture.py"
    shutil.copy(ROOT / "scripts" / "check_architecture.py", script)
    return script


def test_g5_checker_accepts_repo_with_baseline() -> None:
    result = subprocess.run(
        [sys.executable, "scripts/check_architecture.py"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "OK: architecture import boundaries passed" in result.stdout
    assert (ROOT / "scripts" / "architecture_edge_baseline.txt").is_file()


def test_g5_checker_rejects_new_cross_context_import(tmp_path) -> None:
    root = tmp_path / "repo"
    script = _copy_checker(root)
    (script.parent / "architecture_edge_baseline.txt").write_text("", encoding="utf-8")
    target = root / "src" / "allbrain" / "domains" / "analysis" / "world" / "__init__.py"
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    source = root / "src" / "allbrain" / "domains" / "reasoning" / "new_mod.py"
    source.parent.mkdir(parents=True)
    source.write_text("from allbrain.domains.analysis.world import WorldModel\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "scripts/check_architecture.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, result.stdout
    assert "new cross-context" in result.stderr


def test_g5_checker_rejects_stale_baseline_entry(tmp_path) -> None:
    root = tmp_path / "repo"
    script = _copy_checker(root)
    (script.parent / "architecture_edge_baseline.txt").write_text(
        "domains.reasoning.gone|allbrain.domains.analysis.world\n", encoding="utf-8"
    )
    package = root / "src" / "allbrain" / "domains" / "reasoning"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "scripts/check_architecture.py"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0, result.stdout
    assert "no longer exists" in result.stderr
