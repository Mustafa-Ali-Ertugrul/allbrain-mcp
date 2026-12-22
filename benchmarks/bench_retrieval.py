"""Offline retrieval benchmark harness for AllBrain MCP.

Compares no_memory, lexical, dense-if-available, hybrid and temporal
retrieval variants on a holdout fixture under identical query/corpus/prompt/budget.
Reports recall@k, MRR, an offline task-success proxy (precision@k), latency percentiles,
build latency, payload bytes and memory, with explicit SLO status
(PASS / FAIL / SKIP / DEGRADED / INSUFFICIENT).

Everything runs offline: no live DB, no network, no model downloads.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

_PROJECT = Path(__file__).resolve().parent.parent
_SRC = _PROJECT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from allbrain.domains.memory.memory import MemoryRetriever, SemanticMemory  # noqa: E402
from allbrain.domains.memory.memory.dense import load_local_encoder  # noqa: E402
from allbrain.domains.memory.memory.semantic_memory import MemoryItem  # noqa: E402

SLO_P95_MS = 250
SLO_P99_MS = 1500
MIN_SAMPLES = 5
DETERMINISTIC_SEED = 42
DEFAULT_TOP_K = 5
RECALL_KS = (1, 3, 5, 10)
# Fixture rows without an explicit timestamp are stamped with this fixed epoch.
# Wall-clock stamping is forbidden here: per-item datetime.now() put adjacent
# corpus rows microseconds apart, so the temporal variant ranked items with
# exactly equal retrieval evidence by clock jitter instead of by data.
BENCHMARK_EPOCH = datetime(2025, 1, 1, tzinfo=UTC)

HYBRID_DENSE_WEIGHT = 0.6
HYBRID_LEXICAL_WEIGHT = 0.4
TEMPORAL_RECENCY_WEIGHT = 0.3
BM25_K1 = 1.5
BM25_B = 0.75

VARIANTS: tuple[str, ...] = ("no_memory", "lexical", "dense_if_available", "hybrid", "temporal")

_TURKISH_TRANSLATION = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")


@dataclass
class SloResult:
    p95_ms: float
    p99_ms: float
    p95_pass: bool
    p99_pass: bool
    status: str
    n_eff: int
    min_samples: int
    overall: bool


@dataclass
class VariantResult:
    variant: str
    skipped: bool
    skip_reason: str | None
    degraded: bool
    rankings: list[list[str]]
    metrics: dict[str, Any]
    latencies_ms: list[float]
    build_latency_ms: float
    payload_bytes: int
    memory_rss_bytes: int
    memory_delta_bytes: int
    slo: SloResult


def _norm_tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKD", text.translate(_TURKISH_TRANSLATION).lower())
    normalized = "".join(character for character in normalized if not unicodedata.combining(character))
    return re.findall(r"\w+", normalized)


def nearest_rank(samples: list[float], fraction: float) -> float:
    if not samples:
        raise ValueError("Expected nonempty latency samples")
    ordered = sorted(samples)
    rank = math.ceil(fraction * len(ordered))
    if rank < 1:
        rank = 1
    if rank > len(ordered):
        rank = len(ordered)
    return round(ordered[rank - 1], 3)


def evaluate_slo(latencies: list[float], min_samples: int = MIN_SAMPLES) -> SloResult:
    n = len(latencies)
    if n < min_samples:
        p95 = nearest_rank(latencies, 0.95) if latencies else 0.0
        p99 = nearest_rank(latencies, 0.99) if latencies else 0.0
        return SloResult(p95, p99, False, False, "INSUFFICIENT", n, min_samples, False)
    p95 = nearest_rank(latencies, 0.95)
    p99 = nearest_rank(latencies, 0.99)
    p95_pass = p95 <= SLO_P95_MS
    p99_pass = p99 <= SLO_P99_MS
    status = "PASS" if (p95_pass and p99_pass) else "FAIL"
    return SloResult(p95, p99, p95_pass, p99_pass, status, n, min_samples, status == "PASS")


def _canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def load_fixture(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported fixture schema")
    corpus = data.get("corpus")
    queries = data.get("queries")
    if not isinstance(corpus, list) or not corpus:
        raise ValueError("Fixture requires a nonempty corpus")
    if not isinstance(queries, list) or not queries:
        raise ValueError("Fixture requires at least one query")
    for row in corpus:
        if not isinstance(row, dict):
            raise ValueError("Corpus rows must be objects")
        if any(not isinstance(row.get(key), str) or not row[key].strip() for key in ("id", "content")):
            raise ValueError("Corpus id and content must be nonempty strings")
    if len({row["id"] for row in corpus}) != len(corpus):
        raise ValueError("Duplicate corpus IDs")
    contents = {row["id"]: row["content"] for row in corpus}
    for query in queries:
        if not isinstance(query, dict):
            raise ValueError("Query rows must be objects")
        if any(not isinstance(query.get(key), str) or not query[key].strip() for key in ("id", "text")):
            raise ValueError("Query id and text must be nonempty strings")
        relevant = query.get("relevant_ids")
        if not isinstance(relevant, list) or not relevant:
            raise ValueError("Query relevant_ids must be a nonempty list")
        if any(not isinstance(item, str) or item not in contents for item in relevant):
            raise ValueError("Query relevant_ids must reference existing corpus IDs")
        if len(set(relevant)) != len(relevant):
            raise ValueError("Duplicate relevant IDs in a query")
    return data


def _row_timestamp(row: dict[str, Any]) -> datetime:
    """Timestamp for a corpus row: the fixture value when present, else the fixed epoch."""
    raw = row.get("timestamp")
    if not isinstance(raw, str) or not raw.strip():
        return BENCHMARK_EPOCH
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def build_items(corpus: list[dict[str, Any]]) -> list[MemoryItem]:
    semantic = SemanticMemory()
    items = []
    for row in corpus:
        tags = dict(row.get("tags") or {})
        items.append(
            semantic.make_item(
                id=row["id"],
                content=row["content"],
                tags=tags,
                timestamp=_row_timestamp(row),
            )
        )
    return items


def _lexical_rank(
    semantic: SemanticMemory, query: str, items: list[MemoryItem], top_k: int
) -> list[tuple[str, float]]:
    """Real BM25 lexical ranking over the corpus.

    Deterministic, no external model, no network.  Items sharing no token
    with the query score zero and are excluded, which is the honest lexical
    behaviour for no_token_overlap queries.
    """
    if not items or not query.strip():
        return []
    # Sorted, not raw set iteration: the accumulation order of the float scores
    # must not depend on per-process string hash ordering.
    query_tokens = sorted(set(_norm_tokens(query)))
    if not query_tokens:
        return []
    item_token_lists = [_norm_tokens(item.content) for item in items]
    item_sets = [set(tokens) for tokens in item_token_lists]
    document_frequency = {}
    for tokens in item_token_lists:
        for term in set(tokens):
            document_frequency[term] = document_frequency.get(term, 0) + 1
    n = len(items)
    lengths = [len(tokens) for tokens in item_token_lists]
    avgdl = sum(lengths) / n if n else 0.0
    scored = []
    for item, tokens, token_set, dl in zip(items, item_token_lists, item_sets, lengths, strict=True):
        score = 0.0
        for term in query_tokens:
            if term not in token_set:
                continue
            term_freq = tokens.count(term)
            df = document_frequency[term]
            idf = math.log((n - df + 0.5) / (df + 0.5) + 1.0)
            denominator = (
                term_freq + BM25_K1 * (1.0 - BM25_B + BM25_B * dl / avgdl)
                if avgdl
                else term_freq + BM25_K1
            )
            score += idf * (term_freq * (BM25_K1 + 1.0)) / denominator
        if score > 0:
            scored.append((score, item.id))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [(item_id, score) for score, item_id in scored[:top_k]]


def _dense_rank(
    encoder: Any, query: str, items: list[MemoryItem], top_k: int
) -> tuple[list[tuple[str, float]], float | None]:
    if not items or not query.strip():
        return [], None
    texts = [query] + [item.content for item in items]
    start = time.perf_counter()
    vectors = encoder.encode(texts)
    re_encoding_ms = round((time.perf_counter() - start) * 1000, 3)
    if len(vectors) != len(items) + 1:
        raise ValueError("Encoder returned an invalid vector count")
    dimension = len(vectors[0])
    if not dimension:
        raise ValueError("Encoder returned empty vectors")
    from math import isfinite, sqrt

    normalized = []
    for vector in vectors:
        if len(vector) != dimension or not all(isfinite(value) for value in vector):
            raise ValueError("Encoder returned inconsistent or non-finite vectors")
        norm = sqrt(sum(value * value for value in vector))
        if not isfinite(norm) or norm == 0:
            raise ValueError("Encoder returned an invalid vector norm")
        normalized.append([value / norm for value in vector])

    query_vector = normalized[0]
    scored = []
    for vector, item in zip(normalized[1:], items, strict=True):
        similarity = sum(a * b for a, b in zip(query_vector, vector, strict=True))
        scored.append((similarity, item.id))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [(item_id, score) for score, item_id in scored[:top_k] if score > 0], re_encoding_ms


def _temporal_rank(
    semantic: SemanticMemory, query: str, items: list[MemoryItem], top_k: int
) -> list[tuple[str, float]]:
    """Recency-weighted similarity ranking.

    Ages are measured against the freshest item in the corpus, never against the
    wall clock: a wall-clock reference makes the score (and therefore the order
    of equally scored items) depend on when the benchmark happened to run.
    Freshness ordering is preserved: the newest item gets recency 1.0 and older
    items decay with the same half-life as before.
    """
    query_embedding = semantic.embed(query)
    query_tokens = semantic.tokens(query)
    reference = max((item.timestamp for item in items if item.timestamp is not None), default=None)
    scored = []
    for item in items:
        similarity = semantic.similarity(query_embedding, item.embedding)
        coverage = len(query_tokens & semantic.tokens(item.content)) / len(query_tokens) if query_tokens else 0.0
        base = similarity + 0.5 * coverage
        if item.timestamp is not None and reference is not None:
            age_minutes = max(0.0, (reference - item.timestamp).total_seconds() / 60.0)
            recency = 1.0 / (1.0 + age_minutes / 1440.0)
        else:
            recency = 0.0
        score = base * (1.0 + TEMPORAL_RECENCY_WEIGHT * recency)
        scored.append((score, item.id))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [(item_id, score) for score, item_id in scored[:top_k] if score > 0]


def _encoder_available() -> bool:
    raw = os.environ.get("ALLBRAIN_EMBEDDING_MODEL_PATH", "")
    if not raw:
        return False
    path = Path(raw).expanduser()
    return path.is_dir()


def run_variant(
    variant: str,
    items: list[MemoryItem],
    queries: list[str],
    relevant_map: dict[str, set[str]] | set[str],
    *,
    top_k: int = DEFAULT_TOP_K,
    seed: int = DETERMINISTIC_SEED,
) -> VariantResult:
    if isinstance(relevant_map, set):
        relevant_map = {query: relevant_map for query in queries}
    process = psutil.Process()
    baseline_rss = process.memory_info().rss

    semantic = SemanticMemory()
    skipped = False
    degraded = False
    skip_reason: str | None = None
    encoder = None
    re_encoding_ms_total = 0.0

    if variant == "dense_if_available":
        if not _encoder_available():
            skipped = True
            skip_reason = (
                "dense encoder unavailable: ALLBRAIN_EMBEDDING_MODEL_PATH not set "
                "or does not point to an existing local model directory"
            )
            encoder = None
        else:
            encoder = load_local_encoder()
    elif variant == "hybrid" and not _encoder_available():
        degraded = True
        skip_reason = (
            "hybrid requires a dense encoder; ALLBRAIN_EMBEDDING_MODEL_PATH unset or "
            "invalid, running lexical-only degraded (never a PASS fallback)"
        )
        encoder = None

    build_start = time.perf_counter()
    if variant == "no_memory":
        build_latency_ms = 0.0
    else:
        MemoryRetriever(items, encoder=encoder)
        build_latency_ms = round((time.perf_counter() - build_start) * 1000, 3)

    rankings: list[list[str]] = []
    latencies: list[float] = []
    total_payload = 0

    for query in queries:
        # The query timer starts BEFORE ranking so the dense corpus encode
        # (and any lexical/temporal work) is included in measured latency.
        query_start = time.perf_counter()
        if variant == "no_memory":
            result_ids: list[str] = []
        elif variant == "dense_if_available":
            if skipped:
                result_ids = []
            else:
                ranked, re_encoding_ms = _dense_rank(encoder, query, items, top_k)
                re_encoding_ms_total += re_encoding_ms or 0.0
                result_ids = [item_id for item_id, _ in ranked]
        elif variant == "hybrid":
            if degraded:
                ranked = _lexical_rank(semantic, query, items, top_k)
                result_ids = [item_id for item_id, _ in ranked]
            else:
                dense_ranked, re_encoding_ms = _dense_rank(encoder, query, items, top_k)
                re_encoding_ms_total += re_encoding_ms or 0.0
                lexical_ranked = _lexical_rank(semantic, query, items, top_k * 2)
                combined = {}
                for item_id, score in lexical_ranked:
                    combined[item_id] = HYBRID_LEXICAL_WEIGHT * score
                for item_id, score in dense_ranked:
                    combined[item_id] = combined.get(item_id, 0.0) + HYBRID_DENSE_WEIGHT * score
                sorted_items = sorted(combined.items(), key=lambda pair: (-pair[1], pair[0]))
                result_ids = [item_id for item_id, _ in sorted_items[:top_k]]
        elif variant == "lexical":
            ranked = _lexical_rank(semantic, query, items, top_k)
            result_ids = [item_id for item_id, _ in ranked]
        elif variant == "temporal":
            ranked = _temporal_rank(semantic, query, items, top_k)
            result_ids = [item_id for item_id, _ in ranked]
        else:
            raise ValueError(f"Unknown variant: {variant}")

        query_latency = round((time.perf_counter() - query_start) * 1000, 3)
        rankings.append(result_ids)
        latencies.append(query_latency)
        total_payload += len(json.dumps(result_ids, separators=(",", ":")).encode("utf-8"))

    final_rss = process.memory_info().rss
    memory_rss_bytes = final_rss
    memory_delta_bytes = max(0, final_rss - baseline_rss)

    metrics: dict[str, Any] = {}
    if not skipped and queries:
        if variant == "no_memory":
            metrics["recall_at_1"] = None
            metrics["mrr"] = None
            metrics["task_success"] = None
            for k in RECALL_KS:
                metrics[f"recall_at_{k}"] = None
        else:
            recall_sum = 0.0
            mrr_sum = 0.0
            precision_sum = 0.0
            for query_index, query in enumerate(queries):
                relevant = relevant_map.get(query, set())
                ranking = rankings[query_index]
                if relevant:
                    hit = any(item_id in relevant for item_id in ranking)
                    recall_sum += 1.0 if hit else 0.0
                    for rank, item_id in enumerate(ranking, 1):
                        if item_id in relevant:
                            mrr_sum += 1.0 / rank
                            break
                if ranking:
                    relevant_returned = sum(1 for item_id in ranking if item_id in relevant)
                    precision_sum += relevant_returned / len(ranking)
            metrics["recall_at_1"] = round(recall_sum / len(queries), 4)
            metrics["mrr"] = round(mrr_sum / len(queries), 4)
            # task_success is an offline precision@k proxy, deliberately
            # distinct from recall@k; never an alias for it.
            metrics["task_success"] = round(precision_sum / len(queries), 4)
            for k in RECALL_KS:
                hit_sum = 0.0
                for query_index, query in enumerate(queries):
                    relevant = relevant_map.get(query, set())
                    ranking = rankings[query_index]
                    if relevant and any(item_id in relevant for item_id in ranking[:k]):
                        hit_sum += 1.0
                metrics[f"recall_at_{k}"] = round(hit_sum / len(queries), 4) if queries else 0.0
        metrics["re_encoding_ms_total"] = round(re_encoding_ms_total, 3)
        metrics["re_encoding_ms_per_query"] = round(re_encoding_ms_total / len(queries), 3) if queries else 0.0

    slo = (
        SloResult(0.0, 0.0, False, False, "SKIPPED", 0, MIN_SAMPLES, False)
        if skipped
        else evaluate_slo(latencies)
    )

    return VariantResult(
        variant=variant,
        skipped=skipped,
        skip_reason=skip_reason,
        degraded=degraded,
        rankings=rankings,
        metrics=metrics,
        latencies_ms=latencies,
        build_latency_ms=build_latency_ms,
        payload_bytes=total_payload,
        memory_rss_bytes=memory_rss_bytes,
        memory_delta_bytes=memory_delta_bytes,
        slo=slo,
    )


def _summary_status(first_report: dict[str, Any]) -> str:
    if first_report.get("degraded"):
        return "DEGRADED"
    if first_report["skipped"]:
        return "SKIP"
    return first_report["slo"]["status"]


def run_benchmark(
    fixture_path: Path | str,
    output_path: Path | str | None = None,
    *,
    repeats: int = 1,
    seed: int = DETERMINISTIC_SEED,
    force: bool = False,
) -> dict[str, Any]:
    fixture = load_fixture(Path(fixture_path))
    corpus = fixture["corpus"]
    queries_data = fixture["queries"]

    query_texts = [q["text"] for q in queries_data]
    relevant_map = {q["text"]: set(q["relevant_ids"]) for q in queries_data}

    items = build_items(corpus)

    variant_results: dict[str, Any] = {}
    aggregates: dict[str, Any] = {}
    summary: dict[str, str] = {}
    overall_pass = True

    fixture_path_obj = Path(fixture_path)
    try:
        fixture_rel = fixture_path_obj.relative_to(_PROJECT)
    except ValueError:
        fixture_rel = fixture_path_obj

    for variant_name in VARIANTS:
        variant_reports = []
        pooled_latencies: list[float] = []
        for _repetition in range(repeats):
            result = run_variant(
                variant_name,
                items,
                query_texts,
                relevant_map,
                top_k=DEFAULT_TOP_K,
                seed=seed,
            )
            variant_reports.append(
                {
                    "skipped": result.skipped,
                    "degraded": result.degraded,
                    "skip_reason": result.skip_reason,
                    "rankings": result.rankings,
                    "metrics": result.metrics,
                    "latencies_ms": result.latencies_ms,
                    "build_latency_ms": result.build_latency_ms,
                    "payload_bytes": result.payload_bytes,
                    "memory_rss_bytes": result.memory_rss_bytes,
                    "memory_delta_bytes": result.memory_delta_bytes,
                    "slo": {
                        "p95_ms": result.slo.p95_ms,
                        "p99_ms": result.slo.p99_ms,
                        "p95_pass": result.slo.p95_pass,
                        "p99_pass": result.slo.p99_pass,
                        "status": result.slo.status,
                        "n_eff": result.slo.n_eff,
                        "min_samples": result.slo.min_samples,
                        "overall": result.slo.overall,
                    },
                }
            )
            pooled_latencies.extend(result.latencies_ms)
        variant_results[variant_name] = variant_reports

        first_report = variant_reports[0]
        if first_report.get("degraded"):
            status = "DEGRADED"
        elif first_report["skipped"]:
            status = "SKIP"
        else:
            aggregate = evaluate_slo(pooled_latencies)
            aggregates[variant_name] = {
                "slo": {
                    "p95_ms": aggregate.p95_ms,
                    "p99_ms": aggregate.p99_ms,
                    "p95_pass": aggregate.p95_pass,
                    "p99_pass": aggregate.p99_pass,
                    "status": aggregate.status,
                    "n_eff": aggregate.n_eff,
                    "min_samples": aggregate.min_samples,
                    "overall": aggregate.overall,
                },
                "n_eff": aggregate.n_eff,
            }
            status = aggregate.status
            if status != "PASS":
                overall_pass = False
        summary[variant_name] = status

    report = {
        "schema_version": 1,
        "seed": seed,
        "generated_at": datetime.now(UTC).isoformat(),
        "slo": {"p95_ms": SLO_P95_MS, "p99_ms": SLO_P99_MS, "min_samples": MIN_SAMPLES},
        "workload": {
            "fixture": str(fixture_rel.as_posix()),
            "fixture_sha256": _canonical_hash(fixture),
            "corpus_size": len(corpus),
            "query_count": len(queries_data),
            "repeats": repeats,
            "top_k": DEFAULT_TOP_K,
        },
        "telemetry": {
            "tokens": "unmeasured",
            "cost": "unmeasured",
            "note": "No model or provider API is invoked; token counts and cost are not measured.",
        },
        "variants": variant_results,
        "aggregates": aggregates,
        "summary": summary,
        "overall_pass": overall_pass,
        "limitations": [
            "Offline synthetic fixture; results are not a proxy for production retrieval quality.",
            "Lexical variant is a deterministic BM25 baseline; no_token_overlap queries score zero lexically.",
            "Dense variant skipped when ALLBRAIN_EMBEDDING_MODEL_PATH is unset or invalid.",
            "Hybrid without a dense encoder is DEGRADED (lexical-only), never a PASS fallback.",
            "no_memory recall metrics are n/a (None); no retrieval is performed.",
            "task_success is an offline precision@k proxy, distinct from recall@k.",
            "Latency measured in a single process; no network or model downloads involved.",
            "Memory measured as psutil RSS of the benchmark process only, per-variant baseline isolated.",
            "Nearest-rank percentiles require at least MIN_SAMPLES observations, otherwise INSUFFICIENT.",
            "Temporal scores use the freshest corpus item as their reference clock, never the wall clock; "
            "rows without a timestamp share BENCHMARK_EPOCH and are therefore equally fresh.",
            "Token counts and cost are unmeasured; no provider API is invoked.",
        ],
    }

    if output_path is not None:
        output = Path(output_path)
        if output.exists() and not force:
            raise FileExistsError(f"Output already exists and force is not set: {output}")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return report


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Offline retrieval benchmark harness for AllBrain MCP")
    parser.add_argument("--fixture", type=Path, default=_PROJECT / "benchmarks" / "holdout_cases.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=DETERMINISTIC_SEED)
    parser.add_argument("--force", action="store_true", help="Overwrite an existing output file")
    args = parser.parse_args()

    if args.repeats < 1:
        parser.error("Repeats must be a positive integer")

    report = run_benchmark(
        fixture_path=args.fixture,
        output_path=args.output,
        repeats=args.repeats,
        seed=args.seed,
        force=args.force,
    )

    print(
        json.dumps(
            {
                "output": str(args.output) if args.output else None,
                "seed": report["seed"],
                "overall_pass": report["overall_pass"],
                "summary": report["summary"],
                "slo": report["slo"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
