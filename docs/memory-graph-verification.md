# Memory, pagination, and temporal graph verification

Date: 2026-11-01. Branch: `feat/cross-project-memory`. No remote push.

## Delivered scope

- Ascending and descending `list_events` share repository keyset pagination, cursor validation, and raw cursor progress across hidden records.
- Optional dense retrieval accepts a locally provisioned Sentence Transformers model. Default lexical ranking remains unchanged. No automatic model download or external embedding API is introduced.
- Explicit `knowledge_relation_asserted` events carry subject, predicate, object, and half-open validity intervals. `query_knowledge_graph` projects visible events with source IDs and agent attribution.
- Relation payloads are validated at both MCP and storage boundaries. Legacy malformed relations are skipped and their IDs reported, rather than disabling context packs.
- Context packs capture their graph window before audit-producing subtools execute. `event_limit` and `window_full` disclose the bounded projection.
- The memory profile exposes graph queries. Full MCP discovery reports 54 tools.
- README competitor exclusivity, pricing, and zero-dependency claims were replaced with measured positioning and official references.

No database migration, persistent client configuration change, or stress writes to the live project database were required. Test databases and stderr logs reside in isolated temporary directories.

## Regression evidence

Descending pagination: five reproducing failures before the fix; 40 related tests passed afterward.

Dense retrieval: seven failures before implementation, including injected encoder support, invalid-vector rejection, backend validation, and visibility. The loader tests assert local-only loading, disabled remote code, CPU selection, and cache reuse. These are adapter tests, not evidence of real-model recall quality.

Temporal graph: initial feature tests reproduced missing functionality. Independent review then identified two additional failures:

1. Root cause: a malformed legacy relation raised an uncaught validation error in graph projection. Evidence: both graph query and context pack returned `validation_error`. Smallest fix: shared relation validation at storage writes, per-record validation handling during replay. Verification: legacy-invalid, storage-rejection, and graph regression tests. Alternative: unreadable JSON or unrelated repository errors require separate diagnosis.
2. Root cause: subtool audit writes displaced relations from a small latest-event window. Evidence: a visible relation disappeared from a context pack with `limit=3`. Smallest fix: capture graph events before subtools. Verification: small-limit audit-eviction regression. Alternative: legitimate window truncation remains possible and is exposed through metadata.

Three review regressions failed before these fixes; all passed afterward. Independent follow-up review reported no remaining blockers.

Architecture check: valid UTF-8 BOM source was rejected by the AST scanner. A focused reproducer failed; decoding with `utf-8-sig` fixed it. Event-domain count now includes the new event; the legacy `SemanticEventType` set remains unchanged.

## MCP load evidence

Harness: `scripts/mcp_bounded_stress.py`, version 1. MCP SDK: 1.28.1. Official SDK initialization, bounded concurrent calls, parsed envelopes, timeouts, descending readback, exact expected payload fields, duplicate/loss checks, invalid-input rejection, SQLite integrity check. No automatic retry.

Latest run:

- 1,000 saves; concurrency 8; one 200,000-byte blob, remaining blobs 32 bytes.
- 1,000 unique records read back; no reported errors or duplicates.
- Write phase: 27.360277 seconds; 36.549338 saves/second.
- Write-call latency: p50 199.44 ms; p95 399.94 ms; p99 702.88 ms.
- Exact expected payload fields, invalid rejection, `PRAGMA integrity_check`: passed.
- Raw result: `C:\Users\Ali\AppData\Local\Temp\opencode\allbrain-bounded-final-1000.json`.
- Artifact directory: `C:\Users\Ali\AppData\Local\Temp\opencode\allbrain-bounded-1t38gmyl`.

This is one MCP server with concurrent in-flight requests, not eight independent server processes. Throughput excludes startup and readback. It is not a saturation ceiling, sustained multi-process benchmark, or proof of agent task quality. Hash-chain validity was not checked. `serverInfo.version=3.4.2` is the observed FastMCP metadata, not proof of the AllBrain package version.

Reproduce on Windows from the project environment:

```powershell
.venv\Scripts\python.exe scripts/mcp_bounded_stress.py --events 1000 --concurrency 8 --payload-bytes 200000 --output C:\Users\Ali\AppData\Local\Temp\opencode\allbrain-bounded.json
```

## Verification gates

