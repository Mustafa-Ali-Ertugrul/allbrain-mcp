# Local multilingual semantic-memory benchmark

Tiny, hand-authored synthetic coding-memory fixture. **Not a public dataset; not evidence of general retrieval quality.**
Operator/session attestation: labels, distractors, model, and scoring were fixed before the first real run;
one real run, no fixture-based model selection, threshold adjustment, prompt rewriting, or quality tuning.
These are attestations, not independently audited counters or history guarantees. Keep the original JSON report;
the harness refuses to overwrite an existing report. Measurement failures are not quality-tuning runs.

## Workload and scoring

- 24 synthetic workflow memories: 16 relevant procedures, eight topic-adjacent distractors.
- 24 labeled queries: eight English, eight Turkish, eight cross-language; 13 have no normalized token overlap
  with their relevant memory. Labels use one relevant memory per query; metric code also supports multiple labels.
- Both adapters call the actual `MemoryRetriever.retrieve_similar_workflows`. Lexical uses its existing
  coverage/kind/hash-vector ranking and token-overlap filter. Dense supplies actual `LocalSentenceEncoder`;
  no fake embeddings during measurement. Tests use fake vectors only to verify wiring.
- Top-1 is the fraction whose first result is relevant. Recall@3 averages the fraction of relevant IDs in
  the first three results. MRR averages reciprocal first-relevant rank across the full returned ranking;
  misses contribute zero. All rankings and labels are retained. Dense keeps the retriever's positive-score filter.
- Dense currently re-encodes the query plus the entire corpus on every retrieval, with no embedding cache.
  Batch size is 25 texts. These timings are not indexed-vector-search timings.

## Measurement boundaries

Fresh Python process, CPU only, existing local model files. `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`,
telemetry disabled, socket connections blocked during measurement, `trust_remote_code=False`, zero retries.
No API calls, downloads, live-memory reads, or persisted memory items. Output is a report only.

Cold/model-load time includes lazy ML library imports and `LocalSentenceEncoder` construction. OS file caches
are not cleared, so this is process-cold, not disk-cold. First retrieval is reported separately per adapter.
Then three complete query passes produce 72 warm samples per adapter, in fixed order, dense before lexical.
Repeated passes measure latency only; they do not change labels, model, or retrieval parameters. Percentiles
use linear interpolation at `(n-1)*p`. Concurrent machine activity can affect timings.

`psutil.Process.memory_info().rss` measures process RSS; a 10 ms sampler tracks observed peak. Windows
`peak_wset`, when available, reports the OS process-lifetime peak. Short peaks may evade the sampler.
Both adapters share one process; post-lexical RSS includes the resident dense model, not lexical-only cost.
The original report includes package versions, CPU/thread counts, weight SHA256, local paths, source hashes, fixture byte
hash, canonical corpus/query hashes, workload size, phase RSS snapshots, raw latencies, and per-query rankings.
The model revision is the operator-confirmed download pin; SHA256 identifies actual local weight bytes.
Original harness v1 hashed expected checkout source paths, not imported `__file__` paths, and weights only,
not inference configurations/tokenizers. The reviewer verified the original documented `PYTHONPATH` was correct;
the reported metrics remain valid. Supplementary provenance below does not retroactively fill original capture gaps.
Harness v2 hashes all local model assets except `.cache`, records actual imported source paths/hashes,
rejects imports outside this checkout's `src`, and labels run/freeze claims as operator attestations.
V2 captures provenance before measurement; importing project modules before its cold timer can change import timing.
All measured timings below remain the preserved v1 results, not a v2 rerun.

## Reproduce

PowerShell; use the prepared environment, not the older installed project wheel. Never install/download as
part of measurement. A new output path is required if preserving an earlier report.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:HF_HUB_OFFLINE = '1'
& 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-env/Scripts/python.exe' scripts/semantic_memory_benchmark.py --model-path 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-multilingual-model' --output 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-benchmark.json' --repeats 3
```

Model: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`.
Pinned revision: `e8f8c211226b894fcb81acc59f3b34ba3efd5f42`.

## Validation evidence

Tests written first. Initial `.venv/Scripts/python.exe -m pytest tests/test_semantic_memory_benchmark.py -q`
returned exit 2: missing `scripts/semantic_memory_benchmark.py`, the intended absent implementation.
After implementation: same target, exit 0, `13 passed in 0.87s`.
Tests cover metric misses/multiple relevance labels, percentile interpolation, malformed fixtures,
language/zero-overlap constraints, real retriever wiring with a fake encoder, and offline environment enforcement.
The initial delegated benchmark created no commits. Parent-level scoped local commits and complete-suite verification are recorded in [follow-up verification](memory-followup-verification.md). Real-run results recorded below.

