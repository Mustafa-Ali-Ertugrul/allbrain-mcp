"""Static preflight checks for the Windows CI job in ``.github/workflows/ci.yml``.

GitHub Actions is the only environment that can prove ``windows-latest`` executes
successfully. These tests pin the committed workflow contract locally so that a
drift in the YAML fails in a normal test run instead of on the remote runner.

Every structural assertion reads the parsed YAML document. PyYAML is part of the
locked dev dependency tree, so it is imported at module scope: a missing PyYAML
fails collection loudly instead of skipping the contract.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"

WINDOWS_JOB = "windows-test"
EXPECTED_MATRIX = ["3.12", "3.13"]
REQUIRED_JOBS = (
    "lint",
    "security",
    "test",
    "postgres-contract",
    "installer-smoke",
    "broker-contracts",
    "windows-test",
)
INTEGRATION_ENV_VARS = (
    "ALLBRAIN_TEST_POSTGRES_URL",
    "ALLBRAIN_TEST_REDIS_URL",
    "ALLBRAIN_TEST_AMQP_URL",
)
FORBIDDEN_SYNC_EXTRAS = ("postgres", "distributed")
COVERAGE_GATE = "84"
PROJECT_ROOTS_VAR = "ALLBRAIN_ALLOWED_PROJECT_ROOTS"
UNSET_MARKERS = (
    f"Remove-Item Env:{PROJECT_ROOTS_VAR}",
    f"unset {PROJECT_ROOTS_VAR}",
)


def load_workflow(path: Path = WORKFLOW_PATH) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    document = yaml.safe_load(text)
    assert isinstance(document, dict), "workflow must parse to a mapping"
    return document


def workflow_jobs(document: dict[str, Any]) -> dict[str, Any]:
    jobs = document.get("jobs")
    assert isinstance(jobs, dict) and jobs, "workflow has no jobs section"
    return jobs


def job_names(document: dict[str, Any]) -> set[str]:
    return set(workflow_jobs(document))


def windows_job(document: dict[str, Any]) -> dict[str, Any]:
    jobs = workflow_jobs(document)
    assert WINDOWS_JOB in jobs, f"missing job: {WINDOWS_JOB}"
    job = jobs[WINDOWS_JOB]
    assert isinstance(job, dict), f"job {WINDOWS_JOB} must be a mapping"
    return job


def needs_jobs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs")
    if needs is None:
        return set()
    if isinstance(needs, str):
        return {needs}
    return set(needs)


def matrix_versions(job: dict[str, Any]) -> list[Any]:
    strategy = job.get("strategy")
    if not isinstance(strategy, dict):
        return []
    matrix = strategy.get("matrix")
    if not isinstance(matrix, dict):
        return []
    versions = matrix.get("python-version")
    if not isinstance(versions, list):
        return []
    return versions


def run_steps(job: dict[str, Any]) -> list[tuple[int, str]]:
    """Return ``(step index, run script)`` for every step that has a run script."""
    steps = []
    for index, step in enumerate(job.get("steps") or []):
        if not isinstance(step, dict):
            continue
        run = step.get("run")
        if isinstance(run, str) and run.strip():
            steps.append((index, run))
    return steps


def command_lines(job: dict[str, Any]) -> list[tuple[int, int, str]]:
    """Flatten run scripts to ``(step index, line index, command)`` in execution order."""
    commands = []
    for step_index, run in run_steps(job):
        for line_index, line in enumerate(run.splitlines()):
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                commands.append((step_index, line_index, stripped))
    return commands


def matching_run(job: dict[str, Any], prefix: str) -> list[str]:
    return [command for _, _, command in command_lines(job) if command.startswith(prefix)]


def command_positions(job: dict[str, Any], predicate: Callable[[str], bool]) -> list[tuple[int, int]]:
    return [(step, line) for step, line, command in command_lines(job) if predicate(command)]


def flag_values(command: str, flag: str) -> list[str]:
    tokens = command.split()
    values = []
    for index, token in enumerate(tokens):
        if token == flag and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith(f"{flag}="):
            values.append(token.split("=", 1)[1])
    return values


def extra_names(command: str) -> set[str]:
    return set(flag_values(command, "--extra"))


def has_cov_flag(command: str) -> bool:
    return any(token == "--cov" or token.startswith("--cov=") for token in command.split())


def coverage_gate(command: str) -> str | None:
    values = flag_values(command, "--cov-fail-under")
    return values[0] if values else None


def has_parallel_auto(command: str) -> bool:
    tokens = command.split()
    for index, token in enumerate(tokens):
        if token in ("-n", "--numprocesses") and index + 1 < len(tokens) and tokens[index + 1] == "auto":
            return True
        if token in ("-nauto", "--numprocesses=auto"):
            return True
    return False


def job_env(job: dict[str, Any]) -> dict[str, Any]:
    env = job.get("env")
    if env is None:
        return {}
    assert isinstance(env, dict), "job env must be a mapping"
    return env


def workflow_env(document: dict[str, Any]) -> dict[str, Any]:
    env = document.get("env")
    if env is None:
        return {}
    assert isinstance(env, dict), "workflow env must be a mapping"
    return env


def effective_env(document: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Return the job environment after job-level keys override workflow-level keys."""
    merged = dict(workflow_env(document))
    merged.update(job_env(job))
    return merged


