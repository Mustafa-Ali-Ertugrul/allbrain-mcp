from __future__ import annotations

from types import SimpleNamespace

import pytest
from allbrain_sdk import (
    AllBrainClient,
    AllBrainProtocolError,
    AllBrainToolError,
    EventRecord,
)

from .conftest import FakeMCPClient, response


@pytest.mark.asyncio
async def test_save_event_maps_friendly_arguments_and_validates_response() -> None:
    client = AllBrainClient(project=".", agent="code-agent", db_path="brain.db")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "id": "01900000-0000-7000-8000-000000000001",
                        "project_id": 1,
                        "session_id": 2,
                        "agent_id": "code-agent",
                        "type": "task_started",
                        "source": "agent",
                        "payload": {"task": "implement auth"},
                        "created_at": "2026-07-02T20:00:00Z",
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]

    event = await client.save_event("task_started", {"task": "implement auth"}, importance=4)

    assert event.agent_id == "code-agent"
    assert fake.calls == [
        (
            "save_event",
            {"type": "task_started", "payload": {"task": "implement auth"}, "importance": 4},
        )
    ]


@pytest.mark.asyncio
async def test_tool_error_becomes_typed_exception() -> None:
    client = AllBrainClient(project=".", agent="security-agent")
    client._client = FakeMCPClient([response({"ok": False, "error": "invalid event", "data": None})])  # type: ignore[assignment]

    with pytest.raises(AllBrainToolError, match="invalid event"):
        await client.save_event("not-valid", {})


@pytest.mark.asyncio
async def test_protocol_error_and_disconnected_client_are_explicit() -> None:
    client = AllBrainClient(project=".", agent="security-agent")
    with pytest.raises(AllBrainProtocolError, match="not connected"):
        await client.list_events()

    client._client = FakeMCPClient([response(None, is_error=True)])  # type: ignore[assignment]
    with pytest.raises(AllBrainProtocolError, match="MCP tool 'list_events' failed"):
        await client.list_events()


@pytest.mark.asyncio
async def test_create_task_returns_typed_result_with_queue() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "id": "ev-create-1",
                        "project_id": 1,
                        "session_id": 2,
                        "agent_id": "code-agent",
                        "type": "task_created",
                        "source": "allbrain",
                        "payload": {"task_id": "t-1", "goal": "implement auth"},
                        "created_at": "2026-07-17T09:00:00Z",
                        "queue": {"queue_item_id": "q-1", "state": "queued"},
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]
    result = await client.create_task("implement auth", enqueue=True, agent_id="code-agent")
    assert result.id == "ev-create-1"
    assert result.queue is not None
    assert result.queue["queue_item_id"] == "q-1"
    assert fake.calls[0][0] == "create_task"
    assert fake.calls[0][1]["enqueue"] is True
    assert fake.calls[0][1]["priority"] == 3


@pytest.mark.asyncio
async def test_assign_task_returns_event_decision_and_assignment() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "event": {
                            "id": "ev-assign",
                            "project_id": 1,
                            "session_id": 2,
                            "agent_id": "codex",
                            "type": "task_assigned",
                            "source": "allbrain",
                            "payload": {"task_id": "t-1", "agent_id": "codex"},
                            "created_at": "2026-07-17T09:01:00Z",
                        },
                        "decision_event": {
                            "id": "ev-decision",
                            "project_id": 1,
                            "session_id": 2,
                            "agent_id": "codex",
                            "type": "selection_decision",
                            "source": "allbrain",
                            "payload": {"task_id": "t-1"},
                            "created_at": "2026-07-17T09:01:01Z",
                        },
                        "assignment": {
                            "agent_id": "codex",
                            "score": 0.85,
                            "reason": "highest_score",
                            "breakdown": {"capability_score": 0.9},
                            "candidate_agents": [],
                        },
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]
    result = await client.assign_task("t-1")
    assert isinstance(result.event, EventRecord)
    assert result.event.id == "ev-assign"
    assert result.decision_event.id == "ev-decision"
    assert result.assignment.agent_id == "codex"
    assert result.assignment.score == 0.85
    assert fake.calls[0] == ("assign_task", {"task_id": "t-1", "limit": 5000})


