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
WORKSPACE_TOKENS = (
    "$env:GITHUB_WORKSPACE",
    "${env:GITHUB_WORKSPACE}",
    "github.workspace",
    "GITHUB_WORKSPACE",
)
HOME_TOKENS = (
    "$HOME",
    "${HOME}",
    "$env:USERPROFILE",
    "${env:USERPROFILE}",
    "USERPROFILE",
)
TEMP_TOKENS = (
    "GetTempPath",
    "$env:TEMP",
    "${env:TEMP}",
    "$env:TMP",
    "${env:TMP}",
    "runner.temp",
)
UNIX_ROOT_MARKERS = ("/home/", "/tmp", "/usr/", "/var/", "/opt/", "/root/")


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


def unix_style_literal(value: str) -> bool:
    """True when a literal value references a Unix-only root.

    ``src/allbrain/config.py`` splits the platform path list on ``;`` on Windows,
    so the workflow-level value ``/home/runner:/tmp`` is one non-existent root
    there. The in-step assignment is a PowerShell expression, so this checks for
    literal Unix path markers rather than the ``::`` in ``[System.IO.Path]``.
    """
    return any(marker in value for marker in UNIX_ROOT_MARKERS)


def roots_assignment_value(command: str) -> str | None:
    """Return the right-hand side of ``$env:ALLBRAIN_ALLOWED_PROJECT_ROOTS = ...``."""
    stripped = command.strip()
    if not stripped.startswith("$"):
        return None
    head, separator, tail = stripped.partition("=")
    if not separator:
        return None
    target = head.strip().rstrip("}").lstrip("$").lstrip("{").lower()
    if target != f"env:{PROJECT_ROOTS_VAR}".lower():
        return None
    return tail.strip()


def is_roots_unset(command: str) -> bool:
    lowered = command.lower()
    return any(marker.lower() in lowered for marker in UNSET_MARKERS)


def project_roots_before_pytest(job: dict[str, Any], initial: Any) -> tuple[Any, bool]:
    """Model the effective project-roots value at the pytest line.

    Starts from the merged workflow/job env, then applies in-step assignments and
    removals in execution order. Returns ``(value, pytest_seen)``.
    """
    value = initial
    for _, _, command in command_lines(job):
        if command.startswith("uv run pytest"):
            return value, True
        assigned = roots_assignment_value(command)
        if assigned is not None:
            value = assigned
        elif is_roots_unset(command):
            value = None
    return value, False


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
    """Require the checkout in the effective project roots when pytest runs.

    ``tests/conftest.py`` uses ``os.environ.setdefault`` and its default is only
    ``{Path.home(), tempfile.gettempdir()}``; both live on ``C:``. The checkout
    (``GITHUB_WORKSPACE``, also the cwd) is on ``D:\\a\\<repo>\\<repo>``, so a
    bare removal leaves the repo outside the allowlist and repo-cwd tests fail
    with ``PathTraversalError`` on Windows only.
    """
    job = windows_job(document)
    initial = effective_env(document, job).get(PROJECT_ROOTS_VAR)
    value, pytest_seen = project_roots_before_pytest(job, initial)
    assert pytest_seen, f"{WINDOWS_JOB} has no uv run pytest command"
    assert value is None or isinstance(value, str), f"{PROJECT_ROOTS_VAR} must be a string, got {value!r}"
    missing_message = (
        f"{WINDOWS_JOB} must set {PROJECT_ROOTS_VAR} before pytest to a ';'-joined value "
        "including the checkout (workspace), the user home and the temp dir; a bare "
        "Remove-Item drops the D: checkout and repo-cwd tests fail with PathTraversalError"
    )
    if not value:
        raise AssertionError(missing_message)
    assert not unix_style_literal(value), (
        f"{WINDOWS_JOB} effective {PROJECT_ROOTS_VAR} at pytest time must not be a Unix-style value, got {value!r}"
    )
    missing = [
        label
        for label, tokens in (
            ("checkout workspace", WORKSPACE_TOKENS),
            ("user home", HOME_TOKENS),
            ("temp dir", TEMP_TOKENS),
        )
        if not any(token in value for token in tokens)
    ]
    assert not missing, f"{missing_message}; missing {missing} in {value!r}"
    assert ";" in value, (
        f"{WINDOWS_JOB} {PROJECT_ROOTS_VAR} must join roots with a Windows ';' separator, got {value!r}"
    )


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


def test_windows_project_roots_include_checkout() -> None:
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


def _strip_roots_assignment(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if isinstance(run, str):
            step["run"] = "\n".join(line for line in run.splitlines() if roots_assignment_value(line) is None)


def _roots_assignment_missing_workspace(document: dict[str, Any]) -> None:
    _rewrite_pytest_step(document, lambda run: run.replace(", $env:GITHUB_WORKSPACE", ""))


def _roots_assignment_after_pytest(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if not isinstance(run, str):
            continue
        assignment = [line for line in run.splitlines() if roots_assignment_value(line) is not None]
        rest = [line for line in run.splitlines() if roots_assignment_value(line) is None]
        if assignment:
            step["run"] = "\n".join(rest + assignment)


def _roots_unix_value(document: dict[str, Any]) -> None:
    job = windows_job(document)
    for step in job["steps"]:
        run = step.get("run") if isinstance(step, dict) else None
        if isinstance(run, str):
            step["run"] = "\n".join(
                f"$env:{PROJECT_ROOTS_VAR} = '/home/runner:/tmp'" if roots_assignment_value(line) is not None else line
                for line in run.splitlines()
            )


def _set_windows_roots_override(document: dict[str, Any]) -> None:
    job = windows_job(document)
    job.setdefault("env", {})[PROJECT_ROOTS_VAR] = "${{ github.workspace }};${{ env.USERPROFILE }};${{ runner.temp }}"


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
    ("roots-assignment-stripped", _strip_roots_assignment, "Unix-style"),
    ("roots-assignment-missing-workspace", _roots_assignment_missing_workspace, "missing"),
    ("roots-assignment-after-pytest", _roots_assignment_after_pytest, "Unix-style"),
    ("roots-unix-value", _roots_unix_value, "Unix-style"),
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


def test_windows_project_roots_accepts_job_level_override(contract_copy: Path) -> None:
    """A job-level env value that references the workspace is accepted too."""
    document = copy.deepcopy(load_workflow(contract_copy))
    _set_windows_roots_override(document)
    _strip_roots_assignment(document)
    write_workflow(document, contract_copy)
    assert_windows_contract(contract_copy)


def test_contract_rejects_removed_job(contract_copy: Path) -> None:
    document = copy.deepcopy(load_workflow(contract_copy))
    _remove_existing_job(document)
    write_workflow(document, contract_copy)
    with pytest.raises(AssertionError, match="postgres-contract"):
        assert_windows_contract(contract_copy)