Final verification commands (all exit 0):

```powershell
& .venv/Scripts/python.exe -m pytest tests/test_semantic_memory_benchmark.py -q --cov=scripts --cov-report= --cov-fail-under=0
& .venv/Scripts/python.exe -m coverage report '--include=*/semantic_memory_benchmark.py' --fail-under=80 --show-missing
& .venv/Scripts/python.exe -m ruff check scripts/semantic_memory_benchmark.py tests/test_semantic_memory_benchmark.py
& .venv/Scripts/python.exe -m pyright scripts/semantic_memory_benchmark.py tests/test_semantic_memory_benchmark.py
```

After provenance regressions: `24 passed in 2.25s`; owned harness coverage 95% (214 statements, seven missed;
60 branches, seven partial). Ruff: `All checks passed!`. Pyright: `0 errors, 0 warnings, 0 informations`.
Coverage is scoped to the owned harness, not unrelated scripts or the whole application.
An initial coverage invocation used a file path as a module name and collected no coverage; a subsequent
whole-scripts threshold failed on unrelated uncovered scripts. The explicit include-filtered report above
is the final valid coverage gate. One added CLI assertion initially mishandled JSON-escaped Windows paths;
corrected by parsing stdout as JSON, without modifying the measured harness or fixture.
Nested reviewer dispatch was unavailable: `Subagent depth limit reached (1)`; the parent session subsequently
provided independent review, identifying both provenance gaps corrected here. Tests include metadata/RSS integration with a fake model and a live
psutil process, socket denial, repeated-pass stability, report preservation, and invalid latency handling.

## First measured result (2026-11-01; kesin)

Recorded successful measurement: command above, `BENCHMARK_EXIT=0` (**kesin**, captured command output).
Exactly-one-run, pre-run fixture freeze, and no tuning are operator/session attestations, not audited counters.
Report: `C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-benchmark.json`, 35,484 bytes.
V1 harness and fixture SHA256 were rechecked immediately after measurement; both matched then.
The harness changed for provenance hardening afterward; the fixture and original report remain unchanged.

| Query subset | Dense top-1 | Dense recall@3 | Dense MRR | Lexical top-1 | Lexical recall@3 | Lexical MRR |
|---|---:|---:|---:|---:|---:|---:|
| All 24 | 0.7083 | 0.9167 | 0.8174 | 0.4583 | 0.4583 | 0.4583 |
| English (8) | 0.6250 | 0.8750 | 0.7604 | 0.6250 | 0.6250 | 0.6250 |
| Turkish (8) | 0.8750 | 1.0000 | 0.9375 | 0.7500 | 0.7500 | 0.7500 |
| Cross-language (8) | 0.6250 | 0.8750 | 0.7542 | 0.0000 | 0.0000 | 0.0000 |
| No token overlap (13) | 0.4615 | 0.8462 | 0.6628 | 0.0000 | 0.0000 | 0.0000 |

| Measurement | Dense | Lexical |
|---|---:|---:|
| First retrieval | 234.0814 ms | 0.8054 ms |
| Warm retrieval p50 (72 samples) | 224.2499 ms | 0.7266 ms |
| Warm retrieval p95 (72 samples) | 297.2279 ms | 1.0938 ms |

Process-cold model load including lazy imports: **28,375.3033 ms**.
RSS after model load: **1,204,473,856 bytes** (1,148.68 MiB).
RSS after dense retrieval: **1,240,244,224 bytes** (1,182.79 MiB).
Sampled process peak RSS: **1,253,478,400 bytes** (1,195.41 MiB).
OS process-lifetime peak RSS: **1,262,563,328 bytes** (1,204.07 MiB).
Baseline RSS: 28,229,632 bytes. These are actual process measurements, not model-file-size estimates.

Dense top-1 misses: `en-03`, `en-05`, `en-08`, `tr-05`, `cross-03`, `cross-04`, `cross-06`.
Recall@3 misses: `en-08` (billing paraphrase), `cross-06` (cross-language zero-downtime column rename).
Do not hide these misses or optimize repeatedly against them. Dense improved this fixture's aggregate
recall while remaining substantially slower and more memory-intensive. Broader quality, production-scale
latency, independent lexical-only RSS, and disk-cold startup are **doğrulama gerekli**.

