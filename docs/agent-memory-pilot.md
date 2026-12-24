# Coding-agent memory pilot

## Scope

Ten separate genuine coding-agent sessions, ten small Python bug fixes, one memory-enabled condition. No paid API, no live DB/config changes, no repository production edits. Every task gets its own temporary project and SQLite database. Hidden deterministic input/output tests remain outside agent briefs. Agents see buggy code, a goal, and a helper command that retrieves prior project decisions over actual stdio MCP.

This is a feasibility pilot, not evidence of benefit relative to a no-memory control. Starter failures are mutation checks, not a no-memory agent baseline. Ten artificial bounded tasks cannot establish broad coding effectiveness.

## Current execution status

**Executed: ten genuine agent sessions.** Initial nested delegation failed:

```text
Subagent depth limit reached (1). Increase "experimental.subagent_depth" to allow nested subagents.
```

The parent dispatched ten separate `general` subagents instead. All ten completed and retrieved their prior decisions through isolated real MCP. The first finalization reported **raw grader 9/10 tasks, 35/36 hidden cases passed; one specification-sensitive failure**. No failed solution was repaired or rerun to improve this score. Independent review verified artifacts, sessions, hashes, isolated SQLite reads, and exactly one outcome event per task; complete tool-transcript compliance is not independently established.

P07 failed the new-subtree nested-null case: override `{"c":{"x":null,"y":2}}` with no base `c` retained `x:null`; the grader expected `{"c":{"y":2}}`. The supplied decision says both “Merge recursively only when both values are dictionaries” and “Explicit null deletes ... including nested keys.” This wording may admit different interpretations; preserve the failure and disclose the ambiguity rather than silently changing the grader.

Prepared run directory:

```text
C:\Users\Ali\AppData\Local\Temp\opencode\agent-memory-pilot-vw8dp0i2
```

Each task directory contains `BRIEF.md`, `solution.py`, and `.memory/`. `prepared.json` contains raw seed MCP replies, initialized server/protocol versions, event IDs, all starter grader outputs, dependency versions, and manifest SHA-256. `dispatches.json` records actual session IDs and timestamps; `results.json` preserves the first hidden grading, raw MCP reads/outcomes, and solution hashes. A controller smoke retrieval succeeded for P01; it does not count as agent memory usage.

| Task directory | Bug domain |
|---|---|
| P01-pagination | Stable cursor ordering |
| P02-time-boundary | UTC half-open ranges |
| P03-batch-rollback | Atomic sequential transfers |
| P04-currency-rounding | Decimal line rounding |
| P05-cache-expiry | Falsy cache values and expiry |
| P06-idempotency | Failed webhook retries |
| P07-config-overlay | Recursive merge and deletion |
| P08-job-order | Deterministic dependency ordering |
| P09-retry-after | HTTP date and delay parsing |
| P10-byte-chunks | UTF-8 byte budget |

## Run contract

The preserved run used harness/parser `agent-memory-pilot/1`; current harness is version 2 after a type-aware JSON comparator correction. Existing artifacts are not rewritten. Enforced dependencies: MCP `1.28.1`, FastMCP `3.4.2`, Pydantic `2.13.4`, SQLAlchemy `2.0.51`. Actual Python version is recorded. No dependency installs or lock changes. Server command is direct `.venv` Python `-m allbrain.cli.main start --project <task-dir> --db-path <task-dir>/.memory/pilot.db`; it never resolves the default DB. The global AllBrain MCP tool surface is forbidden. Model is `9router/cx/gpt-6.1-sol`.

Preparation:

```powershell
.venv\Scripts\python.exe scripts/agent_memory_pilot.py prepare
```

Parent dispatches ten `general` subagents using that model. Each prompt says `FREE IMPLEMENTATION`, points only to its allocated `BRIEF.md`, forbids accessing the harness/manifest/other task directories, and restricts edits to its `solution.py`. No answer/decision appears in the prompt. The helper command includes `--actor agent`; controller checks use the default controller actor.

Agent completion text alone is not grading evidence. For this run, elapsed seconds are the difference between the session's initial user-message `createdAt` and final assistant-message `completedAt`, independently read through `session.messages`. They include tool execution, scheduling, and response time; they are not model-only latency. Actual durations range from 59.463 to 119.239 seconds. Write `dispatches.json` under the run root with precisely these ten task IDs:

```json
{
  "P01-pagination": {
    "session_id": "ses_REAL_RETURNED_ID",
    "elapsed_seconds": 0.0,
    "response": "concise report summary, not a verbatim transcript"
  }
}
```

The displayed entry is schema illustration, not an execution record. Actual records also retain `started_at_ms` and `completed_at_ms`. The `response` field contains controller-written summaries, not verbatim agent replies; authoritative completion text remains in the sessions. Finalization rejects missing/duplicate sessions or absent measured duration. Do not fabricate token/cost metrics: unavailable fields are null.

```powershell
.venv\Scripts\python.exe scripts/agent_memory_pilot.py finalize --root <run-root>
```

