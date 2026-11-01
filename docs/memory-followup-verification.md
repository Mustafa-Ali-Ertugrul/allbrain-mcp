# Memory follow-up verification

Date: 2026-11-01. Branch: `feat/cross-project-memory`.

This follows [the initial delivery](memory-graph-verification.md). Live project databases and persistent client configuration are outside the test scope. Model provisioning was explicitly approved; the CPU-only environment and pinned model live under the approved temporary directory, not in the default runtime environment.

## Acceptance and progress

- [x] Atomic batch ingestion: input order and attribution preserved; validation/storage failure produces no partial batch; per-event quarantine/redaction preserved; one audit record. Tests: `tests/test_batch_events.py`.
- [x] Independent MCP processes: four or more server processes share an isolated database, with exact readback and integrity evidence.
- [x] Real multilingual encoder: pinned local model, fixed labeled corpus, lexical baseline, recall/latency/RAM measurements, offline inference.
- [x] Graph lifecycle and conflict integration: append-only retractions, explicit cardinality, source-linked conflicts, full-history opt-in with clear scan boundaries.
- [x] Ten real coding-agent tasks: isolated task directories, actual memory calls, independent deterministic grading, no causal benefit claim without a control condition.
- [x] Final verification: independent scoped review, configured/scoped type checks, lint/build and complete frozen-source suite with coverage; wider typing and runtime limits disclosed below.

## Batch ingestion evidence

User journey: an agent records several related events as one operation without losing validation, attribution, or atomicity.

- RED: `.venv\Scripts\python.exe -m pytest tests/test_batch_events.py -q` executed eight cases; all failed because `save_events_impl` did not exist. Checkpoint: `fe625ef`.
- GREEN: the same command passed all eight cases after implementation. An additional FastMCP round-trip/error-envelope test then passed; final focused command passed nine cases.
- Integration: `.venv\Scripts\python.exe -m pytest tests/test_batch_events.py tests/test_mcp_tool_profiles.py tests/test_stdio_windows.py tests/test_server.py -q` passed 24 tests before the ninth batch case was added.
- Pyright for `src/allbrain/server/tools/events.py`: zero errors. Bandit for that file: no findings.
- Review regression pass: 15 batch cases cover the central audit quarantine leak, failed-batch safe outcome, exact UTF-8 envelope boundary, postcommit snapshot failure, and audit rollback without cache/snapshot effects. Batch/profile/stdio/server/middleware selection: 37 passed in 13.35 s.
- Central middleware does not log raw batch arguments. A successful batch writes one count-only audit in its transaction, even with central auditing enabled; middleware still records a safe outcome. A rejected batch has no domain writes or success audit; its failure outcome remains. Postcommit snapshot failure returns saved IDs/count with `warnings=["auto_snapshot_failed"]`.
- Final batch review: APPROVE, no remaining concrete findings. Reviewer selection: 95 passed. Independent MCP concurrency probe: 12 simultaneous batches, 78 events, 12 distinct audit call IDs and matching outcomes. Context resets on exception/cancellation. Oversized-string preflight rejects before JSON encoding; transactional audit uses a trusted `ContextVar` call ID.

Contract: `save_events(events=[...])`, full profile only, 1–100 entries, maximum 1,000,000 encoded request bytes. Each item uses `SaveEventInput`, including per-event payload limits. All items and session bindings validate before transaction writes. Storage writes and one count-only audit share the transaction. Retrying a lost response can duplicate events; no idempotency guarantee is introduced.

## Real encoder measurement

See [the complete benchmark](semantic-memory-benchmark.md). A fixed 24-memory/24-query synthetic English/Turkish fixture ran offline with the pinned multilingual MiniLM model. Dense recall@3 was 0.9167 versus lexical 0.4583; warm p95 was 297.23 ms versus 1.09 ms. Dense process RSS after retrieval was 1,240,244,224 bytes. These results apply only to this fixture; two recall@3 misses are retained. The current dense adapter re-encodes the corpus on each retrieval. No general effectiveness or production-scale latency claim follows.

## Independent-process verification

Harness: `scripts/mcp_multiprocess_stress.py`. The first single-event and batch-10 runs each saved/read exactly 1,000 events across four independent MCP servers with SQLite integrity and chain checks. Both exited 1 because source fingerprints changed; their timings are provisional, not final acceptance evidence. Preserve `allbrain-multiprocess.json` and `allbrain-multiprocess-batch.json` under the approved temporary directory. Independent review required explicit missing-hash rejection, actual payload-version validation, and complete before/after source, harness, and dependency manifests. All corrections approved; 62 harness tests pass, including 17 negative regressions.

