"""Handlers of the ``hook`` command: generic IDE hooks and the Claude Code hooks (``--claude``)."""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

from allbrain.config import canonicalize_project_path
from allbrain.security.redaction import mask_before_cut, sanitize_payload, sanitize_text
from allbrain.server.context import BrainContext
from allbrain.storage import BrainRepository

OpenEngine = Callable[[bool], Any]
"""Open the database the command was called with; True also allows creating it. None means it may not be opened."""

HOOK_DATABASE_WAIT_SECONDS = 3.5
"""Whole-run database wait budget of one hook invocation, shared by the schema check and the engine."""


@contextmanager
def quiet_library_logging() -> Iterator[None]:
    """Keep library log records (and the tracebacks they carry) off stderr during one hook run."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        yield
    finally:
        logging.disable(previous)


def failure_reason(exc: BaseException) -> str:
    """Short safe reason for stderr: no stored text, SQL or traceback."""
    orig = getattr(exc, "orig", exc)
    code = getattr(orig, "sqlite_errorname", None)
    if code in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
        return "database is locked"
    if isinstance(code, str) and code:
        return f"database error ({code})"
    return f"hook failed ({type(exc).__name__})"


def emit_hook_warning(event: str, reason: str) -> None:
    clean = " ".join(str(reason).split())[:200] or "database unavailable"
    typer.echo(f"allbrain hook {event}: {clean}", err=True)


def neutral_answer(
    event: str,
    reason: str,
    *,
    project: str | Path | None = None,
    agent: str | None = None,
    target_file: str | None = None,
) -> dict[str, Any]:
    clean = " ".join(str(reason).split())[:200] or "database unavailable"
    body: dict[str, Any] = {"event": event, "ok": True, "skipped": True, "reason": clean}
    if event == "pre-edit":
        body.update({"allowed": True, "conflict": False, "file": target_file, "agent": agent, "conflicts": []})
    elif event == "post-tool":
        body.update({"recorded": False, "file": target_file})
    elif event == "session-start":
        body.update({"project": str(project) if project is not None else None, "agent": agent})
    elif event == "stop":
        body.update(
            {
                "project": str(project) if project is not None else None,
                "agent": agent,
                "closed_sessions": [],
                "summaries_written": [],
            }
        )
    return sanitize_payload(body)


def parse_hook_payload(json_input: str | None) -> dict[str, Any]:
    raw = ""
    if json_input is not None:
        raw = json_input.strip()
    elif sys.stdin is not None and not sys.stdin.isatty():
        try:
            raw = sys.stdin.read().strip()
        except (OSError, UnicodeDecodeError):
            raw = ""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def extract_hook_file(file_arg: str | None, payload: dict[str, Any]) -> str | None:
    candidates: list[Any] = [file_arg, payload.get("file_path"), payload.get("file")]
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        candidates.extend([tool_input.get("file_path"), tool_input.get("notebook_path"), tool_input.get("path")])
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _relative_lock_candidate(absolute: Path, project_root: Path, *, resolve: bool) -> str | None:
    try:
        if resolve:
            rel = absolute.resolve().relative_to(project_root.resolve())
        else:
            lex_abs = Path(os.path.abspath(str(absolute)))
            lex_root = Path(os.path.abspath(str(project_root)))
            rel = lex_abs.relative_to(lex_root)
        return rel.as_posix()
    except (OSError, ValueError):
        return None


def _candidate_lock_paths(target_file: str, project_path: str | Path, base_dir: str | Path | None = None) -> list[str]:
    from allbrain.models.schemas import UserInputError
    from allbrain.storage.collab_repository import _normalize_lock_path

    if not target_file or not target_file.strip():
        return []
    candidates: list[str] = []
    try:
        raw = Path(target_file).expanduser()
        base = Path(base_dir).expanduser() if base_dir is not None else Path.cwd()
        absolute = raw if raw.is_absolute() else base / raw
        for resolve in (True, False):
            rel = _relative_lock_candidate(absolute, Path(project_path), resolve=resolve)
            norm_rel = _normalize_lock_path(rel) if rel is not None else ""
            if norm_rel and norm_rel not in candidates:
                candidates.append(norm_rel)
    except (OSError, ValueError, UserInputError):
        pass
    if base_dir is None:
        try:
            norm_raw = _normalize_lock_path(target_file)
            if norm_raw and norm_raw not in candidates:
                candidates.append(norm_raw)
        except UserInputError:
            pass
    return candidates


def _lock_conflicts(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str,
    base_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Active path locks on target_file held by another agent (shared by both pre-edit modes)."""
    from allbrain.storage.collab_repository import _paths_overlap

    candidates = _candidate_lock_paths(target_file, project_path, base_dir)
    locks = repo.collab.list_active_locks(project_path)
    return [
        lock
        for lock in locks
        if lock.get("owner_agent") != agent
        and any(_paths_overlap(candidate, str(lock.get("path_pattern", ""))) for candidate in candidates)
    ]