Finalizer independently executes every hidden case in a fresh Python subprocess, checks exact JSON result or expected exception, imposes a five-second case timeout, records stdout/stderr/exit code, and saves each task outcome through `save_event` MCP. `results.json` contains task/session IDs, measured dispatch durations, per-case pass/fail, raw memory calls, outcome event IDs, solution SHA-256, and null token/cost fields. Preserve the first finalization: rerunning writes additional outcome events. The grader is process isolation, not an OS security sandbox; honest agents must respect file-access constraints. No automatic agent retries. MCP calls have a 60-second deadline and no automatic retries.

## TDD evidence

```text
.venv\Scripts\python.exe -m pytest tests/test_agent_memory_pilot.py -q
RED: 9 failed (missing intended harness implementation), exit 1
GREEN: 9 passed in 0.84s, exit 0
```

Real preparation exposed Windows console encoding corruption. A Unicode round-trip regression was added before fixing ASCII-safe grader JSON:

```text
.venv\Scripts\python.exe -m pytest tests/test_agent_memory_pilot.py::test_grade_unicode_output -q
RED: 1 failed in 0.38s, exit 1
GREEN full target: 10 passed in 0.87s, exit 0
```

Dispatch validation and controller/agent attribution tests were added RED (`2 failed, 10 passed`) before implementation. Parser tests cover structured/text replies, protocol/domain errors, missing explicit success. Grading tests cover exact output, independent per-case failures, import crashes, timeouts, Unicode output. Real integration evidence: preparation exit 0, ten successful MCP seeds, all ten starter implementations fail their hidden task suite. The initial delegated preparation made no commits and ran no full repository coverage or live-system integration. Parent-level local commits and complete-suite validation are recorded in [follow-up verification](memory-followup-verification.md); live databases remain outside scope.

Initial preparation checks (before version-2 comparator regressions):

```text
.venv\Scripts\python.exe -m pytest tests/test_agent_memory_pilot.py -q
12 passed in 0.99s; exit 0
.venv\Scripts\python.exe -m ruff check scripts/agent_memory_pilot.py tests/test_agent_memory_pilot.py
All checks passed!; exit 0
.venv\Scripts\python.exe -m pyright --pythonpath .venv\Scripts\python.exe scripts/agent_memory_pilot.py tests/test_agent_memory_pilot.py
0 errors, 0 warnings, 0 informations; exit 0
```

The first Pyright invocation without `--pythonpath` reported unresolved MCP imports plus a test-loader optional-type issue. Explicit interpreter selection and a loader assertion resolved these; no configuration edits. Nested code-review delegation was unavailable for the same depth restriction. `blocked.json` preserves the raw dispatch error; `prepared.json` preserves actual seed/grading data.

## Independent review and comparator correction

The reviewer independently confirmed all ten sessions and durations, actual MCP decisions/outcomes, solution hashes, and all 36 recorded case outputs. P07's failure is specification-sensitive, not unequivocal failure to follow memory. Before any new pilot, revise/version the specification to state whether nested null normalization applies when a base key is absent or non-dictionary; include examples. The original manifest remains unchanged to preserve this run.

Python equality previously accepted `false` for `0` and `true` for `1`, including nested values. Four regression cases failed before the comparator fix; the numeric-equivalence control passed. Version 2 recursively distinguishes JSON booleans from numbers while allowing equivalent numeric representations. All 17 harness tests pass. The reviewer found no such substitution in the recorded pilot; no finalizer or agent rerun was used.

Execution is suitable only for cooperative trusted local tasks: timeout applies to the direct subprocess, not descendants; output/memory are not bounded; filesystem/network access and inherited environment are not isolated. Input mutation is not detected by hidden grading. These limitations prevent using this harness as security containment or a complete behavioral audit.

## Paired v3 harness

The historical record above describes the preserved single-condition `agent-memory-pilot/1`/`2` runs and their artifacts; those results, paths, and dependency pins are unchanged. Harness version 3 keeps v1 compatibility while adding a paired no-memory control and retrieval-mode measurements. No new model or agent comparison was executed for this harness change, and no new pilot results are claimed here.

### Measured limitations and confounders

- The v1 manifest stored a per-task `decision` text that was seeded as a single event and read with `list_events`. Running `list_events` against a one-event database measures whether a hidden specification is available to the agent, not whether lexical or dense retrieval ranks the right memory among distractors. It cannot inform a lexical-versus-dense retrieval decision.
- To measure retrieval quality, use a realistic distractor history in a shared project database and access it through `retrieve_memory` or `get_context_pack`.
- Prompt asymmetry is a confounder: both arms must run in separate fresh directories and fresh agent sessions, with randomized per-task order recorded in `prepared.json`. The `no_memory` `BRIEF.md` omits the retrieval instruction and never mentions hidden decisions, memory, or AllBrain.
- The v1 manifest `P07-config-overlay` wording is ambiguous for nested `null` under an absent or non-dictionary base key. `benchmarks/agent-memory-pilot-tasks-v2.json` clarifies that a dictionary override is normalized from an empty base before nested `null` deletion, so absent-base nested nulls are never emitted (examples included in its decision). The v1 manifest is left untouched for provenance.
- Dependency versions are no longer pinned to exact versions. `prepared.json` records the actual Python/platform and installed `mcp`, `fastmcp`, `pydantic`, and `sqlalchemy` versions; every memory call records its environment, and paired `finalize` rejects a run when current, prepared, or arm environments differ.