@pytest.mark.asyncio
async def test_get_task_graph_returns_views() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "task_view": {"tasks": {"t-1": {"goal": "g"}}},
                        "task_graph": {"nodes": [], "edges": []},
                        "agent_state": {"codex": {"assigned_count": 1}},
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]
    result = await client.get_task_graph(limit=1000)
    assert result.task_view["tasks"]["t-1"]["goal"] == "g"
    assert result.agent_state["codex"]["assigned_count"] == 1
    assert fake.calls[0] == ("get_task_graph", {"limit": 1000})


@pytest.mark.asyncio
async def test_run_decision_pipeline_proxies_flags() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "run_id": "run-1",
                        "objective": {"goal": "ship v1"},
                        "decision": {"state": "DECISION"},
                        "stages": [{"name": "governance_precheck"}],
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]
    result = await client.run_decision_pipeline(
        {"goal": "ship v1"},
        enable_counterfactual=True,
        enable_foresight=True,
    )
    assert result.run_id == "run-1"
    assert fake.calls[0][0] == "run_decision_pipeline"
    args = fake.calls[0][1]
    assert args["objective"] == {"goal": "ship v1"}
    assert args["enable_counterfactual"] is True
    assert args["enable_foresight"] is True


@pytest.mark.asyncio
async def test_get_context_pack_omits_nullables() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response(
                {
                    "ok": True,
                    "data": {
                        "project_resume": {"next_step": "review"},
                        "sessions": [],
                        "memory": [{"score": 0.8}],
                        "recent_events": [],
                    },
                }
            )
        ]
    )
    client._client = fake  # type: ignore[assignment]
    result = await client.get_context_pack(window_hours=48, top_k=10)
    assert result.project_resume["next_step"] == "review"
    assert result.memory[0]["score"] == 0.8
    args = fake.calls[0][1]
    assert args["window_hours"] == 48
    assert args["top_k"] == 10
    # Nullables should not appear when None
    assert "task_id" not in args
    assert "query" not in args


@pytest.mark.asyncio
async def test_detect_conflicts_passes_threshold() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient([response({"ok": True, "data": {"conflicts": [{"id": "c1"}], "count": 1, "threshold": 0.8}})])
    client._client = fake  # type: ignore[assignment]
    result = await client.detect_conflicts(threshold=0.8, limit=1000)
    assert result.count == 1
    assert result.conflicts[0]["id"] == "c1"
    assert fake.calls[0] == ("detect_conflicts", {"limit": 1000, "threshold": 0.8})


@pytest.mark.asyncio
async def test_connect_and_close_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    import allbrain_sdk.client as client_mod

    transport_calls: list[tuple[str, list[str], str | None, dict[str, str] | None]] = []
    lifecycle_events: list[str] = []

    class DummyTransport:
        def __init__(
            self, command: str, args: list[str], env: dict[str, str] | None = None, cwd: str | None = None
        ) -> None:
            transport_calls.append((command, args, cwd, env))

    class DummyFastMCPClient:
        def __init__(self, transport: object, *, timeout: float) -> None:
            self.transport = transport
            self.timeout = timeout

        async def __aenter__(self) -> DummyFastMCPClient:
            lifecycle_events.append("enter")
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            lifecycle_events.append("exit")

    monkeypatch.setattr(client_mod, "StdioTransport", DummyTransport)
    monkeypatch.setattr(client_mod, "Client", DummyFastMCPClient)
    monkeypatch.setenv("ALLBRAIN_ALLOWED_PROJECT_ROOTS", "roots")
    monkeypatch.setenv("ALLBRAIN_DATABASE_URL", "sqlite:///other.db")

    async with AllBrainClient(
        project="proj",
        agent="worker-1",
        db_path="db.sqlite",
        server_cwd="srv",
        tool_profile="full",
        timeout_seconds=45.0,
    ) as client:
        assert client._client is not None
        # Second connect() is a no-op
        assert await client.connect() is client

    assert client._client is None
    assert lifecycle_events == ["enter", "exit"]
    cmd, args, cwd, env = transport_calls[0]
    assert env == {"ALLBRAIN_ALLOWED_PROJECT_ROOTS": "roots"}
    assert cmd == "uv"
    assert "--tool-profile" in args and "full" in args
    assert "--db-path" in args and "db.sqlite" in args
    assert cwd == "srv"

    # Explicit connect/close
    monkeypatch.delenv("ALLBRAIN_ALLOWED_PROJECT_ROOTS")
    client2 = AllBrainClient(project=".", agent="worker-2")
    await client2.connect()
    assert transport_calls[1][3] is None
    assert client2._client is not None
    await client2.close()
    assert client2._client is None


