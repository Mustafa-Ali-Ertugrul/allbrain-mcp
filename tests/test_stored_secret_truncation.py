"""Old stored secrets stay masked before any answer cuts or stringifies stored text."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from allbrain.cli._hooks import _claude_session_start, _one_line, _scope_stop_reason, _TurnScan
from allbrain.domains.memory.memory.memory_builder import _first_text, _format_outcome_value
from allbrain.domains.memory.memory.memory_helpers import build_session_items
from allbrain.domains.memory.memory.semantic_memory import SemanticMemory
from allbrain.events.integrity import attach_integrity_hash
from allbrain.models.entities import Event, MemoryRecord
from allbrain.models.schemas import EventRead
from allbrain.models.session_summary import build_session_summary
from allbrain.orchestrator.task_state import _short_text
from allbrain.security.redaction import sanitize_text
from allbrain.server.context import BrainContext
from allbrain.server.tools._shared import _brief_value
from allbrain.server.tools.context_pack import (
    _PREVIEW_MAX_CHARS,
    _payload_preview,
    _shorten_entries,
    get_context_pack_impl,
)
from allbrain.server.tools.memory import retrieve_memory_impl
from allbrain.server.tools.observability import get_observability_dashboard_impl
from allbrain.server.tools.projections import shorten
from allbrain.server.tools.snapshots import resume_project_impl
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.storage._json import dumps as json_dumps
from allbrain.storage.database import open_session, open_write_session
from tests._helpers import make_context

SECRET = "Zx81-fake-value"
SK_SECRET = "sk-ant-" + "a" * 40
ASSIGNMENT = f'dbPassword="{SECRET}"'
_shifts = range(-40, 6)


def _assert_clean(text: str) -> None:
    # No marker made only of digits: answers hold timestamps with microseconds.
    for marker in ("Zx81", "sk-ant-", "s9k2x", "p9x"):
        assert marker not in text, f"{marker!r} leaked in {text[:240]!r}"


def _placed(secret: str, start: int, min_length: int, *, word: str = "") -> str:
    head = f"{word} " if word else ""
    if len(head) > start:
        head = ""
    if start <= 0:
        return secret + "z" * max(0, min_length - len(secret))
    prefix = head + "p" * max(0, start - len(head) - 1) + " "
    body = prefix + secret
    tail = "z" * max(0, min_length - len(body) - 1)
    return f"{body} {tail}" if tail else body


def _legacy_event(
    context: BrainContext,
    event_type: str,
    payload: dict[str, Any],
    *,
    file_path: str | None = None,
) -> str:
    session_id = context.active_session.id if context.active_session is not None else 0
    saved = context.repository.append_event(
        project_path=context.project_path,
        session_id=session_id or 0,
        type=event_type,
        source="legacy",
        payload={"seed": 1},
    )
    raw_payload = attach_integrity_hash(payload, None)
    with open_session(context.repository.engine) as db:
        row = db.get(Event, saved.id)
        assert row is not None
        row.payload_json = json_dumps(raw_payload)
        row.integrity_hash = raw_payload["_meta"]["integrity_hash"]
        row.meta_json = json_dumps(raw_payload["_meta"])
        if file_path is not None:
            row.file_path = file_path
        db.add(row)
        db.commit()
    return saved.id


def _raw_memory(context: BrainContext, memory_id: str, content: str, *, tags: list[str] | None = None) -> None:
    project = context.repository.get_project_by_path(context.project_path)
    assert project is not None and project.id is not None
    with open_write_session(context.repository.engine) as db:
        db.add(
            MemoryRecord(
                id=memory_id,
                project_id=project.id,
                scope="project",
                kind="note",
                title="legacy note",
                content=content,
                tags_json=json.dumps(tags or []),
                pinned=True,
            )
        )
        db.commit()


def test_url_query_empty_credentials_keep_rest_of_url() -> None:
    prefix = "https://api.example.com/v1"
    expected = {
        f"{prefix}?api_token=&page=2&sort=asc": f"{prefix}?api_token=********&page=2&sort=asc",
        f"{prefix}?db_password=&page=2": f"{prefix}?db_password=********&page=2",
        f"{prefix}?my_secret=&page=2&sort=asc": f"{prefix}?my_secret=********&page=2&sort=asc",
        f"{prefix}?my_api_key=&page=2": f"{prefix}?my_api_key=********&page=2",
        f"{prefix}?session_token=&page=2&sort=asc": f"{prefix}?session_token=********&page=2&sort=asc",
        f"{prefix}?page=2&api_token=": f"{prefix}?page=2&api_token=********",
        f"{prefix}?api_token=&api_secret=tok123456&page=2": (f"{prefix}?api_token=********&api_secret=********&page=2"),
        f"{prefix}?page=2&api_token=&session_token=&sort=asc": (
            f"{prefix}?page=2&api_token=********&session_token=********&sort=asc"
        ),
    }
    for url, wanted in expected.items():
        assert sanitize_text(url) == wanted


def test_payload_preview_masks_reviewer_cases() -> None:
    nested = _payload_preview({"nested": {"note": f'dbPassword="{SECRET}"'}})
    assert nested is not None
    _assert_clean(nested)

    short_values = _payload_preview(
        {
            "nested": {"password": "p9x"},
            "api_key": "s9k2x",
            "db_password": 54321,
            "otp_token": "887766",
        }
    )
    assert short_values is not None
    _assert_clean(short_values)
    assert "54321" not in short_values and "887766" not in short_values
    assert short_values.count("********") >= 4

    pad = _PREVIEW_MAX_CHARS - len("note=") - 19
    cut_preview = _payload_preview({"note": "a" * pad + SK_SECRET})
    assert cut_preview is not None
    _assert_clean(cut_preview)


def test_payload_preview_masks_secret_at_every_cut_offset() -> None:
    cut = _PREVIEW_MAX_CHARS - 1
    for shift in _shifts:
        start = cut + shift - len("note=")
        if start < 0:
            continue
        note = _placed(SK_SECRET, start, _PREVIEW_MAX_CHARS + 30)
        preview = _payload_preview({"note": note})
        assert preview is not None
        assert "sk-ant-" not in preview
        assert SECRET not in preview


def test_cut_helpers_mask_before_cut_at_every_offset() -> None:
    for limit in (40, 100, 120, 128, 160, 200, 300, 400, 500, 600, 2000):
        for seed in (ASSIGNMENT, SK_SECRET):
            for shift in _shifts:
                text = _placed(seed, limit + shift, limit + 30)
                result = _short_text(text, limit)
                assert result is not None
                _assert_clean(result)
                shortened = shorten(text, limit)
                assert isinstance(shortened, str)
                _assert_clean(shortened)
                if limit in (80, 100, 120, 160, 300, 400, 500, 600, 2000):
                    cut_text = _placed(seed, limit - 1 + shift, limit + 30)
                    shortened = shorten(cut_text, limit)
                    assert isinstance(shortened, str)
                    _assert_clean(shortened)
                    entries = _shorten_entries(
                        [{"content": cut_text, "rationale": cut_text}], max_items=1, max_chars=limit
                    )
                    _assert_clean(json.dumps(entries))
                if limit == 400:
                    outcome = _format_outcome_value(text)
                    assert outcome is not None
                    _assert_clean(outcome)
                    first = _first_text({"summary": text}, "summary")
                    assert first is not None
                    _assert_clean(first)
                if limit in (40, 100, 120, 200):
                    line = _one_line(text, limit)
                    _assert_clean(line)

    for shift in _shifts:
        brief_text = _placed(ASSIGNMENT, 200 + shift, 360)
        brief = _brief_value(brief_text)
        assert isinstance(brief, str)
        _assert_clean(brief)


def _new_context(tmp_path: Path, name: str) -> BrainContext:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return make_context(root)


def test_resume_project_slim_and_full_mask_secret_at_every_cut(tmp_path: Path) -> None:
    context = _new_context(tmp_path, "resume")
    try:
        for index, shift in enumerate(_shifts):
            task_id = f"t{index:02d}"
            _legacy_event(
                context,
                "task_started",
                {
                    "task_id": task_id,
                    "goal": _placed(ASSIGNMENT, 299 + shift, 330),
                    "next_step": _placed(ASSIGNMENT, 499 + shift, 530),
                },
            )
            _legacy_event(context, "task_updated", {"task_id": task_id, "done": _placed(ASSIGNMENT, 400 + shift, 430)})
            _legacy_event(
                context, "task_blocked", {"task_id": task_id, "reason": _placed(ASSIGNMENT, 399 + shift, 430)}
            )
            _legacy_event(
                context,
                "handoff_created",
                {
                    "task_id": task_id,
                    "from_agent": _placed(ASSIGNMENT, 128 + shift, 160),
                    "to_agent": _placed(ASSIGNMENT, 128 + shift, 160),
                    "reason": _placed(ASSIGNMENT, 400 + shift, 430),
                    "commit_sha": _placed(ASSIGNMENT, 128 + shift, 160),
                    "open_questions": [_placed(ASSIGNMENT, 160 + shift, 190)],
                },
            )
            slim = resume_project_impl(context, detail="slim", include_git=False)
            assert slim.ok
            _assert_clean(slim.model_dump_json())
        full = resume_project_impl(context, detail="full", include_git=False)
        assert full.ok
        _assert_clean(full.model_dump_json())
    finally:
        context.repository.close()


def test_retrieve_memory_masks_secret_at_every_cut(tmp_path: Path) -> None:
    done_context = _new_context(tmp_path, "memory_done")
    try:
        for index, shift in enumerate(_shifts):
            task_id = f"t{index:02d}"
            _legacy_event(done_context, "task_started", {"task_id": task_id, "goal": "needle goal"})
            _legacy_event(
                done_context,
                "task_updated",
                {"task_id": task_id, "done": _placed(ASSIGNMENT, 400 + shift, 430, word="needle")},
            )
        result = retrieve_memory_impl(done_context, query="needle", top_k=50, limit=2000)
        assert result.ok
        _assert_clean(result.model_dump_json())
    finally:
        done_context.repository.close()

    outcome_context = _new_context(tmp_path, "memory_outcome")
    try:
        for index, shift in enumerate(_shifts):
            task_id = f"t{index:02d}"
            _legacy_event(outcome_context, "task_started", {"task_id": task_id, "goal": "needle goal"})
            _legacy_event(
                outcome_context,
                "task_completed",
                {"task_id": task_id, "solution": _placed(ASSIGNMENT, 400 + shift, 430, word="needle")},
            )
        result = retrieve_memory_impl(outcome_context, query="needle", top_k=50, limit=2000)
        assert result.ok
        _assert_clean(result.model_dump_json())
    finally:
        outcome_context.repository.close()

    decision_context = _new_context(tmp_path, "memory_decision")
    try:
        for shift in _shifts:
            _legacy_event(
                decision_context,
                "decision_recorded",
                {"title": _placed(ASSIGNMENT, 400 + shift, 430, word="needle")},
            )
        result = retrieve_memory_impl(decision_context, query="needle", top_k=50, limit=2000)
        assert result.ok
        _assert_clean(result.model_dump_json())
    finally:
        decision_context.repository.close()


def test_get_context_pack_masks_secret_before_every_cut(tmp_path: Path) -> None:
    context = _new_context(tmp_path, "pack")
    try:
        cut = _PREVIEW_MAX_CHARS - 1
        shifts = list(_shifts)
        for offset in range(0, len(shifts), 10):
            for shift in shifts[offset : offset + 10]:
                start = cut + shift - len("note=")
                if start < 0:
                    continue
                _legacy_event(
                    context,
                    "file_modified",
                    {"note": _placed(SK_SECRET, start, _PREVIEW_MAX_CHARS + 30)},
                    file_path="x.py",
                )
            pack = get_context_pack_impl(context, include_git=False)
            assert pack.ok
            _assert_clean(pack.model_dump_json())

        _legacy_event(context, "task_started", {"task_id": "t1", "goal": "needle note task"})
        _raw_memory(
            context,
            "mem-pin",
            _placed(ASSIGNMENT, 1999 - 10, 2030, word="needle"),
            tags=["task:t1"],
        )
        pack = get_context_pack_impl(context, task_id="t1", include_git=False)
        assert pack.ok
        text = pack.model_dump_json()
        assert "mem-pin" in text
        _assert_clean(text)
    finally:
        context.repository.close()


def test_stringified_stored_dicts_are_masked_before_embedding(tmp_path: Path) -> None:
    context = _new_context(tmp_path, "stringify")
    try:
        payload_dict = {"password": "p9x", "api_key": "s9k2x", "note": ASSIGNMENT}
        _legacy_event(context, "task_started", {"task_id": "t-goal", "goal": payload_dict})
        session_id = context.active_session.id if context.active_session is not None else 0
        _legacy_event(
            context,
            "session_summary",
            {
                "session_id": session_id,
                "status": "closed",
                "goals": [payload_dict],
                "errors": [payload_dict],
            },
        )
        _legacy_event(context, "task_started", {"task_id": "t-split", "goal": "needle split task"})
        _legacy_event(
            context,
            "task_updated",
            {"task_id": "t-split", "done": 'needle dbPassword="Zx81;fake-value"'},
        )
        result = retrieve_memory_impl(context, query="password", top_k=50, limit=2000)
        assert result.ok
        _assert_clean(result.model_dump_json())
        split_result = retrieve_memory_impl(context, query="needle", top_k=50, limit=2000)
        assert split_result.ok
        _assert_clean(split_result.model_dump_json())

        session = context.repository.list_sessions(project_path=context.project_path)[0]
        visible = context.repository.list_visible_events(project_path=context.project_path, limit=200)
        summary = build_session_summary(session, visible, status="closed", reason="x")
        _assert_clean(json.dumps(summary, default=str))
        items = build_session_items(visible, SemanticMemory())
        _assert_clean(json.dumps([item.to_dict() for item in items], default=str))

        _legacy_event(context, "task_created", {"task_id": "t-created", "goal": payload_dict})
        _legacy_event(
            context,
            "selection_decision",
            {"task_id": "t-created", "reason": payload_dict, "breakdown": payload_dict, "agent_id": "a"},
        )
        dashboard = get_observability_dashboard_impl(context, limit=200, include_exports=True)
        assert dashboard.ok
        _assert_clean(dashboard.model_dump_json())
    finally:
        context.repository.close()


def test_session_start_hook_masks_cut_secrets(tmp_path: Path) -> None:
    for limit in (40, 100, 120, 200):
        for shift in _shifts:
            text = _placed(ASSIGNMENT, limit + shift, limit + 30)
            _assert_clean(_one_line(text, limit))
    for shift in _shifts:
        scan = _TurnScan(prompt=_placed(ASSIGNMENT, 120 + shift, 160), completed=["task-one", "task-two"])
        reason = _scope_stop_reason(scan)
        assert reason is not None
        _assert_clean(reason)

    context = _new_context(tmp_path, "hook")
    try:
        project = Path(context.project_path)
        for shift in _shifts:
            _legacy_event(
                context,
                "task_started",
                {
                    "task_id": "t1",
                    "goal": _placed(ASSIGNMENT, 100 - len("- t1 | ") + shift, 140),
                    "next_step": _placed(ASSIGNMENT, 200 - len("Continue with t1, next: ") + shift, 240),
                },
            )
            handle = _claude_session_start(context.repository, project, "agent-a", "s-hook")
            _assert_clean(json.dumps(handle))
    finally:
        context.repository.close()


def test_hook_post_tool_masks_summary_before_cut(tmp_path: Path) -> None:
    from allbrain.cli._hooks import hook_post_tool

    context = _new_context(tmp_path, "post_tool")
    try:
        for shift in _shifts:
            result = hook_post_tool(
                context.repository,
                Path(context.project_path),
                "agent-a",
                "x.py",
                {"tool_name": "Write", "ok": True, "summary": _placed(ASSIGNMENT, 200 + shift, 260)},
                event_type="file_modified",
            )
            event = context.repository.get_event(result["event_id"])
            assert event is not None
            _assert_clean(json.dumps(event.payload, default=str))
    finally:
        context.repository.close()