Runtime: Python 3.13.15; sentence-transformers 5.7.0; torch 2.15.0+cpu; transformers 5.22.1;
huggingface-hub 2.4.0; numpy 2.5.4; psutil 5.9.8; allbrain-agent-runtime metadata 1.1.1, source from `src`.
Windows 11 build 26200; AMD64 Family 25 Model 80 Stepping 0 AuthenticAMD; eight physical/16 logical CPUs;
eight torch threads. Installed project-wheel metadata does not identify the exact source checkout;
the report records source hashes instead.

Model weights: `model.safetensors`, 470,641,600 bytes.
SHA256: `eaa086f0ffee582aeb45b36e34cdd1fe2d6de2bef61f8a559a1bbc9bd955917b`.
Corpus SHA256: `1557f0fb9ade7b882dc30f324ed67b38b6f4ddc70457449b7fbcbe65755a70ef`.
Queries SHA256: `468d635cc4ebacbcad4ab7d51bf17214e98066c3c9429b1e7c1bfa6876ad539a`.

## Supplementary provenance (post-run attestation; not original capture)

Artifact: `C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-benchmark-provenance.json`.
Created separately, without loading the model or running dense/lexical retrieval. Original report preserved.
This records current bytes and imported paths only: it cannot prove original tokenizer/configuration bytes
or original process imports. Reviewer confirmation of original `PYTHONPATH` is external review evidence,
not a fact inferred from the supplementary hashes.

```powershell
$env:PYTHONPATH = (Resolve-Path src).Path
$env:HF_HUB_OFFLINE = '1'
& 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-env/Scripts/python.exe' scripts/semantic_memory_benchmark.py --model-path 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-multilingual-model' --attest-report 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-benchmark.json' --output 'C:/Users/Ali/AppData/Local/Temp/opencode/allbrain-semantic-benchmark-provenance.json'
```

`ATTESTATION_EXIT=0`; `capture_kind=post_run_attestation_not_original_capture`; `measurement_rerun=false`.
Manifest covers **11 files**: weights, model/sentence-transformer configs, module/pooling configs,
sentencepiece/unigram assets, tokenizer JSON/config, special tokens. All files outside `.cache` are included,
using sorted POSIX relative paths, byte lengths, SHA256; canonical manifest hash uses UTF-8
`json.dumps(files, sort_keys=True, ensure_ascii=False)` with default separators.

Manifest SHA256: `f3628afdaf43d6f65f612b422d3ef1e18c866a11a26ba62eef4f6957211fc3c2`.
Preserved original report SHA256: `0cab7333caa8c723166f371afedcae21c2cc84453c76122a6abbf68c1faea57e`.
Actual imported retriever/encoder/lexical modules resolve inside this checkout's `src`; their current hashes
match the original expected-path hashes. Current weights and fixture hashes also match the original.

Regressions written first: three failures, exit 1, absent provenance functions. GREEN: 24 tests, exit 0.
Tests prove tokenizer changes alter the manifest, `.cache` changes do not, actual imported paths are hashed,
outside-checkout imports fail, original bytes remain intact, and attestation never calls model loading or retrieval.
The delegated provenance work made no dense rerun, fixture change, model tuning, commit, or out-of-scope file
change except this approved supplementary temp artifact. Parent-level local commits followed independent approval.

## Delivery self-check

| Axis | Score | Evidence / remaining improvement |
|---|---:|---|
| Accuracy | 4/5 | Real offline run, hashes matched; revision pin is operator-provided, not independently authenticated. |
| Completeness | 4/5 | Review provenance gaps fixed; original configs/imports cannot be retroactively captured. |
| Clarity | 4/5 | Explicit cold/warm/shared-process definitions; fixed-order timing remains a limitation. |
| Actionability | 4/5 | Exact commands and preserved report; local environment/model paths require substitution elsewhere. |
| Conciseness | 4/5 | Summary tables plus raw report; provenance detail makes this document longer than a quick summary. |

Overall 4.0/5. Parent-session independent review approved provenance hardening; current hashes and the preserved
original report were verified. Highest-value follow-up: separately held-out data for any future general-quality
evaluation. No tuning against this fixture. Would the requester agree:
expected yes, conditional on accepting the disclosed review and measurement boundaries.