def looks_like_windows_absolute(component: str) -> bool:
    return len(component) > 2 and component[0].isalpha() and component[1] == ":" and component[2] in ("\\", "/")


def unix_style_project_roots(value: str) -> bool:
    """True when a project-roots value would break on Windows.

    ``src/allbrain/config.py`` splits on ``;`` on Windows, so the workflow-level
    value ``/home/runner:/tmp`` collapses to one non-existent root, or to a
    colon-separated Unix list that no Windows drive can match.
    """
    for part in value.split(";"):
        component = part.strip()
        if not component:
            continue
        if component.startswith("/"):
            return True
        if ":" in component and not looks_like_windows_absolute(component):
            return True
    return False


def continue_on_error_entries(document: dict[str, Any]) -> list[str]:
    offenders = []
    for name, job in workflow_jobs(document).items():
        if not isinstance(job, dict):
            continue
        if job.get("continue-on-error") is True:
            offenders.append(name)
        for index, step in enumerate(job.get("steps") or []):
            if isinstance(step, dict) and step.get("continue-on-error") is True:
                offenders.append(f"{name}.steps[{index}]")
    return offenders


def assert_required_jobs(document: dict[str, Any]) -> None:
    missing = [job for job in REQUIRED_JOBS if job not in job_names(document)]
    assert not missing, f"missing jobs: {missing}"


def assert_windows_runner(job: dict[str, Any]) -> None:
    runner = job.get("runs-on")
    assert runner == "windows-latest", f"{WINDOWS_JOB} must run on windows-latest, got {runner!r}"


def assert_windows_needs(job: dict[str, Any]) -> None:
    needs = needs_jobs(job)
    assert needs == {"lint", "security"}, (
        f"{WINDOWS_JOB} must depend on exactly lint and security, got {sorted(needs)!r}"
    )


def assert_windows_matrix(job: dict[str, Any]) -> None:
    versions = matrix_versions(job)
    assert versions == EXPECTED_MATRIX, f"{WINDOWS_JOB} matrix must be exactly 3.12 and 3.13, got {versions!r}"


def assert_failure_policy(document: dict[str, Any]) -> None:
    job = windows_job(document)
    assert "continue-on-error" not in job, f"{WINDOWS_JOB} must not soften failures with continue-on-error"
    offenders = continue_on_error_entries(document)
    assert not offenders, f"no job may ignore failures with continue-on-error: true, found {offenders}"


def assert_no_services(job: dict[str, Any]) -> None:
    assert "services" not in job, f"{WINDOWS_JOB} must not require service containers"


