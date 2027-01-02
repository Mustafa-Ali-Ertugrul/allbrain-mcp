"""No ``allbrain`` command may print a secret that is part of a path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import allbrain.config as config
from allbrain import ops
from allbrain.cli import main as cli_main
from allbrain.ops import clients as ops_clients
from allbrain.storage import BrainRepository, create_engine_for_path, init_db

MARKER = "ZQPATHSEC01"
SECRET_FOLDER = f"proj_db_password={MARKER}"
runner = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"})
VALID_EVENT_JSONL = (
    '{"record_type":"event","id":"evt-mask-1","type":"task_started",'
    '"created_at":"2026-12-10T00:00:00Z","source":"test","payload_json":"{}",'
    '"task_hint":"mask-test","agent_id":"mask-test","file_path":null,'
    '"payload_version":1,"integrity_hash":null,"meta_json":null}\n'
)

CASES = [
    "status_good_text",
    "status_good_json",
    "status_broken_text",
    "status_broken_json",
    "events_good",
    "events_missing",
    "events_broken",
    "export_good",
    "export_missing",
    "export_broken",
    "start_broken",
    "restart_good_dry_run",
    "restart_ambiguous_databases",
    "backup_good",
    "backup_missing",
    "doctor_good_text",
    "doctor_good_json",
    "doctor_missing_text",
    "doctor_missing_json",
    "doctor_broken_text",
    "doctor_broken_json",
    "doctor_clients_text",
    "doctor_clients_json",
    "repair_history_dry_run",
    "repair_history_apply",
    "repair_history_broken",
    "rebuild_snapshots_good",
    "rebuild_snapshots_no_project",
    "processes",
    "import_dry_run",
    "import_good",
    "import_missing_input",
    "import_broken_input",
    "import_failing_backup",
    "install_good",
    "install_good_dry_run",
    "install_invalid_json",
    "install_invalid_toml",
    "uninstall_dry_run",
    "uninstall_failure",
    "uninstall_delete_existing_dry_run",
    "uninstall_delete_empty_dir_dry_run",
    "uninstall_legacy_subfolder_dry_run",
]


@pytest.fixture(autouse=True)
def _isolated_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / "AppData" / "Roaming").mkdir(parents=True)
    (home / "AppData" / "Local").mkdir(parents=True)
    for key, value in {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.delenv("ALLBRAIN_DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ALLOWED_PROJECT_ROOTS", [config._normalize_path_for_compare(tmp_path)])

    secret = tmp_path / SECRET_FOLDER
    fake_processes = [
        {
            "pid": 4242,
            "cmdline": (
                f"allbrain start {SECRET_FOLDER} --project {secret} --db-path {secret / 'allbrain.db'} "
                f"--database-url postgresql://user:{MARKER}@host/db"
            ),
        }
    ]
    monkeypatch.setattr(ops, "list_allbrain_processes", lambda: fake_processes)
    monkeypatch.setattr(ops_clients, "list_allbrain_processes", lambda: fake_processes)

    def forbidden_kill() -> list[dict[str, object]]:
        raise AssertionError("tests must never kill processes")

    monkeypatch.setattr(ops, "kill_allbrain_processes", forbidden_kill)


def _seed_db(db_path: Path, project: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine_for_path(db_path)
    init_db(engine)
    repository = BrainRepository(engine)
    try:
        session = repository.create_session(project, "agent-a")
        repository.append_event(
            project_path=str(project),
            session_id=session.id or 0,
            type="task_started",
            source="agent",
            agent_id="agent-a",
            payload={"note": "ordinary event"},
        )
    finally:
        repository.close()
        engine.dispose()


def _allbrain_mcp_config(project: Path, db_path: Path) -> None:
    config_path = project / ".mcp.json"
    config_path.write_text(
        json.dumps({"mcpServers": {"allbrain": {"command": "allbrain", "args": ["start", "--db-path", str(db_path)]}}}),
        encoding="utf-8",
    )


def _combined_output(result: object) -> str:
    text = result.output + (getattr(result, "stderr", "") or "")
    exception = getattr(result, "exception", None)
    if exception is not None:
        text += f"\n{exception}"
    return text


@pytest.mark.parametrize("case", CASES)
def test_cli_output_masks_secret_paths(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / SECRET_FOLDER
    (project / ".git").mkdir(parents=True)
    db = project / "allbrain.db"
    broken = project / "broken.db"
    broken.write_bytes(b"this is not a sqlite database" * 20)
    missing = project / "missing.db"
    output_file = project / "export.jsonl"
    input_file = project / "input.jsonl"
    input_file.write_text(VALID_EVENT_JSONL, encoding="utf-8")
    broken_input = project / "broken.jsonl"
    broken_input.write_text("not json\n", encoding="utf-8")
    expect_folder = True

    if case == "status_good_text":
        _seed_db(db, project)
        args, expected = ["status", "--project", str(project), "--db-path", str(db)], 0
    elif case == "status_good_json":
        _seed_db(db, project)
        args, expected = ["status", "--json", "--project", str(project), "--db-path", str(db)], 0
    elif case == "status_broken_text":
        args, expected = ["status", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "status_broken_json":
        args, expected = ["status", "--json", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "events_good":
        _seed_db(db, project)
        args, expected, expect_folder = ["events", "--project", str(project), "--db-path", str(db)], 0, False
    elif case == "events_missing":
        args, expected = ["events", "--project", str(project), "--db-path", str(missing)], 1
    elif case == "events_broken":
        args, expected = ["events", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "export_good":
        _seed_db(db, project)
        args, expected = (
            ["export", "--output", str(output_file), "--project", str(project), "--db-path", str(db)],
            0,
        )
    elif case == "export_missing":
        args, expected = (
            ["export", "--output", str(output_file), "--project", str(project), "--db-path", str(missing)],
            1,
        )
    elif case == "export_broken":
        args, expected = (
            ["export", "--output", str(output_file), "--project", str(project), "--db-path", str(broken)],
            1,
        )
    elif case == "start_broken":
        args, expected = ["start", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "restart_good_dry_run":
        _allbrain_mcp_config(project, db)
        args, expected = ["restart", "--all", "--dry-run", "--project", str(project)], 0
    elif case == "restart_ambiguous_databases":
        (project / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "allbrain": {"command": "allbrain", "args": ["start", "--db-path", str(project / "a.db")]}
                    }
                }
            ),
            encoding="utf-8",
        )
        gemini = project / ".gemini" / "settings.json"
        gemini.parent.mkdir()
        gemini.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "allbrain": {"command": "allbrain", "args": ["start", "--db-path", str(project / "b.db")]}
                    }
                }
            ),
            encoding="utf-8",
        )
        args, expected = ["restart", "--all", "--dry-run", "--project", str(project)], 1
    elif case == "backup_good":
        _seed_db(db, project)
        args, expected = ["backup", "--db-path", str(db), "--output", str(project / "copy.db")], 0
    elif case == "backup_missing":
        args, expected = ["backup", "--db-path", str(missing)], 1
    elif case == "doctor_good_text":
        _seed_db(db, project)
        args, expected, expect_folder = (
            ["doctor", "--project", str(project), "--db-path", str(db), "--verify-integrity"],
            0,
            False,
        )
    elif case == "doctor_good_json":
        _seed_db(db, project)
        args, expected = (
            ["doctor", "--json", "--project", str(project), "--db-path", str(db), "--verify-integrity"],
            0,
        )
    elif case == "doctor_missing_text":
        args, expected = ["doctor", "--project", str(project), "--db-path", str(missing)], 1
    elif case == "doctor_missing_json":
        args, expected = ["doctor", "--json", "--project", str(project), "--db-path", str(missing)], 1
    elif case == "doctor_broken_text":
        args, expected = ["doctor", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "doctor_broken_json":
        args, expected = ["doctor", "--json", "--project", str(project), "--db-path", str(broken)], 1
    elif case in {"doctor_clients_text", "doctor_clients_json"}:
        _allbrain_mcp_config(project, db)
        extra = ["--json"] if case.endswith("_json") else []
        args, expected = ["doctor", "--clients", *extra, "--project", str(project), "--db-path", str(db)], 0
    elif case == "repair_history_dry_run":
        _seed_db(db, project)
        args, expected = ["repair-history", "--project", str(project), "--db-path", str(db)], 0
    elif case == "repair_history_apply":
        _seed_db(db, project)
        args, expected = ["repair-history", "--apply", "--project", str(project), "--db-path", str(db)], 0
    elif case == "repair_history_broken":
        args, expected = ["repair-history", "--project", str(project), "--db-path", str(broken)], 1
    elif case == "rebuild_snapshots_good":
        _seed_db(db, project)
        args, expected, expect_folder = (
            ["rebuild-snapshots", "--yes", "--project", str(project), "--db-path", str(db)],
            0,
            False,
        )
    elif case == "rebuild_snapshots_no_project":
        _seed_db(db, tmp_path / "other-project")
        args, expected = ["rebuild-snapshots", "--yes", "--project", str(project), "--db-path", str(db)], 1
    elif case == "processes":
        args, expected = ["processes", "--dry-run"], 0
    elif case == "import_dry_run":
        args, expected = (
            ["import", str(input_file), "--dry-run", "--project", str(project), "--db-path", str(db)],
            0,
        )
    elif case == "import_good":
        _seed_db(db, project)
        args, expected = ["import", str(input_file), "--project", str(project), "--db-path", str(db)], 0
    elif case == "import_missing_input":
        args, expected = (
            ["import", str(missing), "--project", str(project), "--db-path", str(db)],
            1,
        )
    elif case == "import_broken_input":
        args, expected = (
            ["import", str(broken_input), "--project", str(project), "--db-path", str(db)],
            1,
        )
    elif case == "import_failing_backup":
        _seed_db(db, project)

        def fail_backup(path: Path) -> Path:
            raise OSError(f"cannot back up {path}")

        monkeypatch.setattr("allbrain.storage.history_repair.backup_sqlite", fail_backup)
        args, expected = ["import", str(input_file), "--project", str(project), "--db-path", str(db)], 1
    elif case in {"install_good", "install_good_dry_run"}:
        (project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "echo", "args": ["keep"]}}}),
            encoding="utf-8",
        )
        extra = ["--dry-run"] if case == "install_good_dry_run" else ["--force"]
        args, expected = (
            ["install", "--claude", "--project", str(project), "--db-path", str(db), *extra],
            0,
        )
    elif case == "install_invalid_json":
        (project / ".mcp.json").write_text("{ invalid json\n", encoding="utf-8")
        args, expected = (
            ["install", "--claude", "--project", str(project), "--db-path", str(db), "--dry-run"],
            1,
        )
    elif case == "install_invalid_toml":
        codex = project / ".codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text("[mcp_servers.allbrain\nbroken = \n", encoding="utf-8")
        args, expected = (
            ["install", "--codex", "--project", str(project), "--db-path", str(db), "--dry-run"],
            1,
        )
    elif case == "uninstall_dry_run":
        _allbrain_mcp_config(project, db)
        args, expected = ["uninstall", "claude", "--dry-run", "--project", str(project)], 0
    elif case == "uninstall_failure":
        (project / ".mcp.json").write_text("{ invalid json\n", encoding="utf-8")
        args, expected = ["uninstall", "claude", "--project", str(project)], 1
    elif case == "uninstall_delete_existing_dry_run":
        _seed_db(db, project)
        args, expected = (
            [
                "uninstall",
                "claude",
                "--delete-data",
                "--dry-run",
                "--project",
                str(project),
                "--db-path",
                str(db),
            ],
            0,
        )
    elif case == "uninstall_delete_empty_dir_dry_run":
        empty_dir = project / "emptydir"
        empty_dir.mkdir()
        args, expected = (
            [
                "uninstall",
                "claude",
                "--delete-data",
                "--dry-run",
                "--project",
                str(project),
                "--db-path",
                str(empty_dir / "missing.db"),
            ],
            0,
        )
    elif case == "uninstall_legacy_subfolder_dry_run":
        sub = project / "sub"
        sub.mkdir()
        _allbrain_mcp_config(sub, db)
        args, expected = ["uninstall", "claude", "--dry-run", "--project", str(sub)], 0
    else:
        raise AssertionError(f"unhandled case: {case}")

    result = runner.invoke(cli_main.app, args)
    text = _combined_output(result)

    assert result.exit_code == expected, (case, text)
    assert MARKER not in text, (case, text)
    if expect_folder:
        assert "proj_db_password" in text, (case, text)

    if case == "export_good":
        assert output_file.is_file()
        assert MARKER in output_file.read_text(encoding="utf-8")
    if case == "backup_good":
        assert (project / "copy.db").is_file()
    if case == "install_good":
        assert MARKER in (project / ".mcp.json").read_text(encoding="utf-8")
        assert (project / ".allbrain" / "mcp.json.sha256").is_file()
    if case == "install_good_dry_run":
        assert MARKER not in (project / ".mcp.json").read_text(encoding="utf-8")
        assert not (project / ".allbrain" / "mcp.json.sha256").exists()
    if case == "uninstall_dry_run":
        assert "allbrain" in (project / ".mcp.json").read_text(encoding="utf-8")
    if case == "uninstall_delete_existing_dry_run":
        assert db.is_file()
    if case == "uninstall_delete_empty_dir_dry_run":
        assert (project / "emptydir").is_dir()
