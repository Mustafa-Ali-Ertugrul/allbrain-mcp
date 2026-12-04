from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def harness():
    path = Path(__file__).resolve().parents[1] / "scripts" / "mcp_multiprocess_stress.py"
    spec = importlib.util.spec_from_file_location("multiprocess_stress", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parser_defaults_meet_minimum_real_load(harness, tmp_path):
    args = harness.parse_args(["--output", str(tmp_path / "result.json")])
    assert args.processes == 4
    assert args.events == 250
    assert args.processes * args.events >= 1000
    assert args.batch_size == 1
    assert args.concurrency == 4
    assert args.timeout == 300


@pytest.mark.parametrize(
    "flags",
    [
        ["--processes", "3"],
        ["--processes", "17"],
        ["--events", "99"],
        ["--events", "10001"],
        ["--events", "100"],
        ["--concurrency", "0"],
        ["--concurrency", "17"],
        ["--payload-bytes", "0"],
        ["--payload-bytes", "200001"],
        ["--batch-size", "0"],
        ["--batch-size", "101"],
        ["--timeout", "0"],
        ["--timeout", "nan"],
        ["--timeout", "inf"],
        ["--timeout", "3601"],
        ["--processes", "16", "--events", "10000"],
        ["--payload-bytes", "200000", "--events", "1000"],
    ],
)
def test_parser_rejects_unsafe_or_insufficient_dimensions(harness, tmp_path, flags):
    with pytest.raises(SystemExit) as error:
        harness.parse_args(["--output", str(tmp_path / "result.json"), *flags])
    assert error.value.code == 2


def test_parser_accepts_batch_and_minimum_events_with_more_processes(harness, tmp_path):
    args = harness.parse_args(
        [
            "--output",
            str(tmp_path / "result.json"),
            "--processes",
            "10",
            "--events",
            "100",
            "--batch-size",
            "10",
        ]
    )
    assert args.batch_size == 10


def test_unpack_handles_both_sdk_result_shapes(harness):
    assert harness.unpack(SimpleNamespace(isError=False, structuredContent={"ok": True})) == {"ok": True}
    result = SimpleNamespace(
        isError=False,
        structuredContent=None,
        content=[SimpleNamespace(type="text", text='{"ok": true}')],
    )
    assert harness.unpack(result) == {"ok": True}


@pytest.mark.parametrize("data", [{"ok": False, "error": "rejected"}, [], {"data": {}}])
def test_unpack_rejects_application_errors_and_invalid_envelopes(harness, data):
    with pytest.raises((RuntimeError, ValueError)):
        harness.unpack(SimpleNamespace(isError=False, structuredContent=data))


def test_unpack_rejects_transport_error(harness):
    with pytest.raises(RuntimeError, match="transport"):
        harness.unpack(SimpleNamespace(isError=True, content="transport"))


def test_percentiles_use_nearest_rank(harness):
    assert harness.latency_summary([float(i) for i in range(1, 101)]) == {
        "p50_s": 50.0,
        "p95_s": 95.0,
        "p99_s": 99.0,
    }
    assert harness.latency_summary([]) == {"p50_s": None, "p95_s": None, "p99_s": None}


def expected_event():
    return {
        "id": 7,
        "project_id": 1,
        "session_id": 3,
        "agent_id": "stress-0",
        "source": "multiprocess-stress-0",
        "type": "task_started",
        "payload": {"worker": 0, "index": 0, "blob": "xxx"},
    }


def test_exact_readback_accepts_reordered_events(harness):
    first = expected_event()
    second = {**first, "id": 8, "payload": {"worker": 0, "index": 1, "blob": "xxx"}}
    result = harness.validate_readback({7: first, 8: second}, [second, first], 2)
    assert result["passed"] is True
    assert result["payload_exact"] is True
    assert result["attribution_exact"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("payload", {"worker": 0, "index": 0, "blob": "xxx", "extra": True}),
        ("agent_id", "wrong"),
        ("session_id", 4),
        ("project_id", 2),
        ("source", "wrong"),
        ("type", "task_finished"),
        ("id", 99),
    ],
)
def test_readback_rejects_any_payload_or_attribution_drift(harness, field, value):
    event = expected_event()
    result = harness.validate_readback({7: event}, [{**event, field: value}], 1)
    assert result["passed"] is False


def test_readback_rejects_loss_duplicate_and_extra_ids(harness):
    event = expected_event()
    for seen in ([], [event, event], [event, {**event, "id": 8}]):
        assert harness.validate_readback({7: event}, seen, 1)["passed"] is False
    assert harness.validate_readback({7: event}, [event], 2)["passed"] is False


def test_pin_rejects_unexpected_sdk(harness, monkeypatch):
    monkeypatch.setattr(harness.importlib.metadata, "version", lambda name: "9.9.9")
    with pytest.raises(RuntimeError, match="1.28.1"):
        harness.require_sdk_version()


