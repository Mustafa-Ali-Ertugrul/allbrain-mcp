"""Regression tests for GitBrain hardening, EventReplayEngine frame immutability &
tolerance prefixes, WorkflowGraphBuilder learned_from edges, and entity-filtered
knowledge graph conflict detection.
"""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from allbrain.domains.analysis.drift import make_payload as make_drift_payload
from allbrain.domains.analysis.graph.knowledge_graph import build_knowledge_graph
from allbrain.domains.analysis.graph.workflow_graph_builder import WorkflowGraphBuilder
from allbrain.domains.memory.foundations import current_payload_version
from allbrain.domains.memory.foundations.tolerance import (
    KNOWN_EVENT_PREFIXES,
    is_known_event,
)
from allbrain.domains.memory.gitbrain.parser import GitBrain
from allbrain.domains.memory.replay.event_replay_engine import EventReplayEngine
from allbrain.events import EventType
from allbrain.models.schemas import EventRead, ToolResult, UserInputError
from allbrain.server.context import BrainContext
from allbrain.server.tools.git import (
    _validate_info_type,
    git_info_impl,
    register_tools,
)


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }


def _init_unborn_repo(repo_path: Path) -> None:
    repo_path.mkdir(parents=True, exist_ok=True)
    env = _git_env()
    subprocess.run(["git", "init", "-q"], cwd=repo_path, check=True, env=env)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=repo_path, check=True, env=env)
    subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=repo_path, check=True, env=env)


def _init_committed_repo(repo_path: Path) -> None:
    _init_unborn_repo(repo_path)
    env = _git_env()
    (repo_path / "README.md").write_text("# test\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo_path, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_path, check=True, env=env)


def _make_event(
    event_type: str,
    *,
    event_id: str | None = None,
    payload: dict | None = None,
    caused_by: str | None = None,
    project_id: int = 1,
    agent_id: str = "agent-1",
) -> EventRead:
    return EventRead(
        id=event_id or str(uuid4()),
        project_id=project_id,
        session_id=1,
        agent_id=agent_id,
        type=event_type,
        source="test",
        file_path="",
        payload=payload if payload is not None else {},
        task_hint="",
        importance=1,
        created_at=datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC),
        caused_by=caused_by,
        payload_version=current_payload_version(),
    )


