from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "semantic_memory_benchmark", ROOT / "scripts/semantic_memory_benchmark.py"
)
assert SPEC is not None and SPEC.loader is not None
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


@pytest.fixture(autouse=True)
def restore_environment(monkeypatch):
    for key in (
        "HF_HUB_OFFLINE",
        "TRANSFORMERS_OFFLINE",
        "HF_HUB_DISABLE_TELEMETRY",
        "DO_NOT_TRACK",
        "CUDA_VISIBLE_DEVICES",
        "TOKENIZERS_PARALLELISM",
    ):
        if key in os.environ:
            monkeypatch.setenv(key, os.environ[key])
        else:
            monkeypatch.delenv(key, raising=False)


def test_metrics_include_misses_and_multiple_relevant_items():
    result = benchmark.ranking_metrics(
        [["a", "b", "c", "d"], ["x", "b", "c", "a"], []],
        [{"a", "d"}, {"a"}, {"z"}],
    )
    assert result["top1"] == pytest.approx(1 / 3)
    assert result["recall_at_3"] == pytest.approx(1 / 6)
    assert result["mrr"] == pytest.approx(1.25 / 3)


@pytest.mark.parametrize("rankings,labels", [([], []), ([["a"]], []), ([["a"]], [set()])])
def test_metrics_reject_invalid_inputs(rankings, labels):
    with pytest.raises(ValueError):
        benchmark.ranking_metrics(rankings, labels)


def test_latency_percentiles_use_linear_interpolation():
    assert benchmark.latency_summary([1, 2, 3, 4])["p50_ms"] == 2.5
    assert benchmark.latency_summary([1, 2, 3, 4])["p95_ms"] == pytest.approx(3.85)
    assert benchmark.latency_summary([7])["p95_ms"] == 7
    with pytest.raises(ValueError):
        benchmark.latency_summary([])


def test_fixture_covers_languages_and_zero_overlap():
    fixture = benchmark.load_fixture(ROOT / "benchmarks/semantic-memory-cases.json")
    assert len(fixture["queries"]) >= 20
    assert {query["group"] for query in fixture["queries"]} == {"english", "turkish", "cross_language"}
    assert sum(query["no_token_overlap"] for query in fixture["queries"]) >= 6


@pytest.mark.parametrize("mutation", ["duplicate", "unknown", "empty", "too_small", "false_overlap"])
def test_parser_rejects_invalid_fixture(tmp_path, mutation):
    fixture = json.loads((ROOT / "benchmarks/semantic-memory-cases.json").read_text(encoding="utf-8"))
    fixture = copy.deepcopy(fixture)
    if mutation == "duplicate":
        fixture["corpus"][1]["id"] = fixture["corpus"][0]["id"]
    elif mutation == "unknown":
        fixture["queries"][0]["relevant_ids"] = ["missing"]
    elif mutation == "empty":
        fixture["queries"][0]["text"] = " "
    elif mutation == "too_small":
        fixture["queries"] = fixture["queries"][:2]
    else:
        query = fixture["queries"][0]
        query["no_token_overlap"] = True
        query["text"] = fixture["corpus"][0]["content"]
        query["relevant_ids"] = [fixture["corpus"][0]["id"]]
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fixture), encoding="utf-8")
    with pytest.raises(ValueError):
        benchmark.load_fixture(path)


class FakeEncoder:
    def __init__(self):
        self.calls = []

    def encode(self, texts):
        self.calls.append(texts)
        return [[1.0, 0.0] if "credential" in text else [0.0, 1.0] for text in texts]


def test_adapter_uses_real_memory_retriever_with_fake_encoder():
    corpus = [
        {"id": "credentials", "content": "credential renewal", "language": "en"},
        {"id": "cache", "content": "cache eviction", "language": "en"},
    ]
    encoder = FakeEncoder()
    dense = benchmark.make_retriever(corpus, encoder=encoder)
    lexical = benchmark.make_retriever(corpus)
    assert benchmark.retrieve_ids(dense, "credential expiry", 2)[0] == "credentials"
    assert encoder.calls == [["credential expiry", "credential renewal", "cache eviction"]]
    assert benchmark.retrieve_ids(lexical, "credential expiry", 2) == ["credentials"]
    assert benchmark.retrieve_ids(lexical, "unrelated", 2) == []