def _get_or_create_hook_session(repo: BrainRepository, project_path: str | Path, agent: str) -> Any:
    active = [s for s in repo.list_sessions(project_path=project_path, status="active") if s.agent_name == agent]
    if active:
        return active[0]
    return repo.create_session(project_path, agent)


_CLAUDE_HOOK_CLIENT = "claude-code-hook"


def _find_claude_hook_session(repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str) -> Any:
    """Active hook session row of one Claude Code session (keyed by its session_id), or None."""
    for sess in repo.list_sessions(project_path=project_path, status="active", limit=1000):
        if sess.agent_name == agent and sess.client_name == _CLAUDE_HOOK_CLIENT and sess.client_version == claude_sid:
            return sess
    return None


def _get_or_create_claude_hook_session(
    repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str | None
) -> Any:
    """Reuse only this Claude session's row; a missing session_id always gets a fresh, unshared row."""
    if claude_sid:
        existing = _find_claude_hook_session(repo, project_path, agent, claude_sid)
        if existing is not None:
            return existing
    return repo.create_session(project_path, agent, client_name=_CLAUDE_HOOK_CLIENT, client_version=claude_sid or None)


def hook_session_start(repo: BrainRepository, project_path: str | Path, agent: str) -> dict[str, Any]:
    session = _get_or_create_hook_session(repo, project_path, agent)
    locks = repo.collab.list_active_locks(project_path)
    recent = repo.list_visible_events(project_path=project_path, limit=10)
    return {
        "event": "session-start",
        "ok": True,
        "project": str(project_path),
        "agent": agent,
        "session_id": session.id,
        "active_locks": len(locks),
        "recent_events": len(recent),
    }


def hook_pre_edit(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str | None,
    base_dir: str | Path | None = None,
) -> tuple[dict[str, Any], int]:
    if not target_file:
        return {
            "event": "pre-edit",
            "allowed": True,
            "conflict": False,
            "file": None,
            "agent": agent,
            "conflicts": [],
        }, 0

    conflicts = _lock_conflicts(repo, project_path, agent, target_file, base_dir)
    if conflicts:
        return {
            "event": "pre-edit",
            "allowed": False,
            "conflict": True,
            "file": target_file,
            "agent": agent,
            "conflicts": conflicts,
        }, 2
    return {
        "event": "pre-edit",
        "allowed": True,
        "conflict": False,
        "file": target_file,
        "agent": agent,
        "conflicts": [],
    }, 0


