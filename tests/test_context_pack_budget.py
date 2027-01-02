"""Budget and session-detail reporting for get_context_pack."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlmodel import Session as DbSession
from sqlmodel import col, select

from allbrain.core.tokens import estimate_tokens
from allbrain.models.entities import Session
from allbrain.server.context import BrainContext
from allbrain.server.tools.context_pack import _pack_size, _trim_pack_to_budget, get_context_pack_impl
from allbrain.server.tools.events import save_event_impl
from allbrain.server.tools.knowledge_graph import upsert_relation_impl
from tests._helpers import make_context


def _seed_pack(context: BrainContext, *, events: int = 40) -> None:
    for index in range(events):
        saved = save_event_impl(
            context,
            type="goal_set",
            payload={"goal": "x" * 300, "task_id": f"task-{index}"},
            file_path=f"file-{index % 7}.py",
        )
        assert saved.ok, saved.error
    for index in range(6):
        related = upsert_relation_impl(
            context,
            subject=f"svc-{index}",
            predicate="depends_on",
            object=f"db-{index}",
        )
        assert related.ok, related.error


def _backdate_first_sessions(context: BrainContext, *, count: int, hours: int) -> None:
    started_at = datetime.now(UTC) - timedelta(hours=hours)
    with DbSession(context.repository.engine) as db:
        sessions = db.exec(select(Session).order_by(col(Session.id))).all()
        for session in sessions[:count]:
            session.started_at = started_at
            db.add(session)
        db.commit()


def test_budget_fields_reported_when_requested_budget_is_roomy(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context)

    result = get_context_pack_impl(context, include_git=False, max_tokens=100000)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["token_budget"] == 100000
    assert pack["trimmed"] is False
    assert pack["token_budget_exceeded"] is False
    assert pack["trimmed_sections"] == []
    assert pack["token_count"] == estimate_tokens(json.dumps(pack, ensure_ascii=False, default=str))


def test_budget_fields_reported_without_max_tokens(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context)

    result = get_context_pack_impl(context, include_git=False)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["token_budget"] is None
    assert pack["trimmed"] is False
    assert pack["token_budget_exceeded"] is False
    assert pack["trimmed_sections"] == []
    assert pack["token_count"] > 0


def test_trim_reports_which_sections_budget_dropped(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context)

    result = get_context_pack_impl(context, include_git=False, max_tokens=1000)
    assert result.ok is True, result.error
    pack = result.data
    assert pack["trimmed"] is True
    assert pack["token_budget"] == 1000
    assert pack["trimmed_sections"]
    assert all(isinstance(name, str) and name for name in pack["trimmed_sections"])
    assert pack["trimmed_sections"] == sorted(pack["trimmed_sections"])


def test_trim_decision_is_repeatable(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context)

    first = get_context_pack_impl(context, include_git=False, max_tokens=6000, event_limit=30)
    second = get_context_pack_impl(context, include_git=False, max_tokens=6000, event_limit=30)
    assert first.ok is True, first.error
    assert second.ok is True, second.error
    assert first.data["trimmed"] == second.data["trimmed"]
    assert first.data["token_budget"] == second.data["token_budget"] == 6000
    assert first.data["trimmed_sections"] == second.data["trimmed_sections"]
    assert [item["latest_event_id"] for item in first.data["file_history"]] == [
        item["latest_event_id"] for item in second.data["file_history"]
    ]
    assert first.data["knowledge_graph"]["relations"] == second.data["knowledge_graph"]["relations"]


def test_session_detail_limit_backfills_to_requested_count(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for index in range(19):
        context.repository.create_session(context.project_path, f"agent-{index}")
    _backdate_first_sessions(context, count=17, hours=48)

    result = get_context_pack_impl(
        context,
        include_git=False,
        session_limit=20,
        session_detail_limit=10,
        window_hours=24,
    )
    assert result.ok is True, result.error
    sessions = result.data["sessions"]
    selection = sessions["detail_selection"]
    assert len(sessions["details"]) == 10
    assert selection["requested"] == 10
    assert selection["returned"] == 10
    assert selection["available"] == 20
    assert selection["out_of_window"] == 17
    assert selection["backfilled"] == 7
    assert selection["backfilled_from_outside_window"] is True
    assert selection["shortfall_reason"] is None


def test_session_pool_is_not_capped_by_session_limit(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    for index in range(19):
        context.repository.create_session(context.project_path, f"agent-{index}")

    result = get_context_pack_impl(
        context,
        include_git=False,
        session_limit=5,
        session_detail_limit=10,
        window_hours=24,
    )
    assert result.ok is True, result.error
    sessions = result.data["sessions"]
    selection = sessions["detail_selection"]
    assert sessions["session_count"] == 5
    assert len(sessions["details"]) == 10
    assert selection["requested"] == 10
    assert selection["available"] == 10
    assert selection["returned"] == 10
    assert selection["out_of_window"] == 0
    assert selection["backfilled"] == 0
    assert selection["backfilled_from_outside_window"] is False
    assert selection["shortfall_reason"] is None


def test_session_detail_limit_reports_shortfall(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    context.repository.create_session(context.project_path, "agent-a")
    context.repository.create_session(context.project_path, "agent-b")

    result = get_context_pack_impl(context, include_git=False, session_detail_limit=10)
    assert result.ok is True, result.error
    sessions = result.data["sessions"]
    selection = sessions["detail_selection"]
    assert len(sessions["details"]) == 3
    assert selection["requested"] == 10
    assert selection["returned"] == 3
    assert selection["available"] == 3
    assert selection["out_of_window"] == 0
    assert selection["backfilled"] == 0
    assert selection["backfilled_from_outside_window"] is False
    assert selection["shortfall_reason"] == "not_enough_sessions"


def test_budget_exceeded_flag_uses_final_size(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context)

    for max_tokens in (100, 200, 1000, 6000):
        result = get_context_pack_impl(context, include_git=False, max_tokens=max_tokens)
        assert result.ok is True, result.error
        pack = result.data
        assert pack["token_count"] == estimate_tokens(json.dumps(pack, ensure_ascii=False, default=str))
        assert pack["token_budget_exceeded"] == (pack["token_count"] > max_tokens)


def test_untrimmable_pack_reports_why_budget_is_exceeded() -> None:
    pack = {"blob": "x" * 320}

    trimmed = _trim_pack_to_budget(pack, 100)

    assert trimmed["trimmed"] is False
    assert trimmed["trimmed_sections"] == []
    assert trimmed["token_count"] == estimate_tokens(json.dumps(trimmed, ensure_ascii=False, default=str))
    assert trimmed["token_count"] > 100
    assert trimmed["token_budget_exceeded"] is True
    assert trimmed["budget_exceeded_reason"] == "no_trimmable_sections"


def test_pack_size_measures_characters_not_tokens() -> None:
    payload = {"k": "x" * 400}
    assert _pack_size(payload) == len(json.dumps(payload, ensure_ascii=False, default=str))
    assert _pack_size(payload) > 400


def test_session_detail_returned_after_budget_trim(tmp_path: Path) -> None:
    context = make_context(tmp_path)
    _seed_pack(context, events=100)
    for index in range(10):
        assert context.repository.create_session(context.project_path, f"agent-{index}-{'x' * 600}")

    common_kwargs = {
        "include_git": False,
        "session_limit": 20,
        "session_detail_limit": 10,
        "event_limit": 100,
    }

    base = get_context_pack_impl(context, **common_kwargs)
    assert base.ok is True, base.error
    base_selection = base.data["sessions"]["detail_selection"]
    assert len(base.data["sessions"]["details"]) == 10
    assert base_selection["requested"] == 10
    assert base_selection["returned"] == 10
    assert base_selection["available"] == 11
    assert base_selection["out_of_window"] == 0
    assert base_selection["backfilled"] == 0
    assert base_selection["backfilled_from_outside_window"] is False
    assert base_selection["shortfall_reason"] is None

    for max_tokens, expected_details in ((6000, 2), (200, 0)):
        result = get_context_pack_impl(context, max_tokens=max_tokens, **common_kwargs)
        assert result.ok is True, result.error
        pack = result.data
        sessions = pack["sessions"]
        selection = sessions["detail_selection"]

        assert len(sessions["details"]) == expected_details
        assert selection["requested"] == 10
        assert selection["returned"] == len(sessions["details"])
        assert selection["available"] == 11
        assert selection["out_of_window"] == 0
        assert selection["backfilled"] == 0
        assert selection["backfilled_from_outside_window"] is False
        assert selection["shortfall_reason"] == "trimmed_by_budget"

        assert pack["token_count"] == estimate_tokens(json.dumps(pack, ensure_ascii=False, default=str))
        assert pack["token_budget_exceeded"] == (pack["token_count"] > max_tokens)
