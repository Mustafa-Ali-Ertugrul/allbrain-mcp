# Windows CI verification

The `windows-test` job in `.github/workflows/ci.yml` is configured to run the
full pytest suite on `windows-latest` for Python 3.12 and 3.13. This document
separates what can be verified locally from what only GitHub Actions can verify,
and records the evidence an operator must capture after a push.

## Local preflight (what we can prove here)

`tests/test_ci_workflow.py` reads the committed workflow and fails when the
Windows job drifts from its contract:

```powershell
uv run pytest tests/test_ci_workflow.py -q -n 0
uv run ruff check tests/test_ci_workflow.py
uv run ruff format --check tests/test_ci_workflow.py
```

The contract pinned by the test:

| Check | Expected |
|---|---|
| Job presence | `windows-test` exists and the existing jobs (`lint`, `security`, `test`, `postgres-contract`, `installer-smoke`, `broker-contracts`) are still present (only their names are checked; their job bodies are not validated) |
| Runner | `runs-on: windows-latest` |
| Dependencies | `needs: [lint, security]` |
| Matrix | exactly `["3.12", "3.13"]` |
| Failure policy | no `continue-on-error` on the job, no `continue-on-error: true` anywhere |
| Sync | `uv sync --group dev`, no `--extra postgres` and no `--extra distributed` |
| Tests | `uv run pytest` includes `--cov`, `--cov-fail-under=84`, and `-n auto` |
| Services | no `services:` block; `ALLBRAIN_TEST_POSTGRES_URL`, `ALLBRAIN_TEST_REDIS_URL`, `ALLBRAIN_TEST_AMQP_URL` are empty or unset |
| Project roots | at the pytest line, the effective `ALLBRAIN_ALLOWED_PROJECT_ROOTS` (workflow env, then job env, then in-step assignment/removal) is a `;`-joined value that includes the checkout workspace, the user home and the temp dir, and has no Unix-style paths |

The workflow-level `env.ALLBRAIN_ALLOWED_PROJECT_ROOTS: "/home/runner:/tmp"` is
correct for the Ubuntu jobs but wrong on Windows: `tests/conftest.py` uses
`os.environ.setdefault`, so the inherited value is not replaced, and
`src/allbrain/config.py` splits the platform path list on `;` on Windows. The
inherited value therefore stays one non-existent root (`/home/runner:/tmp`), and
tests that canonicalise a `tmp_path` project fail with `PathTraversalError`.

Removing the variable alone is not enough. On `windows-latest` the checkout
(`GITHUB_WORKSPACE`, also the cwd) is on `D:\a\<repo>\<repo>`, while conftest's
fallback default is only the user home and `tempfile.gettempdir()`, both on
`C:`. Tests such as `tests/test_cli_doctor_inventory.py` and
`tests/test_cli_ops_fixes.py` use the repo cwd as a project (`--project "."`),
so they would still fail on Windows only. The `windows-test` pytest step
therefore runs in its own `pwsh` shell and, immediately before pytest, builds a
Windows `;`-joined allowlist from `$HOME`,
`[System.IO.Path]::GetTempPath()` and `$env:GITHUB_WORKSPACE`. The workflow-level
env and every other job are unchanged.

Every check reads the parsed YAML document, so the tests do not depend on the
file's indentation or line endings. PyYAML is a locked dependency in this
project and is imported at module scope; if it is missing the test module fails
at collection instead of silently skipping the contract. No dependency was
added.
The test also mutates parsed copies of the workflow (wrong runner, missing or
extra needs, shrunken or grown matrix, added extras, changed sync group,
duplicated sync step, lowered coverage gate, removed `-n auto`,
`continue-on-error` on the job and on another job's step, added services,
non-empty service URLs, a stripped roots assignment, an assignment missing the
workspace, an assignment placed after pytest, a Unix-style roots value, renamed
job) and asserts each mutation is rejected for the expected reason, so the guard
cannot silently become vacuous.

**Boundary:** local preflight validates the committed YAML contract only. It
does not execute the workflow, does not resolve dependencies on a Windows
runner, does not prove native wheels install, and does not prove the suite
passes on Windows. Nothing in this document is evidence that GitHub Actions ran
or passed; those facts exist only in an actual GitHub Actions run.

## The one thing only GitHub can verify

Actual execution on a hosted `windows-latest` runner: runner image contents,
Windows-specific dependency resolution and wheel availability, path and
line-ending behavior, absence of service containers, and the real coverage
result of the suite on Windows.

## Operator steps after push

1. Push the branch containing the workflow change (never assume a previous run
   covers a new commit).
2. Open the Actions run for the exact pushed commit SHA and select the
   `CI` workflow.
3. Confirm the `windows-test` job shows two legs: `py3.12` and `py3.13`.
4. Wait for both legs to reach a terminal state. Do not read a queued or
   in-progress job as success.
5. On failure, open the failing step log (`uv sync` or `uv run pytest`) and
   capture the first error plus the failing test IDs.
6. Record the evidence below before reporting that Windows CI is verified.

## Evidence to record

```
Workflow:        CI (.github/workflows/ci.yml)
Commit SHA:      <full 40-char SHA that triggered the run>
Run URL:         <https://github.com/<owner>/<repo>/actions/runs/<id>>
windows-test:    py3.12 = <success|failure|cancelled>, duration <m>
                 py3.13 = <success|failure|cancelled>, duration <m>
Coverage line:   <"Required test coverage of 84% reached" or actual figure>
Sync step:       <exit code / first error, if any>
Pytest step:     <exit code / failing test IDs, if any>
Observed at:     <UTC timestamp>
```

Until that record exists, the correct status is "local preflight passed; remote
`windows-latest` execution not yet observed". A green local run is not evidence
that GitHub Actions passed.
