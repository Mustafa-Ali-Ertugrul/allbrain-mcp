from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import socket
import sys
import threading
import time
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import Any

MODEL_ID = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_REVISION = "e8f8c211226b894fcb81acc59f3b34ba3efd5f42"
HARNESS_VERSION = "2"
ROOT = Path(__file__).resolve().parents[1]


def configure_offline() -> None:
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        DO_NOT_TRACK="1",
        CUDA_VISIBLE_DEVICES="",
        TOKENIZERS_PARALLELISM="false",
    )


def ranking_metrics(rankings: list[list[str]], labels: list[set[str]]) -> dict[str, float]:
    if not rankings or len(rankings) != len(labels) or any(not label for label in labels):
        raise ValueError("Expected nonempty, equally sized rankings and nonempty relevance labels")
    top1 = recall = reciprocal = 0.0
    for ranking, relevant in zip(rankings, labels, strict=True):
        if len(ranking) != len(set(ranking)):
            raise ValueError("Rankings must not contain duplicate IDs")
        top1 += bool(ranking and ranking[0] in relevant)
        recall += len(set(ranking[:3]) & relevant) / len(relevant)
        reciprocal += next((1 / rank for rank, item in enumerate(ranking, 1) if item in relevant), 0.0)
    return {"top1": top1 / len(labels), "recall_at_3": recall / len(labels), "mrr": reciprocal / len(labels)}


def latency_summary(samples: list[float]) -> dict[str, float | int]:
    if not samples or any(not math.isfinite(value) or value < 0 for value in samples):
        raise ValueError("Expected nonnegative finite latency samples")
    ordered = sorted(samples)

    def percentile(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        lower = math.floor(position)
        upper = math.ceil(position)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)

    return {"samples": len(samples), "p50_ms": percentile(0.5), "p95_ms": percentile(0.95)}


def load_fixture(path: Path) -> dict[str, Any]:
    from allbrain.domains.memory.memory.semantic_memory import SemanticMemory

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError("Unsupported fixture schema")
    corpus, queries = data.get("corpus"), data.get("queries")
    if not isinstance(corpus, list) or not corpus or not isinstance(queries, list) or len(queries) < 20:
        raise ValueError("Fixture requires a corpus and at least 20 labeled queries")
    for rows, fields in ((corpus, ("id", "content", "language")), (queries, ("id", "text", "group"))):
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError("Fixture rows must be objects")
        if any(any(not isinstance(row.get(key), str) or not row[key].strip() for key in fields) for row in rows):
            raise ValueError("Fixture fields must be nonempty strings")
        if len({row["id"] for row in rows}) != len(rows):
            raise ValueError("Duplicate fixture IDs")
    contents = {row["id"]: row["content"] for row in corpus}
    tokenizer = SemanticMemory()
    for query in queries:
        relevant = query.get("relevant_ids")
        if (
            not isinstance(relevant, list)
            or not relevant
            or any(not isinstance(item, str) or item not in contents for item in relevant)
            or len(set(relevant)) != len(relevant)
            or query["group"] not in {"english", "turkish", "cross_language"}
            or not isinstance(query.get("no_token_overlap"), bool)
        ):
            raise ValueError("Invalid relevance labels or query metadata")
        if query["no_token_overlap"] and any(
            tokenizer.tokens(query["text"]) & tokenizer.tokens(contents[item]) for item in relevant
        ):
            raise ValueError("A no-token-overlap query shares tokens with its relevant memory")
    return data


def make_retriever(corpus: list[dict[str, str]], *, encoder: Any = None) -> Any:
    from allbrain.domains.memory.memory.memory_retriever import MemoryRetriever
    from allbrain.domains.memory.memory.semantic_memory import SemanticMemory

    semantic = SemanticMemory()
    items = [
        semantic.make_item(id=row["id"], content=row["content"], tags={"kind": "workflow"}) for row in corpus
    ]
    return MemoryRetriever(items, encoder=encoder)


def retrieve_ids(retriever: Any, query: str, top_k: int) -> list[str]:
    return [str(result["id"]) for result in retriever.retrieve_similar_workflows(query, top_k=top_k)]


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def model_manifest(model_path: Path) -> dict[str, Any]:
    root = model_path.resolve()
    files = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root)
        if ".cache" in relative.parts or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError("Model asset resolves outside local model directory")
        files.append({"path": relative.as_posix(), "bytes": path.stat().st_size, "sha256": file_hash(path)})
    if not any(entry["path"].endswith((".safetensors", ".bin")) for entry in files):
        raise ValueError("No local model weights found")
    return {
        "root": str(root), "files": files, "manifest_sha256": canonical_hash(files),
        "canonicalization": "SHA256 of UTF-8 json.dumps(files, sort_keys=True, ensure_ascii=False); sorted POSIX paths",
        "scope": "all local model files, including inference configs/tokenizers/pooling; excludes .cache directories",
    }