Frozen-source reruns both exited 0: `allbrain-multiprocess-final-single-typed.json` and `allbrain-multiprocess-final-batch-typed.json`, under the approved temporary directory. Each saved/read exactly 1,000 events with zero task-call errors and zero missing/duplicate/unexpected IDs, exact payload/attribution, four distinct server PIDs/sessions, `PRAGMA integrity_check=["ok"]`, every event hash present/valid, complete chain verification, payload version 1, and no source drift. Earlier `final-single.json`/`final-batch.json` files also passed at their captured source revision; a subsequent iterator type annotation required the authoritative `-typed` reruns. No performance selection or tuning was performed.

Background health is not error-free: authoritative single-mode `stderr-0.log` and `stderr-1.log` each contain `Session heartbeat failed` with `sqlite3.OperationalError: database is locked`. These errors are outside the harness's task-call `errors` list; they do not negate verified write/readback integrity, but prevent a general error-free or contention-free claim. Batch logs contain no matching heartbeat failures. Investigate heartbeat transaction contention separately before claiming production readiness under sustained concurrent load.

Heartbeat diagnosis: (1) likely cause is SQLite write contention during session refresh, not established transaction-level causality; (2) evidence is the recorded `_heartbeat_loop` / `touch_session` traceback and explicit lock error during four-process writes; (3) smallest safe next change is a reproducing regression before choosing transaction ordering or bounded retry, not a speculative product fix in this delivery; (4) verify the eventual fix with independent processes, stderr health and unchanged exact readback/hash chain; (5) alternatives include read-to-write transaction upgrade behavior or lock duration from concurrent lifecycle/audit work. No failure-free rerun is claimed.

| Mode | Events/s | Call p50 / p95 / p99, seconds | All hashed events |
|---|---:|---|---:|
| Single | 42.8335 | 0.11536 / 1.43128 / 2.36281 | 3,028 |
| Batch 10 | 208.2245 | 0.17891 / 2.71581 / 3.24558 | 1,228 |

Each authoritative mode ran once at the final source revision, sequentially on a shared host; earlier runs remain preserved as described above. Batch latencies measure whole ten-event calls, not individual event latency. Startup is excluded; audit/snapshot checks and lock waits are included. Raw latency samples were not retained: independent review checked quantile ordering/bounds, not recomputed percentile ranks. These observations establish workload correctness, not a capacity ceiling or controlled speedup estimate. Endpoint hashes cannot detect modifications reverted between snapshots; source editing was paused operationally.

Reproduction commands (use new output filenames; earlier artifacts are evidence, not scratch files):

```powershell
.venv\Scripts\python.exe scripts/mcp_multiprocess_stress.py --output C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-multiprocess-new-single.json
.venv\Scripts\python.exe scripts/mcp_multiprocess_stress.py --batch-size 10 --output C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-multiprocess-new-batch.json
```

## Graph lifecycle verification

Retractions are append-only, source-linked, same-project validated and effective at a specified instant. Default cardinality is `many`; only explicit `one` assertions with differing active objects conflict. Quarantine/promotions and temporal boundaries are regression-tested. Full history uses bounded keyset pages in one snapshot, not a materialized index; retained graph data still grows with relevant history.

Both graph review HIGHs are fixed: uppercase aliases are normalized consistently, and knowledge-conflict output is capped at 1,000 with exact pair count/truncation metadata. Independent re-review: 109 tests and 250 randomized differential probes passed. A 5,000-assertion probe counted 12,497,500 pairs, returned 1,000, and peaked at approximately 9.91 MB in that probe. No discarded pair dictionaries are built. Database review additionally verified atomic external visibility, stream-counter rollback, snapshot exclusion of concurrent appends, and indexed keyset query planning on SQLite.

## Genuine coding-agent pilot

See [the pilot report](agent-memory-pilot.md). Ten actual sessions completed with one agent-attributed MCP decision retrieval each. The preserved raw grader result is 9/10 tasks and 35/36 hidden cases passed, with one specification-sensitive P07 failure. Independent review confirmed ambiguous precedence in new-subtree null deletion; do not attribute this unequivocally to failure to follow memory. No result repair or score-improving rerun. Version 2's type-aware comparator independently reproduced all 36 recorded verdicts without rerunning finalization. There is no no-memory agent control and therefore no causal effectiveness claim.