def test_offline_environment_overrides_online_settings(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    benchmark.configure_offline()
    assert os.environ["HF_HUB_OFFLINE"] == "1"
    assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_repeated_evaluation_has_full_mrr_and_latency_samples():
    fixture = benchmark.load_fixture(ROOT / "benchmarks/semantic-memory-cases.json")
    result = benchmark.evaluate(benchmark.make_retriever(fixture["corpus"]), fixture, 2)
    assert result["warm_retrieval"]["samples"] == 48
    assert len(result["per_query"]) == 24
    assert result["metrics"]["no_token_overlap"]["top1"] == 0
    assert result["metrics"]["all"]["recall_at_3"] <= 1


def test_duplicate_ranking_is_invalid():
    with pytest.raises(ValueError):
        benchmark.ranking_metrics([["a", "a"]], [{"a"}])


@pytest.mark.parametrize("samples", [[-1], [float("nan")], [float("inf")]])
def test_latency_rejects_invalid_numbers(samples):
    with pytest.raises(ValueError):
        benchmark.latency_summary(samples)


def test_run_emits_metadata_and_measured_memory_with_fake_model(tmp_path, monkeypatch):
    import socket

    from allbrain.domains.memory.memory import dense

    monkeypatch.setattr(socket, "create_connection", socket.create_connection)
    monkeypatch.setattr(socket.socket, "connect", socket.socket.connect)
    monkeypatch.setattr(socket.socket, "connect_ex", socket.socket.connect_ex)
    monkeypatch.setattr(dense, "LocalSentenceEncoder", lambda path: FakeEncoder())
    monkeypatch.setattr(benchmark.importlib.metadata, "version", lambda package: "test-version")
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(get_num_threads=lambda: 1))
    weights = tmp_path / "model.safetensors"
    weights.write_bytes(b"synthetic-test-weights-not-a-real-model")
    args = argparse.Namespace(fixture=ROOT / "benchmarks/semantic-memory-cases.json", model_path=tmp_path, repeats=1)
    report = benchmark.run(args)
    assert report["model"]["weights"][0]["sha256"] == benchmark.file_hash(weights)
    assert report["model"]["revision"] == benchmark.MODEL_REVISION
    assert report["workload"]["corpus_size"] == 24
    assert report["workload"]["batch_size"] == 25
    assert report["memory"]["after_dense"]["rss_bytes"] > 0
    assert report["memory"]["final"]["sampled_peak_rss_bytes"] >= report["memory"]["baseline_rss_bytes"]
    assert report["cold"]["model_load_ms"] >= 0
    assert report["policy"]["max_retries"] <= 2
    assert report["dense"]["warm_retrieval"]["samples"] == 24
    assert report["workload"]["queries_sha256"] == benchmark.canonical_hash(
        benchmark.load_fixture(args.fixture)["queries"]
    )
    with pytest.raises(RuntimeError, match="Network access forbidden"):
        socket.create_connection(("example.invalid", 443))


def test_main_writes_once_and_refuses_existing_report(tmp_path, monkeypatch, capsys):
    report = {
        "cold": {},
        "dense": {"metrics": {}, "warm_retrieval": {}},
        "lexical": {"metrics": {}, "warm_retrieval": {}},
        "memory": {},
    }
    output = tmp_path / "report.json"
    monkeypatch.setattr(benchmark, "run", lambda args: report)
    monkeypatch.setattr(
        sys, "argv", ["semantic_memory_benchmark.py", "--model-path", str(tmp_path), "--output", str(output)]
    )
    benchmark.main()
    assert json.loads(output.read_text(encoding="utf-8")) == report
    assert json.loads(capsys.readouterr().out)["output"] == str(output)
    with pytest.raises(SystemExit) as error:
        benchmark.main()
    assert error.value.code == 2
    assert json.loads(output.read_text(encoding="utf-8")) == report


