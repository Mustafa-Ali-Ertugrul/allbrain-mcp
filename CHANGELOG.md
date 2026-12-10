# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **`allbrain install --db-path`:** put every selected client on one shared database, with a warning when other configured clients use a different file.
- **Database-safe restarts:** `allbrain restart --all` reuses the existing shared database, refuses ambiguous database choices before stopping servers, and accepts `--db-path` explicitly.

### Fixed
- **Heartbeats failed under write load:** `touch_session` read the session row inside a `BEGIN DEFERRED` transaction and then updated it, so SQLite refused the read-to-write upgrade with an immediate `database is locked` whenever a bulk append held the writer lock. The conditional update is now the first statement, letting `busy_timeout` wait for the writer instead of logging `Session heartbeat failed`.
- **Verification passed broken installs:** `allbrain verify` ignored `--db-path` and `--agent`, counted tool responses with `ok: false` as passing, and never checked that the saved event was read back. The probe is now `allbrain.install.probe`; it launches the same entry written to client configs, requires `ok: true`, and reads the saved event back by id.
- **Client smoke test rewrote real configs:** `scripts/smoke_client.py` installed desktop clients (Claude Desktop, Antigravity, Windsurf, Zed) into their real global configs with a temporary project and never restored them. It now restores every config it may touch and keeps its database inside the test directory.
- **Context pack dropped recent events:** `get_context_pack` treated the paginated `list_events` envelope as a bare list. It now reads the latest visible events directly, applying the time window before the visible-record limit.
- **Recorded solutions were not recallable:** task memory summaries only carried goal, status, agents, and failure reason. `root_cause`, `solution`, `decision`, `outcome`, `verification`, `summary`, and `result` fields are now included, so `retrieve_memory` can surface how a problem was actually solved.
- **Session summaries were unreachable:** `retrieve_memory` only ranked `workflow` and `failure_pattern` items. General recall now covers `workflow`, `session`, and `goal` items while agent-selection policy uses workflow-only experience.
- **Turkish token fragmentation:** the tokenizer kept only `[a-z0-9_]`, so `çğıöşü` broke words apart (`hafıza` → `haf`, `za`). Query and content normalization now preserve equivalent spellings, and recall requires a shared query token instead of relying solely on hash-vector similarity.
- **Mixed task outcomes:** summaries use the latest terminal event instead of merging outcome fields across attempts; later task-state transitions invalidate obsolete outcomes. Tool audit events no longer create workflow memories.
- **Quarantine visibility:** transformed event quarantine flags are honored by the shared filter; session summaries exclude quarantined source content while respecting project-scoped promotions.
- **Policy recommendation quarantine leak:** `recommend_policy` built its memory index from unfiltered events; it now uses the visible-event path, so quarantined and unsafe-summary content cannot appear in policy memory.
- **Event pagination through quarantine:** page cursors advance over hidden records, and promotion checks use complete project-scoped history without a stale process cache.
- **Session-summary provenance:** invalid or cross-project source session IDs are rejected; source-session safety checks are reused only within each read to avoid repeatedly scanning the same history.
- **Resume quarantine bypass:** snapshot and intent resume now filter event history consistently, reject snapshots covering hidden source records, and replay safe history instead of reusing contaminated state.
- **Intent history with snapshots:** intent extraction keeps safe pre-snapshot history instead of considering only the incremental delta.
- **Portable snapshot resume:** SQLite JSON inspection is restricted to SQLite; other storage dialects use safe full replay.
- **Duplicate session summaries in recall:** session memory kept every `stale` → `closed` summary pair for the same session. Recall now indexes only the latest summary per session id, so duplicate hits and wasted result slots are removed.
- **Session metadata outranked real workflows:** session items carried long file and tool inventories into token matching, so a summary that merely mentioned `project_repository.py` could beat the workflow that solved the task. Session files and tools remain in the displayed content but are excluded from match coverage; ranking now uses coverage, then workflow → goal → session priority, then similarity. `retrieve_memory`'s `similar_workflows` results expose `match_coverage`; `score` remains cosine similarity.
- **Latest session summary ignored stream position:** read-side deduplication now orders summaries by database stream position first and normalizes naive/aware timestamps, so a later summary from a clock-skewed host is not discarded.
- **Missing progress and open issues in recall:** workflow memory now indexes the latest `task_updated.done` progress note from the current attempt and `open_issues` values (including lists; non-string items are skipped). `retrieve_memory` also returns up to three `outcome_hints` entries when matching workflows lack `root_cause`, `solution`, or `verification`; `all_projects` hints carry `project`, so the closing record can be completed.