class TestGitBrainHardeningAndBugs:
    def test_unborn_repo_returns_untracked_files_and_branch(self, tmp_path: Path) -> None:
        repo_path = tmp_path / "unborn"
        _init_unborn_repo(repo_path)
        (repo_path / "untracked.py").write_text("x = 1\n", encoding="utf-8")

        with GitBrain(repo_path) as brain:
            ctx = brain.build_git_context()
            fp = brain.build_fingerprint()

        assert ctx["is_repo"] is True
        assert "untracked.py" in ctx["files"]
        assert isinstance(ctx["branch"], str) and len(ctx["branch"]) > 0
        assert fp["is_repo"] is True
        assert fp["head"] is None
        assert "untracked.py" in fp["files"]
        assert len(fp["files"]["untracked.py"]) == 64

    def test_diff_external_override_and_truncation(self, tmp_path: Path) -> None:
        assert "diff.external=" in " ".join(GitBrain._GIT_CONFIG_OVERRIDES)

        repo_path = tmp_path / "repo"
        _init_committed_repo(repo_path)
        canary = tmp_path / "DIFF_PWNED"
        cmd = f'cmd /c "echo PWNED > {canary}"' if sys.platform == "win32" else f"touch {canary}"
        subprocess.run(["git", "config", "diff.external", cmd], cwd=repo_path, check=True, env=_git_env())

        big_text = "line-" + ("a" * 120) + "\n"
        (repo_path / "README.md").write_text(big_text * 600, encoding="utf-8")

        with GitBrain(repo_path) as brain:
            ctx = brain.build_git_context()

        assert not canary.exists(), "diff.external must be neutralized by _GIT_CONFIG_OVERRIDES"
        assert ctx["diff"].endswith(GitBrain._DIFF_TRUNCATED_MARKER)
        assert len(ctx["diff"]) <= GitBrain._MAX_DIFF_CHARS + len(GitBrain._DIFF_TRUNCATED_MARKER)

    def test_changed_paths_between_dirty_file_then_committed_is_modified(self, tmp_path: Path) -> None:
        repo_path = tmp_path / "repo"
        _init_committed_repo(repo_path)
        env = _git_env()

        target = repo_path / "feature.py"
        target.write_text("def run():\n    return 1\n", encoding="utf-8", newline="\n")

        with GitBrain(repo_path) as brain:
            baseline = brain.build_fingerprint()
            assert "feature.py" in baseline["files"]

            subprocess.run(["git", "add", "feature.py"], cwd=repo_path, check=True, env=env)
            subprocess.run(["git", "commit", "-q", "-m", "commit feature"], cwd=repo_path, check=True, env=env)

            after = brain.build_fingerprint()
            assert "feature.py" not in after["files"]
            changes = brain.changed_paths_between(baseline, after)

        by_path = {item["path"]: item["change_kind"] for item in changes}
        assert by_path.get("feature.py") == "modified"

    def test_normalize_intent_priority_not_overwritten_by_docs(self, tmp_path: Path) -> None:
        brain = GitBrain(tmp_path / "non-repo")
        fix_with_md = brain._normalize(
            status="M src/app.py\nM README.md",
            diff="fix bug in parser",
            files=["src/app.py", "README.md"],
        )
        assert fix_with_md["intent"] == "fix"

        refactor_with_md = brain._normalize(
            status="M src/app.py\nM docs/guide.md",
            diff="refactor internal helper",
            files=["src/app.py", "docs/guide.md"],
        )
        assert refactor_with_md["intent"] == "refactor"

        test_with_md = brain._normalize(
            status="M tests/test_app.py\nM README.md",
            diff="add unit coverage",
            files=["tests/test_app.py", "README.md"],
        )
        assert test_with_md["intent"] == "test"

        docs_only = brain._normalize(
            status="M README.md",
            diff="update installation section",
            files=["README.md"],
        )
        assert docs_only["intent"] == "docs"


class TestGitInfoToolFixes:
    @pytest.fixture
    def mock_context(self, tmp_path: Path) -> MagicMock:
        ctx = MagicMock(spec=BrainContext)
        ctx.project_path = str(tmp_path)
        ctx.agent_name = "test-agent"
        return ctx

    def test_invalid_info_type_rejected_with_user_input_error(self, mock_context: MagicMock) -> None:
        with pytest.raises(UserInputError):
            _validate_info_type("bogus_mode")

        res = git_info_impl(mock_context, info_type="bogus_mode")
        assert res.ok is False
        assert res.error_code == "user_input_error"
        assert "Invalid info_type" in (res.error or "")

        mcp = MagicMock()
        register_tools(mcp, mock_context)
        tool_fn = mcp.tool.call_args[0][0]
        raw = tool_fn(info_type="bogus_mode")
        assert raw["ok"] is False
        assert raw["error_code"] == "user_input_error"

    def test_git_info_all_propagates_subcall_error(self, mock_context: MagicMock) -> None:
        mcp = MagicMock()
        register_tools(mcp, mock_context)
        tool_fn = mcp.tool.call_args[0][0]

        with (
            patch("allbrain.server.tools.git.get_git_context_impl") as mock_ctx,
            patch("allbrain.server.tools.git.get_git_status_impl") as mock_st,
            patch("allbrain.server.tools.git.get_recent_changes_impl") as mock_ch,
        ):
            mock_ctx.return_value = ToolResult(ok=True, data={"branch": "main"})
            mock_st.return_value = ToolResult(ok=True, data={"branch": "main"})
            mock_ch.return_value = ToolResult(ok=False, error="limit out of range", error_code="validation_error")
            out = tool_fn(info_type="all", limit=-5)

        assert out["ok"] is False
        assert out["error"] == "limit out of range"
        assert out["error_code"] == "validation_error"

    def test_git_info_all_reuses_single_gitbrain_and_single_audit(self, tmp_path: Path) -> None:
        repo_path = tmp_path / "repo"
        _init_committed_repo(repo_path)
        ctx = MagicMock(spec=BrainContext)
        ctx.project_path = str(repo_path)
        ctx.agent_name = "test-agent"

        real_cls = GitBrain
        created: list[GitBrain] = []

        def _spy_gitbrain(path):
            instance = real_cls(path)
            created.append(instance)
            return instance

        with (
            patch("allbrain.server.tools.git.GitBrain", side_effect=_spy_gitbrain),
            patch("allbrain.server.tools.git.bind_session_id", return_value=1),
            patch("allbrain.server.tools.git.audit_tool_call") as mock_audit,
        ):
            res = git_info_impl(ctx, info_type="all", limit=5)

        assert res.ok is True
        assert res.data["context"]["is_repo"] is True
        assert res.data["status"] == res.data["context"]
        assert len(res.data["changes"]) == 1
        assert len(created) == 1
        assert mock_audit.call_count == 1