def hook_post_tool(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    target_file: str | None,
    payload: dict[str, Any],
    *,
    session: Any = None,
    event_type: str | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    from allbrain.events import EventType

    if session is None:
        session = _get_or_create_hook_session(repo, project_path, agent)
    tool_name = str(payload.get("tool_name") or payload.get("tool") or "hook")
    ok = bool(payload.get("ok", True))
    event_payload: dict[str, Any] = {"tool_name": tool_name, "ok": ok}
    stored_file = _project_relative_path(target_file, project_path, base_dir) if target_file else target_file
    if stored_file:
        event_payload["file_path"] = stored_file
    if payload.get("summary"):
        summary = payload["summary"]
        rendered = summary if isinstance(summary, str) else str(sanitize_payload(summary))
        event_payload["summary"] = mask_before_cut(rendered, 200)
    recorded = repo.append_event(
        project_path=project_path,
        session_id=session.id or 0,
        type=event_type or EventType.TOOL_CALL_OUTCOME.value,
        source="hook",
        file_path=stored_file,
        agent_id=agent,
        payload=event_payload,
    )
    return {
        "event": "post-tool",
        "ok": True,
        "recorded": True,
        "event_id": recorded.id,
        "session_id": session.id,
        "file": target_file,
    }


def _close_hook_session(
    repo: BrainRepository,
    project_path: str | Path,
    agent: str,
    sess: Any,
    reason: str,
    existing_summaries: dict[int, Any],
) -> bool:
    """Close one hook session, writing its session_summary first if missing. Returns True if a summary was written."""
    from allbrain.models.session_summary import build_session_summary

    sid = sess.id
    summary = None
    if sid not in existing_summaries:
        try:
            summary = build_session_summary(sess, repo.list_session_events(sid), status="closed", reason=reason)
        except Exception:  # a hook close must still close the session
            summary = None
    _closed, wrote_summary, _changed = repo.sessions.close_session_with_summary(
        sid,
        status="closed",
        reason=reason,
        summary=summary,
        summary_project_path=project_path,
        summary_agent=agent,
        summary_source="hook",
    )
    return wrote_summary


def hook_stop(repo: BrainRepository, project_path: str | Path, agent: str) -> dict[str, Any]:
    active = [s for s in repo.list_sessions(project_path=project_path, status="active") if s.agent_name == agent]
    session_ids = [s.id for s in active if s.id is not None]
    existing_summaries = repo.latest_session_summaries(session_ids) if session_ids else {}
    closed_sessions: list[int] = []
    summaries_written: list[int] = []
    for sess in active:
        if sess.id is None:
            continue
        if _close_hook_session(repo, project_path, agent, sess, "hook_stop", existing_summaries):
            summaries_written.append(sess.id)
        closed_sessions.append(sess.id)
    return {
        "event": "stop",
        "ok": True,
        "project": str(project_path),
        "agent": agent,
        "closed_sessions": closed_sessions,
        "summaries_written": summaries_written,
    }


_CLAUDE_FILE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
_CLAUDE_READ_TOOLS = frozenset({"Read", "NotebookRead"})
_ALLBRAIN_SAVE_TOOL = "mcp__allbrain__save_event"
_TASK_EVENT_TYPES = frozenset({"task_started", "task_updated", "task_completed"})
_CLAUDE_TASK_CAP = 10
_CLAUDE_INVESTIGATION_MIN_TOOLS = 3
_CLAUDE_UNCOUNTED_TOOLS = frozenset({"ToolSearch"})
_CLAUDE_UNCOUNTED_PREFIX = "mcp__allbrain__"
_CLAUDE_LINE_CAP = 100
_CLAUDE_NEXT_CAP = 200
_CLAUDE_STALE_ID_CAP = 40
_CLAUDE_RULES = (
    "AllBrain task rules (record work as you go, do not rely on memory):\n"
    '- New work: save_event type "task_started", payload {"task_id": "<repo>:<slug>", "goal": "<repo>: <goal>"}.\n'
    '- After each step: save_event "task_updated" with "next_step" (what to do next) and "done".\n'
    '- Finished: save_event "task_completed" (summary, root_cause, solution, verification, open_issues, files).\n'
    '- On "devam et" or "continue": call resume_project detail "slim" and continue the same task_id.\n'
    "- Investigation/diagnosis is work: task_updated with next_step before stopping unfinished."
)
_CLAUDE_MULTI_TASK_RULE = (
    "If the user names one task, continue only that one; do not complete or change other open tasks unless asked."
)
_CLAUDE_SCOPE_PROMPT_CHARS = 120
_CLAUDE_STOP_REASON = (
    "You changed files in this turn but recorded no AllBrain task. Record it now: save_event task_started if this "
    "was new work, then task_completed (summary, root_cause, solution, verification), or task_updated with "
    "next_step if unfinished. Then stop."
)
_CLAUDE_INVESTIGATION_REASON = (
    "You used tools in this turn but recorded nothing in AllBrain. If this was work (including "
    "investigation/diagnosis) that someone may continue, record it now: task_started, then task_updated with "
    "next_step (or task_completed if finished). If it was only a quick question, just stop."
)


def _transcript_content(entry: dict[str, Any]) -> Any:
    message = entry.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _is_user_prompt(entry: dict[str, Any]) -> bool:
    """A user entry with typed text (tool results are not prompts)."""
    if entry.get("type") != "user":
        return False
    content = _transcript_content(entry)
    if isinstance(content, str):
        return True
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "text" for b in content)


def _prompt_text(entry: dict[str, Any]) -> str:
    content = _transcript_content(entry)
    if isinstance(content, str):
        return content
    parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(part for part in parts if isinstance(part, str))


def _assistant_tool_uses(entry: dict[str, Any]) -> list[dict[str, Any]]:
    content = _transcript_content(entry)
    if entry.get("type") != "assistant" or not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def _is_task_record(block: dict[str, Any]) -> bool:
    tool_input = block.get("input")
    return (
        block.get("name") == _ALLBRAIN_SAVE_TOOL
        and isinstance(tool_input, dict)
        and tool_input.get("type") in _TASK_EVENT_TYPES
    )