@pytest.mark.asyncio
async def test_call_tool_escape_hatch_and_core_profile_methods() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response({"ok": True, "data": {"custom": 42}}),
            response({"ok": True, "data": {"matches": [{"id": "m1"}], "mode": "similar_workflows"}}),
            response({"ok": True, "data": {"branch": "main", "commits": []}}),
            response({"ok": True, "data": {"next_step": "ship", "task_counts": {"open": 1}}}),
            response({"ok": True, "data": {"snapshot_id": 7, "reused": False}}),
        ]
    )
    client._client = fake  # type: ignore[assignment]

    assert await client.call_tool("any_tool", {"x": 1}) == {"custom": 42}
    mem = await client.retrieve_memory(
        "auth",
        scope="project",
        kind="decision",
        top_k=3,
        limit=100,
        all_projects=True,
        include_embeddings=True,
    )
    assert mem["matches"] == [{"id": "m1"}]
    git = await client.git_info(info_type="status", limit=10, include_diff=True, paths=["src/auth.py"])
    assert git["branch"] == "main"
    orch = await client.orchestrate_project(limit=150, include_git=False, detail="full")
    assert orch["next_step"] == "ship"
    snap = await client.create_snapshot(limit=500, include_derived=True, force=True)
    assert snap["snapshot_id"] == 7

    assert fake.calls == [
        ("any_tool", {"x": 1}),
        (
            "retrieve_memory",
            {
                "query": "auth",
                "scope": "project",
                "top_k": 3,
                "limit": 100,
                "all_projects": True,
                "include_embeddings": True,
                "include_superseded": False,
                "kind": "decision",
            },
        ),
        ("git_info", {"info_type": "status", "limit": 10, "include_diff": True, "paths": ["src/auth.py"]}),
        ("orchestrate_project", {"limit": 150, "include_git": False, "detail": "full"}),
        ("create_snapshot", {"limit": 500, "include_derived": True, "force": True}),
    ]