class TestEventReplayAndToleranceFixes:
    def test_replay_drift_frames_are_not_mutated_in_place(self) -> None:
        events = [
            _make_event(
                EventType.BELIEF_DRIFT_DETECTED.value,
                event_id=f"00000000-0000-7000-8000-{i:012d}",
                payload=make_drift_payload(
                    context_key="default",
                    belief_before=0.4,
                    belief_after=0.7,
                    reason="trust_shift",
                ),
            )
            for i in range(1, 4)
        ]
        replay = EventReplayEngine().replay(events)
        counts = [frame["state"]["drift"]["default"]["count"] for frame in replay["frames"]]
        assert counts == [1, 2, 3]
        assert replay["final_state"]["drift"]["default"]["count"] == 3

        replay["frames"][0]["state"]["drift"]["default"]["count"] = 99
        assert replay["frames"][1]["state"]["drift"]["default"]["count"] == 2
        assert replay["final_state"]["drift"]["default"]["count"] == 3

    def test_replay_with_cursor_matches_full_replay_final_state(self) -> None:
        events = [
            _make_event(
                EventType.TASK_CREATED.value,
                event_id="00000000-0000-7000-8000-000000000001",
                payload={"task_id": "t1", "goal": "ship"},
            ),
            _make_event(
                EventType.BELIEF_DRIFT_DETECTED.value,
                event_id="00000000-0000-7000-8000-000000000002",
                payload={"context_key": "ctx-a"},
            ),
            _make_event(
                EventType.WORKSPACE_ITEM_ADDED.value,
                event_id="00000000-0000-7000-8000-000000000003",
                payload={"item_id": "i1", "salience": 0.9, "kind": "fact"},
            ),
            _make_event(
                EventType.TASK_COMPLETED.value,
                event_id="00000000-0000-7000-8000-000000000004",
                payload={"task_id": "t1"},
            ),
        ]
        engine = EventReplayEngine()
        full = engine.replay(events)
        windowed = engine.replay(events, cursor=2)

        assert windowed["final_state"] == full["final_state"]
        assert len(windowed["frames"]) == 2
        assert windowed["frames"][0]["state"] == full["frames"][2]["state"]
        assert windowed["frames"][1]["state"] == full["frames"][3]["state"]

    def test_all_canonical_event_types_are_known_events(self) -> None:
        assert "session_" in KNOWN_EVENT_PREFIXES
        assert "knowledge_relation_" in KNOWN_EVENT_PREFIXES
        assert "quarantine_" in KNOWN_EVENT_PREFIXES

        missing = [member.value for member in EventType if not is_known_event(member.value)]
        assert missing == []

        assert is_known_event("future_unknown_event") is False
        assert is_known_event("totally_unknown_event") is False