@dataclass
class _TurnScan:
    edited: bool = False
    recorded: bool = False
    other_calls: int = 0
    prompt: str = ""  # the last plain-text user prompt of the turn
    completed: list[str] = field(default_factory=list)  # task_ids this turn saved as task_completed
    reads: list[tuple[str, datetime]] = field(default_factory=list)  # (file path, time) of each Read this turn
    edits: list[tuple[str, datetime]] = field(default_factory=list)  # (file path, time) of each file edit this turn


def _entry_time(entry: dict[str, Any]) -> datetime | None:
    raw = entry.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _tool_file_path(block: dict[str, Any]) -> str | None:
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return None
    for key in ("file_path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _completed_task_id(block: dict[str, Any]) -> str | None:
    tool_input = block.get("input")
    if block.get("name") != _ALLBRAIN_SAVE_TOOL or not isinstance(tool_input, dict):
        return None
    payload = tool_input.get("payload")
    task_id = payload.get("task_id") if isinstance(payload, dict) else None
    if tool_input.get("type") != "task_completed" or not isinstance(task_id, str) or not task_id:
        return None
    return task_id


def _scan_transcript_turn(path: Path) -> _TurnScan:
    """Scan the current turn of a Claude Code transcript (edits, task records, prompt, completed tasks)."""
    scan = _TurnScan()
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if _is_user_prompt(entry):
                if not entry.get("isMeta"):
                    scan.prompt = _prompt_text(entry)
                scan.edited = scan.recorded = False  # a new user prompt starts a new turn
                scan.other_calls = 0
                scan.completed = []
                scan.reads = []
                scan.edits = []
                continue
            when = _entry_time(entry)
            for block in _assistant_tool_uses(entry):
                _scan_tool_use(scan, block, when)
    return scan


def _scan_tool_use(scan: _TurnScan, block: dict[str, Any], when: datetime | None) -> None:
    name = str(block.get("name") or "")
    scan.edited = scan.edited or name in _CLAUDE_FILE_TOOLS
    scan.recorded = scan.recorded or _is_task_record(block)
    task_id = _completed_task_id(block)
    if task_id is not None and task_id not in scan.completed:
        scan.completed.append(task_id)
    if name not in _CLAUDE_FILE_TOOLS and not _is_uncounted_tool(name):
        scan.other_calls += 1
    file_path = _tool_file_path(block) if when is not None else None
    if file_path is not None and when is not None and name in _CLAUDE_READ_TOOLS:
        scan.reads.append((file_path, when))
    elif file_path is not None and when is not None and name in _CLAUDE_FILE_TOOLS:
        scan.edits.append((file_path, when))


def _is_uncounted_tool(name: str) -> bool:
    return name in _CLAUDE_UNCOUNTED_TOOLS or name.startswith(_CLAUDE_UNCOUNTED_PREFIX)


def _turn_block_reasons(scan: _TurnScan) -> list[str]:
    """Edit, no-edit and scope reasons for one scanned turn. Edit and no-edit are mutually exclusive."""
    reasons: list[str] = []
    if not scan.recorded and scan.edited:
        reasons.append(_CLAUDE_STOP_REASON)
    elif not scan.recorded and scan.other_calls >= _CLAUDE_INVESTIGATION_MIN_TOOLS:
        reasons.append(_CLAUDE_INVESTIGATION_REASON)
    scope = _scope_stop_reason(scan)  # only ever set when the turn recorded a task_completed
    if scope is not None:
        reasons.append(scope)
    return reasons


def _join_stop_reasons(reasons: list[str]) -> str:
    """One block reason: a single reason unchanged, several numbered and separated by a blank line."""
    if len(reasons) == 1:
        return reasons[0]
    return "\n\n".join(f"{number}) {reason}" for number, reason in enumerate(reasons, start=1))


def _scope_stop_reason(scan: _TurnScan) -> str | None:
    """Block once when one turn completed two or more tasks: the user may have asked for only one."""
    if len(scan.completed) < 2:
        return None
    named = scan.prompt.lower()
    if all(task_id.lower() in named for task_id in scan.completed):
        return None  # the user explicitly asked for every one of these tasks
    prompt = mask_before_cut(" ".join(scan.prompt.split()), _CLAUDE_SCOPE_PROMPT_CHARS) or "(no text)"
    return (
        f"You completed {', '.join(scan.completed)} in this turn. The user asked: '{prompt}'. "
        "If the user did not ask for all of these, reopen the extra ones with task_updated "
        "(with next_step) and say so in your reply; if they did, just stop."
    )


def _resume_data(context: BrainContext) -> dict[str, Any]:
    from allbrain.server.tools.snapshots import resume_project_impl

    result = resume_project_impl(context, detail="full", include_git=False)
    if not result.ok or not isinstance(result.data, dict):
        raise RuntimeError("open tasks could not be read")
    return result.data


def _one_line(text: str, limit: int) -> str:
    """Keep stored text on one visible line: line breaks and control characters could forge a rule below."""
    line = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return mask_before_cut(line, limit)


def _next_step_line(data: dict[str, Any]) -> str | None:
    point = data.get("resume_point")
    if not isinstance(point, dict) or not (step := _one_line(point.get("next_step") or "", _CLAUDE_NEXT_CAP)):
        return None
    return _one_line(f"Continue with {point['task_id']}, next: {step}", _CLAUDE_NEXT_CAP)


def _stale_task_line(data: dict[str, Any]) -> str | None:
    stale = data.get("stale_open_tasks")
    if not stale:
        return None
    count = data["stale_open_task_count"]
    names = ", ".join(_one_line(item["task_id"], _CLAUDE_STALE_ID_CAP) for item in stale)
    more = f" (+{count - len(stale)} more)" if count > len(stale) else ""
    return f"{count} open task(s) without activity for 7+ days: {names}{more}. Ask the user before closing any of them."


def _open_task_lines(context: BrainContext, data: dict[str, Any] | None = None) -> tuple[list[str], int, list[str]]:
    """Return the newest open-task lines, the number of such tasks, and open task IDs without a usable goal."""
    data = _resume_data(context) if data is None else data
    without_goal: list[str] = []
    if "open_task_items" in data:
        without_goal = data["invalid_open_task_ids"]
        items = [
            (item["task_id"], item["goal"]) for item in data["open_task_items"] if item["task_id"] not in without_goal
        ]
    else:
        items = [("", str(label)) for label in data.get("open_tasks") or []]
    lines = []
    for task_id, label in items[-_CLAUDE_TASK_CAP:]:  # most recently active tasks come last
        text = f"- {task_id} | {label}" if task_id else f"- {label}"
        lines.append(_one_line(text, _CLAUDE_LINE_CAP))
    return lines, len(items), without_goal


def _touch_claude_hook_session(
    repo: BrainRepository, project_path: str | Path, agent: str, claude_sid: str | None
) -> None:
    """Refresh this Claude session's hook-row heartbeat so a live session is never reconciled as dead."""
    if not claude_sid:
        return
    sess = _find_claude_hook_session(repo, project_path, agent, claude_sid)
    if sess is not None and sess.id is not None:
        repo.touch_session(sess.id)


def _reconcile_project_sessions(repo: BrainRepository, project_path: Path, agent: str) -> None:
    """Close this project's expired sessions (MCP and hook rows); a failure must not break the hook."""
    from allbrain.server.lifecycle_session import reconcile_stale_sessions as _reconcile_project

    with suppress(Exception):  # hooks must never crash the user's session
        _reconcile_project(BrainContext(repository=repo, project_path=str(project_path), agent_name=agent))


def _heartbeat_claude_hook(
    project: Path,
    agent: str,
    claude_sid: str | None,
    open_engine: OpenEngine,
    failures: list[str] | None = None,
) -> None:
    """Stop-hook heartbeat: open the DB, refresh the row, close the connection; errors are ignored."""
    engine = None
    try:
        engine = open_engine(False)
        if engine is None:
            if failures is not None:
                failures.append("database unavailable")
            return
        repo = BrainRepository(engine, owns_engine=False)
        _touch_claude_hook_session(repo, canonicalize_project_path(project), agent, claude_sid)
    except Exception as exc:  # a heartbeat failure must not affect the Stop decision
        if failures is not None:
            failures.append(failure_reason(exc))
    finally:
        if engine is not None:
            engine.dispose()


def _claude_session_start(
    repo: BrainRepository, project_path: Path, agent: str, claude_sid: str | None
) -> dict[str, Any]:
    session = _get_or_create_claude_hook_session(repo, project_path, agent, claude_sid)
    _reconcile_project_sessions(repo, project_path, agent)
    context = BrainContext(repository=repo, project_path=str(project_path), active_session=session, agent_name=agent)
    data = _resume_data(context)
    lines, total, without_goal = _open_task_lines(context, data)
    next_line, stale_line = _next_step_line(data), _stale_task_line(data)
    if total == 0 and not without_goal:
        status = "AllBrain: no open tasks for this project."
    else:
        status = "\n".join([f"AllBrain: {total} open task(s) for {Path(str(project_path)).name}:", *lines])
        if total > len(lines):
            status += f"\n(+{total - len(lines)} more; call resume_project for the full list)"
    if stale_line:
        status += f"\n{stale_line}"
    if without_goal:
        names = ", ".join(_one_line(task_id, _CLAUDE_LINE_CAP) for task_id in without_goal[-_CLAUDE_TASK_CAP:])
        status += f"\n{len(without_goal)} open task(s) without a usable goal: {names}"[:_CLAUDE_LINE_CAP]
    if next_line:
        status += f"\n{next_line}"
    context = f"{status}\n{_CLAUDE_RULES}"
    if total >= 2:
        context += f"\n{_CLAUDE_MULTI_TASK_RULE}"
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}


