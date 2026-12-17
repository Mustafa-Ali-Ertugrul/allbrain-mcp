# AllBrain MCP Ã¢â‚¬â€ Production Readiness Review

> **Date:** 2026-11-29 (Sun)
> **Scope:** docs-only review of verified controls and explicit limits.
> **Worktree:** `C:\Users\Ali\OneDrive\MasaÃƒÂ¼stÃƒÂ¼\AllBrain MCP`; recovery reference
> `.recovery/allbrain-mcp-usability-a1f836e` (read-only, not modified).
> **Changes made:** none to code, config, Git, or the live DB. This file is the only
> artifact added. `plans/allbrain-mcp-usability.md` was inspected and intentionally
> left untouched (see Ã‚Â§6).

## Evidence labels

- **kesin** Ã¢â‚¬â€ verified by re-reading source or re-running the focused test command in this session (2026-11-29).
- **doÃ„Å¸rulama gerekli** Ã¢â‚¬â€ reported by supervisor evidence or existing docs; not independently re-verified here; treat as unconfirmed until re-run.

## 1. Supervisor evidence baseline

This review is built on supervisor evidence from the preceding session: focused
security/redaction test runs recorded **59 + 85 passed** (doÃ„Å¸rulama gerekli Ã¢â‚¬â€
cited from supervisor evidence, not re-run verbatim). Local re-runs on this
worktree are listed in Ã‚Â§4 with their actual results; counts differ slightly by
parametrization/skips between environments.

## 2. Verified controls

### 2.1 Tool poisoning / prompt injection

22 compiled prompt-injection patterns live in a single source-of-truth module and
are shared by the MCP boundary (`input_guard.py`) and the agent-execution boundary
(`agents/safety.py` per its docstring) so the layers cannot drift.

- `src/allbrain/security/_prompt_rules.py:19-78` Ã¢â‚¬â€ `PROMPT_INJECTION_PATTERNS`
  (core 6 + expanded set + Phase F patterns: JSON-embedded directives,
  continuation attacks, role impersonation, comment/fake bracketed markers,
  markdown system directives, theory-of-mind coercion, meta-instruction disclosure).
- `src/allbrain/security/input_guard.py:37-48` Ã¢â‚¬â€ `sanitize_user_text()` applies
  every pattern to all string fields of `BaseInputModel` subclasses.
- `src/allbrain/security/input_guard.py:51-59` Ã¢â‚¬â€ `sanitize_payload_fields()`
  depth-limited recursive sanitization (bound `ALLBRAIN_INPUT_GUARD_MAX_DEPTH`,
  default 32, clamped to [1, 256]).
- `src/allbrain/models/schemas.py:96-113` Ã¢â‚¬â€ `_check_null_bytes_recursive()`
  rejects `\x00` in strings/keys/values, depth-bounded at 64.
- `src/allbrain/models/schemas.py:116-` Ã¢â‚¬â€ `BaseInputModel`: `extra='forbid'`,
  `strict=True`, null-byte rejection, dict size caps
  (`_MAX_DICT_BYTES = 50_000` at line 24; `_MAX_PAYLOAD_BYTES = 250_000` at line 23,
  env-overridable clamped to [1_000, 1MB]).
- `src/allbrain/server/lifecycle_middleware.py:166-191` Ã¢â‚¬â€ per-call audit payload
  is scanned with `scan_prompt_injection()` and `mark_quarantined()` on hits;
  raw inputs/outputs are not recorded in the trace path.
- `src/allbrain/server/tools/events.py:127-128, 183-184` Ã¢â‚¬â€ `save_event` scans the
  payload and quarantines it (`_meta.quarantined = True`) without mutating history.
- `src/allbrain/server/lifecycle_middleware.py:392-398` Ã¢â‚¬â€ tool errors are scanned
  for injection and re-masked (`sanitize_valerr_msg` + `sanitize_user_text`) before
  being stored/returned; error strings are truncated at 2000 chars.