### Commands

```text
uv run python scripts/agent_memory_pilot.py prepare --paired --seed <int> \
  --temp-root <temp-dir> --model <model-label> \
  --manifest benchmarks/agent-memory-pilot-tasks-v2.json \
  --retrieval-mode list_events|retrieve_memory|context_pack [--shared-db]
```

`prepare --paired` creates `<root>/<task_id>/memory/` and `<root>/<task_id>/no_memory/` with identical starter `solution.py` files and symmetric `BRIEF.md` files (the memory brief adds only the retrieval command). The per-task execution order of `["memory", "no_memory"]` is shuffled from `--seed` and recorded under each task's `order` in `prepared.json`. The default `--temp-root` is the OS temp directory plus `allbrain-pilot`; there is no Windows-specific temp path or `ses_` session-ID prefix requirement. Any non-empty unique `session_id` is accepted across all `2 * N` runs, and `elapsed_seconds` must be nonnegative.

Retrieval modes select both how decisions are stored and which MCP tool `read` uses. The default query is the task goal, never the task ID; `--query` overrides it, and the memory brief says so.

| Mode | Decisions are seeded with | `read` calls |
|---|---|---|
| `list_events` | `save_event` (`decision_explained`) | `list_events` (`type="decision_explained"`, limit 50) |
| `retrieve_memory` | `remember` (`kind="decision"`) | `retrieve_memory` (project scope, `top_k=10`) |
| `context_pack` | `remember` (`kind="decision"`) | `get_context_pack` (`top_k=10`, limit 500, no global memory) |

`--shared-db` seeds one shared SQLite database under `<root>/shared/pilot.db` with all tasks' decisions plus two realistic, unrelated project decisions per task from the manifest's `distractors` list (`shared_seed_count` in `prepared.json`). Stored text carries no task ID. Retrieval is deliberately not filtered by task: the other tasks' decisions are legitimate competitors for ranking. `--shared-db` with `list_events` is refused, because that call returns every decision and measures no retrieval. Isolated mode keeps one database per task arm and holds only that task's decision, so it does not measure ranking either.

Before any agent runs, `prepare` performs the default read once per task and records `retrieval_hit` (the full decision was returned in the memory section) and `retrieval_rank`, prints the hit count, and warns when it is zero. A miss is a measurement, not an error. For `context_pack`, `recent_event_leak` records whether the seeded decision was also visible through `recent_events`; that mode measures search plus recency, not search alone.

At this revision, the default read hit 10/10 tasks at rank 1 for `retrieve_memory` and `context_pack` with `--shared-db` (30 stored decisions, no recent-event leak). That only shows the memory arm is wired correctly. The set is too easy to separate retrieval methods, so it says nothing about lexical versus dense search. No agent was run.

Disable any globally configured AllBrain MCP server, and any other persistent memory, in the agent client for both arms. Otherwise the `no_memory` arm can read real memories and the comparison is contaminated. The harness cannot detect this.

Write `dispatches.json` as paired records:

```json
{
  "P01-pagination": {
    "memory": {"session_id": "unique-memory-id", "elapsed_seconds": 0.0, "response": "summary"},
    "no_memory": {"session_id": "unique-control-id", "elapsed_seconds": 0.0, "response": "summary"}
  }
}
```

```text
uv run python scripts/agent_memory_pilot.py finalize --root <run-root> --temp-root <temp-dir>
```

`finalize` refuses to run when the manifest no longer matches the recorded `manifest_sha256`, or when the platform, Python, or dependency versions differ. Paired `finalize` grades both arms independently with the unchanged hidden subprocess grader, preserves per-case and raw MCP call records, records outcome events through MCP, and writes `results.json` with per-task `paired_status` (`both_pass`, `memory_only`, `no_memory_only`, `both_fail`), pass counts/rates, `paired_diff`, `both_pass`/`memory_only` (`b`)/`no_memory_only` (`c`)/`both_fail` counts, `elapsed_delta_seconds`, and exact two-sided McNemar `p` from `math.comb`. The `interpretation` string refuses significance claims whenever `n < 20` paired tasks or `p >= 0.05`.

### Sample-size threshold

Ten paired tasks (20 runs) is only a directional smoke check. Even a 5-0 discordant split has exact two-sided McNemar `p = 0.0625`; 6-0 gives `p = 0.03125`, while one reversal (7-1) returns `p = 0.0703125`. Repeating the same tasks reduces sampling noise only and must be aggregated per task, not treated as independent `n`. Before deciding on dense-search rework, use at least 25-30 distinct tasks with realistic distractor history in a shared project database accessed through real retrieval.