def _claude_stop(
    payload: dict[str, Any],
    project: Path,
    open_engine: OpenEngine,
    base_dir: str | Path | None = None,
    failures: list[str] | None = None,
) -> dict[str, Any]:
    """Stop hook: decision only. It never closes sessions; Stop fires after every turn, not at session end."""
    reasons = _stop_reasons(payload, project, open_engine, base_dir, failures)
    if reasons:
        return {"decision": "block", "reason": _join_stop_reasons(reasons)}
    return {}


def _claude_session_end(
    repo: BrainRepository, project_path: Path, agent: str, claude_sid: str | None
) -> dict[str, Any]:
    """SessionEnd hook: close only this Claude session's own hook row, with its session_summary."""
    sess = _find_claude_hook_session(repo, project_path, agent, claude_sid) if claude_sid else None
    if sess is None or sess.id is None:
        return {}
    existing = repo.latest_session_summaries([sess.id])
    _close_hook_session(repo, project_path, agent, sess, "hook_session_end", existing)
    return {}


_CLAUDE_EDIT_WINDOW = timedelta(minutes=15)
_CLAUDE_OVERLAP_FILE_CAP = 5
_CLAUDE_OVERLAP_HINT = (
    "Another agent session changed these files recently; re-read them before relying on their contents, "
    "and mention the overlap in your task record."
)