def test_main_rejects_invalid_repeats(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "semantic_memory_benchmark.py",
            "--model-path",
            str(tmp_path),
            "--output",
            str(tmp_path / "report.json"),
            "--repeats",
            "0",
        ],
    )
    with pytest.raises(SystemExit) as error:
        benchmark.main()
    assert error.value.code == 2


def test_model_manifest_covers_configs_tokenizer_pooling_and_excludes_cache(tmp_path):
    for name in ("model.safetensors", "config.json", "tokenizer.json", "modules.json", "1_Pooling/config.json"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    cache = tmp_path / ".cache/huggingface/download/metadata"
    cache.parent.mkdir(parents=True)
    cache.write_text("download metadata", encoding="utf-8")
    first = benchmark.model_manifest(tmp_path)
    assert [entry["path"] for entry in first["files"]] == sorted(
        ["model.safetensors", "config.json", "tokenizer.json", "modules.json", "1_Pooling/config.json"]
    )
    assert first["manifest_sha256"] == benchmark.canonical_hash(first["files"])
    cache.write_text("changed metadata", encoding="utf-8")
    assert benchmark.model_manifest(tmp_path) == first
    (tmp_path / "tokenizer.json").write_text("different tokenizer", encoding="utf-8")
    assert benchmark.model_manifest(tmp_path)["manifest_sha256"] != first["manifest_sha256"]


def test_imported_sources_hash_actual_imported_file_not_expected_path(tmp_path, monkeypatch):
    module_file = tmp_path / "src/actual_module.py"
    module_file.parent.mkdir()
    module_file.write_text("actual imported source", encoding="utf-8")
    monkeypatch.setattr(benchmark, "import_module", lambda name: SimpleNamespace(__file__=str(module_file)))
    sources = benchmark.imported_sources(tmp_path)
    assert all(entry["path"] == str(module_file.resolve()) for entry in sources["modules"].values())
    assert all(entry["sha256"] == benchmark.file_hash(module_file) for entry in sources["modules"].values())
    with pytest.raises(ValueError, match="outside checkout"):
        benchmark.imported_sources(tmp_path / "different-checkout")


def test_supplementary_attestation_preserves_report_and_never_loads_model(tmp_path, monkeypatch, capsys):
    from allbrain.domains.memory.memory import dense

    def forbidden(*args, **kwargs):
        raise AssertionError("Attestation must not load model or run retrieval")

    monkeypatch.setattr(dense, "LocalSentenceEncoder", forbidden)
    monkeypatch.setattr(benchmark, "run", forbidden)
    monkeypatch.setattr(benchmark, "evaluate", forbidden)
    model = tmp_path / "model"
    model.mkdir()
    (model / "model.safetensors").write_bytes(b"weights")
    (model / "tokenizer.json").write_text("{}", encoding="utf-8")
    original = tmp_path / "original.json"
    original.write_text(json.dumps({"model": {"weights": []}, "source": {}, "workload": {}}), encoding="utf-8")
    original_bytes = original.read_bytes()
    args = argparse.Namespace(model_path=model, fixture=ROOT / "benchmarks/semantic-memory-cases.json")
    attestation = benchmark.provenance_attestation(args, original)
    assert original.read_bytes() == original_bytes
    assert attestation["capture_kind"] == "post_run_attestation_not_original_capture"
    assert attestation["original_report"]["sha256"] == benchmark.file_hash(original)
    assert attestation["measurement_rerun"] is False
    assert "operator_attestations" in attestation
    assert len(attestation["model_assets"]["files"]) == 2
    output = tmp_path / "supplement.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "semantic_memory_benchmark.py",
            "--model-path",
            str(model),
            "--output",
            str(output),
            "--attest-report",
            str(original),
        ],
    )
    benchmark.main()
    assert json.loads(output.read_text(encoding="utf-8"))["measurement_rerun"] is False
    assert json.loads(capsys.readouterr().out)["asset_count"] == 2
    assert original.read_bytes() == original_bytes