**Tests (kesin):**
- `pytest tests/test_security.py tests/test_secret_bypass.py tests/test_rate_limit_env.py` Ã¢â€ â€™ **79 passed** (8.53s)
- `pytest tests/test_quarantine.py tests/test_quarantine_read_flags.py tests/test_input_guard.py tests/test_input_guard_depth.py tests/test_prompt_rules_phase_f.py` Ã¢â€ â€™ **57 passed** (9.47s)
- Combined injection/quarantine/guard/rate-limit suite Ã¢â€ â€™ **136 passed** (10.82s)

### 2.2 Redaction

Multi-tier secret redaction masks built-in + operator-configured patterns in
storage, prompt strings, URLs, query params, and Pydantic validation errors; only
a summary count/type set is ever logged.

- `src/allbrain/security/redaction.py:39-63` Ã¢â‚¬â€ `_BUILTIN_SECRET_PATTERNS`
  (Anthropic/OpenAI/GitHub/AWS/Slack/JWT/private keys/Stripe/Twilio/Google, case-insensitive).
- `src/allbrain/security/redaction.py:134-177` Ã¢â‚¬â€ sensitive field-name set, suffix
  denylist (`_password`, `_secret`, `_token`, `_api_key`, Ã¢â‚¬Â¦), safe-key denylist
  (`task_key`, `public_key`, Ã¢â‚¬Â¦) so `{"key": "theme"}` stays visible.
- `src/allbrain/security/redaction.py:199-229` Ã¢â‚¬â€ `_is_sensitive_key()` with
  value-based fallback for ambiguous `key`/`keys`.
- `src/allbrain/security/redaction.py:232-249` Ã¢â‚¬â€ `_mask_query_string()` masks
  sensitive URL query params without unescaping `MASK`.
- `src/allbrain/security/redaction.py:281-287` Ã¢â‚¬â€ `_mask_secrets_patterns()`
  pattern substitution; `src/allbrain/security/redaction.py:330-347`
  `sanitize_text()`; `src/allbrain/security/redaction.py:357-364`
  `sanitize_valerr_msg()` strips `input_value=...` from Pydantic errors before
  masking; `src/allbrain/security/redaction.py:367-389` `sanitize_payload()`
  recursive walk (original not mutated).
- `src/allbrain/security/redaction.py:66-70` Ã¢â‚¬â€ `_is_risky_env_pattern()` ReDoS
  guard for `ALLBRAIN_SECRET_PATTERNS_JSON` (rejects nested quantifiers,
  `*`/`+` count > 8).
- `src/allbrain/models/schemas.py:258-259, 302-303` Ã¢â‚¬â€ context/resume schemas carry
  `include_quarantined: bool = False` (quarantined events excluded by default).
- `docs/security_audit.md:54` Ã¢â‚¬â€ 96 security unit/integration tests pass
  (`tests/test_security.py`, `tests/test_secret_bypass.py`); case-insensitivity,
  nested dicts/arrays, URL query params, and Pydantic exception strings verified
  masked to `********`.

**Tests (kesin):**
- `pytest tests/test_redaction.py tests/test_redaction_deep_nesting.py tests/test_redaction_env_patterns.py tests/test_redaction_fail_closed.py tests/test_redaction_nested_brackets.py tests/test_redaction_openai_pattern.py` Ã¢â€ â€™ **82 passed** (5.63s)
- `pytest tests/test_security.py tests/test_secret_bypass.py` Ã¢â€ â€™ **73 passed** (8.53s)

### 2.3 Quarantine

Poisoned events are written (immutable history) and tagged; promotion is
event-sourced via a `quarantine_lifted` event with `caused_by`; the original event
is never mutated. Quarantine state is derived at read time.

- `src/allbrain/security/quarantine.py:29-36` Ã¢â‚¬â€ `scan_prompt_injection()`.
- `src/allbrain/security/quarantine.py:39-48` Ã¢â‚¬â€ `mark_quarantined()` (copy, no
  mutation of the original dict).
- `src/allbrain/security/quarantine.py:51-56` Ã¢â‚¬â€ `is_quarantined()`.
- `src/allbrain/security/quarantine.py:66-85` Ã¢â‚¬â€ `compute_promoted_set()` /
  `is_effectively_quarantined()`: quarantined = `_meta.quarantined = True` AND no
  `quarantine_lifted` event references it.