def _claude_now() -> datetime:
    return datetime.now(UTC)


def _project_relative_path(target_file: str, project_path: str | Path, base_dir: str | Path | None = None) -> str:
    root = Path(project_path)
    raw = Path(target_file)
    base = Path(base_dir) if base_dir is not None else root
    absolute = raw if raw.is_absolute() else base / raw
    try:
        return absolute.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return target_file


def _claude_post_tool(
    repo: BrainRepository,
    project_path: Path,
    agent: str,
    claude_sid: str | None,
    payload: dict[str, Any],
    target: str,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """PostToolUse: record a file_modified event on this Claude session's own hook row."""
    from allbrain.events import EventType

    session = _get_or_create_claude_hook_session(repo, project_path, agent, claude_sid)
    hook_post_tool(
        repo,
        project_path,
        agent,
        _project_relative_path(target, project_path, base_dir),
        payload,
        session=session,
        event_type=EventType.FILE_MODIFIED.value,
    )
    return {}


def _safe_warning_path(path: str) -> str | None:
    """Project-relative, single-line path fit for model context; None when it must not be shown."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        return None  # control characters and newlines can forge context lines
    if path.startswith(("/", "\\")) or (len(path) >= 2 and path[1] == ":"):
        return None  # absolute or drive-letter paths
    if ".." in path.replace("\\", "/").split("/"):
        return None
    return sanitize_text(path)[:200]


def _claude_pre_edit(
    repo: BrainRepository,
    project_path: Path,
    agent: str,
    claude_sid: str | None,
    target_file: str,
    base_dir: str | Path | None = None,
    failures: list[str] | None = None,
) -> dict[str, Any]:
    """PreToolUse (edit tools): deny on another agent's path lock; else warn about recent Claude-hook edits."""
    from allbrain.events import EventType

    try:
        conflicts = _lock_conflicts(repo, project_path, agent, target_file, base_dir)
    except Exception as exc:  # fail open: a lock-check crash must not block all editing
        reason = f"lock check failed: {failure_reason(exc)}"
        if failures is None:
            emit_hook_warning("pre-edit", reason)
        else:
            failures.append(reason)
        return {}
    if conflicts:
        from allbrain.security.redaction import sanitize_text

        lock = conflicts[0]
        # Mask before quoting: an escaped quote hides an assignment from the pass over the whole answer.
        file, owner, pattern = (
            json.dumps(sanitize_text(str(text)))
            for text in (target_file, lock.get("owner_agent"), lock.get("path_pattern"))
        )
        reason = f"{file} is locked by {owner} ({pattern}); coordinate or wait before editing."
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }

    own = _find_claude_hook_session(repo, project_path, agent, claude_sid) if claude_sid else None
    active_ids = {
        sess.id
        for sess in repo.list_sessions(project_path=project_path, status="active", limit=1000)
        if sess.client_name == _CLAUDE_HOOK_CLIENT
    }
    if own is not None:
        active_ids.discard(own.id)
    if not active_ids:
        return {}
    now = _claude_now()
    events = repo.list_events(
        project_path=project_path,
        type=EventType.FILE_MODIFIED.value,
        since=now - _CLAUDE_EDIT_WINDOW,
        limit=500,
    )
    latest: dict[str, datetime] = {}
    for event in events:
        if event.source != "hook" or event.session_id not in active_ids or not event.file_path:
            continue
        path = _safe_warning_path(event.file_path)
        if path is None:
            continue
        created = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
        if created > latest.get(path, created - timedelta(days=1)):
            latest[path] = created
    if not latest:
        return {}
    ranked = sorted(latest.items(), key=lambda item: item[1], reverse=True)
    lines = [f"- {json.dumps(path)} ({int((now - when).total_seconds() // 60)} min ago)" for path, when in ranked]
    shown = lines[:_CLAUDE_OVERLAP_FILE_CAP]
    if len(lines) > len(shown):
        shown.append(f"(+{len(lines) - len(shown)} more)")
    warning = _CLAUDE_OVERLAP_HINT + "\n" + "\n".join(shown)
    # Context only: no permissionDecision, so the normal permission flow is untouched.
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": warning}}