- Ruff across source and changed scripts/tests: passed.
- Configured Pyright with `.venv` interpreter: zero errors.
- Expanded Pyright over changed retrieval, graph, context, event, and repository modules: zero errors.
- `uv build`: wheel and source distribution built successfully.
- Bandit over the dense loader/retriever, relation schema, graph projection, and graph tool: no findings after the explicit encoder guard replaced an assertion.
- Feature coverage run before the final encoder guard: 53 tests passed. Five feature files: 170 statements, 14 missed; branch-inclusive coverage 90%. Individual files: dense loader 93%, retriever 90%, graph projection 89%, relation schema 92%, graph tool 89%.
- This is scoped feature coverage, not whole-project coverage. The earlier wider directory selection yielded 39% because unrelated graph implementations were not exercised by those selected tests.
- Standard `pytest --cov` module-source discovery hit a local beartype import-hook circularity. Programmatic Coverage with `source_dirs=['src/allbrain']`, `config_file=False`, `branch=True`, and pytest-cov disabled measured the feature run successfully. Dependency files were not edited.
- Two SDK integration tests passed with a temporary PATH wrapper adding `--no-sync` to `uv run`. Ordinary execution attempted to reinstall a locked live `allbrain.exe`. No live process was killed; the wrapper is validation-only, not a product fix. Windows subprocess teardown warnings remain observable.
- Complete suite before the final explicit dense-encoder guard: 3,434 passed, 5 skipped, 80 warnings, 241.06 seconds, exit 0. The guard's reproducer then failed on the old assertion; after replacement with `ValueError`, 21 selected tests passed.
- Final complete suite including the encoder guard: 3,435 passed, 5 skipped, 81 warnings, 373.93 seconds. Coverage across `src/allbrain`: 86.72% including branches (27,338 statements, 2,854 missed; 7,232 branches, 1,188 partial). The terminal report rounds this to 87%. Reloading the saved coverage data confirmed coverage exceeds 85%; `config_file=False` means the configured coverage threshold was not automatically enforced by this command.
- Final run log: `C:\Users\Ali\.local\share\opencode\shell\2ea6dd98cc742a7dee4c8df5efb7a40c85f543b7\sh_19897df70001R4f14e62sMgs4a.out`. Coverage data: `C:\Users\Ali\AppData\Local\Temp\opencode\allbrain-full.coverage`. Coverage measures the current Python process, not separately launched MCP server processes.

The coverage workaround can be reproduced without editing dependencies:

```powershell
.venv\Scripts\python.exe -c "import coverage, pytest; c=coverage.Coverage(source_dirs=['src/allbrain'],data_file=r'C:\Users\Ali\AppData\Local\Temp\opencode\allbrain-full.coverage',config_file=False,branch=True); c.start(); code=pytest.main(['tests','-q','-p','no:pytest_cov']); c.stop(); c.save(); c.report(); raise SystemExit(code)"
```

SDK tests still require a validation environment where `uv run` does not attempt to replace a running executable. This run used a temporary PATH wrapper to add `--no-sync`; setting `UV_NO_SYNC` on the parent alone did not work because MCP stdio filters inherited environment variables. A normal bare suite in the busy live checkout is not claimed to pass without that wrapper.

## Explicitly unfinished

- Real multilingual embedding-model recall, latency, and resource benchmark. No model was installed or downloaded.
- Batch-save API and sustained independent multi-process contention benchmark.
- Automated entity extraction, relationship retraction, graph-driven conflict detection, and full-history graph indexing.
- Real ten-task coding-agent effectiveness pilot; MCP request success is not an agent-effectiveness metric.
- Hosted service, compliance certification, and competitor head-to-head evaluation.

These are not implied by the delivered optional encoder and explicit bounded relation graph.

## Delivery self-check

- Accuracy 4/5: tests and raw MCP results support delivered behavior; real-model ranking and the capacity ceiling remain unverified.
- Completeness 3/5: batch saves, real-model benchmark, graph conflict integration, and the real agent pilot remain open rather than silently counted as delivered.
- Clarity 4/5: README distinguishes optional trained embeddings from default lexical matching; the local SDK test workaround needs explicit disclosure.
- Actionability 4/5: code, regression tests, build artifacts, and reproduction commands are available; dense mode still requires operator model provisioning.
- Conciseness 4/5: this evidence ledger is intentionally longer than the delivery summary to preserve limitations and reproduction details.

Overall: 3.8/5. Highest-value next work: provision and benchmark one approved multilingual model, run the ten-task agent pilot, then prioritize batch saves and graph conflicts from measured outcomes. The full original plan should not be represented as complete.