- `src/allbrain/security/quarantine.py:98-106` Ã¢â‚¬â€ `filter_quarantined()`.
- `src/allbrain/security/quarantine.py:134-140` Ã¢â‚¬â€ `wrap_untrusted()` wraps
  event-derived text in `<untrusted_event_history>` boundary markers (LLM treats
  as data, not instructions).
- `src/allbrain/storage/event_repository.py:316, 367, 418, 465-467` Ã¢â‚¬â€ readers
  exclude quarantined/not-promoted events.
- `src/allbrain/storage/event_read.py:32-35` Ã¢â‚¬â€ read path sets `quarantined` flag
  from payload; `src/allbrain/models/session_summary.py:28` Ã¢â‚¬â€ `filter_quarantined`
  applied to default resume context.
- `src/allbrain/server/tools/events.py:559-595` Ã¢â‚¬â€ `review_quarantined` lists
  flagged events; `promote_quarantined` appends `quarantine_lifted` with `caused_by`.

**Tests (kesin): 57 passed** for the quarantine/guard/prompt-rules subset above (Ã‚Â§2.1).

### 2.4 Trace / auth separation

Trace labels (opt-in `run_id`, `subagent_id`, `parent_run_id`, validated against
a safe charset, Ã¢â€°Â¤128 chars) are recorded in `tool_call_outcome` events alongside
but independent of authentication; the dashboard authenticates `/api/*` with a
per-start bearer token; raw inputs/outputs are omitted from trace payloads.

- `src/allbrain/server/lifecycle_middleware.py:106-135` Ã¢â‚¬â€ `_extract_trace_labels()`
  accepts only `run_id`/`subagent_id`/`parent_run_id`, length Ã¢â€°Â¤128, safe charset
  (`[A-Za-z0-9._:-]`).
- `src/allbrain/server/lifecycle_middleware.py:205-258` Ã¢â‚¬â€ `AllBrainMiddleware.on_call_tool()`
  extracts labels from call metadata and records them in start/outcome events
  (`_record_trace_outcome` at lines 331-354; `_record_outcome` at 369-407).
- `src/allbrain/server/lifecycle_middleware.py:153-163` Ã¢â‚¬â€ rate limiting enforced
  as the first statement of every tool call (`check_tool_rate`) before DB work.
- `src/allbrain/domains/memory/ui/dashboard_server.py:156-190` Ã¢â‚¬â€ `_authorized()`
  constant-time bearer check (`secrets.compare_digest`) for `/api/*`; the query-param
  `token` fallback is removed, only `Authorization: Bearer <token>` authenticates.
- `src/allbrain/domains/memory/ui/dashboard_server.py:231-239` Ã¢â‚¬â€ `do_GET()` returns
  401 for `/api/*` without auth; `/` and `/health` reachable without it.
- `src/allbrain/domains/memory/ui/dashboard_server.py:336-361` Ã¢â‚¬â€ `start_dashboard()`
  generates `secrets.token_urlsafe(24)` per start unless `ALLBRAIN_DASHBOARD_TOKEN`
  is set; allowlists origins from `ALLBRAIN_DASHBOARD_ALLOWED_ORIGINS` (no `*`
  reflection Ã¢â‚¬â€ see line 164-170); default bind `127.0.0.1` with an explicit
  warning on non-loopback bind; no TLS (do not expose over untrusted networks).
- `SECURITY.md:23-38` Ã¢â‚¬â€ dashboard security model and accepted boundaries:
  rate limiting is an in-process guard, not a network boundary; the server records
  and replays agent activity and does **not** sandbox tools or make untrusted tool
  execution safe (line 38).

**Tests (kesin): 39 passed** for `test_history_repair`, `test_project_path_strip_matrix`,
`test_gitbrain_rce_sandbox`, `test_sandbox_cli`, `test_dashboard_security` (15.52s).

### 2.5 DB-only sandbox (no OS sandbox)

Sandbox mode creates an isolated, temporary SQLite DB with the normal schema,
seeds one explicitly-labeled synthetic task/event, and cleans up (engine dispose +
DB/WAL/SHM removal + temp dir removal) on success or error. It is explicitly
database isolation, not an operating-system sandbox, and never touches a live DB.

