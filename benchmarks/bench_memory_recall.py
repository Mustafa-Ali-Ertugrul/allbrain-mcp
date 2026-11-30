"""Read-only memory recall benchmark for AllBrain MCP.

Usage:
    python -m benchmarks.bench_memory_recall [--db PATH] [--output PATH]

The benchmark copies the live database through SQLite's backup API, runs the
primary, secondary cross-project, and all-projects suites, and reports retrieval
quality, outcome coverage, duplicates, latency, and response size. It opens the
source read-only and never issues writes against it.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROJECT = Path(__file__).resolve().parent.parent
_SRC = _PROJECT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

PRIMARY_CASES: list[tuple[int | None, str, str]] = [
    (None, "allbrain:agent-writeback-rules", "agents write back to AllBrain"),
    (None, "allbrain:heartbeat-sleep-stale", "live sessions stale after sleep"),
    (None, "allbrain:resume-next-step", "resume next step trustworthy"),
    (None, "allbrain:mid-task-handoff-rules", "agents hand off unfinished work"),
    (None, "allbrain:per-project-binding", "each repository own AllBrain project"),
    (None, "allbrain:bind-git-root", "bind repo subfolder git root"),
    (None, "allbrain:cross-project-memory", "search memory across all projects"),
    (None, "AllBrain MCP:nightly-stress-fail", "Nightly Stress jobs fail"),
]

SECONDARY_CASES: list[tuple[int | None, str, str]] = [
    (6, "bist_bot:stop-exit-delik", "stop degince cikmayan pozisyon"),
    (6, "bist_bot:missed-session-reconcile", "bilgisayar kapaliyken kacirilan seanslar"),
    (6, "bist_bot:tracker-fixes-uptime", "signal_outcomes.csv yanlis STOP etiketleri"),
    (6, "bist_bot:loss-attribution", "zararlar bot metriklerinden mi dis etkenlerden mi"),
    (8, "guvenli-arama:kisa-kod-daraltma", "kisa kod kuralini daralt"),
    (8, "guvenli-arama:adim3-test-izolasyonu", "/tmp yollarini tmp_path cevir"),
    (8, "guvenli-arama:pol-tr-izinli-alan-adi", ".pol.tr izinli alan adi elle dogrulama"),
    (8, "guvenli-arama:adim-4-gemini-talimat", "Gemini veri toplama talimati taslagi"),
    (7, "Ali:opencode-codecraft-provider", "CodeCraft API provider opencode.json"),
    (7, "Ali:cv-hr-review", "CV IK gozuyle degerlendirme"),
]

ALL_PROJECT_CASES: list[tuple[str, str]] = [
    ("GuvenliArama:spike-call-screening", "CallScreeningSpikeService spike_calls"),
]

NEGATIVE_CASES = [
    "zzq xvv unrelated-token-947",
    "quantum entanglement zucchini",
    "!!!",
]


def _readonly_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


def copy_database(source: Path, destination: Path) -> None:
    source_connection = sqlite3.connect(_readonly_uri(source), uri=True)
    try:
        destination_connection = sqlite3.connect(destination)
        try:
            source_connection.backup(destination_connection)
        finally:
            destination_connection.close()
    finally:
        source_connection.close()


def load_project_paths(database: Path) -> dict[int, str]:
    connection = sqlite3.connect(_readonly_uri(database), uri=True)
    try:
        rows = connection.execute("select id, canonical_project_path from project order by id").fetchall()
    finally:
        connection.close()
    return {int(row[0]): str(row[1]) for row in rows}


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, round((len(ordered) - 1) * fraction))
    return round(ordered[index], 3)


def strip_embeddings(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: strip_embeddings(item) for key, item in value.items() if key != "embedding"}
    if isinstance(value, list):
        return [strip_embeddings(item) for item in value]
    return value


def serialized_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def make_context(repository: Any, project_path: str) -> Any:
    from allbrain.server import BrainContext

    session = repository.create_session(project_path, "memory-benchmark")
    return BrainContext(
        repository=repository,
        project_path=project_path,
        active_session=session,
        agent_name="memory-benchmark",
        auto_snapshot_threshold=1_000_000,
        central_audit_enabled=True,
    )


def run_query(context: Any, query: str, *, top_k: int = 5, all_projects: bool = False) -> tuple[Any, float]:
    from allbrain.server.tools.memory import retrieve_memory_impl

    started = time.perf_counter()
    result = retrieve_memory_impl(context, query=query, top_k=top_k, all_projects=all_projects)
    elapsed = (time.perf_counter() - started) * 1000
    if not result.ok:
        raise RuntimeError(f"retrieval failed for {query!r}: {result.error}")
    return result, elapsed


def collect_index(context: Any) -> tuple[list[Any], list[Any]]:
    from allbrain.domains.memory.memory import MemoryBuilder

    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=5000, exclude_unsafe_summaries=True
    )
    return events, MemoryBuilder().build(events)


def run_suite(
    cases: list[tuple[int | None, str, str]],
    contexts: dict[str, Any],
    project_paths: dict[int, str],
    default_project_path: str,
) -> dict[str, Any]:
    from allbrain.domains.memory.memory.memory_builder import _OUTCOME_FIELDS

    signal_fields = tuple(field for field in _OUTCOME_FIELDS if field != "open_issues")
    case_results: list[dict[str, Any]] = []
    latencies: list[float] = []
    for project_id, task_id, query in cases:
        project_path = default_project_path if project_id is None else project_paths[project_id]
        context = contexts[project_path]
        expected = f"workflow:{task_id}"
        first_result, first_latency = run_query(context, query)
        latencies.append(first_latency)
        for _ in range(2):
            _, latency = run_query(context, query)
            latencies.append(latency)
        workflows = first_result.data["similar_workflows"]
        ids = [item["id"] for item in workflows]
        rank = ids.index(expected) + 1 if expected in ids else None
        case_results.append(
            {
                "project_path": project_path,
                "query": query,
                "expected_id": expected,
                "rank": rank,
                "returned_ids": ids,
                "duplicate_returned_ids": sorted(item for item, count in Counter(ids).items() if count > 1),
                "latency_ms": round(first_latency, 3),
                "response_bytes": serialized_size(first_result.data),
                "response_bytes_without_embeddings": serialized_size(strip_embeddings(first_result.data)),
                "outcome_hints": first_result.data.get("outcome_hints", []),
            }
        )

    index_by_path: dict[str, dict[str, Any]] = {}
    for path in dict.fromkeys(case["project_path"] for case in case_results):
        events, items = collect_index(contexts[path])
        item_ids = [item.id for item in items]
        duplicates = sorted(item for item, count in Counter(item_ids).items() if count > 1)
        summary_counts = Counter(
            str(event.payload.get("session_id") or event.session_id)
            for event in events
            if event.type == "session_summary"
        )
        index_by_path[path] = {
            "events": events,
            "items": items,
            "items_by_id": {item.id: item for item in items},
            "duplicate_ids": duplicates,
            "raw_session_summaries": sum(summary_counts.values()),
            "raw_duplicate_summary_pairs": sum(count - 1 for count in summary_counts.values() if count > 1),
        }

    outcome_coverage: list[dict[str, Any]] = []
    for case in case_results:
        path = case["project_path"]
        item = index_by_path[path]["items_by_id"].get(case["expected_id"])
        tags = item.tags if item else {}
        outcome_fields = [field for field in tags.get("outcome_fields", "").split(",") if field]
        present_signal_fields = [field for field in signal_fields if field in outcome_fields]
        outcome_coverage.append(
            {
                "project_path": path,
                "id": case["expected_id"],
                "indexed": item is not None,
                "outcome_fields": outcome_fields,
                "signal_fields": present_signal_fields,
                "has_open_issues": "open_issues" in outcome_fields,
                "has_done": tags.get("has_done") == "true",
            }
        )

    reciprocal_ranks = [1 / case["rank"] for case in case_results if case["rank"] is not None]
    total_bytes = sum(case["response_bytes"] for case in case_results)
    without_embeddings = sum(case["response_bytes_without_embeddings"] for case in case_results)
    duplicate_memory_ids = [
        {"project_path": path, "id": item_id}
        for path, index in index_by_path.items()
        for item_id in index["duplicate_ids"]
    ]
    return {
        "case_results": case_results,
        "metrics": {
            "real_task_count": len(case_results),
            "hit_at_1": round(sum(case["rank"] == 1 for case in case_results) / len(case_results), 4),
            "hit_at_5": round(sum(case["rank"] is not None for case in case_results) / len(case_results), 4),
            "mrr": round(sum(reciprocal_ranks) / len(case_results), 4),
            "queries_with_duplicate_results": sum(bool(case["duplicate_returned_ids"]) for case in case_results),
            "duplicate_memory_ids_in_index": len(duplicate_memory_ids),
            "raw_session_summaries": sum(index["raw_session_summaries"] for index in index_by_path.values()),
            "raw_duplicate_summary_pairs": sum(
                index["raw_duplicate_summary_pairs"] for index in index_by_path.values()
            ),
            "latency_p50_ms": percentile(latencies, 0.5),
            "latency_p95_ms": percentile(latencies, 0.95),
            "latency_sample_count": len(latencies),
            "first_case_latency_ms": case_results[0]["latency_ms"],
            "mean_response_bytes": round(statistics.mean(case["response_bytes"] for case in case_results), 1),
            "embedding_share_of_response_bytes": round(1 - without_embeddings / total_bytes, 4) if total_bytes else 0,
            "expected_items_indexed": sum(case["indexed"] for case in outcome_coverage),
            "expected_items_with_any_outcome": sum(bool(case["signal_fields"]) for case in outcome_coverage),
            "expected_items_with_summary": sum("summary" in case["signal_fields"] for case in outcome_coverage),
            "expected_items_with_solution": sum("solution" in case["signal_fields"] for case in outcome_coverage),
            "expected_items_with_verification": sum(
                "verification" in case["signal_fields"] for case in outcome_coverage
            ),
            "expected_items_with_open_issues": sum(case["has_open_issues"] for case in outcome_coverage),
            "expected_items_with_done": sum(case["has_done"] for case in outcome_coverage),
            "expected_items_without_outcome": sum(not case["signal_fields"] for case in outcome_coverage),
            "cases_with_outcome_hints": sum(bool(case["outcome_hints"]) for case in case_results),
            "total_outcome_hints": sum(len(case["outcome_hints"]) for case in case_results),
        },
        "index": {
            "visible_events": sum(len(index["events"]) for index in index_by_path.values()),
            "project_event_counts": {path: len(index["events"]) for path, index in index_by_path.items()},
            "memory_items": sum(len(index["items"]) for index in index_by_path.values()),
            "items_by_kind": dict(
                sorted(
                    Counter(
                        item.tags.get("kind", "unknown") for index in index_by_path.values() for item in index["items"]
                    ).items()
                )
            ),
            "duplicate_memory_ids": duplicate_memory_ids,
        },
        "outcome_coverage": outcome_coverage,
    }


def run_all_projects_suite(context: Any, cases: list[tuple[str, str]]) -> dict[str, Any]:
    case_results: list[dict[str, Any]] = []
    latencies: list[float] = []
    for task_id, query in cases:
        first_result, first_latency = run_query(context, query, all_projects=True)
        latencies.append(first_latency)
        workflows = first_result.data["similar_workflows"]
        ids = [item["id"] for item in workflows]
        matching = [item for item in workflows if item.get("tags", {}).get("task_id") == task_id]
        rank = next(
            (index + 1 for index, item in enumerate(workflows) if item.get("tags", {}).get("task_id") == task_id), None
        )
        case_results.append(
            {
                "query": query,
                "expected_task_id": task_id,
                "rank": rank,
                "returned_ids": ids,
                "matching_projects": [item.get("tags", {}).get("project") for item in matching],
                "duplicate_returned_ids": sorted(item for item, count in Counter(ids).items() if count > 1),
                "latency_ms": round(first_latency, 3),
                "response_bytes": serialized_size(first_result.data),
                "outcome_hints": first_result.data.get("outcome_hints", []),
            }
        )
    reciprocal_ranks = [1 / case["rank"] for case in case_results if case["rank"] is not None]
    return {
        "case_results": case_results,
        "metrics": {
            "real_task_count": len(case_results),
            "hit_at_1": round(sum(case["rank"] == 1 for case in case_results) / len(case_results), 4),
            "hit_at_5": round(sum(case["rank"] is not None for case in case_results) / len(case_results), 4),
            "mrr": round(sum(reciprocal_ranks) / len(case_results), 4),
            "queries_with_duplicate_results": sum(bool(case["duplicate_returned_ids"]) for case in case_results),
            "latency_p50_ms": percentile(latencies, 0.5),
            "latency_p95_ms": percentile(latencies, 0.95),
            "latency_sample_count": len(latencies),
            "mean_response_bytes": round(statistics.mean(case["response_bytes"] for case in case_results), 1),
            "cases_with_outcome_hints": sum(bool(case["outcome_hints"]) for case in case_results),
            "total_outcome_hints": sum(len(case["outcome_hints"]) for case in case_results),
        },
    }


def profile_pipeline(context: Any, query: str, *, top_k: int = 5) -> dict[str, Any]:
    from allbrain.domains.memory.memory import MemoryBuilder, MemoryRetriever

    started = time.perf_counter()
    events = context.repository.list_visible_events(
        project_path=context.project_path, limit=5000, exclude_unsafe_summaries=True
    )
    after_read = time.perf_counter()
    items = MemoryBuilder().build(events)
    after_build = time.perf_counter()
    retriever = MemoryRetriever(items)
    result = {
        "similar_workflows": retriever.retrieve_similar_workflows(query, top_k=top_k),
        "failure_patterns": retriever.retrieve_failure_patterns(query, top_k=top_k),
    }
    after_rank = time.perf_counter()
    serialized_size(result)
    after_serialize = time.perf_counter()
    return {
        "db_read_ms": round((after_read - started) * 1000, 3),
        "build_ms": round((after_build - after_read) * 1000, 3),
        "rank_ms": round((after_rank - after_build) * 1000, 3),
        "serialize_ms": round((after_serialize - after_rank) * 1000, 3),
        "total_ms": round((after_serialize - started) * 1000, 3),
        "event_count": len(events),
        "item_count": len(items),
    }


def profile_suite(
    cases: list[tuple[int | None, str, str]],
    contexts: dict[str, Any],
    project_paths: dict[int, str],
    default_project_path: str,
) -> dict[str, Any]:
    profiles = []
    for project_id, task_id, query in cases:
        project_path = default_project_path if project_id is None else project_paths[project_id]
        profile = profile_pipeline(contexts[project_path], query)
        profile.update({"project_path": project_path, "query": query, "expected_id": f"workflow:{task_id}"})
        profiles.append(profile)
    phase_keys = ("db_read_ms", "build_ms", "rank_ms", "serialize_ms", "total_ms")
    return {
        "profiles": profiles,
        "p50_ms": {key: percentile([profile[key] for profile in profiles], 0.5) for key in phase_keys},
        "p95_ms": {key: percentile([profile[key] for profile in profiles], 0.95) for key in phase_keys},
    }


def evaluate(repository: Any, project_paths: dict[int, str], default_project_path: str) -> dict[str, Any]:
    used_paths = [default_project_path]
    used_paths.extend(project_paths[project_id] for project_id, _, _ in SECONDARY_CASES if project_id is not None)
    contexts = {path: make_context(repository, path) for path in dict.fromkeys(used_paths)}

    primary = run_suite(PRIMARY_CASES, contexts, project_paths, default_project_path)
    secondary = run_suite(SECONDARY_CASES, contexts, project_paths, default_project_path)
    primary_context = contexts[default_project_path]
    all_projects = run_all_projects_suite(primary_context, ALL_PROJECT_CASES)

    negative_cases = []
    for query in NEGATIVE_CASES:
        result, latency = run_query(primary_context, query)
        ids = [item["id"] for key in ("similar_workflows", "failure_patterns") for item in result.data[key]]
        negative_cases.append({"query": query, "unexpected_ids": ids, "latency_ms": round(latency, 3)})

    profiles = {
        "primary": profile_suite(PRIMARY_CASES, contexts, project_paths, default_project_path),
        "secondary": profile_suite(SECONDARY_CASES, contexts, project_paths, default_project_path),
    }
    return {
        "primary": primary,
        "secondary": secondary,
        "all_projects": all_projects,
        "negative_case_results": negative_cases,
        "negative_controls_with_results": sum(bool(case["unexpected_ids"]) for case in negative_cases),
        "latency_breakdown": profiles,
    }


def validate_project_paths(project_paths: dict[int, str], default_project_path: str) -> None:
    missing = sorted(
        {
            project_id
            for project_id, _, _ in SECONDARY_CASES
            if project_id is not None and project_id not in project_paths
        }
    )
    if missing:
        raise SystemExit(
            f"benchmark cases reference missing project ids {missing}; available ids: {sorted(project_paths)}"
        )
    known_paths = {os.path.normcase(path) for path in project_paths.values()}
    if os.path.normcase(default_project_path) not in known_paths:
        raise SystemExit(f"default project path {default_project_path!r} is not present in the copied database")


def main() -> int:
    from allbrain.storage import BrainRepository, create_engine_for_path

    parser = argparse.ArgumentParser(description="Measure memory recall on a read-only copy of project history.")
    parser.add_argument("--db", type=Path, default=_PROJECT / ".allbrain.db")
    parser.add_argument("--project", type=Path, default=_PROJECT)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or _PROJECT / "benchmarks" / "results" / f"memory_recall_{datetime.now(UTC):%Y%m%d}.json"
    with tempfile.TemporaryDirectory(prefix="allbrain-recall-") as temp:
        copied_db = Path(temp) / "history.db"
        copy_database(args.db, copied_db)
        project_paths = load_project_paths(copied_db)
        validate_project_paths(project_paths, str(args.project.resolve()))
        engine = create_engine_for_path(copied_db)
        try:
            repository = BrainRepository(engine)
            evaluation = evaluate(repository, project_paths, str(args.project.resolve()))
        finally:
            engine.dispose()
    report = {
        "schema_version": 2,
        "generated_at": datetime.now(UTC).isoformat(),
        "source_database": str(args.db),
        "project_path": str(args.project.resolve()),
        "method": (
            "read-only SQLite backup into a temporary database; primary, secondary cross-project, "
            "and all-projects suites; three runs per primary/secondary query; one run per "
            "all-projects query; separate pipeline profile"
        ),
        "evaluation": evaluation,
        "limitations": [
            "Historical self-lookup measures findability, not actual reuse or time saved.",
            "Eight primary tasks and ten secondary cross-project tasks were curated "
            "from recorded history; no tasks were fabricated.",
            "No new ten-task user pilot or independent human relevance judgments were performed.",
            "The secondary suite comes from three projects with different sizes and is not a causal control; "
            "both suites use the same ranking code.",
            "The all-projects suite has one case and does not namespace item ids by project.",
            "Outcome hints are measured on historical workflows; the primary suite has no workflow with a done note, "
            "and synthetic positive-control and cross-session reuse cases are covered by tests rather than this "
            "historical benchmark.",
            "No live PostgreSQL backend was exercised; the benchmark runs on SQLite only.",
        ],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "primary": primary_summary(evaluation["primary"]),
        "secondary": primary_summary(evaluation["secondary"]),
        "all_projects": all_projects_summary(evaluation["all_projects"]),
        "negative_controls_with_results": evaluation["negative_controls_with_results"],
        "latency_breakdown_p50_ms": {
            name: evaluation["latency_breakdown"][name]["p50_ms"] for name in ("primary", "secondary")
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"REPORT={output}")
    return 0


def all_projects_summary(suite: dict[str, Any]) -> dict[str, Any]:
    metrics = suite["metrics"]
    return {
        "cases": metrics["real_task_count"],
        "hit_at_1": metrics["hit_at_1"],
        "hit_at_5": metrics["hit_at_5"],
        "mrr": metrics["mrr"],
        "queries_with_duplicate_results": metrics["queries_with_duplicate_results"],
        "latency_p50_ms": metrics["latency_p50_ms"],
        "latency_p95_ms": metrics["latency_p95_ms"],
        "latency_sample_count": metrics["latency_sample_count"],
        "mean_response_bytes": metrics["mean_response_bytes"],
        "cases_with_outcome_hints": metrics["cases_with_outcome_hints"],
        "total_outcome_hints": metrics["total_outcome_hints"],
    }


def primary_summary(suite: dict[str, Any]) -> dict[str, Any]:
    metrics = suite["metrics"]
    return {
        "cases": metrics["real_task_count"],
        "hit_at_1": metrics["hit_at_1"],
        "hit_at_5": metrics["hit_at_5"],
        "mrr": metrics["mrr"],
        "duplicate_memory_ids": metrics["duplicate_memory_ids_in_index"],
        "raw_duplicate_summary_pairs": metrics["raw_duplicate_summary_pairs"],
        "latency_p50_ms": metrics["latency_p50_ms"],
        "latency_p95_ms": metrics["latency_p95_ms"],
        "latency_sample_count": metrics["latency_sample_count"],
        "mean_response_bytes": metrics["mean_response_bytes"],
        "expected_items_with_any_outcome": metrics["expected_items_with_any_outcome"],
        "expected_items_with_summary": metrics["expected_items_with_summary"],
        "expected_items_with_open_issues": metrics["expected_items_with_open_issues"],
        "expected_items_with_done": metrics["expected_items_with_done"],
        "cases_with_outcome_hints": metrics["cases_with_outcome_hints"],
        "total_outcome_hints": metrics["total_outcome_hints"],
    }


if __name__ == "__main__":
    raise SystemExit(main())