def imported_sources(checkout: Path = ROOT) -> dict[str, Any]:
    source_root = (checkout / "src").resolve()
    modules = {}
    for role, name in {
        "retriever": "allbrain.domains.memory.memory.memory_retriever",
        "encoder": "allbrain.domains.memory.memory.dense",
        "lexical": "allbrain.domains.memory.memory.semantic_memory",
    }.items():
        module = import_module(name)
        if not module.__file__:
            raise ValueError(f"Imported module has no source file: {name}")
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(source_root):
            raise ValueError(f"Imported module outside checkout src: {name}: {path}")
        modules[role] = {"module": name, "path": str(path), "sha256": file_hash(path)}
    return {
        "root": str(checkout.resolve()), "harness_path": str(Path(__file__).resolve()),
        "harness_sha256": file_hash(Path(__file__)), "modules": modules,
    }


def operator_attestations() -> dict[str, Any]:
    return {
        "basis": "operator/session attestations, not audited counters or mechanically enforced history",
        "original_measurement_runs": 1,
        "fixture_frozen_before_original_measurement": True,
        "fixture_quality_tuning_runs": 0,
    }


def provenance_attestation(args: argparse.Namespace, original_path: Path) -> dict[str, Any]:
    configure_offline()
    original_bytes = original_path.read_bytes()
    original = json.loads(original_bytes)
    sources = imported_sources()
    assets = model_manifest(args.model_path)
    current_assets = {entry["path"]: entry for entry in assets["files"]}
    fixture = load_fixture(args.fixture)
    return {
        "schema_version": 1, "harness_version": HARNESS_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "capture_kind": "post_run_attestation_not_original_capture", "measurement_rerun": False,
        "limitations": "Current bytes/import paths only; cannot establish original tokenizer/config bytes or imports. "
        "Original documented PYTHONPATH was independently verified by reviewer; metrics remain valid.",
        "original_report": {
            "path": str(original_path.resolve()), "bytes": len(original_bytes),
            "sha256": hashlib.sha256(original_bytes).hexdigest(),
        },
        "operator_attestations": operator_attestations(),
        "model_assets": assets, "source": sources,
        "model_revision": {"id": MODEL_ID, "revision": MODEL_REVISION, "basis": "operator-confirmed download pin"},
        "fixture": {
            "path": str(args.fixture.resolve()), "sha256": file_hash(args.fixture),
            "corpus_sha256": canonical_hash(fixture["corpus"]), "queries_sha256": canonical_hash(fixture["queries"]),
        },
        "comparison_to_original": {
            "weights": {
                item["path"]: current_assets.get(item["path"], {}).get("sha256") == item["sha256"]
                for item in original.get("model", {}).get("weights", [])
            },
            "source": {
                role: entry["sha256"] == original.get("source", {}).get(f"{role}_sha256")
                for role, entry in sources["modules"].items()
            },
            "fixture_sha256_matches": file_hash(args.fixture) == original.get("workload", {}).get("fixture_sha256"),
        },
    }


class RssMonitor:
    def __init__(self) -> None:
        import psutil

        self.process = psutil.Process()
        self.baseline = self.process.memory_info().rss
        self.sampled_peak = self.baseline
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self) -> None:
        while not self.stop.wait(0.01):
            self.sampled_peak = max(self.sampled_peak, self.process.memory_info().rss)

    def __enter__(self) -> RssMonitor:
        self.thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop.set()
        self.thread.join()

    def snapshot(self) -> dict[str, int | None]:
        info = self.process.memory_info()
        self.sampled_peak = max(self.sampled_peak, info.rss)
        return {
            "rss_bytes": info.rss,
            "sampled_peak_rss_bytes": self.sampled_peak,
            "os_process_lifetime_peak_rss_bytes": getattr(info, "peak_wset", None),
        }


def evaluate(retriever: Any, fixture: dict[str, Any], repeats: int) -> dict[str, Any]:
    corpus_size = len(fixture["corpus"])
    queries = fixture["queries"]
    start = time.perf_counter()
    retrieve_ids(retriever, queries[0]["text"], corpus_size)
    warmup_ms = (time.perf_counter() - start) * 1000
    rankings: list[list[str]] = []
    latencies = []
    for repetition in range(repeats):
        for index, query in enumerate(queries):
            start = time.perf_counter()
            ranking = retrieve_ids(retriever, query["text"], corpus_size)
            latencies.append((time.perf_counter() - start) * 1000)
            if repetition == 0:
                rankings.append(ranking)
            elif ranking != rankings[index]:
                raise RuntimeError("Ranking changed across repeated measurements")
    groups = {"all": list(range(len(queries)))}
    groups.update(
        {
            group: [i for i, query in enumerate(queries) if query["group"] == group]
            for group in sorted({query["group"] for query in queries})
        }
    )
    groups["no_token_overlap"] = [i for i, query in enumerate(queries) if query["no_token_overlap"]]
    metrics = {
        group: ranking_metrics([rankings[i] for i in indices], [set(queries[i]["relevant_ids"]) for i in indices])
        for group, indices in groups.items()
        if indices
    }
    return {
        "metrics": metrics,
        "first_retrieval_ms": warmup_ms,
        "warm_retrieval": {**latency_summary(latencies), "raw_ms": latencies},
        "per_query": [
            {"id": query["id"], "relevant_ids": query["relevant_ids"], "ranking": ranking}
            for query, ranking in zip(queries, rankings, strict=True)
        ],
    }