_CLAUDE_STALE_FILE_CAP = 5
_CLAUDE_STALE_READ_REASON = (
    "These files were changed by another agent session after you read them in this turn: {files}. "
    "Re-read them and check that your work and your AllBrain task record still match the current contents; "
    "if they do, just stop."
)


def _latest_by_path(
    project_path: Path, items: list[tuple[str, datetime]], base_dir: str | Path | None = None
) -> dict[str, datetime]:
    """Latest timestamp per safe project-relative path."""
    latest: dict[str, datetime] = {}
    for raw, when in items:
        path = _safe_warning_path(_project_relative_path(raw, project_path, base_dir))
        if path is not None:
            latest[path] = max(when, latest.get(path, when))
    return latest


def _stale_read_files(
    repo: BrainRepository,
    project_path: Path,
    claude_sid: str | None,
    scan: _TurnScan,
    base_dir: str | Path | None = None,
) -> list[str]:
    """Files this turn read and then changed by another Claude hook session (not by this one) before now."""
    from allbrain.events import EventType

    reads = _latest_by_path(project_path, scan.reads, base_dir)
    own_edits = _latest_by_path(project_path, scan.edits, base_dir)
    # A file this session edited after reading it is its own change, not a stale read.
    watched = {path: when for path, when in reads.items() if path not in own_edits or own_edits[path] <= when}
    if not watched:
        return []
    other_ids = {
        sess.id
        for sess in repo.list_sessions(project_path=project_path, limit=1000)
        if sess.client_name == _CLAUDE_HOOK_CLIENT and sess.client_version != claude_sid
    }
    if not other_ids:
        return []
    now = _claude_now()
    events = repo.list_events(
        project_path=project_path,
        type=EventType.FILE_MODIFIED.value,
        since=min(watched.values()),
        limit=500,
    )
    changed: set[str] = set()
    for event in events:
        if event.source != "hook" or event.session_id not in other_ids or not event.file_path:
            continue
        path = _safe_warning_path(event.file_path)
        if path is None or path not in watched:
            continue
        created = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=UTC)
        if watched[path] < created <= now:
            changed.add(path)
    return sorted(changed)[:_CLAUDE_STALE_FILE_CAP]