class TestWorkflowAndKnowledgeGraphFixes:
    def test_workflow_graph_builds_learned_from_edges(self) -> None:
        cycle_event = _make_event(
            EventType.LEARNING_CYCLE_COMPLETED.value,
            event_id="00000000-0000-7000-8000-000000000010",
            payload={"cycle_id": "cyc-1"},
        )
        exec_event = _make_event(
            EventType.AGENT_EXECUTION_COMPLETED.value,
            event_id="00000000-0000-7000-8000-000000000011",
            payload={"task_id": "task-1", "agent_id": "agent-a"},
        )
        pattern_event = _make_event(
            EventType.ORGANIZATIONAL_PATTERN_DISCOVERED.value,
            event_id="00000000-0000-7000-8000-000000000012",
            payload={
                "pattern_id": "pat-1",
                "kind": "latency",
                "source_event_ids": [cycle_event.id, exec_event.id],
            },
            caused_by=cycle_event.id,
        )

        graph = WorkflowGraphBuilder().build([cycle_event, exec_event, pattern_event])
        assert {
            "from": "learning_event:cyc-1",
            "to": "optimization:pat-1",
            "edge_type": "learned_from",
        } in graph["edges"]
        assert {
            "from": f"agent_execution:{exec_event.id}",
            "to": "optimization:pat-1",
            "edge_type": "learned_from",
        } in graph["edges"]
        assert {
            "from": "learning_event:cyc-1",
            "to": "optimization:pat-1",
            "edge_type": "caused_by",
        } in graph["edges"]

    def test_knowledge_graph_entity_filter_retains_cardinality_one_conflicts(self) -> None:
        e1 = _make_event(
            "knowledge_relation_asserted",
            event_id="00000000-0000-7000-8000-000000000021",
            agent_id="agent-a",
            payload={
                "subject": "allbrain",
                "predicate": "uses_db",
                "object": "sqlite",
                "cardinality": "one",
                "valid_from": "2026-01-01T00:00:00Z",
            },
        )
        e2 = _make_event(
            "knowledge_relation_asserted",
            event_id="00000000-0000-7000-8000-000000000022",
            agent_id="agent-b",
            payload={
                "subject": "allbrain",
                "predicate": "uses_db",
                "object": "postgres",
                "cardinality": "one",
                "valid_from": "2026-01-02T00:00:00Z",
            },
        )
        e3 = _make_event(
            "knowledge_relation_asserted",
            event_id="00000000-0000-7000-8000-000000000023",
            agent_id="agent-c",
            payload={
                "subject": "other_service",
                "predicate": "uses_db",
                "object": "mysql",
                "cardinality": "one",
                "valid_from": "2026-01-01T00:00:00Z",
            },
        )
        e4 = _make_event(
            "knowledge_relation_asserted",
            event_id="00000000-0000-7000-8000-000000000024",
            agent_id="agent-d",
            payload={
                "subject": "other_service",
                "predicate": "uses_db",
                "object": "redis",
                "cardinality": "one",
                "valid_from": "2026-01-02T00:00:00Z",
            },
        )

        sqlite_graph = build_knowledge_graph(
            [e1, e2, e3, e4],
            entity="sqlite",
            as_of=datetime(2026, 1, 10, tzinfo=UTC),
        )
        assert [rel["object"] for rel in sqlite_graph["relations"]] == ["sqlite"]
        assert len(sqlite_graph["conflicts"]) == 1
        assert sqlite_graph["conflict_pair_count"] == 1
        assert sqlite_graph["conflicts"][0]["subject"] == "allbrain"
        assert sqlite_graph["conflicts"][0]["objects"] == ["sqlite", "postgres"]

        postgres_graph = build_knowledge_graph(
            [e1, e2, e3, e4],
            entity="postgres",
            as_of=datetime(2026, 1, 10, tzinfo=UTC),
        )
        assert [rel["object"] for rel in postgres_graph["relations"]] == ["postgres"]
        assert len(postgres_graph["conflicts"]) == 1
        assert postgres_graph["conflict_pair_count"] == 1
        assert postgres_graph["conflicts"][0]["objects"] == ["sqlite", "postgres"]