def test_pid_evidence_requires_unique_live_cli_process(harness, monkeypatch):
    process = SimpleNamespace(
        pid=1234,
        cmdline=lambda: ["python", "-m", "allbrain.cli.main", "start", "--agent", "a", "--db-path", "d"],
        create_time=lambda: 1.0,
        is_running=lambda: True,
        ppid=lambda: 1,
    )
    monkeypatch.setattr(harness.psutil, "Process", lambda: SimpleNamespace(children=lambda recursive: [process]))
    assert harness.process_evidence("a", Path("d"))["pid"] == 1234
    with pytest.raises(RuntimeError):
        harness.process_evidence("different", Path("d"))


def test_pid_evidence_uses_server_not_windows_venv_launcher(harness, monkeypatch):
    command = ["python", "-m", "allbrain.cli.main", "start", "--agent", "a", "--db-path", "d"]
    processes = [
        SimpleNamespace(
            pid=pid,
            ppid=lambda parent=parent: parent,
            cmdline=lambda: command,
            create_time=lambda: 1.0,
            is_running=lambda: True,
        )
        for pid, parent in [(100, 1), (101, 100)]
    ]
    monkeypatch.setattr(harness.psutil, "Process", lambda: SimpleNamespace(children=lambda recursive: processes))
    evidence = harness.process_evidence("a", Path("d"))
    assert evidence["pid"] == 101
    assert evidence["launcher_pids"] == [100]


@pytest.mark.asyncio
async def test_read_events_follows_cursor_and_keeps_duplicates_visible(harness):
    calls = []
    pages = [
        {"events": [{"id": 1}], "has_more": True, "next_cursor": "next"},
        {"events": [{"id": 1}], "has_more": False},
    ]

    async def call_tool(name, arguments):
        calls.append((name, arguments))
        return SimpleNamespace(isError=False, structuredContent={"ok": True, "data": pages.pop(0)})

    events = await harness.read_events(SimpleNamespace(call_tool=call_tool), 1000)
    assert events == [{"id": 1}, {"id": 1}]
    assert "cursor" not in calls[0][1]
    assert calls[1][1]["cursor"] == "next"


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [None, "repeated"])
async def test_read_events_rejects_broken_pagination(harness, cursor):
    async def call_tool(name, arguments):
        return SimpleNamespace(
            isError=False,
            structuredContent={
                "ok": True,
                "data": {"events": [], "has_more": True, "next_cursor": cursor},
            },
        )

    with pytest.raises(RuntimeError, match="advance"):
        await harness.read_events(SimpleNamespace(call_tool=call_tool), 1000)


