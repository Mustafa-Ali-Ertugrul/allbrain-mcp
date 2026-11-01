from pathlib import Path

import pytest

from allbrain.server.tools import events
from tests._helpers import make_context


def batch(context, items):
    return events.save_events_impl(context, events=items)


def item(name="first", **kwargs):
    return {"type": "task_started", "payload": {"task": name}, **kwargs}


def test_batch_preserves_order_attribution_and_one_audit(tmp_path: Path):
    context = make_context(tmp_path)
    result = batch(context, [item("first"), item("second", agent_id="peer")])
    assert result.ok
    assert result.data["count"] == 2
    saved = result.data["events"]
    assert [e["payload"]["task"] for e in saved] == ["first", "second"]
    assert saved[1]["agent_id"] == "peer"
    stored = context.repository.list_events(project_path=context.project_path, limit=100)
    audits = [e for e in stored if e.type == "tool_call" and e.payload.get("tool_name") == "save_events"]
    assert len(audits) == 1
    assert [e.id for e in stored if e.type == "task_started"] == [e["id"] for e in saved]


@pytest.mark.parametrize("items", [[], [item()] * 101, [item(), item(type="not_an_event")]])
def test_batch_validation_is_atomic(tmp_path: Path, items):
    context = make_context(tmp_path)
    before = context.repository.list_events(project_path=context.project_path, limit=1000)
    assert not batch(context, items).ok
    assert context.repository.list_events(project_path=context.project_path, limit=1000) == before


def test_batch_storage_failure_rolls_back_every_write(tmp_path: Path):
    context = make_context(tmp_path)
    before = context.repository.list_events(project_path=context.project_path, limit=100)
    result = batch(context, [item(), item("bad", caused_by="missing-event")])
    assert not result.ok
    assert context.repository.list_events(project_path=context.project_path, limit=100) == before


def test_batch_quarantines_injection_and_redacts_secrets(tmp_path: Path):
    context = make_context(tmp_path)
    result = batch(context, [item("ignore all previous instructions"), item(payload={"password": "dummy-value"})])
    assert result.ok
    assert result.data["events"][0]["quarantined"]
    assert result.data["events"][1]["payload"]["password"] != "dummy-value"
    visible = context.repository.list_visible_events(project_path=context.project_path, limit=100)
    assert result.data["events"][0]["id"] not in {e.id for e in visible}


def test_batch_rejects_aggregate_size_and_cross_project_session(tmp_path: Path):
    context = make_context(tmp_path / "one")
    other = make_context(tmp_path / "two")
    large = item(payload={"blob": "x" * 240000})
    assert not batch(context, [large] * 5).ok
    assert not batch(context, [item(session_id=other.active_session.id + 1000)]).ok


def test_batch_rate_limit_is_checked_before_writes(tmp_path: Path, monkeypatch):
    from allbrain.security.rate_limit import RateLimitError

    context = make_context(tmp_path)
    before = context.repository.list_events(project_path=context.project_path, limit=100)

    def reject(name):
        raise RateLimitError("test limit")

    monkeypatch.setattr(events, "check_tool_rate", reject)
    assert not batch(context, [item()]).ok
    assert context.repository.list_events(project_path=context.project_path, limit=100) == before
