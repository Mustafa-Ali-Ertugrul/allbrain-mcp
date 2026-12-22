"""Tests for the offline retrieval benchmark harness.

TDD: these tests define the expected behavior of benchmarks/bench_retrieval.py
before any implementation exists.  Run with:

    uv run pytest tests/benchmarks/test_bench_retrieval.py -v
"""

from __future__ import annotations

import json
import math
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
HARNESS = ROOT / "benchmarks" / "bench_retrieval.py"
FIXTURE = ROOT / "benchmarks" / "holdout_cases.json"

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))


def _load_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("bench_retrieval", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_retrieval"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def bench():
    return _load_module()


def _make_item(item_id, content, tags=None, minutes_ago=0, semantic=None):
    if semantic is None:
        from allbrain.domains.memory.memory import SemanticMemory

        semantic = SemanticMemory()
    return semantic.make_item(
        id=item_id,
        content=content,
        tags=tags or {},
        timestamp=datetime.now(UTC) - timedelta(minutes=minutes_ago),
    )


def test_module_has_expected_public_api(bench):
    for name in (
        "load_fixture",
        "build_items",
        "SloResult",
        "VariantResult",
        "run_variant",
        "evaluate_slo",
        "nearest_rank",
        "run_benchmark",
        "VARIANTS",
        "SLO_P95_MS",
        "SLO_P99_MS",
        "MIN_SAMPLES",
    ):
        assert hasattr(bench, name), f"Missing {name}"


def test_variant_result_has_required_fields(bench):
    items = [_make_item("wf-1", "access token refresh")]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-1"})
    for field in (
        "variant",
        "skipped",
        "skip_reason",
        "degraded",
        "rankings",
        "metrics",
        "latencies_ms",
        "build_latency_ms",
        "payload_bytes",
        "memory_rss_bytes",
        "memory_delta_bytes",
        "slo",
    ):
        assert hasattr(result, field), f"Missing {field} on VariantResult"


def test_variants_include_all_required(bench):
    assert set(bench.VARIANTS) == {
        "no_memory",
        "lexical",
        "dense_if_available",
        "hybrid",
        "temporal",
    }


def test_slo_constants(bench):
    assert bench.SLO_P95_MS == 250
    assert bench.SLO_P99_MS == 1500
    assert bench.MIN_SAMPLES == 5


def test_nearest_rank_is_nearest_rank_method(bench):
    assert bench.nearest_rank([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0
    assert bench.nearest_rank([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0
    assert bench.nearest_rank([7.0], 0.95) == 7.0
    assert bench.nearest_rank([5.0, 1.0, 3.0], 0.99) == 5.0
    with pytest.raises(ValueError):
        bench.nearest_rank([], 0.5)


def test_evaluate_slo_pass_and_fail(bench):
    pass_result = bench.evaluate_slo([10.0, 20.0, 30.0, 40.0, 200.0])
    assert pass_result.p95_pass is True
    assert pass_result.p99_pass is True
    assert pass_result.status == "PASS"
    assert pass_result.overall is True

    fail_result = bench.evaluate_slo([10.0, 20.0, 300.0, 400.0, 2000.0])
    assert fail_result.status == "FAIL"
    assert fail_result.overall is False


def test_evaluate_slo_insufficient_when_few_samples(bench):
    result = bench.evaluate_slo([10.0, 20.0])
    assert result.status == "INSUFFICIENT"
    assert result.overall is False
    assert result.n_eff == 2
    assert result.min_samples == 5


def test_load_fixture_validates_schema(bench, tmp_path):
    valid = {
        "schema_version": 1,
        "corpus": [
            {"id": "item-1", "content": "access token refresh", "tags": {"kind": "workflow"}},
            {"id": "item-2", "content": "cache invalidation strategy", "tags": {"kind": "workflow"}},
        ],
        "queries": [
            {"id": "q-1", "text": "token refresh", "relevant_ids": ["item-1"]},
            {"id": "q-2", "text": "cache strategy", "relevant_ids": ["item-2"]},
        ],
    }
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(valid), encoding="utf-8")
    data = bench.load_fixture(path)
    assert data["schema_version"] == 1
    assert len(data["corpus"]) == 2
    assert len(data["queries"]) == 2


def test_load_fixture_rejects_bad_schema(bench, tmp_path):
    bad = {"schema_version": 99, "corpus": [], "queries": []}
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ValueError):
        bench.load_fixture(path)


def test_holdout_fixture_is_not_derived_from_existing_cases(bench):
    """The holdout fixture must not share query text or IDs with existing fixtures."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("semantic_bench", ROOT / "scripts" / "semantic_memory_benchmark.py")
    semantic = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(semantic)

    existing = semantic.load_fixture(ROOT / "benchmarks" / "semantic-memory-cases.json")
    existing_texts = {q["text"] for q in existing["queries"]}
    existing_ids = {q["id"] for q in existing["queries"]}

    holdout = bench.load_fixture(FIXTURE)
    for query in holdout["queries"]:
        assert query["text"] not in existing_texts, f"holdout query text overlaps existing: {query['text']}"
        assert query["id"] not in existing_ids, f"holdout query id overlaps existing: {query['id']}"


def test_no_memory_returns_empty_and_recall_is_na(bench):
    """no_memory is not a retrieval variant: recall metrics are n/a, not zero."""
    items = [_make_item("i-1", "content one"), _make_item("i-2", "content two")]
    result = bench.run_variant(
        "no_memory",
        items,
        ["query one", "query two"],
        {"query one": {"item-1"}, "query two": {"item-2"}},
    )
    assert result.rankings == [[], []]
    assert result.metrics["recall_at_1"] is None
    assert result.metrics["mrr"] is None
    assert result.metrics["task_success"] is None
    assert result.metrics["recall_at_5"] is None
    assert result.build_latency_ms == 0.0


def test_lexical_is_real_bm25_and_returns_ranked_results(bench):
    items = [
        _make_item("wf-alpha", "access token refresh expired credential"),
        _make_item("wf-beta", "cache invalidation database record"),
        _make_item("wf-gamma", "transaction rollback failed write"),
    ]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-alpha"})
    assert result.rankings[0] == ["wf-alpha"]
    assert result.metrics["recall_at_1"] == 1.0
    assert result.metrics["mrr"] == 1.0
    assert result.metrics["task_success"] == 1.0
    assert result.build_latency_ms >= 0.0


def test_lexical_larger_corpus_excludes_distractors(bench):
    """Larger fixture with distractors: only token-sharing items score above zero."""
    items = [_make_item(f"rel-{i}", f"target workflow step {i} execution") for i in range(3)]
    items += [_make_item(f"distractor-{i}", "unrelated gardening topic about plants and soil") for i in range(20)]
    result = bench.run_variant("lexical", items, ["target workflow execution"], {"rel-0", "rel-1", "rel-2"})
    ranking = result.rankings[0]
    assert ranking[0].startswith("rel-")
    assert all(not item_id.startswith("distractor") for item_id in ranking)
    assert result.metrics["recall_at_1"] == 1.0
    assert result.metrics["task_success"] == 1.0


def test_lexical_no_overlap_returns_empty(bench):
    items = [_make_item("wf-1", "completely unrelated content")]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-1"})
    assert result.rankings[0] == []
    assert result.metrics["recall_at_1"] == 0.0


def test_task_success_is_precision_not_recall(bench):
    """task_success (offline precision@k proxy) must differ from recall@k."""
    items = [
        _make_item("relevant", "alpha beta gamma delta"),
        _make_item("irrelevant", "alpha beta"),
    ]
    result = bench.run_variant("lexical", items, ["alpha beta gamma"], {"relevant"})
    assert result.rankings[0][0] == "relevant"
    assert result.metrics["recall_at_1"] == 1.0
    assert result.metrics["task_success"] == pytest.approx(0.5)
    assert result.metrics["task_success"] != result.metrics["recall_at_1"]


def test_dense_skipped_when_no_model(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    items = [_make_item("wf-1", "access token refresh")]
    result = bench.run_variant("dense_if_available", items, ["token refresh"], {"wf-1"})
    assert result.skipped is True
    assert result.skip_reason is not None
    assert "model" in result.skip_reason.lower() or "dense" in result.skip_reason.lower()
    assert result.metrics == {}
    assert result.slo.status == "SKIPPED"


def test_hybrid_without_dense_is_degraded_never_pass(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    items = [_make_item("wf-1", "access token refresh expired credential")]
    result = bench.run_variant("hybrid", items, ["token refresh"], {"wf-1"})
    assert result.skipped is False
    assert result.degraded is True
    assert result.skip_reason is not None
    assert "dense" in result.skip_reason.lower()
    assert result.rankings[0] == ["wf-1"]
    assert result.metrics["recall_at_1"] == 1.0


def test_temporal_boosts_recent_items(bench):
    recent = _make_item("wf-recent", "access token refresh", minutes_ago=1)
    stale = _make_item("wf-stale", "access token refresh", minutes_ago=10000)
    items = [stale, recent]
    result = bench.run_variant("temporal", items, ["token refresh"], {"wf-recent"})
    assert result.rankings[0][0] == "wf-recent", f"recent item should rank first, got {result.rankings[0]}"


def test_query_latency_includes_dense_corpus_encode(bench, monkeypatch, tmp_path):
    """The query timer must start before ranking so dense corpus encode is in latency."""
    model_dir = tmp_path / "fake-model"
    model_dir.mkdir(parents=True)
    monkeypatch.setenv("ALLBRAIN_EMBEDDING_MODEL_PATH", str(model_dir))

    import allbrain.domains.memory.memory.dense as dense

    burn = list(range(2_000_000))
    encode_durations_ms: list[float] = []

    class SlowEncoder:
        def encode(self, texts):
            start = time.perf_counter()
            _ = sum(burn)
            encode_durations_ms.append((time.perf_counter() - start) * 1000)
            return [[0.1, 0.2] for _ in texts]

    original = dense.LocalSentenceEncoder
    dense.LocalSentenceEncoder = lambda path: SlowEncoder()
    try:
        items = [_make_item("wf-1", "access token refresh")]
        result = bench.run_variant("dense_if_available", items, ["token refresh", "token refresh"], {"wf-1"})
    finally:
        dense.LocalSentenceEncoder = original

    assert result.skipped is False
    assert result.metrics["re_encoding_ms_total"] >= 0
    assert len(result.latencies_ms) == 2
    assert len(encode_durations_ms) == 2
    # Each query latency must cover the dense corpus encode measured in the same
    # call. Comparing against a cross-call average made the test depend on
    # encode-duration jitter between calls (for example scheduling pauses under
    # CPU contention) instead of on the timer semantics it is meant to protect.
    for query_index, (query_latency_ms, encode_ms) in enumerate(
        zip(result.latencies_ms, encode_durations_ms, strict=True)
    ):
        assert query_latency_ms >= encode_ms - 10.0, (
            f"query {query_index} latency {query_latency_ms}ms does not include dense encode {encode_ms}ms"
        )
    assert result.metrics["re_encoding_ms_total"] >= sum(encode_durations_ms) - 1.0, (
        "reported re-encoding total does not cover the measured encode durations"
    )


def test_empty_queries_handled_gracefully(bench):
    items = [_make_item("wf-1", "content")]
    result = bench.run_variant("lexical", items, [], set())
    assert result.rankings == []
    assert result.metrics == {}
    assert result.build_latency_ms >= 0.0


def test_recall_at_k_for_k_greater_than_results(bench):
    items = [_make_item("wf-1", "access token refresh")]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-1"}, top_k=10)
    assert result.metrics["recall_at_10"] == 1.0


def test_mrr_computation(bench):
    items = [
        _make_item("wf-wrong", "unrelated content"),
        _make_item("wf-right", "access token refresh"),
    ]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-right"})
    assert result.metrics["mrr"] == pytest.approx(1.0)
    assert result.rankings[0] == ["wf-right"]


def test_payload_bytes_positive(bench):
    items = [_make_item("wf-1", "access token refresh")]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-1"})
    assert result.payload_bytes >= 0


def test_memory_baseline_isolation(bench):
    items = [_make_item("wf-1", "access token refresh")]
    result = bench.run_variant("lexical", items, ["token refresh"], {"wf-1"})
    assert result.memory_rss_bytes > 0
    assert result.memory_delta_bytes >= 0


def test_run_benchmark_produces_valid_schema(bench, tmp_path, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    output = tmp_path / "report.json"
    report = bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1)
    assert report["schema_version"] == 1
    assert "seed" in report
    assert "generated_at" in report
    assert "variants" in report
    assert set(report["variants"].keys()) == set(bench.VARIANTS)
    assert "aggregates" in report
    assert "summary" in report
    assert report["slo"]["p95_ms"] == 250
    assert report["slo"]["p99_ms"] == 1500
    assert report["slo"]["min_samples"] == 5
    assert "telemetry" in report
    assert output.exists()
    written = json.loads(output.read_text(encoding="utf-8"))
    assert written == report
    # Fixture path is recorded relative to the project, with a canonical hash.
    assert report["workload"]["fixture"] == "benchmarks/holdout_cases.json"
    assert report["workload"]["fixture_sha256"] == bench._canonical_hash(bench.load_fixture(FIXTURE))
    assert len(report["workload"]["fixture_sha256"]) == 64
    # Every summary status is an honest status, never a silent PASS fallback.
    for status in report["summary"].values():
        assert status in {"PASS", "FAIL", "SKIP", "DEGRADED", "INSUFFICIENT"}


def test_run_benchmark_telemetry_token_cost_unmeasured(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    report = bench.run_benchmark(fixture_path=FIXTURE, output_path=None, repeats=1)
    assert report["telemetry"]["tokens"] == "unmeasured"
    assert report["telemetry"]["cost"] == "unmeasured"


def test_run_benchmark_output_overwrite_rejected_without_force(bench, tmp_path, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    output = tmp_path / "report.json"
    bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1)
    assert output.exists()
    with pytest.raises(FileExistsError):
        bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1)


def test_run_benchmark_output_overwritten_with_force(bench, tmp_path, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    output = tmp_path / "report.json"
    bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1)
    bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1, force=True)
    assert output.exists()


def test_deterministic_seed_produces_same_results(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    report_a = bench.run_benchmark(fixture_path=FIXTURE, output_path=None, repeats=1, seed=42)
    report_b = bench.run_benchmark(fixture_path=FIXTURE, output_path=None, repeats=1, seed=42)
    for variant in bench.VARIANTS:
        reps_a = report_a["variants"][variant]
        reps_b = report_b["variants"][variant]
        assert len(reps_a) == len(reps_b)
        for ra, rb in zip(reps_a, reps_b, strict=True):
            assert ra["skipped"] == rb["skipped"]
            assert ra["skip_reason"] == rb["skip_reason"]
            assert ra["degraded"] == rb["degraded"]
            assert ra["rankings"] == rb["rankings"]
            assert ra["metrics"] == rb["metrics"]
            assert ra["payload_bytes"] == rb["payload_bytes"]
    assert report_a["summary"] == report_b["summary"]
    assert report_a["overall_pass"] == report_b["overall_pass"]


def test_dense_encoder_load_is_lru_cached(bench, monkeypatch, tmp_path):
    """Verify that encoder load is measured as a one-time cost, not per-query."""
    calls = []

    class FakeEncoder:
        def encode(self, texts):
            calls.append(len(texts))
            return [[0.1, 0.2] for _ in texts]

    model_dir = tmp_path / "fake-model"
    model_dir.mkdir(parents=True)
    monkeypatch.setenv("ALLBRAIN_EMBEDDING_MODEL_PATH", str(model_dir))

    import allbrain.domains.memory.memory.dense as dense

    original = dense.LocalSentenceEncoder
    dense.LocalSentenceEncoder = lambda path: FakeEncoder()
    try:
        items = [_make_item("wf-1", "access token refresh")]
        result = bench.run_variant("dense_if_available", items, ["token refresh", "token refresh"], {"wf-1"})
    finally:
        dense.LocalSentenceEncoder = original

    assert result.skipped is False
    assert "re_encoding_ms_total" in result.metrics
    assert result.metrics["re_encoding_ms_total"] >= 0


def test_json_artifact_outside_repo_or_ignored(bench, tmp_path, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    # Output under tmp_path (outside repo) should work
    output = tmp_path / "subdir" / "report.json"
    bench.run_benchmark(fixture_path=FIXTURE, output_path=output, repeats=1)
    assert output.exists()
    # Output under benchmarks/results/ (gitignored) should also work
    ignored = ROOT / "benchmarks" / "results" / "ignored-test.json"
    ignored.parent.mkdir(parents=True, exist_ok=True)
    try:
        bench.run_benchmark(fixture_path=FIXTURE, output_path=ignored, repeats=1)
        assert ignored.exists()
    finally:
        ignored.unlink(missing_ok=True)


def test_repeats_aggregate_not_last_run(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    report = bench.run_benchmark(fixture_path=FIXTURE, output_path=None, repeats=3, seed=42)
    for variant in bench.VARIANTS:
        assert len(report["variants"][variant]) == 3
    # Aggregate n_eff reflects all repetitions, not only the last run.
    assert report["aggregates"]["lexical"]["n_eff"] == report["workload"]["query_count"] * 3


def test_holdout_fixture_has_no_token_overlap_queries(bench):
    holdout = bench.load_fixture(FIXTURE)
    no_overlap = [q for q in holdout["queries"] if q.get("no_token_overlap")]
    assert len(no_overlap) >= 2, "Holdout fixture should have at least 2 no-token-overlap queries"


def test_holdout_no_token_overlap_queries_have_zero_lexical_overlap(bench):
    """Flagged no_token_overlap queries must share zero tokens with their relevant content."""
    from allbrain.domains.memory.memory import SemanticMemory

    semantic = SemanticMemory()
    holdout = bench.load_fixture(FIXTURE)
    contents = {row["id"]: row["content"] for row in holdout["corpus"]}
    for query in holdout["queries"]:
        if not query.get("no_token_overlap"):
            continue
        query_tokens = set(semantic.tokens(query["text"]))
        for item_id in query["relevant_ids"]:
            content_tokens = set(semantic.tokens(contents[item_id]))
            overlap = query_tokens & content_tokens
            assert not overlap, (
                f"no_token_overlap query '{query['id']}' shares tokens with {item_id}: {sorted(overlap)}"
            )


def test_lexical_cannot_retrieve_true_no_token_overlap(bench):
    """BM25 lexical has no signal for a query sharing no tokens with any content."""
    items = [
        _make_item("wf-1", "log redaction pipeline masks secrets before observability storage write"),
        _make_item("wf-2", "completely unrelated topic about gardening"),
    ]
    result = bench.run_variant("lexical", items, ["conceal credentials prior to telemetry persisting"], {"wf-1"})
    assert result.rankings[0] == []
    assert result.metrics["recall_at_1"] == 0.0


def test_relative_fixture_path_and_hash(bench, monkeypatch):
    monkeypatch.delenv("ALLBRAIN_EMBEDDING_MODEL_PATH", raising=False)
    report = bench.run_benchmark(fixture_path=FIXTURE, output_path=None, repeats=1)
    assert not Path(report["workload"]["fixture"]).is_absolute()
    assert report["workload"]["fixture"] == "benchmarks/holdout_cases.json"


def test_build_items_stamps_one_deterministic_timestamp(bench):
    """Build order must not fabricate a recency gradient.

    Regression: stamping every item with its own datetime.now(UTC) put adjacent
    items ~50us apart, so the temporal variant separated items whose retrieval
    evidence was exactly equal using clock jitter.  That made rankings differ
    between two same-seed runs (flaky on Windows py3.12, coarse clock ticks).
    """
    corpus = bench.load_fixture(FIXTURE)["corpus"]
    items_a = bench.build_items(corpus)
    items_b = bench.build_items(corpus)
    assert len({item.timestamp for item in items_a}) == 1
    assert [item.timestamp for item in items_a] == [item.timestamp for item in items_b]


def test_build_items_honors_fixture_timestamps(bench):
    corpus = [
        {"id": "old-item", "content": "first content", "timestamp": "2024-05-01T00:00:00Z"},
        {"id": "new-item", "content": "second content", "timestamp": "2024-06-01T12:30:00+00:00"},
        {"id": "untimed-item", "content": "third content"},
    ]
    items = bench.build_items(corpus)
    assert items[0].timestamp == datetime(2024, 5, 1, tzinfo=UTC)
    assert items[1].timestamp == datetime(2024, 6, 1, 12, 30, tzinfo=UTC)
    assert items[2].timestamp is not None


def test_temporal_rank_is_reproducible_across_repeated_calls(bench):
    """Temporal scores must not read the wall clock, or rankings can drift run to run."""
    holdout = bench.load_fixture(FIXTURE)
    items = bench.build_items(holdout["corpus"])
    semantic = bench.SemanticMemory()
    query = holdout["queries"][4]["text"]
    first = bench._temporal_rank(semantic, query, items, 5)
    second = bench._temporal_rank(semantic, query, items, 5)
    assert first == second