def assert_windows_project_roots(document: dict[str, Any]) -> None:
    """Reject an inherited Unix-only ``ALLBRAIN_ALLOWED_PROJECT_ROOTS`` on Windows.

    ``tests/conftest.py`` uses ``os.environ.setdefault``, so the workflow-level
    value reaches Windows unchanged unless the job overrides or unsets it.
    """
    job = windows_job(document)
    value = effective_env(document, job).get(PROJECT_ROOTS_VAR)
    if value is None or value == "":
        return
    assert isinstance(value, str), f"{PROJECT_ROOTS_VAR} must be a string, got {value!r}"
    if not unix_style_project_roots(value):
        return
    reason = (
        f"{WINDOWS_JOB} inherits Unix-style {PROJECT_ROOTS_VAR}={value!r} and never unsets it "
        "before pytest; on Windows that value is one non-existent root, so conftest's "
        "home/temp default never applies"
    )
    unset = command_positions(job, lambda command: any(marker in command for marker in UNSET_MARKERS))
    pytest_positions = command_positions(job, lambda command: command.startswith("uv run pytest"))
    assert unset, reason
    assert pytest_positions, reason
    assert min(unset) < min(pytest_positions), reason


def assert_windows_sync(job: dict[str, Any]) -> None:
    sync = matching_run(job, "uv sync")
    assert len(sync) == 1, f"expected exactly one uv sync step, found {len(sync)}: {sync!r}"
    command = sync[0]
    groups = set(flag_values(command, "--group"))
    assert "dev" in groups, f"windows sync must install the dev group: {command!r}"
    forbidden = sorted(extra_names(command) & set(FORBIDDEN_SYNC_EXTRAS))
    assert not forbidden, f"windows sync must not request forbidden extras {forbidden}"


def assert_windows_pytest(job: dict[str, Any]) -> None:
    runs = matching_run(job, "uv run pytest")
    assert len(runs) == 1, f"expected exactly one uv run pytest step, found {len(runs)}: {runs!r}"
    command = runs[0]
    assert has_cov_flag(command), f"windows pytest command must include --cov: {command!r}"
    gate = coverage_gate(command)
    assert gate == COVERAGE_GATE, f"windows pytest coverage gate must be --cov-fail-under={COVERAGE_GATE}, got {gate!r}"
    assert has_parallel_auto(command), f"windows pytest command must pass -n auto: {command!r}"


def assert_integration_urls_unset(job: dict[str, Any]) -> None:
    env = job_env(job)
    for variable in INTEGRATION_ENV_VARS:
        value = env.get(variable)
        assert value in (None, ""), f"{variable} must stay empty or unset on windows-latest, got {value!r}"


def assert_windows_contract(path: Path = WORKFLOW_PATH) -> None:
    """Raise ``AssertionError`` when the workflow drifts from the windows contract."""
    document = load_workflow(path)
    assert_required_jobs(document)
    job = windows_job(document)
    assert_windows_runner(job)
    assert_windows_needs(job)
    assert_windows_matrix(job)
    assert_failure_policy(document)
    assert_no_services(job)
    assert_windows_sync(job)
    assert_windows_pytest(job)
    assert_integration_urls_unset(job)
    assert_windows_project_roots(document)


def write_workflow(document: dict[str, Any], path: Path) -> Path:
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def test_workflow_file_is_present_and_parses() -> None:
    assert WORKFLOW_PATH.is_file(), f"missing workflow: {WORKFLOW_PATH}"
    assert load_workflow().get("name") == "CI"


def test_existing_jobs_remain_present() -> None:
    assert_required_jobs(load_workflow())


def test_windows_job_targets_windows_latest_after_lint_and_security() -> None:
    job = windows_job(load_workflow())
    assert_windows_runner(job)
    assert_windows_needs(job)


def test_windows_matrix_is_exactly_312_and_313() -> None:
    assert_windows_matrix(windows_job(load_workflow()))


def test_windows_job_never_continues_on_error() -> None:
    assert_failure_policy(load_workflow())


def test_windows_sync_uses_dev_group_without_heavy_extras() -> None:
    assert_windows_sync(windows_job(load_workflow()))


def test_windows_pytest_enforces_coverage_and_parallelism() -> None:
    assert_windows_pytest(windows_job(load_workflow()))


def test_windows_integration_service_urls_are_unset() -> None:
    job = windows_job(load_workflow())
    assert_no_services(job)
    assert_integration_urls_unset(job)


def test_windows_project_roots_are_overridden_or_unset() -> None:
    assert_windows_project_roots(load_workflow())