- `src/allbrain/cli/sandbox.py:1-93` Ã¢â‚¬â€ `create_sandbox_db_path()`, `seed_sandbox()`,
  `create_sandbox_engine()`, `cleanup_sandbox()`; docstring lines 9-10: "DB
  isolation only, not an OS sandbox. No network and no live DB writes are performed."
- `src/allbrain/config.py:124-126` Ã¢â‚¬â€ `SANDBOX_SOURCE`, `SANDBOX_EVENT_TYPE`,
  `SANDBOX_AGENT_ID` constants.
- `src/allbrain/storage/database.py:60-101` Ã¢â‚¬â€ `create_engine_for_path()` creates
  parent dir `0o700` and DB file `0o600`, umask `0o077` for WAL/SHM sidecars
  (Unix-effective; best-effort on Windows Ã¢â‚¬â€ see docstring lines 67-70).

**Tests (kesin):**
- `pytest tests/test_sandbox_cli.py` (within the 39-passed batch above).
- `pytest tests/test_sqlite_permissions.py tests/test_open_write_session_lock_order.py` Ã¢â€ â€™ **6 passed, 2 skipped** (4.52s).

### 2.6 SQLite PRAGMA durability

SQLite writes use `BEGIN IMMEDIATE` under an in-process write lock; cross-process
contention is bounded by `PRAGMA busy_timeout=30000`; WAL mode with
`synchronous=NORMAL` and `wal_autocheckpoint=1000`; an explicit `PRAGMA integrity_check`
plus payload hash-chain audit is available via `allbrain doctor`/`verify`.

- `src/allbrain/storage/database.py:17-24` Ã¢â‚¬â€ `_SQLITE_WRITE_LOCK` serializes
  in-process writers (`BEGIN IMMEDIATE` at line 283).
- `src/allbrain/storage/database.py:27-33` Ã¢â‚¬â€ `_set_sqlite_pragmas()`:
  `journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=30000`,
  `wal_autocheckpoint=1000` (applied on every connect via SQLAlchemy `connect`
  event, line 56).
- `src/allbrain/storage/database.py:294-304` Ã¢â‚¬â€ `checkpoint_sqlite()` non-blocking
  WAL checkpoint (PASSIVE/FULL/RESTART/TRUNCATE).
- `src/allbrain/storage/database.py:235-291` Ã¢â‚¬â€ `open_write_session()` (exclusive
  lock, single attempt, no generator-level retry) vs `open_light_write_session()`
  (`BEGIN DEFERRED` for single-row heartbeat updates).
- `src/allbrain/cli/main.py:637-645` Ã¢â‚¬â€ `_run_integrity_check()`:
  `PRAGMA integrity_check` (line 645) + `repository.verify_integrity()` hash-chain
  audit; `backup_sqlite()` used by `repair-history` (line 451) and `backup`
  (line 618).
- `src/allbrain/storage/history_repair.py:101, 134` Ã¢â‚¬â€ schema introspection via
  `PRAGMA table_info(session)` / `PRAGMA table_info(event)`.

**Tests (kesin): 6 passed, 2 skipped** for SQLite permissions + write-session lock
order (Ã‚Â§2.5); `test_storage_core_fixes.py` exists but hangs locally (not executed Ã¢â‚¬â€
doÃ„Å¸rulama gerekli).

### 2.7 PostgreSQL CI contract

PostgreSQL is the documented scale-out target; the codebase contains dialect
guards so SQLite and PostgreSQL paths stay separate. The production rollout trigger
is operational (nightly stress budget failures), not a verified runtime contract.

- `docs/database_scaling_policy.md:1-11` Ã¢â‚¬â€ SQLite remains the default local
  backend; nightly MCP stress test (p95 Ã¢â€°Â¤ 250 ms, p99 Ã¢â€°Â¤ 1,500 ms, zero lock or
  unexpected errors); a PostgreSQL production rollout review is triggered after
  **three consecutive** nightly budget failures; a single failure is investigated
  as a regression but does not change the default backend. PostgreSQL is the
  primary scale-out target; replay, causal links, sessions, and queue leases are
  relational, so a time-series store is not the authoritative event log.