def _stale_read_stop_reason(
    scan: _TurnScan,
    payload: dict[str, Any],
    project: Path,
    open_engine: OpenEngine,
    base_dir: str | Path | None = None,
    failures: list[str] | None = None,
) -> str | None:
    """Stop check: block once when a file read this turn changed in another session after the read. Never raises."""
    if not scan.reads:  # no DB access unless the turn read a file
        return None
    claude_sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    engine = None
    try:
        engine = open_engine(False)
        if engine is None:
            if failures is not None:
                failures.append("database unavailable")
            return None
        repo = BrainRepository(engine, owns_engine=False)
        files = _stale_read_files(repo, canonicalize_project_path(project), claude_sid, scan, base_dir)
    except Exception as exc:  # a DB problem must not suppress the other Stop checks
        if failures is not None:
            failures.append(failure_reason(exc))
        return None
    finally:
        if engine is not None:
            engine.dispose()
    if not files:
        return None
    from allbrain.security.redaction import sanitize_text

    return _CLAUDE_STALE_READ_REASON.format(files=", ".join(json.dumps(sanitize_text(path)) for path in files))


def _stop_reasons(
    payload: dict[str, Any],
    project: Path,
    open_engine: OpenEngine,
    base_dir: str | Path | None = None,
    failures: list[str] | None = None,
) -> list[str]:
    """Every Stop reason that applies to this turn, in order: edit/no-edit/scope, then stale read. Never raises."""
    if payload.get("stop_hook_active") is True:
        return []
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript.strip():
        return []
    try:
        scan = _scan_transcript_turn(Path(transcript))
    except (OSError, ValueError):
        return []
    reasons = _turn_block_reasons(scan)
    stale = _stale_read_stop_reason(scan, payload, project, open_engine, base_dir, failures)
    if stale is not None:
        reasons.append(stale)
    return reasons


def _run_claude_event(
    repo: BrainRepository,
    event: str,
    project_path: str,
    agent: str,
    claude_sid: str | None,
    payload: dict[str, Any],
    target_file: str | None,
    base_dir: Path | None,
    failures: list[str],
) -> dict[str, Any]:
    if event == "pre-edit":
        response = _claude_pre_edit(repo, project_path, agent, claude_sid, str(target_file), base_dir, failures)
        try:
            _touch_claude_hook_session(repo, project_path, agent, claude_sid)
        except Exception as exc:  # best effort after the decision; never changes it
            failures.append(failure_reason(exc))
        return response
    if event != "session-end":
        _touch_claude_hook_session(repo, project_path, agent, claude_sid)
    if event == "session-start":
        return _claude_session_start(repo, project_path, agent, claude_sid)
    if event == "post-tool":
        return _claude_post_tool(repo, project_path, agent, claude_sid, payload, str(target_file), base_dir)
    return _claude_session_end(repo, project_path, agent, claude_sid)


def run_claude_hook(
    event: str,
    project: Path,
    agent: str,
    payload: dict[str, Any],
    open_engine: OpenEngine,
    target_file: str | None,
    base_dir: Path | None = None,
) -> None:
    """Claude Code command hook: JSON on stdout, always exit 0; any failure allows the stop."""
    response: dict[str, Any] = {}
    claude_sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    if event == "stop":  # decision first; the heartbeat refresh after it is best-effort and cannot change it
        failures: list[str] = []
        try:
            response = _claude_stop(payload, project, open_engine, base_dir, failures)
        except Exception as exc:  # hooks must never crash the user's session
            failures.append(failure_reason(exc))
            response = {}
        _heartbeat_claude_hook(project, agent, claude_sid, open_engine, failures)
        if failures:
            emit_hook_warning("stop", failures[0])
        from allbrain.security.redaction import sanitize_payload

        typer.echo(json.dumps(sanitize_payload(response)))
        return
    if event in {"pre-edit", "post-tool"} and (payload.get("tool_name") not in _CLAUDE_FILE_TOOLS or not target_file):
        typer.echo("{}")  # only edit tools on a file are coordinated; no database access
        return
    engine = None
    failures = []
    try:
        project_path = canonicalize_project_path(project)
        engine = open_engine(True)
        if engine is None:  # fail open; only the server or an explicit command migrates an existing database
            failures.append("database unavailable")
        else:
            repo = BrainRepository(engine, owns_engine=False)
            response = _run_claude_event(
                repo, event, project_path, agent, claude_sid, payload, target_file, base_dir, failures
            )
    except Exception as exc:  # hooks must never crash the user's session
        failures.append(failure_reason(exc))
        response = {}
    finally:
        if engine is not None:
            engine.dispose()
    if failures:
        emit_hook_warning(event, failures[0])
    from allbrain.security.redaction import sanitize_payload

    typer.echo(json.dumps(sanitize_payload(response)))