@pytest.mark.asyncio
async def test_workflow_methods_and_updated_parameters() -> None:
    event_dict = {
        "id": "01900000-0000-7000-8000-000000000099",
        "project_id": 1,
        "session_id": 2,
        "agent_id": "code-agent",
        "type": "note",
        "source": "agent",
        "payload": {"k": "v"},
        "created_at": "2026-07-02T20:00:00Z",
    }
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient(
        [
            response({"ok": True, "data": {"events": [event_dict], "next_cursor": "c-2", "has_more": True}}),
            response({"ok": True, "data": {"events": [event_dict], "count": 1}}),
            response({"ok": True, "data": {"relations": [], "entity": "auth"}}),
            response({"ok": True, "data": {"claimed": True, "queue_item_id": "q-1", "lease_id": "l-1"}}),
            response({"ok": True, "data": {"renewed": True, "lease_id": "l-1"}}),
            response({"ok": True, "data": {"completed": True, "queue_item_id": "q-1"}}),
            response({"ok": True, "data": {"failed": True, "requeued": False}}),
            response({"ok": True, "data": {"session_id": 5, "status": "closed"}}),
            response({"ok": True, "data": {"session_count": 3}}),
            response({"ok": True, "data": {"next_step": "continue"}}),
            response(
                {
                    "ok": True,
                    "data": {
                        "project_resume": {},
                        "sessions": [],
                        "memory": [],
                        "recent_events": [],
                    },
                }
            ),
            response(
                {
                    "ok": True,
                    "data": {
                        "run_id": "r-2",
                        "objective": {"goal": "test"},
                        "decision": {"state": "DECISION"},
                        "stages": [],
                    },
                }
            ),
        ]
    )
    client._client = fake  # type: ignore[assignment]

    events = await client.list_events(
        cursor="c-1",
        summary=True,
        include_quarantined=True,
        order="desc",
        limit=10,
    )
    assert len(events) == 1 and events[0].id == event_dict["id"]

    batch = await client.save_events([{"type": "note", "payload": {"k": "v"}}])
    assert batch["count"] == 1

    kg = await client.query_knowledge_graph(entity="auth", as_of="2026-07-02T00:00:00Z", limit=50, full_history=True)
    assert kg["entity"] == "auth"

    claimed = await client.claim_task(workflow_id="wf-1", lease_ttl_seconds=60)
    assert claimed["claimed"] is True

    renewed = await client.renew_task_lease("q-1", "l-1", lease_ttl_seconds=90)
    assert renewed["renewed"] is True

    completed = await client.complete_task("q-1", "l-1", "done", artifacts=["a.py"])
    assert completed["completed"] is True

    failed = await client.fail_task("q-1", "l-1", "boom", requeue=False)
    assert failed["requeued"] is False

    closed = await client.close_session(5, reason="completed")
    assert closed["status"] == "closed"

    summary = await client.summarize_sessions(limit=25, include_empty=True, detail_limit=5)
    assert summary["session_count"] == 3

    resumed = await client.resume_project(limit=100, detail="full", include_quarantined=True)
    assert resumed.next_step == "continue"

    await client.get_context_pack(task_id="t-1", query="auth", full_history=True)

    await client.run_decision_pipeline(
        {"goal": "test"},
        simulate_before_execute=True,
        counterfactual_limit=100,
        regret_threshold=0.4,
        scenarios_limit=200,
        scenario_recommendation_threshold=0.6,
        foresight_limit=300,
        max_horizon=4,
    )

    assert fake.calls[0] == (
        "list_events",
        {"limit": 10, "cursor": "c-1", "summary": True, "include_quarantined": True, "order": "desc"},
    )
    assert fake.calls[1] == ("save_events", {"events": [{"type": "note", "payload": {"k": "v"}}]})
    assert fake.calls[2] == (
        "query_knowledge_graph",
        {"limit": 50, "full_history": True, "entity": "auth", "as_of": "2026-07-02T00:00:00Z"},
    )
    assert fake.calls[3] == (
        "claim_task",
        {
            "lease_ttl_seconds": 60,
            "include_shared_pool": True,
            "rescue_expired": True,
            "workflow_id": "wf-1",
        },
    )
    assert fake.calls[4] == ("renew_task_lease", {"queue_item_id": "q-1", "lease_id": "l-1", "lease_ttl_seconds": 90})
    assert fake.calls[5] == (
        "complete_task",
        {"queue_item_id": "q-1", "lease_id": "l-1", "output": "done", "artifacts": ["a.py"]},
    )
    assert fake.calls[6] == (
        "fail_task",
        {"queue_item_id": "q-1", "lease_id": "l-1", "reason": "boom", "requeue": False},
    )
    assert fake.calls[7] == ("close_session", {"session_id": 5, "reason": "completed"})
    assert fake.calls[8] == ("summarize_sessions", {"limit": 25, "include_empty": True, "detail_limit": 5})
    assert fake.calls[9] == (
        "resume_project",
        {"limit": 100, "include_git": True, "use_snapshot": True, "detail": "full", "include_quarantined": True},
    )
    assert fake.calls[10][1]["full_history"] is True
    pipeline_args = fake.calls[11][1]
    assert pipeline_args["simulate_before_execute"] is True
    assert pipeline_args["counterfactual_limit"] == 100
    assert pipeline_args["regret_threshold"] == 0.4
    assert pipeline_args["scenarios_limit"] == 200
    assert pipeline_args["scenario_recommendation_threshold"] == 0.6
    assert pipeline_args["foresight_limit"] == 300
    assert pipeline_args["max_horizon"] == 4


