"""Evidence gaps in harness 1.0.0: raw latency samples and background health.

The authoritative 1.0.0 single-mode run passed exact readback and the hash
chain while two servers logged ``Session heartbeat failed`` /
``database is locked``.  These tests pin the 1.1.0 gates: a run is only
healthy when every stderr log is clean, every worker session is still active,
each stored heartbeat sits at least one interval past session start, and that
value is still recent when read.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def harness():
    path = Path(__file__).resolve().parents[1] / "scripts" / "mcp_multiprocess_stress.py"
    spec = importlib.util.spec_from_file_location("multiprocess_stress_health", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


AUTHORITATIVE_STDERR = """\
2026-11-02 21:14:08,102 INFO allbrain.server.lifecycle: Session 12 heartbeat recorded
Traceback (most recent call last):
  File "allbrain/server/lifecycle.py", line 77, in _heartbeat_loop
sqlite3.OperationalError: database is locked
2026-11-02 21:14:08,103 ERROR allbrain.server.lifecycle: Session heartbeat failed
"""

CLEAN_STDERR = """\
2026-11-02 21:14:08,102 INFO allbrain.server.lifecycle: Session 12 heartbeat recorded
"""


def _heartbeats(
    started: str, heartbeat: str, count: int = 4, *, read_at: str = "2026-11-02 21:14:20.000000"
) -> dict[int, dict[str, object]]:
    return {
        worker: {
            "session_id": worker + 1,
            "started_at": started,
            "last_heartbeat_at": heartbeat,
            "status": "active",
            "read_at": read_at,
        }
        for worker in range(count)
    }


def _stderr_paths(tmp_path: Path, count: int, text: str) -> dict[int, Path]:
    paths = {}
    for worker in range(count):
        path = tmp_path / f"stderr-{worker}.log"
        path.write_text(text, encoding="utf-8")
        paths[worker] = path
    return paths


def test_clean_stderr_with_advanced_heartbeats_is_healthy(harness, tmp_path):
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        _heartbeats("2026-11-02 21:13:38.000000", "2026-11-02 21:14:08.000000"),
        observation_window_s=35.0,
    )
    assert result["passed"] is True
    assert result["status"] == "healthy"
    assert result["heartbeat_advanced"] == {0: True, 1: True, 2: True, 3: True}


def test_authoritative_heartbeat_failure_fails_the_run(harness, tmp_path):
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, AUTHORITATIVE_STDERR),
        _heartbeats("2026-11-02 21:13:38.000000", "2026-11-02 21:14:08.000000"),
        observation_window_s=35.0,
    )
    assert result["passed"] is False
    assert result["status"] == "background_errors"
    first = result["stderr"][0]
    assert first["counts"]["Session heartbeat failed"] == 1
    assert first["counts"]["database is locked"] == 1
    assert any("database is locked" in line for line in first["matched_lines"])


def test_missing_stderr_log_is_not_treated_as_clean(harness, tmp_path):
    paths = _stderr_paths(tmp_path, 4, CLEAN_STDERR)
    paths[2] = tmp_path / "absent.log"
    result = harness.assess_background_health(
        paths,
        _heartbeats("2026-11-02 21:13:38.000000", "2026-11-02 21:14:08.000000"),
        observation_window_s=35.0,
    )
    assert result["passed"] is False
    assert result["status"] == "stderr_missing"
    assert result["stderr"][2]["present"] is False


def test_short_run_is_not_health_evidence(harness, tmp_path):
    # create_session writes started_at and last_heartbeat_at a few ms apart, so a
    # bare "last > started" is true before the heartbeat loop ever runs. A run
    # shorter than one interval can therefore never show a real tick.
    seeded = _heartbeats("2026-11-02 21:14:07.800000", "2026-11-02 21:14:08.000000")
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        seeded,
        observation_window_s=12.0,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_not_advanced"
    assert result["observation_window_meets_minimum"] is False


def test_terminal_session_cannot_supply_heartbeat_evidence(harness, tmp_path):
    # close_session/reconcile set last_heartbeat_at = ended_at, which can be far
    # past started_at without any successful heartbeat tick.
    closed = _heartbeats("2026-11-02 21:00:00.000000", "2026-11-02 21:05:00.000000")
    for evidence in closed.values():
        evidence["status"] = "stale"
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        closed,
        observation_window_s=35.0,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_not_advanced"
    assert result["heartbeat_status"] == {0: "stale", 1: "stale", 2: "stale", 3: "stale"}
    assert result["heartbeat_advanced"] == {0: False, 1: False, 2: False, 3: False}


def test_unreadable_heartbeat_state_is_reported_not_hidden(harness, tmp_path):
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        _heartbeats("2026-11-02 21:13:38.000000", "2026-11-02 21:14:08.000000"),
        observation_window_s=35.0,
        read_error="OperationalError: unable to open database file",
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_unreadable"
    assert result["read_error"].startswith("OperationalError")


def test_single_early_tick_is_not_enough_for_a_long_run(harness, tmp_path):
    # A loop that ticked once at +30 s and then died silently would otherwise
    # pass: the stale value must also be recent relative to the read time.
    stale = _heartbeats(
        "2026-11-02 21:00:00.000000",
        "2026-11-02 21:00:30.000000",
        read_at="2026-11-02 21:20:00.000000",
    )
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        stale,
        observation_window_s=20.0,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_not_advanced"
    assert result["heartbeat_advanced"] == {0: True, 1: True, 2: True, 3: True}
    assert result["heartbeat_fresh"] == {0: False, 1: False, 2: False, 3: False}


def test_unobserved_heartbeat_is_not_reported_as_a_failed_tick(harness, tmp_path):
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        {},
        observation_window_s=0.0,
        heartbeat_checked=False,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_unobserved"
    assert result["heartbeat_checked"] is False


def test_heartbeat_must_advance_past_session_start(harness, tmp_path):
    unchanged = _heartbeats("2026-11-02 21:14:08.000000", "2026-11-02 21:14:08.000000")
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        unchanged,
        observation_window_s=35.0,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_not_advanced"
    assert result["heartbeat_advanced"] == {0: False, 1: False, 2: False, 3: False}


def test_seeded_last_heartbeat_at_creation_does_not_count_as_a_tick(harness, tmp_path):
    # create_session writes started_at and last_heartbeat_at a few ms apart, so a
    # bare "last > started" is true before the heartbeat loop ever runs.
    seeded = _heartbeats("2026-11-02 21:14:07.800000", "2026-11-02 21:14:08.000000")
    result = harness.assess_background_health(
        _stderr_paths(tmp_path, 4, CLEAN_STDERR),
        seeded,
        observation_window_s=35.0,
    )
    assert result["passed"] is False
    assert result["status"] == "heartbeat_not_advanced"
    assert result["heartbeat_gap_s"] == {0: 0.2, 1: 0.2, 2: 0.2, 3: 0.2}


@pytest.mark.parametrize(
    "values",
    [
        (None, "2026-11-02 21:14:08"),
        ("2026-11-02 21:13:38", None),
        ("not-a-timestamp", "2026-11-02 21:14:08"),
        ("2026-11-02 21:14:08", "2026-11-02 21:13:38"),
    ],
)
def test_heartbeat_advanced_rejects_missing_malformed_or_regressed_values(harness, values):
    assert harness.heartbeat_advanced(*values) is False


def test_heartbeat_advanced_accepts_tz_aware_and_naive_sqlite_values(harness):
    assert harness.heartbeat_advanced("2026-11-02 21:13:38", "2026-11-02 21:14:08.000000") is True
    assert harness.heartbeat_advanced("2026-11-02 21:13:38+00:00", "2026-11-02 21:14:08+00:00") is True


def test_latency_samples_reproduce_reported_percentiles(harness):
    durations = [round(0.05 + index / 1000, 6) for index in range(200)]
    samples = [
        {"worker": index % 4, "call": index, "events": 1, "ok": True, "duration_s": duration}
        for index, duration in enumerate(durations)
    ]
    recomputed = harness.latency_summary([sample["duration_s"] for sample in samples])
    assert recomputed == harness.latency_summary(durations)
    assert recomputed["p50_s"] == durations[99]


def test_heartbeat_wait_flag_is_bounded(harness, tmp_path):
    args = harness.parse_args(["--output", str(tmp_path / "result.json")])
    assert args.heartbeat_wait == 90
    for flags in (
        ["--heartbeat-wait", "0"],
        ["--heartbeat-wait", "-1"],
        ["--heartbeat-wait", "29"],
        ["--heartbeat-wait", "601"],
        ["--heartbeat-wait", "nan"],
    ):
        with pytest.raises(SystemExit):
            harness.parse_args(["--output", str(tmp_path / "result.json"), *flags])


def test_reported_versions_advertise_the_health_gate(harness):
    assert harness.HARNESS_VERSION == "1.1.0"
    assert harness.RESULT_SCHEMA_VERSION == "1.1.0"
    assert json.loads(json.dumps({"heartbeat": harness.HEARTBEAT_INTERVAL_SECONDS})) == {"heartbeat": 30}