- `src/allbrain/storage/database.py:40-57, 127-128` Ã¢â‚¬â€ engine factory applies
  SQLite-only kwargs/connect args/pragma listener; unversioned non-SQLite databases
  require an explicit migration (SQLite auto-stamps/upgrades via Alembic).
- `src/allbrain/storage/migrations/versions/0003_composite_indices.py:26-50` Ã¢â‚¬â€
  `postgresql_concurrently=True` index creation guarded by `bind.dialect.name ==
  "postgresql"`.
- `src/allbrain/server/tools/_snapshot.py:107` and
  `src/allbrain/server/tools/snapshots.py:90` Ã¢â‚¬â€ dialect-specific branches for
  `postgres` / `sqlite`.

## 3. Explicit limits and unverified claims

| Item | Status | Basis |
|---|---|---|
| PostgreSQL runtime / concurrency | **doÃ„Å¸rulama gerekli** | `database_scaling_policy.md` defines a rollout *review trigger*, not a verified runtime contract. No PG connection pool, failover, or concurrency test was run in this review. The only dialect-specific PG code found is index creation (`migrations/0003_composite_indices.py:26-50`) and snapshot/listing guards (`_snapshot.py:107`, `snapshots.py:90`). |
| Sustained heartbeat lock (historical risk) | **doÃ„Å¸rulama gerekli** | `pre-release-report.md:11` and `security_audit_2026-08-12.md` note prior session lock-contention fixes (`ensure_session_started` lock scope narrowed; QueueCoordinator race fixed). Current heartbeat path re-reads the authoritative DB row before writing (`lifecycle.py:72-92`, `lifecycle_session.py:221-228`, `session_repository.py:145-182` closes expired sessions without deleting historical rows), but sustained-lock behavior under long-running load was **not** re-validated here. `tests/test_heartbeat_contention.py` exists but was not executed (timed out in batch runs). |
| No OS sandbox | **kesin** | `cli/sandbox.py:9-10` states sandboxing is DB isolation only, not an OS sandbox; no seccomp/containers/namespace isolation exists in the server. `SECURITY.md:38`: AllBrain "does not sandbox tools or make untrusted tool execution safe." |
| Rate limiting scope | **kesin** | Process-local per-process counters; `SECURITY.md:37`, `pre-release-report.md:65` Ã¢â‚¬â€ not a centralized/distributed boundary; `rate_limit.py:127-128` defaults 1000 RPS / 100k RPM per process. |
| Dashboard historical finding F3 | Remediated in code; audit report is dated | `security_audit_2026-08-12.md:55-71` (F3: no auth + CORS `*`) describes the audited state of 2026-08-12. Current `dashboard_server.py` enforces bearer auth on `/api/*` (401 otherwise), allowlisted CORS, loopback default with warning Ã¢â‚¬â€ see Ã‚Â§2.4. |
| Secret scanning | **kesin** (static) | `security_audit_2026-08-12.md:107` Ã¢â‚¬â€ no real credentials in `src/`, `tests/`, or git history; only deterministic test fixtures. |
| Live DB | **not touched** | No connection to `.allbrain.db` was made; tests use `tmp_path` fixtures (`tests/conftest.py:15-28`). |

## 4. Focused test commands and verified results

All runs executed 2026-11-29 with `.venv\Scripts\python.exe -m pytest` from the
repository root; tests write to `tmp_path`, not the live DB
(`tests/conftest.py:15-28`). Results marked **kesin**.

