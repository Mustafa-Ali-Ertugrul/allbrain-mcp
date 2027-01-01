# AllBrain Agent Runtime

One brain. Many agents. One shared memory.

![CI](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/actions/workflows/ci.yml/badge.svg)
![PyPI](https://img.shields.io/pypi/v/allbrain-agent-runtime)
![Downloads](https://img.shields.io/pypi/dm/allbrain-agent-runtime)
![Python](https://img.shields.io/pypi/pyversions/allbrain-agent-runtime)
![License](https://img.shields.io/pypi/l/allbrain-agent-runtime)
![Ruff](https://img.shields.io/badge/ruff-passing-22b455)

![AllBrain Agent Runtime banner](https://raw.githubusercontent.com/Mustafa-Ali-Ertugrul/allbrain-mcp/main/docs/images/banner.svg)

![demo](https://raw.githubusercontent.com/Mustafa-Ali-Ertugrul/allbrain-mcp/main/docs/images/demo.svg)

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

For bulk ingestion, `save_events(events=[...])` accepts the same per-event fields as `save_event`, preserving input order in one atomic transaction. The full profile exposes this tool. Batches contain 1–100 events and at most 1 MB of encoded input; individual payload limits still apply. Invalid input or storage failure rolls back the batch. An uncertain response is safe to retry only with the same `batch_key`; without one, a retry saves the batch twice.

`retrieve_memory` already builds its index on demand; calling `build_memory` first is unnecessary. Default retrieval uses normalized word overlap and hashed vectors, not a trained language model. SQLite FTS5 is lexical search, not a semantic embedding model.

For optional dense retrieval, install `allbrain-agent-runtime[semantic]`, provision a trusted Sentence Transformers model directory yourself, then set:

```text
ALLBRAIN_MEMORY_BACKEND=dense
ALLBRAIN_EMBEDDING_MODEL_PATH=/absolute/path/to/local/model
```

Models load locally with remote code disabled. AllBrain does not download a model automatically. Dense mode adds substantial optional dependencies and CPU/memory cost; ranking quality depends on the chosen model. Default `lexical` mode remains dependency-light. `get_context_pack` uses the selected retrieval backend too.

Record explicit relationships using `save_event(type="knowledge_relation_asserted", payload={"subject": "allbrain", "predicate": "uses", "object": "sqlite", "valid_from": "2026-01-01T00:00:00Z", "valid_to": null})`. Query them with `query_knowledge_graph(entity="allbrain", as_of="2026-01-15T00:00:00Z")`. Validity is half-open: `[valid_from, valid_to)`. Relations retain source event IDs and agent attribution; no automatic entity extraction or factual verification is implied. Default queries scan a bounded latest-event window. `full_history=true` opts into a complete graph-event scan in one read snapshot with bounded keyset pages; this is not a materialized graph index and can use memory proportional to relevant history. Quarantined, unpromoted records are excluded. The context pack includes the current visible relation graph and accepts the same opt-in.

Retract an assertion without deleting history using `save_event(type="knowledge_relation_retracted", payload={"source_event_id": "<assertion-id>", "valid_from": "2026-02-01T00:00:00Z"})`; the source must be an assertion in the same project. Assertions default to `cardinality="many"`; explicitly set `cardinality="one"` for single-valued facts. Concurrent differing values conflict only when both assertions are single-valued. Graph/context/conflict responses retain source evidence and report the exact knowledge-relation pair count, a 1,000-pair output limit, and truncation metadata. Conflicts require manual review; no automatic truth resolution.

Verification evidence, MCP load measurements, and limitations: [initial verification](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/memory-graph-verification.md), [follow-up verification](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/memory-followup-verification.md), [real local encoder benchmark](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/semantic-memory-benchmark.md), [ten-session coding pilot](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/agent-memory-pilot.md). Synthetic fixtures and the uncontrolled pilot do not establish general effectiveness.

## 30-second demo

```shell
# Agent A: save a plan
uv run allbrain start --project . --agent agent-a
# In Agent A's client, call:
#   save_event(type="task_started", payload={"task_id": "shop:auth", "goal": "implement auth"})
```

```shell
# Agent B: see what Agent A did
uv run allbrain start --project . --agent agent-b
# In Agent B's client, call:
#   list_events()
#   resume_project()
```

See [`examples/two_agent_sqlite_pilot.py`](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/examples/two_agent_sqlite_pilot.py) for a full two-agent workflow with conflict detection and replay verification.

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

### Lifecycle hooks

`allbrain install --claude --hooks` adds AllBrain hooks to
`<project>/.claude/settings.json`: `SessionStart`, `PreToolUse`, `PostToolUse`,
`Stop` and `SessionEnd`. Every command runs `allbrain hook <event> --claude`:
open tasks are shown at session start, the edit tools `Edit`, `Write`,
`MultiEdit` and `NotebookEdit` are checked against path locks and recorded as
`file_modified`, `Stop` can ask the agent once per turn to save its task record,
and `SessionEnd` closes the session with a summary. Cursor and Codex get only a
template file under `.allbrain/hooks/`. If you installed hooks with an older
version, run the hook installation again: old entries without `--claude` are
replaced and your own hooks stay. `allbrain uninstall` removes the AllBrain
hook entries and templates of the selected clients again and keeps foreign
hooks and the rest of `.allbrain`. When the database is locked or unusable, a
hook waits about 5 seconds at most, answers with neutral JSON and exits 0. See
[Lifecycle hooks](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/setup.md#lifecycle-hooks).

### Tool profiles

Start with `--tool-profile minimal` (3 tools) and expand when needed:

| Profile | Tools | Use when |
|---|---|---|
| `minimal` | save_event, list_events, resume_project | Getting started |
| `memory` | minimal + retrieve_memory, get_context_pack, query_knowledge_graph, list_quarantined_memories, promote_memory | Need recall and source-linked relations |
| `collaboration` | memory + create_task, get_task_graph, orchestrate_project, detect_conflicts, resolve_conflicts | Multi-agent handoff |
| `reasoning` | memory + decision pipeline tools | Planning and analysis |
| `coding` | get_context_pack, remember, supersede_memory, manage_memory, retrieve_memory, get_file_history, get_event, list_events, save_event, save_events, query_knowledge_graph, upsert_relation, git_info, resume_project, create_task, update_task, claim_task, complete_task, handoff_task, get_task_graph, claim_paths, release_paths, list_locks, preview_claimable_tasks, renew_task_lease, fail_task, send_message, read_inbox, ack_message | Coding work with file history, path locks and task handoff |
| `research` | reasoning + observe_world, simulate_action, rank_alternatives, explain_decision, estimate_confidence, detect_knowledge_gaps, recommend_policy | Exploration, simulation and policy analysis |
| `core` | save_event, list_events, retrieve_memory, git_info, create_task, get_task_graph, orchestrate_project, run_decision_pipeline, create_snapshot, resume_project, get_context_pack | Essential workflow + context pack |
| `full` | 74 tools | Complete tool surface |

New `install` configurations default to `--tool-profile coding` (29 tools).
Existing client entries without `--tool-profile` are preserved as implicit
`full` when reinstalling, so pass `--tool-profile coding` (or another profile)
to switch them. Starting the server directly (`allbrain start`) still defaults
to `full`.

```shell
uv run allbrain start --project . --agent my-agent --tool-profile memory
```

## Glama MCP Portal

Glama MCP evaluates this server with the balanced **core tool profile**
(`--tool-profile core` in `glama.json`). Its 11 public tools cover shared
memory, task orchestration, snapshots, Git context, and decision workflows
without exposing the entire development surface.

For local development or to access all capabilities, use the `full` profile:

```bash
uv run allbrain start --project . --agent claude-code --tool-profile full
```

Alternatively, standard client configurations like `.mcp.json` (which default to `full`) can be used. Entries generated by the installer now include an explicit `--tool-profile coding` by default, while existing unprofiled entries keep implicit `full`.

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

See the [full setup guide](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/setup.md) for manual config, troubleshooting, and shared-vs-isolated databases.

## First memory save

Once AllBrain is installed and the client is restarted, call:

```text
save_event(type="task_started", payload={"task_id": "shop:auth", "goal": "implement auth"})
```

Always send both fields: `task_id` ties later updates to the same task, and `goal` is what the next agent sees and searches for.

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
`project`). Recall indexes only the latest summary per session and ranks by
word relevance (BM25), with more weight for a workflow than for a goal or
session, and for finished than for open work. Function words in the query are
ignored. Session file and tool inventories stay in the displayed
content but do not count toward `match_coverage`; a file-only query can still
return the session with `match_coverage=0`. `score` remains the cosine
similarity and is not the sort key, so read the list order rather than sorting
by `score`.

Recall requires at least one shared normalized word; it does not expand
synonyms or translate queries. When hardly any query word matches,
`search.hint` suggests asking again with the question in both languages in
one query. The event limit selects the latest visible records, not complete
task histories. Increase it when earlier task context is missing. Quarantined
content is excluded until a valid same-project
promotion is recorded. Stored session summaries with hidden source events
are withheld conservatively, including older summaries created before
source filtering was added.

## Tool count and supported clients

> **Note:** Glama evaluates the balanced 11-tool `core` profile. The full profile remains available for local development.

- 74 tools in the full MCP profile (`src/allbrain/server/tools/`)
- Direct server start defaults to `full` (all 74 tools); new `install` configs default to `coding` (29 tools)
- `minimal` profile: 3 tools (`save_event`, `list_events`, `resume_project`)
- `core` profile: 11 tools (essential workflow + reasoning + context pack)

## What's New in v1.2.0

* **Working together:** durable memories, path locks, messages between agents and approvals; 74 tools in total.
* **Safer storage:** a schema upgrade is one transaction with a backup before it, and `doctor` checks a database without changing it.
* **Security:** programs planted in a repository are not run, `orjson` is gone, and quarantine and redaction cover more cases.
* **Better recall:** resume starts from the most recent task, and search works for non-English text.

Upgrading from 1.1.x migrates the database, and older versions cannot open it afterwards. Read the [upgrade guide](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/upgrade.md) first.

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
* CI matrix: **Python 3.12 & 3.13**, coverage gate **84%**

## What's New in v1.0.0

### 1. 6 Bounded Contexts & 73 Domain Modules Migration
* **Modular Namespace:** All 73 domain packages have been reorganized into the canonical `allbrain.domains.*` namespace across 6 bounded contexts: `reasoning`, `analysis`, `learning`, `governance`, `memory`, and `collaboration`.
* **Backward Compatibility Shims:** Root imports (`allbrain.<module>`) remain functional with `DeprecationWarning` and are slated for removal in `v2.0.0`.

### 2. High-Performance Benchmarks & FastMCP Engine
* **Cold Startup:** ≤ 0.11 s server initialization.
* **Throughput:** 277–371+ eps across varying payload sizes on local SQLite WAL.
* **Snapshot Generation:** 0.091s for 10,000 events.
* **Memory Footprint:** ~150 MB RSS peak under concurrent load.

### 3. Production Security & Verification
* **Secret Redaction:** Multi-layer masking for 13+ secret formats and Pydantic validation error sanitization.
* **Input Validation:** Strict Pydantic models with null-byte rejection and prompt injection filtering across MCP tools.
* **Filesystem Sandbox:** `ALLBRAIN_ALLOWED_PROJECT_ROOTS` path traversal isolation.
* **Dual-Window Rate Limiting:** Process-local thread-safe rate limiter (1,000 RPS burst, 100,000 RPM rolling).

## Community

- **Issues** — bug reports and feature requests via [issue templates](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/issues/new/choose)
- **Changelog** — every release documented in [CHANGELOG.md](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/CHANGELOG.md)
- **Releases** — tagged, tested builds on [GitHub Releases](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/releases) and [PyPI](https://pypi.org/project/allbrain-agent-runtime/)
- **Contributing** — see [CONTRIBUTING.md](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/CONTRIBUTING.md); PRs welcome, `make ci-local` before opening one

## Data lifecycle and security

AllBrain stores events, sessions, and audit logs in local SQLite. Data never leaves your machine. Credential-like values are redacted before storage.

- [Data lifecycle](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/data-lifecycle.md) — what is stored, retention, cleanup, restore
- [Uninstall guide](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/uninstall.md) — remove AllBrain from clients and delete data

## Advanced docs

- [Full setup guide](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/setup.md) — all clients, shared vs isolated databases, troubleshooting
- [Custom agent integration](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/custom-agent-integration.md) — use AllBrain from any MCP client
- [Python SDK](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/packages/allbrain-sdk/README.md) — typed async client (experimental)
- [Architecture](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/ARCHITECTURE.md) — event sourcing, reducers, stream ordering, pipeline, bounded contexts
- [Storage backends](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/database_scaling_policy.md) — SQLite vs PostgreSQL vs queue adapters
- [Package maturity](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/package-maturity.md) — production core vs opt-in vs experimental packages
- [Multi-agent pilot](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/two-agent-pilot.md) — two-agent workflow walkthrough
- [Upgrade guide](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/upgrade.md) — migrations, rollback, breaking changes
- [Community examples](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/docs/community-examples.md) — real user setups, terminal output, workflows

## Status

- Full test suite runs in CI on Linux and Windows for every push to main
- 74 tools in full profile
- stdio FastMCP handshake verified
- Python 3.12 & 3.13 (CI matrix)
- Coverage: at least 84%, enforced in CI
- Released under [MIT](https://github.com/Mustafa-Ali-Ertugrul/allbrain-mcp/blob/main/LICENSE) · all releases are reproducible from the tagged source