def _deny_network(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("Network access forbidden during local-only benchmark")


def run(args: argparse.Namespace) -> dict[str, Any]:
    configure_offline()
    socket.create_connection = _deny_network
    socket.socket.connect = _deny_network
    socket.socket.connect_ex = _deny_network
    import psutil

    sources = imported_sources()
    assets = model_manifest(args.model_path)
    with RssMonitor() as memory:
        fixture = load_fixture(args.fixture)
        before_load = memory.snapshot()
        start = time.perf_counter()
        from allbrain.domains.memory.memory.dense import LocalSentenceEncoder

        encoder = LocalSentenceEncoder(str(args.model_path.resolve()))
        model_load_ms = (time.perf_counter() - start) * 1000
        after_load = memory.snapshot()
        dense = evaluate(make_retriever(fixture["corpus"], encoder=encoder), fixture, args.repeats)
        after_dense = memory.snapshot()
        lexical = evaluate(make_retriever(fixture["corpus"]), fixture, args.repeats)
        after_lexical = memory.snapshot()
        weights = [entry for entry in assets["files"] if entry["path"].endswith((".safetensors", ".bin"))]
        import torch

        report = {
            "schema_version": 1,
            "harness_version": HARNESS_VERSION,
            "created_at": datetime.now(UTC).isoformat(),
            "scope": fixture["description"],
            "policy": {
                "device": "cpu", "local_only": True, "trust_remote_code": False,
                "max_retries": 0, "network_connect_blocked": True,
                "HF_HUB_OFFLINE": os.environ["HF_HUB_OFFLINE"],
            },
            "operator_attestations": operator_attestations(),
            "model": {
                "id": MODEL_ID, "revision": MODEL_REVISION,
                "revision_provenance": "operator-supplied download pin; weight SHA256 identifies local bytes",
                "path": str(args.model_path.resolve()), "weights": weights, "assets": assets,
            },
            "versions": {
                "python": sys.version,
                **{
                    package: importlib.metadata.version(package)
                    for package in (
                        "sentence-transformers", "torch", "transformers", "huggingface-hub",
                        "numpy", "psutil", "allbrain-agent-runtime",
                    )
                },
            },
            "source": sources,
            "machine": {
                "platform": platform.platform(), "cpu": platform.processor(),
                "logical_cpus": psutil.cpu_count(), "physical_cpus": psutil.cpu_count(logical=False),
                "torch_threads": torch.get_num_threads(), "total_ram_bytes": psutil.virtual_memory().total,
            },
            "workload": {
                "fixture_sha256": file_hash(args.fixture), "corpus_sha256": canonical_hash(fixture["corpus"]),
                "queries_sha256": canonical_hash(fixture["queries"]), "corpus_size": len(fixture["corpus"]),
                "query_count": len(fixture["queries"]), "repeats": args.repeats,
                "batch_size": len(fixture["corpus"]) + 1,
                "retriever": "MemoryRetriever.retrieve_similar_workflows", "corpus_embedding_cache": False,
                "order": "dense then lexical; fixed query order", "top_k": len(fixture["corpus"]),
            },
            "cold": {
                "model_load_ms": model_load_ms,
                "definition": "fresh process including lazy imports and model constructor; OS file cache not cleared",
            },
            "memory": {
                "measurement": "psutil RSS sampled every 10ms; Windows peak_wset when available; one shared process",
                "baseline_rss_bytes": memory.baseline, "before_model_load": before_load,
                "after_model_load": after_load, "after_dense": after_dense,
                "after_lexical": after_lexical, "final": memory.snapshot(),
            },
            "dense": dense,
            "lexical": lexical,
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Offline, synthetic multilingual memory benchmark; never reads live memory"
    )
    parser.add_argument("--fixture", type=Path, default=ROOT / "benchmarks/semantic-memory-cases.json")
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--attest-report", type=Path, help="Post-run provenance only; never loads model or runs retrieval"
    )
    args = parser.parse_args()
    if args.repeats < 1 or not args.model_path.is_dir():
        parser.error("Positive repeats and an existing local model directory required")
    if args.output.exists():
        parser.error("Refusing to overwrite an established report; choose a different output")
    if args.attest_report is not None:
        report = provenance_attestation(args, args.attest_report)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        print(json.dumps({"output": str(args.output), "capture_kind": report["capture_kind"],
                          "original_report": report["original_report"],
                          "manifest_sha256": report["model_assets"]["manifest_sha256"],
                          "asset_count": len(report["model_assets"]["files"]),
                          "comparison_to_original": report["comparison_to_original"]}, indent=2))
        return
    report = run(args)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps({
        "output": str(args.output), "cold": report["cold"],
        "dense": report["dense"]["metrics"], "lexical": report["lexical"]["metrics"],
        "dense_warm": {
            key: value for key, value in report["dense"]["warm_retrieval"].items() if key != "raw_ms"
        },
        "lexical_warm": {
            key: value for key, value in report["lexical"]["warm_retrieval"].items() if key != "raw_ms"
        },
        "memory": report["memory"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