@pytest.mark.parametrize("failure", [RuntimeError("server failed"), TimeoutError()])
def test_main_persists_failure_without_retry(harness, tmp_path, monkeypatch, failure):
    import json

    calls = []

    async def run(args, root, report):
        calls.append(root)
        raise failure

    monkeypatch.setattr(harness, "run", run)
    monkeypatch.setattr(harness, "require_sdk_version", lambda: "1.28.1")
    output = tmp_path / "result.json"
    assert harness.main(["--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["passed"] is False
    assert "fatal_error" in report
    assert report["retries"] == 0
    assert len(calls) == 1
    assert (calls[0] / "result.json").exists()


@pytest.fixture
def fresh_database():
    from allbrain.events.integrity import attach_integrity_hash, extract_integrity_hash, verify_hash_chain

    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE event (id INTEGER PRIMARY KEY, payload_json TEXT, payload_version INTEGER)")
    previous = None
    for index in range(3):
        payload = attach_integrity_hash({"index": index}, previous)
        previous = extract_integrity_hash(payload)
        connection.execute("INSERT INTO event VALUES (?, ?, ?)", (index + 1, json.dumps(payload), 1))

    def verify_integrity(project):
        payloads = [json.loads(row[0]) for row in connection.execute("SELECT payload_json FROM event ORDER BY id")]
        mismatches = verify_hash_chain(payloads)
        return {"ok": not mismatches, "total_events": len(payloads), "mismatches": mismatches}

    yield connection, SimpleNamespace(verify_integrity=verify_integrity)
    connection.close()


def test_fresh_database_requires_all_hashes_and_actual_schema_version(harness, fresh_database):
    connection, repository = fresh_database
    result = harness.verify_fresh_database(connection, repository, Path("project"))
    assert result["ok"] is True
    assert result["invalid_hash_event_ids"] == []
    assert result["payload_schema_versions"] == [1]
    assert result["invalid_payload_version_event_ids"] == []
    assert result["repository_verification"]["ok"] is True


@pytest.mark.parametrize("replacement", [None, "", "z" * 64, "a" * 63, 42])
def test_fresh_database_rejects_missing_or_malformed_stamp(harness, fresh_database, replacement):
    connection, repository = fresh_database
    for event_id, raw in connection.execute("SELECT id, payload_json FROM event").fetchall():
        payload = json.loads(raw)
        if replacement is None:
            payload.pop("_meta")
        else:
            payload["_meta"]["integrity_hash"] = replacement
        connection.execute("UPDATE event SET payload_json=? WHERE id=?", (json.dumps(payload), event_id))
    if replacement is None:
        assert repository.verify_integrity(Path("project"))["ok"] is True
    result = harness.verify_fresh_database(connection, repository, Path("project"))
    assert result["ok"] is False
    assert result["invalid_hash_event_ids"] == [1, 2, 3]


def test_fresh_database_rejects_valid_looking_tampered_chain(harness, fresh_database):
    connection, repository = fresh_database
    payload = json.loads(connection.execute("SELECT payload_json FROM event WHERE id=2").fetchone()[0])
    payload["index"] = 99
    connection.execute("UPDATE event SET payload_json=? WHERE id=2", (json.dumps(payload),))
    result = harness.verify_fresh_database(connection, repository, Path("project"))
    assert result["invalid_hash_event_ids"] == []
    assert result["repository_verification"]["ok"] is False
    assert result["ok"] is False


def test_fresh_database_rejects_one_unstamped_lifecycle_event(harness, fresh_database):
    connection, repository = fresh_database
    connection.execute("UPDATE event SET payload_json='{}' WHERE id=3")
    assert repository.verify_integrity(Path("project"))["ok"] is True
    result = harness.verify_fresh_database(connection, repository, Path("project"))
    assert result["invalid_hash_event_ids"] == [3]
    assert result["ok"] is False


@pytest.mark.parametrize("version", [None, 0, 2])
def test_fresh_database_rejects_actual_payload_schema_drift(harness, fresh_database, version):
    connection, repository = fresh_database
    connection.execute("UPDATE event SET payload_version=? WHERE id=2", (version,))
    result = harness.verify_fresh_database(connection, repository, Path("project"))
    assert result["ok"] is False
    assert result["invalid_payload_version_event_ids"] == [2]


@pytest.fixture
def source_tree(tmp_path):
    root = tmp_path / "repo"
    paths = ["src/allbrain/existing.py", "scripts/mcp_multiprocess_stress.py", "pyproject.toml", "uv.lock"]
    for name in paths:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("initial", encoding="utf-8")
    return root, root / "scripts/mcp_multiprocess_stress.py"


def test_source_manifest_includes_harness_config_and_lock(harness, source_tree):
    root, script = source_tree
    manifest = harness.source_manifest(root, script)
    assert set(manifest) == {
        "src/allbrain/existing.py",
        "scripts/mcp_multiprocess_stress.py",
        "pyproject.toml",
        "uv.lock",
    }
    assert all(len(digest) == 64 for digest in manifest.values())


def test_main_accepts_unchanged_complete_manifest(harness, source_tree, tmp_path, monkeypatch):
    root, script = source_tree
    monkeypatch.setattr(harness, "__file__", str(script))
    monkeypatch.setattr(harness, "require_sdk_version", lambda: "1.28.1")

    async def run(args, artifact_root, report):
        report["passed"] = True

    monkeypatch.setattr(harness, "run", run)
    output = tmp_path / "result.json"
    assert harness.main(["--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["source_changed_during_run"] is False
    assert report["source_sha256_start"] == report["source_sha256_end"] == harness.source_manifest(root, script)


@pytest.mark.parametrize("change", ["add", "delete", "edit", "harness", "pyproject.toml", "uv.lock"])
def test_main_invalidates_pass_for_complete_manifest_drift(harness, source_tree, tmp_path, monkeypatch, change):
    root, script = source_tree
    monkeypatch.setattr(harness, "__file__", str(script))
    monkeypatch.setattr(harness, "require_sdk_version", lambda: "1.28.1")
    target = {
        "add": root / "src/allbrain/new.py",
        "delete": root / "src/allbrain/existing.py",
        "edit": root / "src/allbrain/existing.py",
        "harness": script,
        "pyproject.toml": root / "pyproject.toml",
        "uv.lock": root / "uv.lock",
    }[change]

    async def run(args, artifact_root, report):
        report["passed"] = True
        if change == "delete":
            target.unlink()
        else:
            target.write_text("changed", encoding="utf-8")

    monkeypatch.setattr(harness, "run", run)
    output = tmp_path / "result.json"
    assert harness.main(["--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["passed"] is False
    assert report["source_changed_during_run"] is True
    assert report["source_changed_files"] == [target.relative_to(root).as_posix()]
    assert "source_sha256_end" in report


def test_main_rejects_stripped_hashes_even_when_repository_accepts(harness, fresh_database, tmp_path, monkeypatch):
    connection, repository = fresh_database
    connection.execute("UPDATE event SET payload_json='{}'")
    assert repository.verify_integrity(Path("project"))["ok"] is True

    async def run(args, root, report):
        report["hash_chain"] = harness.verify_fresh_database(connection, repository, root)
        report["passed"] = report["hash_chain"]["ok"]

    monkeypatch.setattr(harness, "run", run)
    monkeypatch.setattr(harness, "require_sdk_version", lambda: "1.28.1")
    output = tmp_path / "result.json"
    assert harness.main(["--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["passed"] is False
    assert "fatal_error" not in report
    assert report["hash_chain"]["invalid_hash_event_ids"] == [1, 2, 3]
