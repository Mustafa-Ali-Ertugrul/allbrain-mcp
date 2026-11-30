# AllBrain MCP usability

## Steps

- [x] Add a disposable SQLite sandbox with synthetic examples and explain tool side effects.
- [x] Preview eligible queue items without leasing and allow an exact task claim with no fallback.
- [x] Add opt-in, per-call subagent tracing without changing authorization.
- [x] Document resume, handoff and evidence-backed completion; surface the source of context recommendations.
- [x] Make keyed batch writes safe to retry without duplicating events.
- [x] Review the combined changes and verify the workflows against an isolated database.
- [ ] Build an independent memory benchmark harness with no-memory, lexical, dense, hybrid and temporal controls.
- [ ] Run a separate security and PostgreSQL readiness review without changing the default backend.
- [ ] Profile retrieval and only design a persistent cache/ANN change if the benchmark crosses the SLO thresholds.
- [ ] Document export/migration, profile choice and the evidence limits without reducing the existing public tool surface.

## Implementation and acceptance

- **Sandbox:** Initialize the normal schema in a fresh temporary database; do not fall back to a configured database. Seed only synthetic examples. Verify cleanup on normal exit and error, including Windows. Distinguish state-changing tools from reads; `event_only` records events and is not a dry run. This is database isolation, not an operating-system sandbox.
- **Queue:** Reuse the existing eligibility and ordering rules for preview and claim. Preview must not create leases or recover them. A targeted claim must never switch to a different task. Preserve untargeted callers and check shared-pool, workflow, deletion and blocked-task behavior.
- **Tracing:** Correlate tool names, outcomes and durations with an opt-in run/subagent label. Keep labels separate from authentication, omit raw inputs and outputs from the new trace path, and preserve existing audit behavior. Document the metadata the client must send.
- **Onboarding:** Provide examples using existing tools and explain when they modify state. Add backward-compatible provenance to context recommendations without inventing task or event IDs. Preserve token-budget behavior.
- **Retries:** A successful keyed batch and its receipt must commit atomically. A matching retry returns the original event IDs in order; reusing the same key with a different batch returns a conflict. Keep unkeyed behavior unchanged. Test concurrent writers, rollback and migration using temporary databases only.
- **Integration:** These workstreams may proceed in parallel on disjoint files. Check tool registration, SDK compatibility, documentation and the new migration together before delivery. Preserve existing working-tree changes; no live-data migration, commit or push is part of this work.

## Revised quality gate

- Benchmark acceptance must include recall@k/MRR, downstream answer correctness, task success, p50/p95/p99 latency, indexing/write latency, memory/storage, token cost, and a no-memory control. Use a holdout set that is not derived from the same self-lookup cases used to build the original fixtures.
- Keep lexical, dense, hybrid, temporal and no-memory variants under the same model, prompt, retrieval budget and judge. Report vendor/self-evaluation separately from independent evaluation.
- SLO names are separate and not interchangeable: retrieval p95 <= 250 ms and p99 <= 1500 ms (budget names `retrieval_p95_ms`, `retrieval_p99_ms`) apply to memory retrieval; MCP stress call p95 <= 5 s and p99 <= 10 s (budget names `mcp_stress_call_p95_s`, `mcp_stress_call_p99_s`) apply to the MCP protocol stress harness. Do not conflate the two named budgets. Do not change the default SQLite/PostgreSQL choice from one measurement. Require repeated evidence before a backend decision.
- Dense encoder loading is already cached; profile the per-query index/corpus encoding path before proposing persistent embeddings or ANN. ANN is conditional on a measured bottleneck and must include recall regression evidence.
- Security review must cover MCP tool poisoning, prompt injection, local data boundaries, redaction, audit integrity, and authorization. PostgreSQL tests are isolated readiness evidence, not an automatic migration decision.
- Documentation work must explain minimal/core/coding/full profiles and provide a documented export path or explicitly record its absence. Do not remove tools or add an external memory provider without a separate measured decision.