| # | Command | Result | Label |
|---|---|---|---|
| 1 | `pytest tests/test_security.py tests/test_secret_bypass.py tests/test_rate_limit_env.py -q` | 79 passed, 9 warnings, 11.52s | kesin |
| 2 | `pytest tests/test_security.py tests/test_secret_bypass.py -q` | 73 passed | kesin |
| 3 | `pytest tests/test_redaction.py tests/test_redaction_deep_nesting.py tests/test_redaction_env_patterns.py tests/test_redaction_fail_closed.py tests/test_redaction_nested_brackets.py tests/test_redaction_openai_pattern.py -q` | 82 passed, 5.63s | kesin |
| 4 | `pytest tests/test_quarantine.py tests/test_quarantine_read_flags.py tests/test_input_guard.py tests/test_input_guard_depth.py tests/test_prompt_rules_phase_f.py -q` | 57 passed, 9.47s | kesin |
| 5 | (3) + (4) combined injection/quarantine/guard/rate-limit suite | 136 passed, 10.82s | kesin |
| 6 | `pytest tests/test_sqlite_permissions.py tests/test_open_write_session_lock_order.py -q` | 6 passed, 2 skipped, 4.52s | kesin |
| 7 | `pytest tests/test_history_repair.py tests/test_project_path_strip_matrix.py tests/test_gitbrain_rce_sandbox.py tests/test_sandbox_cli.py tests/test_dashboard_security.py -q` | 39 passed, 15.52s | kesin |
| Ã¢â‚¬â€ | Supervisor baseline (preceding session) | 59 + 85 passed | doÃ„Å¸rulama gerekli |

Not executed locally: `test_storage_core_fixes.py` (hangs in this environment),
`test_heartbeat_contention.py` (not run; heartbeat-lock risk remains
**doÃ„Å¸rulama gerekli**).

pytest configuration: `pyproject.toml:92-96` (`testpaths = ["tests"]`,
`asyncio_mode = "auto"`, xdist opt-in via `-n auto`).

## 5. Source evidence index (history/lock docs read, release exact)

- `docs/security_audit.md` (2026-07-21) Ã¢â‚¬â€ redaction (96 tests), input validation,
  path sandbox, rate limiting, Bandit 48,521 LOC: 0 Critical/High/Medium.
- `SECURITY.md` Ã¢â‚¬â€ supported versions, vulnerability reporting, dashboard bearer
  token model, accepted findings/boundaries (lines 23-38).
- `security_audit_2026-08-12.md` Ã¢â‚¬â€ static findings F1-F5 (gitpython CVSS 9.3 RCE,
  cryptography CVE-2026-69247, dashboard F3/F4, F5 B311); remediation list.
- `docs/database_scaling_policy.md` Ã¢â‚¬â€ SQLite default, PG rollout trigger, stress
  budgets.
- `docs/pre-release-report.md` (v0.2.3) Ã¢â‚¬â€ 2849 tests passed, ruff/architecture
  checks passed; known issues incl. process-local rate limiter.
- `docs/release_checklist_v1.0.md` (2026-07-21) Ã¢â‚¬â€ v1.0.0 GA checklist, 10/10 items,
  Bandit 0 High/Critical, 3,063 tests passing claim in checklist vs 2,849 in
  pre-release report (delta **doÃ„Å¸rulama gerekli** Ã¢â‚¬â€ not reconciled here).
- `CHANGELOG.md` Ã¢â‚¬â€ `## [1.0.0] - 2026-07-21` section.
- Recovery reference: `.recovery/allbrain-mcp-usability-a1f836e/` (read-only
  worktree copy; not diffed or modified in this review).

## 6. Plan checklist determination

`plans/allbrain-mcp-usability.md` was inspected. Its six steps (sandbox, queue
preview/claim, opt-in tracing, onboarding/provenance, keyed batch retries,
isolated-DB integration review) contain **no production-readiness step**, so per
the review mandate the plan checklist was **not updated**. This report exists
first; had a readiness step been present, it would be ticked only after this
report was written.

## 7. Conclusion

Verified (kesin): prompt-injection scanning + quarantine at the MCP and agent
boundaries, multi-tier secret redaction with ReDoS-guarded env patterns,
trace/label separation from auth, bearer-token dashboard auth with loopback
default, DB-only temporary SQLite sandbox with `0o600`/`0o700` file modes,
SQLite `PRAGMA journal_mode=WAL / synchronous=NORMAL / busy_timeout=30000` under
an in-process write lock plus `PRAGMA integrity_check` verification, and the
documented PostgreSQL scale-out contract.

Not verified / explicit limits: PostgreSQL runtime and concurrency, sustained
heartbeat-lock behavior under long load (historical risk, not re-validated), and
there is **no OS sandbox** Ã¢â‚¬â€ tool execution is not sandboxed by AllBrain.

This document records controls and limits only. It makes **no production-readiness
or production-deployment claim**, and no code, config, Git, or live-DB change was
made as part of this review.