def test_committed_workflow_matches_contract() -> None:
    assert_windows_contract()


Mutation = Callable[[dict[str, Any]], None]


def _set_runner(document: dict[str, Any]) -> None:
    windows_job(document)["runs-on"] = "ubuntu-latest"


def _drop_security_need(document: dict[str, Any]) -> None:
    windows_job(document)["needs"] = ["lint"]


def _add_extra_need(document: dict[str, Any]) -> None:
    windows_job(document)["needs"] = ["lint", "security", "test"]


def _shrink_matrix(document: dict[str, Any]) -> None:
    windows_job(document)["strategy"]["matrix"]["python-version"] = ["3.12"]


def _grow_matrix(document: dict[str, Any]) -> None:
    windows_job(document)["strategy"]["matrix"]["python-version"] = ["3.12", "3.13", "3.14"]


def _continue_on_error_job(document: dict[str, Any]) -> None:
    windows_job(document)["continue-on-error"] = True


def _continue_on_error_other_job(document: dict[str, Any]) -> None:
    document["jobs"]["lint"]["steps"][0]["continue-on-error"] = True


def _add_postgres_extra(document: dict[str, Any]) -> None:
    job = windows_job(document)
    job["steps"] = [
        step
        if not (isinstance(step, dict) and str(step.get("run", "")).startswith("uv sync"))
        else {**step, "run": f"{step['run']} --extra postgres"}
        for step in job["steps"]
    ]


def _add_distributed_extra(document: dict[str, Any]) -> None:
    job = windows_job(document)
    job["steps"] = [
        step
        if not (isinstance(step, dict) and str(step.get("run", "")).startswith("uv sync"))
        else {**step, "run": f"{step['run']} --extra distributed"}
        for step in job["steps"]
    ]


def _drop_dev_group(document: dict[str, Any]) -> None:
    job = windows_job(document)
    job["steps"] = [
        step
        if not (isinstance(step, dict) and str(step.get("run", "")).startswith("uv sync"))
        else {**step, "run": str(step["run"]).replace("--group dev", "--group test")}
        for step in job["steps"]
    ]


def _duplicate_sync(document: dict[str, Any]) -> None:
    windows_job(document)["steps"].append({"run": "uv sync --group dev"})


def _rewrite_pytest_step(document: dict[str, Any], transform: Callable[[str], str]) -> None:
    job = windows_job(document)
    job["steps"] = [
        {**step, "run": transform(step["run"])}
        if isinstance(step, dict) and isinstance(step.get("run"), str) and "uv run pytest" in step["run"]
        else step
        for step in job["steps"]
    ]


def _lower_coverage_gate(document: dict[str, Any]) -> None:
    _rewrite_pytest_step(document, lambda run: run.replace("--cov-fail-under=84", "--cov-fail-under=70"))


def _disable_parallelism(document: dict[str, Any]) -> None:
    _rewrite_pytest_step(document, lambda run: run.replace("-n auto", "-n 0"))


