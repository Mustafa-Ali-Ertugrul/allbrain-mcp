# AllBrain Agent Runtime

One brain. Many agents. One shared memory.

![CI](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/actions/workflows/ci.yml/badge.svg)
![PyPI](https://img.shields.io/pypi/v/allbrain-agent-runtime)
![Downloads](https://img.shields.io/pypi/dm/allbrain-agent-runtime)
![Python](https://img.shields.io/pypi/pyversions/allbrain-agent-runtime)
![License](https://img.shields.io/pypi/l/allbrain-agent-runtime)
![Ruff](https://img.shields.io/badge/ruff-passing-22b455)

![AllBrain Agent Runtime banner](docs/images/banner.svg)

![demo](docs/images/demo.svg)

## Without AllBrain vs with AllBrain

| Scenario | Without AllBrain | With AllBrain |
|---|---|---|
| Agent A saves a plan | Written to local chat history, immediately lost when session ends | Appended to shared event store via `save_event()` |
| Agent B starts the same project | Fresh context — no knowledge of Agent A's work | `resume_project()` returns full event history |
| Two agents write conflicting changes | Silent overwrite, no one knows | `detect_conflicts()` surfaces both versions |
| Handoff between agents | Manual copy-paste of context | `list_events()` with agent filter shows handoff trail |
| Debugging state drift | "It worked in my session" | Deterministic replay from raw events, exactly reproducible |

## The problem

Your AI coding agents don't talk to each other. Agent A saves a plan, Agent B starts fresh, Agent C has no idea what happened. Each agent works in isolation, repeating mistakes and missing context.

AllBrain gives every agent a shared workbench. Each tool call is recorded in an append-only event store. When the next agent arrives, it sees everything that happened before — events, sessions, conflicts, decisions — and picks up cleanly.

## What AllBrain gives you

- **Shared memory** — `save_event`, `list_events`, `resume_project` across any MCP client
- **Agent attribution** — every event is tagged with the agent that wrote it
- **Conflict detection** — automatic surface of conflicting state updates
- **Decision pipelines** — counterfactual reasoning, scenario planning, foresight
- **Deterministic replay** — rebuild project state from raw events
- **74 tools** in full profile (start with 3, enable more as needed)

## Why AllBrain (differentiators)

AllBrain emphasizes an event-sourced, local-first workbench for coding agents:

| Differentiator | What it means | Why it matters |
|---|---|---|
| **Event-sourced architecture** | Append-only events with database-authoritative stream positions | Rebuild derived state and inspect its source history |
| **Conflict detection between agents** | Detect conflicting recorded updates | Surface disagreements for review; does not prevent external file overwrites |
| **Decision pipelines** | Counterfactual, scenario, foresight, meta-reasoning tools | Structured analysis helpers, not a guarantee of decision quality |
| **Tool profiles (progressive disclosure)** | Start with 3 tools (`minimal`), scale to 74 (`full`) | Expose only the tools needed for a workflow |
| **No external database required** | Default storage is a local SQLite file | No separate vector DB, graph DB, or hosted account needed |

**Local-first by design.** Default operation needs no hosted service, account, or API keys. Your data stays in `~/.allbrain/allbrain.db` (or a project-local `.allbrain.db`). Python package dependencies are required; "no external database" does not mean "zero dependencies".

## AllBrain vs the market

Compare AllBrain with [Mem0](https://docs.mem0.ai/), [Zep](https://help.getzep.com/), [Graphiti](https://github.com/getzep/graphiti), [Letta](https://docs.letta.com/), and [Cognee](https://docs.cognee.ai/) against your own workload. Hosted products and their open-source components have different deployment options. Tool counts, prices, and feature availability change; no head-to-head benchmark is claimed here.

**Best fit:** developer teams running multiple AI coding agents (Claude Code, Cursor, Codex, OpenCode, etc.) locally who need shared state, conflict detection, and audit trails — without cloud or vector DB setup.

### Retrieval and temporal relations

For bulk ingestion, `save_events(events=[...])` accepts the same per-event fields as `save_event`, preserving input order in one atomic transaction. The full profile exposes this tool. Batches contain 1–100 events and at most 1 MB of encoded input; individual payload limits still apply. Invalid input or storage failure rolls back the batch. Legacy batches (without ``batch_key``) are not idempotent: an uncertain response must not be blindly retried. When ``batch_key`` is supplied, the same project, agent, key, and canonical ordered request is written exactly once, so a retry replays the original event IDs in order with no duplicate writes.

`retrieve_memory` already builds its index on demand; calling `build_memory` first is unnecessary. Default retrieval uses normalized word overlap and hashed vectors, not a trained language model. SQLite FTS5 is lexical search, not a semantic embedding model.

For optional dense retrieval, install `allbrain-agent-runtime[semantic]`, provision a trusted Sentence Transformers model directory yourself, then set:

```text
ALLBRAIN_MEMORY_BACKEND=dense
ALLBRAIN_EMBEDDING_MODEL_PATH=/absolute/path/to/local/model
```

Models load locally with remote code disabled. AllBrain does not download a model automatically. Dense mode adds substantial optional dependencies and CPU/memory cost; ranking quality depends on the chosen model. Default `lexical` mode remains dependency-light. `get_context_pack` uses the selected retrieval backend too.

Record explicit relationships using `save_event(type="knowledge_relation_asserted", payload={"subject": "allbrain", "predicate": "uses", "object": "sqlite", "valid_from": "2026-01-01T00:00:00Z", "valid_to": null})`. Query them with `query_knowledge_graph(entity="allbrain", as_of="2026-01-15T00:00:00Z")`. Validity is half-open: `[valid_from, valid_to)`. Relations retain source event IDs and agent attribution; no automatic entity extraction or factual verification is implied. Default queries scan a bounded latest-event window. `full_history=true` opts into a complete graph-event scan in one read snapshot with bounded keyset pages; this is not a materialized graph index and can use memory proportional to relevant history. Quarantined, unpromoted records are excluded. The context pack includes the current visible relation graph and accepts the same opt-in.

Retract an assertion without deleting history using `save_event(type="knowledge_relation_retracted", payload={"source_event_id": "<assertion-id>", "valid_from": "2026-02-01T00:00:00Z"})`; the source must be an assertion in the same project. Assertions default to `cardinality="many"`; explicitly set `cardinality="one"` for single-valued facts. Concurrent differing values conflict only when both assertions are single-valued. Graph/context/conflict responses retain source evidence and report the exact knowledge-relation pair count, a 1,000-pair output limit, and truncation metadata. Conflicts require manual review; no automatic truth resolution.

Verification evidence, MCP load measurements, and limitations: [initial verification](docs/memory-graph-verification.md), [follow-up verification](docs/memory-followup-verification.md), [real local encoder benchmark](docs/semantic-memory-benchmark.md), [ten-session coding pilot](docs/agent-memory-pilot.md). Synthetic fixtures and the uncontrolled pilot do not establish general effectiveness.

## 30-second demo

```shell
# Agent A: save a plan
uv run allbrain start --project . --agent agent-a
# In Agent A's client, call:
#   save_event(type="task_planned", payload={"task": "implement auth"})
```

```shell
# Agent B: see what Agent A did
uv run allbrain start --project . --agent agent-b
# In Agent B's client, call:
#   list_events()
#   resume_project()
```

See [`examples/two_agent_sqlite_pilot.py`](examples/two_agent_sqlite_pilot.py) for a full two-agent workflow with conflict detection and replay verification.

## Install for one client

The PyPI distribution is `allbrain-agent-runtime`. The canonical CLI command is
`allbrain`; `allbrain-mcp` and `allbrain-agent-runtime` remain compatibility
aliases for existing installations and scripts.

```shell
uvx allbrain-agent-runtime install --codex
```

This configures Codex to start AllBrain automatically. Replace `--codex` with the client name:

| Client | Flag |
|---|---|
| Codex | `--codex` |
| Claude Code | `--claude` |
| OpenCode | `--opencode` |
| Cursor | `--cursor` |
| VS Code | `--vscode` |
| Zed | `--zed` |
| Gemini CLI | `--gemini` |
| Kiro | `--kiro` |
| Windsurf | `--windsurf` |
| Antigravity | `--antigravity` |
| Claude Desktop | `--claude-desktop` |

Use `--all` to configure every supported client at once. Clients share
`~/.allbrain/allbrain.db` by default; pass `--db-path <file>` to put every
selected client on another shared database. The installer warns when clients
it is not configuring already use a different database, because separate
files mean separate memory.

### Verify it works

```shell
uvx allbrain-agent-runtime install --codex --verify
```

The `--verify` flag starts the server with the same launcher written to the
client config, saves a test event, reads that event back by id, and fails if
any tool returns `ok: false`. With `--isolate`, each selected client's database
is checked separately. `allbrain verify --db-path <file> --agent <name>` runs
the same check against a chosen database. Verification is not read-only: it
creates a session, a test event tagged `source="verify"`, tool audit events,
and normal session summaries. Server startup also performs normal stale-session
reconciliation. Use a temporary project and database for an isolated test.

`allbrain restart --all` preserves the shared database already used by configured
clients. If those clients disagree, it refuses before stopping any servers;
pass `--db-path <file>` to choose the database explicitly. No history is merged.

### Tool profiles

Start with `--tool-profile minimal` (3 tools) and expand when needed. Exact counts come from `src/allbrain/server/tools/` registration.

| If you want to | Profile | Tools | Use when |
|---|---|---|---|
| First save / smoke test | `minimal` | 3: save_event, list_events, resume_project | Getting started, client handshake checks |
| Recall and source-linked relations | `memory` | 6: minimal + retrieve_memory, get_context_pack, query_knowledge_graph | Need recall and source-linked relations |
| Multi-agent handoff | `collaboration` | 11: memory + create_task, get_task_graph, orchestrate_project, detect_conflicts, resolve_conflicts | Multi-agent handoff, tasks and conflicts |
| Planning and analysis | `reasoning` | 15: memory + run_decision_pipeline, generate_counterfactual, generate_scenarios, generate_future_plans, evaluate_plan, evaluate_scenarios, estimate_uncertainty, estimate_information_gain, identify_information_needs | Planning and analysis |
| Essential core workflow | `core` | 11: save_event, list_events, retrieve_memory, git_info, create_task, get_task_graph, orchestrate_project, run_decision_pipeline, create_snapshot, resume_project, get_context_pack | Glama-evaluated profile; essential workflow + context pack |
| Coding agent workbench | `coding` | 26: get_context_pack, remember, supersede_memory, manage_memory, retrieve_memory, get_file_history, get_event, list_events, save_event, query_knowledge_graph, upsert_relation, git_info, create_task, update_task, claim_task, complete_task, handoff_task, get_task_graph, claim_paths, release_paths, list_locks, preview_claimable_tasks, renew_task_lease, fail_task, send_message, read_inbox | Files, path locks, task queue, messaging |
| Research workflows | `research` | 22: reasoning + observe_world, simulate_action, rank_alternatives, explain_decision, estimate_confidence, detect_knowledge_gaps, recommend_policy | Observation, simulation, alternative ranking |
| Everything | `full` | 72 | Complete tool surface; default profile for local development |

```shell
uv run allbrain start --project . --agent my-agent --tool-profile memory
```

## Export and data portability

Event and memory data can be moved out of AllBrain with the CLI. There is no MCP-server export tool and no external provider importer; AllBrain does not send data to external services.

```shell
# Export sessions, events, and memories to JSONL (read-only; source DB is not modified)
allbrain export --output memory-export.jsonl --project . --db-path ~/.allbrain/allbrain.db

# Events and sessions only
allbrain export --output events-only.jsonl --project . --no-memories

# Re-import into another project or database (migration between projects)
allbrain import memory-export.jsonl --project ../other-project --db-path ../other-project/.allbrain.db
```

`allbrain export` writes one JSON object per line with `record_type` of `session`, `event`, or `memory`, and reports `exported_sessions`, `exported_events`, and `exported_memories`. `allbrain import` re-hydrates records into a target project, skipping duplicate event ids and reassigning stream positions.

Supported contract status:
- **Export:** supported via `allbrain export` (JSONL). Read-only; sessions and events always included, memories included by default unless `--no-memories` is passed.
- **Import/migration:** supported via `allbrain import` into a target project/database. Not a cross-product migrator: there are no importers for Mem0, Zep, Graphiti, Letta, Cognee, or other external providers.
- **Acceptance criteria:** export output is valid JSONL covering every session and event of the project (plus optional memories) with an accurate count summary; import deduplicates by id, falls back to a fallback session when a session reference is missing, and preserves event order by stream position.

## Glama MCP Portal

Glama MCP evaluates this server with the balanced **core tool profile**
(`--tool-profile core` in `glama.json`). Its 11 public tools cover shared
memory, task orchestration, snapshots, Git context, and decision workflows
without exposing the entire development surface.

For local development or to access all capabilities, use the `full` profile:

```bash
uv run allbrain start --project . --agent claude-code --tool-profile full
```

Alternatively, standard client configurations like `.mcp.json` (which default to `full`) can be used.

### From source

```shell
git clone https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp.git
cd allbrain-mcp
uv sync
./scripts/install-mcp.sh --all --isolate --verify
```

Or run the guided onboarding wizard:

```shell
uv run allbrain onboard
```

It walks you through client selection, install, verification, and your first event step by step.

See the [full setup guide](docs/setup.md) for manual config, troubleshooting, and shared-vs-isolated databases.

## First memory save

Once AllBrain is installed and the client is restarted, call:

```text
save_event(type="task_started", payload={"task": "implement auth", "agent": "codex"})
```

Then verify it was recorded:

```text
list_events()
```

Switch to another client, call `list_events()` again — the same event appears.

## Recalling past work

Start a task with one focused context call:

```text
get_context_pack(query="csv parser encoding", window_hours=168)
```

The pack combines project resume, recent sessions, memory hits, and recent
events. Memory hits are the `retrieve_memory` payload, so `outcome_hints` can
appear under the pack's `memory` object. Call `retrieve_memory` separately only
when the pack is not enough; `build_memory` is not a prerequisite because
retrieval builds the index on demand. Use `list_events` with type, session, or date filters as evidence, not
as a general history scan.

When a task finishes, record what future work needs:

```text
save_event(
    type="task_completed",
    payload={
        "task_id": "task_csv",
        "root_cause": "cp1254 decoding raised UnicodeDecodeError",
        "solution": "decode utf-8-sig with cp1254 fallback",
        "verification": "pytest tests/test_csv.py passed",
        "open_issues": ["Windows-only fallback remains untested"],
    },
)
```

These outcome fields, the latest `task_updated.done` progress note from the
current attempt, task goals, and session summaries are what `retrieve_memory`
can find later. `open_issues` is read from the closing outcome event
(`task_completed`, `task_failed`, or an agent execution outcome), not from
`task_updated`. If a matching workflow lacks `root_cause`, `solution`, or
`verification`, the response includes `outcome_hints` with the workflow id and
missing fields (at most three workflows; `all_projects` hints also carry
`project`). Recall indexes only the latest summary per session, ranks fuller
query coverage first, and prefers a workflow over a goal or session when
coverage is equal. Session file and tool inventories stay in the displayed
content but do not count toward `match_coverage`; a file-only query can still
return the session with `match_coverage=0`. `score` remains the cosine
similarity and is not the sort key, so read the list order rather than sorting
by `score`.

Recall requires at least one shared normalized word; it does not expand
synonyms or translate queries. The event limit selects the latest visible
records, not complete task histories. Increase it when earlier task context
is missing. Quarantined content is excluded until a valid same-project
promotion is recorded. Stored session summaries with hidden source events
are withheld conservatively, including older summaries created before
source filtering was added.

## Agent onboarding

The 10-minute agent onboarding walkthrough is in
[docs/agent-quickstart.md](docs/agent-quickstart.md). Three working flows:

1. **Resume** — a returning agent opens with `get_context_pack()` (or
   `resume_project()`) and continues from the latest project state, pinned
   memories, active path locks, recent sessions, and recent events.
2. **Human-selected handoff** — a human chooses the session or event to
   continue from with `list_events()`, and the next agent resumes from
   exactly that point with `get_context_pack(task_id="...")` or
   `get_context_pack(query="...")`.
3. **Evidence + complete** — when a task finishes, save `task_completed`
   with `root_cause`, `solution`, and `verification`; the next
   `get_context_pack(task_id="...")` carries it as verification evidence for
   exactly that task, so work is never resumed from memory alone.

The context pack also carries `file_history` (latest-first per-file event
history with real ids, no raw payload content), `active_locks` (path locks),
and `next_step_provenance` (the scope and source of the next-step
suggestion: `task_graph` for an explicit task, `resume_project` for project
state, `unknown` when the requested task is missing). `verification`
evidence is the latest real completion or evidence event for exactly the
requested task. Real event ids are reported only when certain; ids are never
fabricated, and a missing task is reported as missing instead of guessed.
`max_tokens` trimming is a size heuristic (roughly four characters per
token); if even full trimming cannot reach the budget, the response says so
with `token_budget_exceeded: true`.

**Disposable sandbox:** `uv run allbrain start --project . --sandbox` uses a
fresh temporary SQLite database with synthetic examples and cleans it up on
exit. It does not combine with `--db-path` or `--database-url`, and ignores
`ALLBRAIN_DATABASE_URL`. This is database isolation, not an OS sandbox.
For opt-in run and subagent labels, see
[docs/agent-tracing.md](docs/agent-tracing.md).

## Tool count and supported clients

> **Note:** Glama evaluates the balanced 11-tool `core` profile. The full profile remains available for local development.

- 74 tools in the full MCP profile (`src/allbrain/server/tools/`)
- Default profile (`full`) registers all tools
- `minimal` profile: 3 tools (`save_event`, `list_events`, `resume_project`)
- `core` profile: 11 tools (essential workflow + reasoning + context pack)

## What's New in v1.1.0

### Security hardening (threat-model remediation)
* **Fail-closed sanitization (§B1):** Depth-limit bypass closed; configurable max depth and payload size cap.
* **gitbrain RCE sandbox (§D):** No-shell argv, hard env isolation, and dangerous git config overrides.
* **SQLite permissions (§E1):** Restrictive file/dir modes and umask hardening (Windows best-effort documented).
* **Memory poisoning defense (§1):** Event-sourced quarantine, default exclusion from context, untrusted event boundaries, `promote_event` / `review_quarantined`.
* **Safe install (§C1):** `.mcp.json` backup + merge + confirm/`--force` + integrity hash.
* **Windows path hardening (§C2):** Case-insensitive `normcase` + `realpath` containment checks.
* **Event hash-chain (§A2):** Lightweight tamper-evidence via chained payload hashes.

### Runtime changes
* Full tool surface: **74 tools**, including `query_knowledge_graph` and `save_events`
* `list_events` default limit raised to **1000**
* CI matrix: **Python 3.12 & 3.13**, coverage gate **85%**

## What's New in v1.0.0

### 1. 6 Bounded Contexts & 73 Domain Modules Migration
* **Modular Namespace:** All 73 domain packages have been reorganized into the canonical `allbrain.domains.*` namespace across 6 bounded contexts: `reasoning`, `analysis`, `learning`, `governance`, `memory`, and `collaboration`.
* **Backward Compatibility Shims:** Root imports (`allbrain.<module>`) remain functional with `DeprecationWarning` and are slated for removal in `v2.0.0`.

### 2. High-Performance Benchmarks & FastMCP Engine
* **Cold Startup:** $\le 0.11$s server initialization.
* **Throughput:** 277–371+ eps across varying payload sizes on local SQLite WAL.
* **Snapshot Generation:** 0.091s for 10,000 events.
* **Memory Footprint:** ~150 MB RSS peak under concurrent load.

### 3. Production Security & Verification
* **Secret Redaction:** Multi-layer masking for 13+ secret formats and Pydantic validation error sanitization.
* **Input Validation:** Strict Pydantic models with null-byte rejection and prompt injection filtering across MCP tools.
* **Filesystem Sandbox:** `ALLBRAIN_ALLOWED_PROJECT_ROOTS` path traversal isolation.
* **Dual-Window Rate Limiting:** Process-local thread-safe rate limiter (1,000 RPS burst, 100,000 RPM rolling).

## Data lifecycle and security

AllBrain stores events, sessions, and audit logs in local SQLite. Data never leaves your machine. Credential-like values are redacted before storage.

- [Data lifecycle](docs/data-lifecycle.md) — what is stored, retention, cleanup, restore
- [Uninstall guide](docs/uninstall.md) — remove AllBrain from clients and delete data

## Advanced docs

- [Full setup guide](docs/setup.md) — all clients, shared vs isolated databases, troubleshooting
- [Custom agent integration](docs/custom-agent-integration.md) — use AllBrain from any MCP client
- [Python SDK](packages/allbrain-sdk/README.md) — typed async client (experimental)
- [Architecture](docs/ARCHITECTURE.md) — event sourcing, reducers, stream ordering, pipeline, bounded contexts
- [Storage backends](docs/database_scaling_policy.md) — SQLite vs PostgreSQL vs queue adapters
- [Package maturity](docs/package-maturity.md) — production core vs opt-in vs experimental packages
- [Multi-agent pilot](docs/two-agent-pilot.md) — two-agent workflow walkthrough
- [Upgrade guide](docs/upgrade.md) — migrations, rollback, breaking changes
- [Community examples](docs/community-examples.md) — real user setups, terminal output, workflows

## Status

- Latest complete local suite: 3,613 passed, 5 skipped; 80 warnings
- 74 tools in full profile
- stdio FastMCP handshake verified
- Python 3.12 & 3.13 (CI matrix)
- Latest local branch-inclusive coverage: **86.87%**, above 85%; [validation evidence, workarounds and limits](docs/memory-followup-verification.md)