Artifact: `C:/Users/Ali/AppData/Local/Temp/opencode/agent-memory-pilot-vw8dp0i2/results.json`; SHA-256 `f772e955acd1175d4f752c1cccacc2226c2aa5882b73160189ff898476706951`. Session timestamps, raw MCP reads/outcomes, grader stdout/stderr, and solution hashes are retained. Report summaries are not verbatim session transcripts. Tokens/cost remain unavailable, not estimated.

## Final verification evidence

- Final frozen-source complete suite: **3,592 passed, 5 skipped, 81 warnings in 341.18 seconds**, `PYTEST_EXIT=0`; branch-inclusive coverage **86.87645219586358%**, above the delivery target of 85%. Log: `C:/Users/Ali/.local/share/opencode/shell/2ea6dd98cc742a7dee4c8df5efb7a40c85f543b7/sh_198c0eddb001KxwoGq01pfOcuC.out`. Data: `C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-followup-frozen.coverage`. No source/harness/test edits occurred during this run; subsequent edits are documentation only. Coverage measures the current process, not separately launched MCP server processes.
- Earlier suite: **3,592 passed, 5 skipped, 81 warnings in 350.72 seconds**, coverage **86.71581423367087%**, log `sh_198b9c385001Q9xuxMbWeCm369.out` in the same log directory. It started before the final iterator annotation and `zip(strict=True)` edits; subsequent **157 focused tests** and the frozen suite above cover those final edits. The earlier measurement is historical, not final-source coverage.
- Ruff over `src`, all three harnesses and changed tests: passed. Bandit over changed production files: no findings. `uv build`: wheel and source distribution built successfully.
- Built wheel: **813,649 bytes**; source distribution: **846,215 bytes**. Required batch/relation/context modules are included; archive inspection found no `.db`, `.coverage`, `.env` or temporary model-environment artifacts.
- Configured Pyright gate: **0 errors, 0 warnings**. Explicit changed production files plus stress/pilot harnesses: **0 errors, 1 existing `_shared.py` `__all__` warning**. Semantic harness checked using the temporary model environment interpreter: **0 errors, 0 warnings**.
- Wider explicit Pyright is not clean: existing lifecycle attribute errors, batch/graph test optional-result assertions, and interpreter-specific missing optional imports were observed. Configured/specific-file checks must not be generalized to the entire tree.
- Coverage used programmatic `coverage.Coverage(source_dirs=['src/allbrain'], branch=True, config_file=False)` with `pytest.main(['tests','-q','-p','no:pytest_cov'])`. Ordinary package-based coverage discovery triggers a beartype circular import here. A temporary PATH wrapper makes SDK subprocesses use `uv --no-sync`; persistent environment/client settings and dependency lockfiles were not changed.
- Independent scoped reviews approved batch, graph, semantic provenance, stress verification gates, and trusted-pilot reporting. SQLite database review found no new blocker; PostgreSQL and heartbeat follow-ups remain below.

## Scope boundaries

No hosted service, certification, or competitor head-to-head claim. Synthetic encoder fixtures and a bounded agent pilot cannot establish general real-world effectiveness. Timing must be interpreted under the recorded host workload; no capacity ceiling is inferred from a successful run.

PostgreSQL remains untested. Database review identified a pre-existing possible multi-process integrity-chain race: predecessor hash is read before the project-counter write acquires serialization. Separate PostgreSQL writers may retain the same predecessor despite distinct positions. This is a source-backed risk hypothesis, not a reproduced PostgreSQL failure. Follow-up requires an isolated PostgreSQL concurrent-writer reproduction and locking-order fix if confirmed. SQLite results do not establish PostgreSQL correctness.

## Delivery self-check

- Accuracy 4/5: exact readback, retained artifacts and independent checks support the scoped claims; missing raw stress latency samples prevent percentile-rank revalidation.
- Completeness 4/5: requested implementation and bounded experiments delivered; heartbeat contention and PostgreSQL runtime validation remain explicit follow-ups, not production-readiness evidence.
- Clarity 4/5: workload correctness is separated from background health; historical and authoritative runs require the provenance distinctions above.
- Actionability 4/5: committed harnesses/tests and artifact paths make reproduction possible; the optional model environment remains an operator prerequisite.
- Conciseness 4/5: the evidence ledger is longer than the delivery summary to retain unsuccessful runs, workarounds and limits.

Overall 4.0/5. Priorities: reproduce/fix heartbeat contention; validate PostgreSQL concurrency separately; clarify/version P07 and add a matched control before effectiveness claims. These limits should remain visible to the operator.