def _strip_roots_unset(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if isinstance(run, str) and any(marker in run for marker in UNSET_MARKERS):
            step["run"] = "\n".join(
                line for line in run.splitlines() if not any(marker in line for marker in UNSET_MARKERS)
            )


def _rename_roots_unset_target(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if isinstance(run, str) and UNSET_MARKERS[0] in run:
            step["run"] = run.replace(UNSET_MARKERS[0], "Remove-Item Env:ALLBRAIN_OTHER_VAR")


def _unset_roots_after_pytest(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if not isinstance(run, str) or not any(marker in run for marker in UNSET_MARKERS):
            continue
        unset = [line for line in run.splitlines() if any(marker in line for marker in UNSET_MARKERS)]
        rest = [line for line in run.splitlines() if not any(marker in line for marker in UNSET_MARKERS)]
        step["run"] = "\n".join(rest + unset)


def _set_windows_roots_override(document: dict[str, Any]) -> None:
    job = windows_job(document)
    job.setdefault("env", {})[PROJECT_ROOTS_VAR] = r"C:\Users\runneradmin;C:\Windows\Temp"


def _add_services(document: dict[str, Any]) -> None:
    windows_job(document)["services"] = {"postgres": {"image": "postgres:17"}}


def _make_url_factory(variable: str, value: str) -> Mutation:
    def mutate(document: dict[str, Any]) -> None:
        job = windows_job(document)
        job.setdefault("env", {})[variable] = value

    return mutate


def _remove_existing_job(document: dict[str, Any]) -> None:
    del document["jobs"]["postgres-contract"]


DRIFT_MUTATIONS: tuple[tuple[str, Mutation, str], ...] = (
    ("runner", _set_runner, "windows-latest"),
    ("needs-missing", _drop_security_need, "lint and security"),
    ("needs-extra", _add_extra_need, "lint and security"),
    ("matrix-missing", _shrink_matrix, "3.12 and 3.13"),
    ("matrix-extra", _grow_matrix, "3.12 and 3.13"),
    ("continue-on-error-job", _continue_on_error_job, "soften failures"),
    ("continue-on-error-step", _continue_on_error_other_job, "continue-on-error: true"),
    ("extra-postgres", _add_postgres_extra, "forbidden extras"),
    ("extra-distributed", _add_distributed_extra, "forbidden extras"),
    ("sync-group", _drop_dev_group, "dev group"),
    ("sync-duplicate", _duplicate_sync, "exactly one uv sync"),
    ("coverage-gate", _lower_coverage_gate, "cov-fail-under=84"),
    ("parallelism", _disable_parallelism, "-n auto"),
    ("services", _add_services, "service containers"),
    ("roots-unset-stripped", _strip_roots_unset, "never unsets it before pytest"),
    ("roots-unset-wrong-variable", _rename_roots_unset_target, "never unsets it before pytest"),
    ("roots-unset-after-pytest", _unset_roots_after_pytest, "never unsets it before pytest"),
    (
        "url-postgres",
        _make_url_factory("ALLBRAIN_TEST_POSTGRES_URL", "postgresql://localhost:5432/allbrain"),
        "ALLBRAIN_TEST_POSTGRES_URL",
    ),
    (
        "url-redis",
        _make_url_factory("ALLBRAIN_TEST_REDIS_URL", "redis://localhost:6379/0"),
        "ALLBRAIN_TEST_REDIS_URL",
    ),
    (
        "url-amqp",
        _make_url_factory("ALLBRAIN_TEST_AMQP_URL", "amqp://guest:guest@localhost:5672/"),
        "ALLBRAIN_TEST_AMQP_URL",
    ),
)


@pytest.fixture
def contract_copy(tmp_path: Path) -> Path:
    return write_workflow(load_workflow(), tmp_path / "ci.yml")


def test_round_tripped_copy_still_passes(contract_copy: Path) -> None:
    """Sanity guard: the YAML dump/parse path does not itself trip the contract."""
    assert_windows_contract(contract_copy)


@pytest.mark.parametrize(
    ("mutator", "message"),
    [(mutation, message) for _, mutation, message in DRIFT_MUTATIONS],
    ids=[name for name, _, _ in DRIFT_MUTATIONS],
)
def test_contract_rejects_drift(contract_copy: Path, mutator: Mutation, message: str) -> None:
    original = load_workflow(contract_copy)
    document = copy.deepcopy(original)
    mutator(document)
    assert document != original, f"mutation {mutator.__name__} was a no-op"
    write_workflow(document, contract_copy)
    with pytest.raises(AssertionError, match=message):
        assert_windows_contract(contract_copy)


def test_windows_project_roots_accepts_windows_override(contract_copy: Path) -> None:
    """A job-level Windows-path override is accepted, so the guard is not 'unset or fail'."""
    document = copy.deepcopy(load_workflow(contract_copy))
    _set_windows_roots_override(document)
    _strip_roots_unset(document)
    write_workflow(document, contract_copy)
    assert_windows_contract(contract_copy)


def test_contract_rejects_removed_job(contract_copy: Path) -> None:
    document = copy.deepcopy(load_workflow(contract_copy))
    _remove_existing_job(document)
    write_workflow(document, contract_copy)
    with pytest.raises(AssertionError, match="postgres-contract"):
        assert_windows_contract(contract_copy)