### Changed
- **Tool errors set `isError`:** tool results with `ok: false` now carry MCP `isError=true`; the JSON body is unchanged. fastmcp Python clients that call with the default `raise_on_error=True` now raise `ToolError` for these results. The bundled `allbrain-sdk` passes `raise_on_error=False` and still raises `AllBrainToolError`.
- **Payload cap counts UTF-8 bytes:** the `save_event` payload size limit is measured on the compact UTF-8 JSON, so non-ASCII text (Turkish letters, emoji) counts at its real size instead of as `\uXXXX` escapes. The default, environment override, and clamp values are unchanged.
- `build_memory` tool text no longer claims it is a prerequisite for `retrieve_memory`; retrieval builds the index on demand.
- README documents the recall workflow (`get_context_pack` → targeted `retrieve_memory`), the outcome fields to record at task completion, and the `outcome_hints` response.

## [1.1.1] - 2026-09-24

### Fixed
- **MCP prompt compatibility (OpenCode crash):** prompts now return `PromptResult([Message(...), ...])` instead of plain dicts, fixing fastmcp's `messages[0] must be Message or str, got dict` error.
- **Prompt placeholder arguments:** numeric prompt parameters (`resume_project(limit)`, `investigate_conflict(session_id)`) accept strings and coerce safely via `_as_int()`, so clients that prefetch prompts with literal placeholders (e.g. OpenCode's `"$1"`) no longer crash with `Could not convert argument`; invalid session ids return a clear in-prompt error instead of an exception.
- **Zombie-session resurrection (sessions 355/356 incident):** `touch_session` now refuses to update heartbeats on terminal session rows. A hung process that wakes up after another instance reconciled its session can no longer push `last_heartbeat_at` past `ended_at` (observed drift: 10–12 h), which corrupted staleness accounting.
- **Live sessions marked stale after laptop sleep (root cause of 355/356):** on wake from sleep the cleanup loop fired before any heartbeat and reconciled every live session whose heartbeat was hours old. The loop now detects that it woke far later than scheduled and skips reconciliation for that round, giving heartbeats time to catch up.
- **Duplicate session summaries:** `finalize_active_session` re-reads the authoritative DB row before writing a summary. A zombie process receiving stdio EOF after a cross-process stale reconciliation no longer appends a second `session_summary` claiming `status=closed` while the row stays `stale`.
- **Heartbeat writes into dead sessions:** the heartbeat loop now touches first and skips git-change recording for terminal rows; it also detaches a session closed or reconciled elsewhere so the next tool call starts a fresh session instead of writing events into a dead one.
- **Manual `close_session` alignment:** closing the current session via the tool detaches it from the process context immediately, so subsequent tool calls no longer attribute events to the closed row.
- **Dashboard API 500s:** `_get_events` omitted the required `project_path` argument of `list_events`, breaking every `/api/*` endpoint. The dashboard now resolves the project with the most recent event (fallback: newest project).

### Security
- **GitPython 3.1.50 → 3.1.62** (F1, HIGH): closes 15 known advisories incl. a CVSS 9.3 conditional RCE via `clone_from` option-injection (`uv lock --upgrade-package gitpython`).
- **cryptography 49.0.0 → 50.0.1** (F2, MEDIUM): closes CVE-2026-69247 / PYSEC-2026-3552 (Bleichenbacher-style PKCS#7 EnvelopedData decryption oracle; transitive via keyring).
- **Dashboard authentication (F3, MEDIUM):** `allbrain ui` now requires a bearer token on all `/api/*` endpoints. A fresh random token is generated per start and printed in the URL; set `ALLBRAIN_DASHBOARD_TOKEN` to pin your own. `/` and `/health` stay open (no data). Non-loopback binds print an explicit warning.
- **Dashboard CORS (F3):** the blanket `Access-Control-Allow-Origin: *` header is removed. Cross-origin access is only granted to origins allowlisted via `ALLBRAIN_DASHBOARD_ALLOWED_ORIGINS` (comma-separated); the bundled page is same-origin and needs none.
- **Dashboard `limit` validation (F4, LOW):** `/api/events?limit=` rejects non-integer and out-of-range values (valid range 1–1000) with a 400 response instead of crashing the request handler.

### Changed
- Version bumped to 1.1.1 via `bump-my-version` (patch).

## [1.1.0] - 2026-07-22

### Security (Threat-Model Remediation)
- **§B1 Fail-Closed Sanitization:** Depth-32 bypass closed; `ALLBRAIN_SANITIZE_MAX_DEPTH` env var (1–256); payload size cap (250KB default).
- **§D gitbrain RCE Sandbox:** All git calls use no-shell argv + `GIT_CONFIG_NOSYSTEM`/`GLOBAL`/`SYSTEM` isolation + `core.fsmonitor`/`protocol.ext`/`filter.lfs` overrides.
- **§E1 SQLite Permissions:** DB `0o600`, directory `0o700`, umask `0o077` (WAL/SHM); Windows best-effort + NTFS ACL documented.
- **§1 Memory Poisoning Defense:** Event-sourced quarantine (`quarantined=True` metadata, `quarantine_lifted` event for promote); `include_quarantined=False` default; untrusted boundary (`<untrusted_event_history>` wrapping); `review_quarantined` + `promote_event` tools.
- **§C1 Safe `.mcp.json` Install:** Existing files are not silently overwritten; `.bak` backup; merge; interactive confirm / `--force`; `.allbrain/mcp.json.sha256` hash.
- **§C2 Windows Path Hardening:** `normcase` + `realpath`; case-insensitive root containment; TOCTOU limitation documented.
- **§A2 Lightweight Event Hash-Chain:** `sha256(prev_hash + payload)`; genesis start; legacy-compatible; tamper-evidence (not full cryptographic signing).

### Changed
- `list_events_default_limit`: 50 → 1000
- Tool count: 51 → 53 (`promote_event`, `review_quarantined` added)
- CI: Python 3.12 & 3.13 matrix, coverage threshold 85%

## [1.0.0] - 2026-07-21

### Added
- **Production GA Release (v1.0.0):** Production-ready release of AllBrain MCP event-sourced memory and multi-agent runtime.
- **Complete Bounded Context Architecture:** All 73 domain modules migrated into canonical namespace `allbrain.domains.*` across 6 Bounded Contexts:
  - `allbrain.domains.reasoning` (10 modules: `decision`, `counterfactual`, `scenarios`, `foresight`, `uncertainty`, `meta_reasoning`, `tradeoff_engine`, `information_seeking`, `intent`, `objective_system`)
  - `allbrain.domains.analysis` (17 modules: `world`, `belief`, `causal`, `contradiction`, `semantic`, `attention`, `attribution`, `compression`, `dynamics`, `episodic`, `evidence`, `failure_memory`, `fusion`, `graph`, `predictive_failure`, `context`, `drift`)
  - `allbrain.domains.learning` (12 modules: `learning`, `capabilities`, `meta_policy`, `calibration`, `evolution`, `coevolution`, `self_play`, `learning_graph`, `learning_safety`, `meta_optimizer`, `meta_scoring`, `meta_meta_scoring`)
  - `allbrain.domains.governance` (12 modules: `policy`, `governance`, `reliability`, `resilience`, `self_repair`, `soft_repair`, `adaptive_recovery`, `recovery_consensus`, `mitigation_learning`, `policy_competition`, `policy_routing`, `value_alignment`)
  - `allbrain.domains.memory` (12 modules: `memory`, `replay`, `resume`, `gitbrain`, `telemetry`, `observability`, `metrics`, `foundations`, `runtime_core`, `revision`, `ui`, `api`)
  - `allbrain.domains.collaboration` (10 modules: `collaboration`, `conflict`, `merge`, `arbitration`, `reputation`, `distributed`, `workflow`, `workspace`, `agents`, `routing`)
- **Performance Benchmark Suite (`scripts/benchmark_performance.py`):**
  - Cold startup time: **0.109s** (target $\le 5.0$s)
  - Event throughput: **451–604 eps** across small, medium, and large payloads (target $\ge 400$ eps)
  - Snapshot generation: **0.091s** for 10k events (target $\le 10.0$s)
  - Memory footprint: **~150 MB RSS** (target $\le 512$ MB)
  - Auto-generated benchmark report in `docs/performance_benchmarks.md`.
- **Comprehensive Functional Verification Suite (`scripts/verify_functional_requirements.py`):**
  - MCP Tool Completeness (51/51 registered tools verified against FastMCP JSON-RPC schemas)
  - 4-step E2E Decision Pipeline (Preparation → Reasoning → Feedback → Learning)
  - Multi-agent Conflict Resolution (`ConflictDetector` + `ConflictResolver`)
  - Event Sourcing & Snapshot Restore Integrity
  - Session Management & Worker Lease Lifecycle (`QueueCoordinator`)
  - Auto-generated functional report in `docs/functional_verification.md`.
- **Security Audit & Hardening Report (`docs/security_audit.md`):**
  - 0 High/Critical vulnerabilities across 48,521 LOC (Bandit SAST scan).
  - Multi-layer secret redaction (13+ high-entropy regexes, field denylists, ReDoS guards, Pydantic error masking).
  - Strict input validation via Pydantic `BaseInputModel` (`extra='forbid'`, strict mode, null-byte rejection, size caps).
  - Filesystem sandboxing via `canonicalize_project_path()` and `ALLBRAIN_ALLOWED_PROJECT_ROOTS`.
  - Process-local thread-safe dual-window rate limiting (`SlidingWindowCounter`).
- **Comprehensive v1.0 Documentation:**
  - `docs/ARCHITECTURE.md`: Updated 4-tier cognitive architecture and canonical bounded context reference.
  - `docs/upgrade.md`: Step-by-step v0.4.x → v1.0 migration guide.

### Changed
- Promoted package classifier to `Development Status :: 5 - Production/Stable`.
- Standardized environment variables:
  - `ALLBRAIN_ALLOWED_PROJECT_ROOTS` (replaces deprecated `ALLOWED_PROJECT_ROOTS`).
  - `ALLBRAIN_RATE_LIMIT_RPM` (default: 100,000 requests/min).
  - `ALLBRAIN_RATE_LIMIT_RPS` (default: 1,000 requests/sec).

### Deprecated
- Legacy root package imports (`allbrain.<module>`) emit `DeprecationWarning` via `_compat.shim_package`.
- **Legacy root shims will be completely removed in v2.0.0.** All callers should migrate to `allbrain.domains.<context>.<module>`.

## [0.4.1] - 2026-07-20

### Changed
- Migrated 17 analysis-domain packages to `allbrain.domains.analysis`:
  `attention`, `attribution`, `belief`, `causal`, `compression`, `context`,
  `contradiction`, `drift`, `dynamics`, `episodic`, `evidence`, `failure_memory`,
  `fusion`, `graph`, `predictive_failure`, `semantic`, `world`.
- Legacy analysis package imports remain available via `allbrain._compat.shim_package` shims.
- Submodule imports like `allbrain.world.manager` continue to resolve seamlessly via shims.

### Deprecated
- Legacy top-level analysis imports (e.g., `allbrain.world`, `allbrain.causal`) emit `DeprecationWarning`.
- Legacy analysis paths will be removed in `v2.0.0`.
- Use canonical imports from `allbrain.domains.analysis` instead.

### Fixed
- Fixed pre-existing ruff issues (UP037 and E501) in `src/allbrain/world/manager.py`.

## [0.4.0] - 2026-07-20

### Changed
- **BREAKING (0.x semver):** Migrated all 10 reasoning modules to `allbrain.domains.reasoning.*`:
  `counterfactual`, `scenarios`, `foresight`, `meta_reasoning`, `uncertainty`, `decision`, `information_seeking`, `intent`, `objective_system`, `tradeoff_engine`.
- **Backward-Compatible Shims:** Top-level `allbrain.<mod>` files re-export public APIs with `DeprecationWarning` (slated for removal in v2.0.0).
- **Internal Imports Migrated:** `server/tools/`, `snapshot/`, `contradiction/`, `predictive_failure/`, `replay/`, `runtime_core/`, `reducers/`, and `tests/` now import directly from `allbrain.domains.reasoning.*`.
- **Reasoning Context Facade:** `allbrain.domains.reasoning.__init__.py` re-exports all 10 modules and declares them in `__all__`.

### Added
- `WorldModel.from_events()` classmethod: rebuild WorldModel state from event history for pipeline warm-starting (API surface, pipeline integration ships in v0.4.1).
- `WorldModel.serialize_transitions()` method: serialize learned transition/prediction state for event-store persistence.
- `docs/ARCHITECTURE.md` **Design Philosophy** section: 5-layer cognitive architecture (Bayesian Epistemology → Metacognition → World Modeling → Decision → Memory).
- `docs/adr/` — 6 Architecture Decision Records (ADR-001 through ADR-006) documenting key migration, compatibility, and infrastructure decisions.
- `tests/test_domains_migration.py`: 4 regression tests verifying new-path imports, shim deprecation warnings, context facade re-exports, and Golden Rule isolation.

## [0.3.0] - 2026-07-19

### Added
- **Bounded Context Scaffold:** New `allbrain.domains.*` namespace with 6 contexts (`reasoning`, `governance`, `learning`, `collaboration`, `analysis`, `memory`) documenting the v0.4.0 module-consolidation target. No module moves yet — Phase 1 is scaffold + docs.
- **Architecture Doc:** `docs/architecture.md` with the full 73-module → 6-context mapping table, a Mermaid dependency diagram, and a coupling ranking for v0.4.0 cleanup candidates.

### Deprecated
- `allbrain.drift` and `allbrain.learning_graph` now emit `DeprecationWarning` at import time. Both are reducer-only (no server-tool, CLI, or public-API importers) and are slated for removal in v0.4.0.



### Changed
- **SnapshotEngine Iterable Acceptance:** `SnapshotEngine.build_snapshot()` now accepts `Iterable[EventRecord]` and materializes it once internally; `_snapshot.py` switched from `load_events_through_cursor()` (eager list) to the lazy `iter_events_through_cursor()` generator. Closes the v0.2.5 backlog TODO.
- **Deprecated Facade Re-exports:** Public re-exports in `_shared.py` now emit `DeprecationWarning` via a `__getattr__` lazy loader, prompting direct imports from `_events`, `_snapshot`, and `_tasks`. Internal tool modules migrated to direct imports. These re-exports will be removed in v0.3.0.
- **README Consistency:** Full-profile tool count corrected to 51 (was inconsistently 50/51), matching the authoritative registration count.

### Fixed
- **Test `test_git_fingerprint_computed_outside_lock`:** Replaced the `RLock._is_owned()` call (absent on some Python builds → `AttributeError`) with a lock-depth tracking wrapper that verifies `GitBrain.build_fingerprint()` runs outside the session mutex.



### Added
- 14 regression tests in `tests/test_v024_fixes.py` protecting performance, safety, and concurrency changes.

### Changed
- **StateEngine Single-Pass Loop:** Merged `final_machine` and `delta_machine` loops in `StateEngine.apply_events()` to eliminate redundant iteration ($O(2n) \to O(n)$).
- **QueueCoordinator claim() Locking:** Switched `claim()` from `open_session` to `open_write_session` to enforce SQLite `BEGIN IMMEDIATE` transaction locking and prevent concurrent double-assignments.
- **Redaction Value-Based Fallback:** Removed generic `"key"` and `"keys"` from `_SAFE_KEY_DENYLIST` to evaluate them dynamically. If the value matches a secret pattern, the value is masked; safe values remain untouched.
- **Lazy Event Streaming:** Added `iter_events_through_cursor()` generator for batched, memory-efficient event streaming without full list materialization.
- **Interruptible DB Backoff:** Replaced `time.sleep` with `threading.Event().wait()` in the database retry loop (then reverted to honest `time.sleep` with clear retry purpose following code review).
- **Subprocess Lock Scope Reduction:** Moved the blocking `GitBrain.build_fingerprint()` subprocess call out of the `_session_lock` mutex in `record_git_changes()`.
- **Shared Facade Decomposition:** Split the 460-line monolithic `_shared.py` file into four focused domain submodules: `_events.py` (cursor batching), `_snapshot.py` (lease management), `_tasks.py` (selection decisions & metrics), and `_shared.py` (facade with core tool utilities). Removed unused private re-exports.
- **SnapshotEngine Iterable Acceptance:** `SnapshotEngine.build_snapshot()` now accepts `Iterable[EventRecord]` and materializes it once internally; `_snapshot.py` switched from `load_events_through_cursor()` (eager list) to the lazy `iter_events_through_cursor()` generator. Closes the v0.2.5 backlog TODO.
- **Deprecated Facade Re-exports:** Public re-exports in `_shared.py` now emit `DeprecationWarning` via a `__getattr__` lazy loader, prompting direct imports from `_events`, `_snapshot`, and `_tasks`. Internal tool modules migrated to direct imports. These re-exports will be removed in v0.3.0.

## [0.2.3] - 2026-07-19

### Added

- `get_context_pack` compact agent context tool.
- Multi-agent claim loop: `create_task(enqueue=…)` and queue coordinator wiring.
- Ops: `allbrain doctor --clients` and `allbrain restart --all`.
- MCP contract polish: event type aliases, `ToolResult.error_code`, slim resume/orchestrate detail mode.
- **Env Variable Prefixing:** `ALLBRAIN_ALLOWED_PROJECT_ROOTS` eklendi, eski değişken için `DeprecationWarning` eklendi.

### Changed (Glama)

- Glama evaluation now uses the balanced 10-tool `core` profile instead of the 3-tool `minimal` profile.
- Added the required `maintainers` metadata so Glama recognizes `glama.json`.
- Glama's public tool surface is reduced from the full profile to a focused core set for reliable tool selection.
- README'ye "Glama MCP Portal" bölümü eklendi.
- `tests/test_mcp_tool_profiles.py`'a `test_minimal_tool_profile_is_exact_and_unique` regression testi eklendi.

### Fixed

- Production hardening: event stream unique invariant on ORM model; redaction key normalize (headers/query); independent snapshot check interval.
- **Security Hardening (M7 & M8):** OpenAI key redaction pattern tightened to `{40,}`, recursive payload redaction depth limit (`_MAX_SANITIZE_DEPTH = 32`) to prevent stack overflow.
- **Queue Coordinator Concurrency:** `QueueCoordinator.enqueue_task` rewritten to use `open_write_session` and catch `IntegrityError` to resolve concurrent idempotency races.
- **Session Lock Optimization:** `ensure_session_started` kilit süresi daraltıldı. Git fingerprinting ve veritabanı yazımları kilit dışına çıkarıldı.
- **Git Observer Cache:** `record_git_changes` için `context._recorded_git_keys` cache'i eklenerek her tool çağrısında oluşan O(n) disk okuma yükü kaldırıldı.
- **Telemetry Dict Outcome:** `_result_outcome` telemetry parsing'i dict sonuçları düzgün okuyacak şekilde güncellendi.
- Restart ops: process match no longer treats `restart` as `start`; installer resolves real package repo root.

## [0.2.1] - 2026-07-03

### Added

- `update_task` and `delete_task` tools for complete CRUD on task objects.
- `TASK_UPDATED` and `TASK_DELETED` event types with stable event-sourcing.
- TaskStateReducer now handles `TASK_UPDATED` (goal/kind/files) and `TASK_DELETED` (soft-delete + exclusions).
- Glama MCP server profile (`glama.json`) for improved discovery.

### Changed

- **Consolidated tools** for better Glama Server Coherence: Git 3→1 (`git_info`), Workflow 3→1 (`workflow_info`), UI 4→1 (`ui_view`). Total tools: 50.
- All 50+ tool docstrings enriched with TDQS-quality descriptions (goal, contract, errors, examples, edge cases, relations).
- `SemanticEventType` expanded to include `TASK_UPDATED` and `TASK_DELETED`.

### Fixed

- Pre-commit test constant fixture now uses `tqdm.write()` to avoid pytest stdout capturing deadlock.

## [0.2.0] - 2026-07-03

### Added

- MIT License added.
- Docstrings added to all 50+ MCP tool wrappers for better discoverability.
- Causal graph cycle detection via Tarjan SCC and weakest-edge pruning.
- `build_causal_graph(..., resolve_cycles=True)` for guaranteed DAG output.
- Counterfactual alternative pruning by risk, confidence, and cost thresholds.
- `CounterfactualEngine.analyze(...)` now accepts `risk_threshold`, `confidence_threshold`, `cost_threshold`.
- Constraint engine live-lock protection with consecutive-failure escalation (attention → supervisor).
- Alignment score oscillation detection in `AlignmentScoreTracker`.
- Self-modification repetitive rejection guard (`SelfModificationGuard`) with configurable window and threshold.

### Changed

- README updated to reflect 2077+ tests, 80%+ coverage, and new Layer 1 / Layer 3 capabilities.
- `pyproject.toml` now declares `license = "MIT"` and `license-files = ["LICENSE"]`.
- `AlternativeGenerator` now accepts an optional simulator and offers `generate_with_pruning()`.
- `CounterfactualEngine` now wires the simulator into the generator for pruning support.

### Fixed

- Causal graph self-loops are now detected and pruned correctly.
- `AlignmentResult` now carries `consecutive_failures`, `escalation_level`, and `oscillation_detected`.

## [0.1.1] - 2026-07-02

### Added

- Stage 4 confidence decay and early exit in foresight simulator.
- Weighted cumulative risk/cost in plan evaluator.

## [0.1.0] - 2026-06-15

### Added

- Initial release with event-sourced memory, task orchestration, and MCP stdio server.
- FastMCP tool definitions for events, tasks, conflicts, sessions, snapshots, and UI views.
- Deterministic replay, scenario generation, counterfactual reasoning, and decision pipelines.
- Observability dashboards, workflow traces, and system metrics.
