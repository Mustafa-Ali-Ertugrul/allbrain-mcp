"""Rounding out masking for hyphen-prefixed names, escaped quotes and CLI paths."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from allbrain.cli import main as cli_main
from allbrain.models.entities import MemoryRecord
from allbrain.security import redaction
from allbrain.security.redaction import _SENSITIVE_FIELD_NAMES, MASK, sanitize_payload, sanitize_text
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage.database import open_write_session

MARKER = "ZQPATHSEC01"
runner = CliRunner(env={"COLUMNS": "1000", "TERM": "dumb"})


def test_hyphen_prefixed_assignment_names_mask() -> None:
    cases = {
        "agent-dbPassword=ZQX41FILE": "********",
        "123-agent-dbPassword=ZQX41FILE": "********",
        "--db-password=ZQX41FILE": "********",
        "--password=ZQX41FILE": "********",
        "--password = Zx81-fake-value": "********",
        "x-api-key=ZQX41APIKEY": "********",
        "x-api-key: ZQX41APIKEY": "********",
        "--password Zx81-fake-value=": "********",
    }
    for text, masked in cases.items():
        out = sanitize_text(text)
        assert masked in out, text
        assert "ZQX41FILE" not in out
        assert "ZQX41APIKEY" not in out
        assert "Zx81-fake-value" not in out


def test_uppercase_word_values_under_sensitive_names_stay_unmasked() -> None:
    for text in ("password = PASSWORD", "token = TOKEN", "secret: PLACEHOLDER"):
        out = sanitize_text(text)
        assert out == text
        assert MASK not in out


def test_sensitive_field_names_use_same_judge_in_text_and_payload() -> None:
    value = "ZQX46GH6S2T7U"
    for name in sorted(_SENSITIVE_FIELD_NAMES):
        assert redaction._is_secret_name(name), name
        assert sanitize_payload({name: value})[name] == MASK, name
        for form in (name, name.replace("_", "-"), f"--{name.replace('_', '-')}", f"-{name}"):
            assert sanitize_payload({form: value})[form] == MASK, form
            out = sanitize_text(f"{form}={value}")
            assert value not in out, (form, out)
            assert MASK in out, (form, out)
            assert redaction._ASSIGNMENT_RE.search(f"{form}={value}") is not None, form


def test_credential_with_a_prefix_masks_in_text_and_payload() -> None:
    for name in ("dbCredential", "agent-credential", "--credential", "my_credential"):
        assert sanitize_text(f"{name}=Zx81-fake-value") == f"{name}={MASK}"
        assert sanitize_payload({name: "Zx81-fake-value"}) == {name: MASK}


@pytest.mark.parametrize(
    "secret",
    ['Zx81-fake"tailSecret99', 'a"b1234567', "back\\slash99", "end-slash99\\", '"Zx81-fake-value"', "it's-Zx81"],
)
def test_secret_with_quotes_or_backslashes_masks_whole_at_every_nesting(secret: str) -> None:
    text = json.dumps({"password": secret, "note": "stays"})
    for depth in range(5):
        value: Any = sanitize_text(text)
        for _ in range(depth + 1):
            value = json.loads(value)
        assert value == {"password": MASK, "note": "stays"}, (depth, value)
        text = json.dumps(text)


def test_unclosed_escaped_quotes_take_linear_time() -> None:
    """Counts the quotes that are looked at instead of measuring time."""
    text = " ".join(f'password={chr(92) * (2 * i + 1)}"x' for i in range(300, 0, -1))
    rising = " ".join(f'password={chr(92) * i}"x' for i in range(300)) + ' \\"' * 3000
    for sample in (text, rising, 'password="' + '\\"password=' * 3000):
        seen = 0

        class Counting:
            def __init__(self, pattern: Any) -> None:
                self.pattern = pattern

            def finditer(self, *args: Any) -> Any:
                nonlocal seen
                for found in self.pattern.finditer(*args):
                    seen += 1
                    yield found

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(redaction, "_QUOTE_RUN_RE", {k: Counting(v) for k, v in redaction._QUOTE_RUN_RE.items()})
            redaction.mask_assignments(sample)
        assert seen <= 40 * sample.count('"')


def test_option_without_a_value_keeps_the_next_option() -> None:
    for text in (
        "--token --format=json",
        "--password --user=alice",
        "--token format=json",
        "Use Authorization: Basic header.",
        "Use Authorization: Basic auth-header for HTTP",
    ):
        assert sanitize_text(text) == text


def test_escaped_json_quotes_mask_and_stay_valid_json() -> None:
    secret = "ZQX12MM2Y6Z3A"
    for slashes in ("\\", "\\\\", "\\\\\\"):
        text = "{" + slashes + '"password' + slashes + '": ' + slashes + '"' + secret + slashes + '"}'
        out = sanitize_text(text)
        assert out == text.replace(secret, MASK)
        assert secret not in out

    escaped_with_tail = r"{\"password\": \"Zx81-fake-value\"} and data=\"x\""
    assert sanitize_text(escaped_with_tail) == escaped_with_tail.replace("Zx81-fake-value", MASK)

    text = json.dumps({"password": secret})
    for depth in range(1, 5):
        if depth > 1:
            text = json.dumps(text)
        out = sanitize_text(text)
        assert secret not in out
        parsed: Any = out
        for _ in range(depth):
            parsed = json.loads(parsed)
        assert parsed == {"password": MASK}


def test_authorization_basic_lowercase_words_stay_unmasked() -> None:
    harmless = [
        "The Authorization: Basic header is standard HTTP.",
        "Authorization: Basic header documentation",
        "Authorization: Basic authentication is described in the docs.",
        "Authorization: Basic abcdef",
    ]
    for text in harmless:
        assert sanitize_text(text) == text

    masked = {
        "Authorization: Basic dXNlcjpwYXNzMTIzNA==": "dXNlcjpwYXNzMTIzNA==",
        "Authorization: Basic ZQX06FF6A3B7C": "ZQX06FF6A3B7C",
        "Authorization: Token tok_9H4k2M7p8Q5v": "tok_9H4k2M7p8Q5v",
        "Authorization: Token abcdef": "abcdef",
        "Authorization: ApiKey invented_header_value_91": "invented_header_value_91",
        "Authorization: Bearer demoBearer_9k4m2x7p8q1v": "demoBearer_9k4m2x7p8q1v",
        "Bearer demoBearer_9k4m2x7p8q1v": "demoBearer_9k4m2x7p8q1v",
    }
    for text, marker in masked.items():
        out = sanitize_text(text)
        assert marker not in out, (text, out)
        assert MASK in out, (text, out)


def test_memory_builder_masks_no_payload_for_unrelated_events(monkeypatch: pytest.MonkeyPatch) -> None:
    from allbrain.domains.memory.memory import memory_builder, memory_domain_items, memory_helpers
    from allbrain.domains.memory.memory.memory_builder import MemoryBuilder
    from allbrain.models.schemas import EventRead

    calls = 0

    def counting(payload: Any) -> Any:
        nonlocal calls
        calls += 1
        return payload

    for module in (memory_builder, memory_domain_items, memory_helpers):
        if hasattr(module, "sanitize_payload"):
            monkeypatch.setattr(module, "sanitize_payload", counting)
    events = [
        EventRead(
            id=f"evt-{index}",
            project_id=1,
            session_id=1,
            agent_id="agent-a",
            type="tool_call",
            source="agent",
            file_path=None,
            payload={"run_id": f"r{index}", "tool_name": "x", "tool_args": {"password": "p9x"}},
            task_hint=None,
            importance=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            stream_position=index,
        )
        for index in range(500)
    ]
    assert MemoryBuilder().build(events) == []
    assert calls == 0


def _secret_project_db(tmp_path: Path) -> tuple[Path, Path, str]:
    project = tmp_path / f"proj_db_password={MARKER}"
    project.mkdir()
    db_file = tmp_path / "allbrain.db"
    engine = create_engine_for_path(db_file)
    init_db(engine)
    repo = BrainRepository(engine)
    try:
        session = repo.create_session(project, "agent-a")
        repo.append_event(
            project_path=str(project),
            session_id=session.id or 0,
            type="file_modified",
            source="agent",
            agent_id="agent-a",
            payload={"note": "ordinary export event"},
            file_path="a.py",
        )
        project_row = repo.get_project_by_path(str(project))
        assert project_row is not None and project_row.id is not None
        with open_write_session(engine) as db:
            db.add(
                MemoryRecord(
                    id="mem-raw-backup",
                    project_id=project_row.id,
                    scope="project",
                    kind="note",
                    title="legacy backup row",
                    content=f"db_password={MARKER}",
                )
            )
            db.commit()
    finally:
        repo.close()
        engine.dispose()
    return project, db_file, MARKER


def test_cli_status_and_export_mask_project_path_but_export_file_stays_raw(tmp_path: Path) -> None:
    project, db_file, marker = _secret_project_db(tmp_path)
    for extra in ([], ["--json"]):
        result = runner.invoke(cli_main.app, ["status", "--project", str(project), "--db-path", str(db_file), *extra])
        assert result.exit_code == 0, result.output
        text = result.output + (result.stderr or "")
        assert marker not in text, (extra, text)
        assert "proj_db_password" in text

    output_file = tmp_path / "export.jsonl"
    result = runner.invoke(
        cli_main.app,
        [
            "export",
            "--output",
            str(output_file),
            "--project",
            str(project),
            "--db-path",
            str(db_file),
        ],
    )
    assert result.exit_code == 0, result.output
    text = result.output + (result.stderr or "")
    assert marker not in text, text
    assert "proj_db_password" in text
    assert marker in output_file.read_text(encoding="utf-8")


def test_server_start_message_masks_project_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, db_file, marker = _secret_project_db(tmp_path)

    class FakeServer:
        def run(self, **_kwargs: Any) -> None:
            return None

    output = io.StringIO()
    monkeypatch.setattr(cli_main, "console", Console(file=output, width=1000))
    monkeypatch.setattr(cli_main, "create_mcp_server", lambda *_a, **_k: FakeServer())
    cli_main.run_mcp_server(project=project, agent="agent-a", db_path=db_file)
    err = output.getvalue()
    assert "AllBrain MCP started for" in err
    assert marker not in err, err
    assert "proj_db_password" in err


def test_cli_status_refusal_masks_project_path(tmp_path: Path) -> None:
    project = tmp_path / f"proj_db_password={MARKER}"
    project.mkdir()
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a sqlite database" * 10)
    result = runner.invoke(cli_main.app, ["status", "--project", str(project), "--db-path", str(broken)])
    assert result.exit_code == 1, result.output
    text = result.output + (result.stderr or "")
    assert MARKER not in text, text
    result = runner.invoke(cli_main.app, ["status", "--json", "--project", str(project), "--db-path", str(broken)])
    assert result.exit_code == 1, result.output
    text = result.output + (result.stderr or "")
    assert MARKER not in text, text


def test_cli_import_doctor_and_restart_mask_paths_inside_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, db_file, marker = _secret_project_db(tmp_path)
    export_file = project / "export.jsonl"
    args = ["--project", str(project), "--db-path", str(db_file)]
    assert runner.invoke(cli_main.app, ["export", "--output", str(export_file), *args]).exit_code == 0
    broken = project / "broken.jsonl"
    broken.write_text("not json\n", encoding="utf-8")
    monkeypatch.setattr("allbrain.ops.list_allbrain_processes", lambda: [])
    monkeypatch.setattr("allbrain.ops.clients.list_allbrain_processes", lambda: [])
    secret_db = ["--project", str(project), "--db-path", str(project / "allbrain.db")]
    for command, exit_code in (
        (["import", str(export_file), "--dry-run", *args], 0),
        (["import", str(project / "missing.jsonl"), *args], 1),
        (["import", str(broken), *args], 1),
        (["doctor", "--clients", *args], 0),
        (["doctor", "--clients", "--json", *args], 0),
        (["restart", "--all", "--dry-run", *secret_db], 0),
    ):
        result = runner.invoke(cli_main.app, command)
        text = result.output + (result.stderr or "")
        assert result.exit_code == exit_code, (command, text)
        assert marker not in text, (command, text)
        assert "proj_db_password" in text, (command, text)