@pytest.mark.asyncio
async def test_all_new_coordination_and_memory_sdk_methods() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    responses = [response({"ok": True, "data": {"res": i}}) for i in range(17)]
    fake = FakeMCPClient(responses)
    client._client = fake  # type: ignore[assignment]

    await client.remember("decision", "Auth switch", "Use JWT", rationale="Fast", files=["auth.py"], tags=["security"])
    await client.supersede_memory("mem-1", "Auth v2", "Use RS256", importance=4)
    await client.manage_memory("mem-1", action="pin")
    await client.get_file_history("src/main.py", limit=10, include_symbols=True)
    await client.get_event("ev-123")
    await client.upsert_relation("auth", "depends_on", "crypto", cardinality="many")
    await client.claim_paths(["src/api.py"], reason="refactoring", ttl_seconds=600)
    await client.release_paths(paths=["src/api.py"], lock_ids=["lock-1"])
    await client.list_locks(path_prefix="src/")
    await client.send_message("verifier", "Please review", channel="review", requires_ack=True)
    await client.read_inbox(unread_only=True, limit=20)
    await client.ack_message("msg-42")
    await client.wait_for_events(since_position=100, types=["task_completed"], timeout_seconds=2.0)
    await client.request_approval("deploy", "Deploy to prod", task_id="task-deploy", details={"env": "prod"})
    await client.resolve_approval("appr-1", "approved", comment="Looks good")
    await client.list_approvals(status="pending", limit=10)
    await client.resume_with_intent(limit=2000, detail="slim")

    call_tools = [c[0] for c in fake.calls]
    assert call_tools == [
        "remember",
        "supersede_memory",
        "manage_memory",
        "get_file_history",
        "get_event",
        "upsert_relation",
        "claim_paths",
        "release_paths",
        "list_locks",
        "send_message",
        "read_inbox",
        "ack_message",
        "wait_for_events",
        "request_approval",
        "resolve_approval",
        "list_approvals",
        "resume_with_intent",
    ]


@pytest.mark.asyncio
async def test_save_events_forwards_batch_key() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient([response({"ok": True, "data": {"count": 2, "batch_key": "k-1"}})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.save_events([{"type": "note", "payload": {"k": "v"}}], batch_key="k-1")
    assert result == {"count": 2, "batch_key": "k-1"}
    assert fake.calls == [
        (
            "save_events",
            {"events": [{"type": "note", "payload": {"k": "v"}}], "batch_key": "k-1"},
        )
    ]


@pytest.mark.asyncio
async def test_save_events_without_batch_key_stays_legacy() -> None:
    client = AllBrainClient(project=".", agent="code-agent")
    fake = FakeMCPClient([response({"ok": True, "data": {"count": 1}})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.save_events([{"type": "note", "payload": {"k": "v"}}])
    assert result == {"count": 1}
    assert fake.calls == [("save_events", {"events": [{"type": "note", "payload": {"k": "v"}}]})]


@pytest.mark.asyncio
async def test_list_quarantined_memories_sdk() -> None:
    client = AllBrainClient(project=".", agent="reviewer")
    fake = FakeMCPClient([response({"ok": True, "data": {"memories": [], "count": 0}})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.list_quarantined_memories(scope="project", limit=10)
    assert result == {"memories": [], "count": 0}
    assert fake.calls == [("list_quarantined_memories", {"scope": "project", "limit": 10})]


@pytest.mark.asyncio
async def test_promote_memory_sdk() -> None:
    client = AllBrainClient(project=".", agent="reviewer")
    fake = FakeMCPClient([response({"ok": True, "data": {"id": "mem-1", "status": "active"}})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.promote_memory("mem-1")
    assert result == {"id": "mem-1", "status": "active"}
    assert fake.calls == [("promote_memory", {"memory_id": "mem-1"})]


@pytest.mark.asyncio
async def test_review_quarantined_sdk() -> None:
    client = AllBrainClient(project=".", agent="reviewer")
    fake = FakeMCPClient([response({"ok": True, "data": []})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.review_quarantined(limit=20)
    assert result == []
    assert fake.calls == [("review_quarantined", {"limit": 20})]


@pytest.mark.asyncio
async def test_promote_event_sdk() -> None:
    client = AllBrainClient(project=".", agent="reviewer")
    fake = FakeMCPClient([response({"ok": True, "data": {"id": "ev-lifted"}})])  # type: ignore[assignment]
    client._client = fake  # type: ignore[assignment]

    result = await client.promote_event("ev-123")
    assert result == {"id": "ev-lifted"}
    assert fake.calls == [("promote_event", {"event_id": "ev-123"})]
