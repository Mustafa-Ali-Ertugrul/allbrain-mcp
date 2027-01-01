from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import socket
import sys
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer as _BaseHTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any

from allbrain.cli._startup_errors import clean_startup_errors
from allbrain.config import PathTraversalError, default_db_path
from allbrain.domains.memory.ui import GraphExplorer, MetricsDashboard
from allbrain.events import EventType
from allbrain.models.schemas import UserInputError
from allbrain.orchestrator.task_state import TASK_EVENT_TYPES, TaskStateReducer
from allbrain.security.quarantine import is_effectively_quarantined
from allbrain.security.redaction import sanitize_payload, sanitize_text
from allbrain.storage import BrainRepository, init_db
from allbrain.storage.collab_repository import VALID_APPROVAL_DECISIONS, VALID_APPROVAL_STATUSES
from allbrain.storage.database import resolve_engine

_DEFAULT_EVENTS_LIMIT = 50
_MAX_EVENTS_LIMIT = 1000
_MAX_POST_BODY_BYTES = 64 * 1024
_MAX_DISCARD_BODY_BYTES = 1024 * 1024
_ACTIVE_HEARTBEAT_WINDOW = timedelta(minutes=5)
_STALLED_CLIENT_SECONDS = 10
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
# The page is one inline document, so it needs inline script and style; everything else stays on this server.
_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

_HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AllBrain Dashboard</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: #0d1117; color: #c9d1d9; padding: 20px; }
  h1 { color: #58a6ff; font-size: 1.5rem; margin-bottom: 4px; }
  .subtitle { color: #8b949e; font-size: 0.9rem; margin-bottom: 16px; }
  .toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; margin-bottom: 16px; }
  .toolbar select { background: #161b22; color: #c9d1d9; border: 1px solid #30363d;
                    border-radius: 6px; padding: 4px 8px; font-size: 0.85rem; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; }
  .card { background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 16px; }
  .card h2 { font-size: 1rem; color: #58a6ff; margin-bottom: 12px;
             border-bottom: 1px solid #21262d; padding-bottom: 8px; }
  .stat { display: flex; justify-content: space-between; padding: 4px 0; font-size: 0.85rem; }
  .stat .val { color: #7ee787; font-weight: 600; }
  table { width: 100%; border-collapse: collapse; font-size: 0.8rem; }
  th, td { text-align: left; padding: 6px 4px; border-bottom: 1px solid #21262d; }
  th { color: #8b949e; font-weight: 500; }
  .badge { display: inline-block; padding: 1px 6px; border-radius: 8px; font-size: 0.75rem; }
  .badge-ok { background: #1b4721; color: #7ee787; }
  .badge-warn { background: #4d3400; color: #d29922; }
  .badge-err { background: #49241e; color: #f85149; }
  .btn { background: #21262d; color: #c9d1d9; border: 1px solid #30363d; border-radius: 6px;
         padding: 2px 8px; font-size: 0.75rem; cursor: pointer; margin-right: 4px; }
  .btn:hover { border-color: #58a6ff; color: #58a6ff; }
  .btn-ok { border-color: #238636; color: #7ee787; }
  .btn-err { border-color: #da3633; color: #f85149; }
  .ttrunc { max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .nav a { color: #58a6ff; text-decoration: none; margin-right: 16px; font-size: 0.85rem; }
  .nav a:hover { text-decoration: underline; }
  .nav { margin-bottom: 16px; }
  pre { font-size: 0.75rem; max-height: 300px; overflow: auto; }
  .refresh { float: right; color: #8b949e; font-size: 0.8rem; cursor: pointer; }
  .refresh:hover { color: #58a6ff; }
</style>
</head>
<body>
<h1>AllBrain Dashboard</h1>
<div class="subtitle" id="subtitle">loading...</div>
<div class="toolbar">
  <label for="projectSelect">Project:</label>
  <select id="projectSelect" onchange="onProjectChange()"></select>
</div>
<div class="nav">
  <a href="#" onclick="showTab('overview'); return false;">Overview</a>
  <a href="#" onclick="showTab('events'); return false;">Events</a>
  <a href="#" onclick="showTab('tasks-locks'); return false;">Tasks &amp; Locks</a>
  <a href="#" onclick="showTab('approvals-quarantine'); return false;">Approvals &amp; Quarantine</a>
  <a href="#" onclick="showTab('graph'); return false;">Graph</a>
  <span class="refresh" onclick="refresh()">↻ refresh</span>
</div>
<div id="overview" class="tab-content"></div>
<div id="events" class="tab-content" style="display:none"></div>
<div id="tasks-locks" class="tab-content" style="display:none"></div>
<div id="approvals-quarantine" class="tab-content" style="display:none"></div>
<div id="graph" class="tab-content" style="display:none"></div>
<script>
let selectedProject = '';

function withProject(path) {
  if (!selectedProject) return path;
  const sep = path.includes('?') ? '&' : '?';
  return path + sep + 'project=' + encodeURIComponent(selectedProject);
}
async function api(path, options) {
  const tok = sessionStorage.getItem('ab_token');
  const headers = Object.assign({}, (options && options.headers) || {});
  if (tok) headers['Authorization'] = 'Bearer ' + tok;
  const fetchOpts = Object.assign({}, options || {}, { headers });
  const r = await fetch(withProject(path), fetchOpts);
  if (r.status === 401) {
    document.getElementById('subtitle').textContent =
      'unauthorized — set sessionStorage.ab_token to the bearer token printed at startup, ' +
      'or call the API with Authorization: Bearer <token>';
    throw new Error('unauthorized');
  }
  if (!r.ok) throw new Error(r.statusText);
  return r.json();
}
async function apiPost(path, body) {
  return api(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
}
const ESCAPES = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'};
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ESCAPES[c]); }

function showTab(name) {
  document.querySelectorAll('.tab-content').forEach(el => el.style.display = 'none');
  const target = document.getElementById(name);
  if (target) target.style.display = '';
}

function onProjectChange() {
  const sel = document.getElementById('projectSelect');
  selectedProject = sel.value || '';
  refresh();
}

async function loadProjects() {
  const data = await api('/api/projects');
  const sel = document.getElementById('projectSelect');
  const projects = data.projects || [];
  if (!selectedProject && data.active_project) {
    selectedProject = data.active_project;
  }
  let html = '';
  for (const p of projects) {
    const val = p.canonical_project_path || '';
    const isSel = val === selectedProject ? ' selected' : '';
    html += `<option value="${esc(val)}"${isSel}>${esc(p.name || val)} (${esc(val)})</option>`;
  }
  if (!html) {
    html = '<option value="">(no projects)</option>';
  }
  sel.innerHTML = html;
}

async function refresh() {
  const subtitle = document.getElementById('subtitle');
  subtitle.textContent = 'refreshing...';
  await loadProjects();
  await Promise.all([
    renderOverview(),
    renderEvents(),
    renderTasksAndLocks(),
    renderApprovalsAndQuarantine(),
    renderGraph(),
  ]);
  subtitle.textContent = 'last updated: ' + new Date().toLocaleTimeString();
}

async function renderOverview() {
  const data = await api('/api/overview');
  const el = document.getElementById('overview');
  let html = '<div class="grid">';
  html += `<div class="card"><h2>Database</h2>
    <div class="stat"><span>Events</span><span class="val">${esc(data.event_count)}</span></div>
    <div class="stat"><span>Sessions</span><span class="val">${esc(data.session_count)}</span></div>
    <div class="stat"><span>Conflicts</span><span class="val">${esc(data.conflict_count)}</span></div>
    <div class="stat"><span>Agents</span><span class="val">${esc(data.agent_count)}</span></div>
    <div class="stat"><span>DB file size (all projects)</span>
    <span class="val">${esc(data.db_file_size_mb ?? data.db_size_mb)} MB</span></div>
  </div>`;
  html += `<div class="card"><h2>Agents</h2>`;
  for (const a of (data.agents || [])) {
    const cls = a.status === 'active' ? 'badge-ok' : (a.status === 'stale' ? 'badge-warn' : 'badge-err');
    html += `<div class="stat"><span>${esc(a.name)}</span><span class="badge ${cls}">${esc(a.status)}</span></div>`;
  }
  html += '</div>';
  html += `<div class="card"><h2>Leaderboard</h2>`;
  for (const l of (data.leaderboard || [])) {
    html += `<div class="stat"><span>${esc(l.agent)}</span><span class="val">${esc(l.events)} events</span></div>`;
  }
  html += '</div></div>';
  el.innerHTML = html;
}

async function renderEvents() {
  const data = await api('/api/events?limit=50');
  const el = document.getElementById('events');
  let html = '<div class="card"><h2>Recent Events</h2>'
    + '<table><tr><th>Time</th><th>Agent</th><th>Type</th><th>Payload</th></tr>';
  for (const e of (data.events || [])) {
    const p = esc(typeof e.payload === 'object' ? JSON.stringify(e.payload).slice(0, 120) : (e.payload ?? ''));
    html += `<tr><td>${esc(e.created_at || '').slice(11,19)}</td>
      <td>${esc(e.agent_id || e.agent_name || '')}</td>
      <td>${esc(e.type)}</td>
      <td class="ttrunc">${p}</td></tr>`;
  }
  html += '</table></div>';
  el.innerHTML = html;
}

async function renderTasksAndLocks() {
  const [tasksData, locksData] = await Promise.all([api('/api/tasks'), api('/api/locks')]);
  const el = document.getElementById('tasks-locks');
  let html = '<div class="grid">';
  html += `<div class="card"><h2>Tasks</h2>
    <div class="stat"><span>Open tasks</span><span class="val">${esc((tasksData.open_tasks || []).length)}</span></div>
    <div class="stat"><span>Completed</span><span class="val">${esc(tasksData.completed_count)}</span></div>
    <table><tr><th>ID</th><th>Status</th><th>Owner</th><th>Goal</th></tr>`;
  for (const t of (tasksData.open_tasks || [])) {
    html += `<tr><td class="ttrunc">${esc(t.task_id)}</td>
      <td><span class="badge badge-warn">${esc(t.status)}</span></td>
      <td>${esc(t.owner || '-')}</td>
      <td class="ttrunc">${esc(t.goal || '')}</td></tr>`;
  }
  html += '</table></div>';

  html += `<div class="card"><h2>Active Path Locks (${esc(locksData.count || 0)})</h2>
    <table><tr><th>Path</th><th>Owner</th><th>Expires</th><th>Action</th></tr>`;
  for (const lk of (locksData.locks || [])) {
    html += `<tr><td class="ttrunc">${esc(lk.path_pattern)}</td>
      <td>${esc(lk.owner_agent)}</td>
      <td>${esc(lk.expires_at || '').slice(11,19)}</td>
      <td><button class="btn btn-err" data-action="release-lock" data-id="${esc(lk.id)}">Release</button></td></tr>`;
  }
  html += '</table></div></div>';
  el.innerHTML = html;
}

async function renderApprovalsAndQuarantine() {
  const [approvalsData, quarantineData] = await Promise.all([api('/api/approvals'), api('/api/quarantine')]);
  const el = document.getElementById('approvals-quarantine');
  let html = '<div class="grid">';
  html += `<div class="card"><h2>Approvals (${esc(approvalsData.count || 0)})</h2>
    <table><tr><th>Action</th><th>By</th><th>Status</th><th>Summary</th><th>Decide</th></tr>`;
  for (const ap of (approvalsData.approvals || [])) {
    const cls = ap.status === 'approved' ? 'badge-ok' : (ap.status === 'rejected' ? 'badge-err' : 'badge-warn');
    const btns = ap.status === 'pending'
      ? `<button class="btn btn-ok" data-action="approve" data-id="${esc(ap.id)}">Approve</button>`
        + `<button class="btn btn-err" data-action="reject" data-id="${esc(ap.id)}">Reject</button>`
      : esc(ap.decided_by || '-');
    html += `<tr><td>${esc(ap.action)}</td>
      <td>${esc(ap.requested_by)}</td>
      <td><span class="badge ${cls}">${esc(ap.status)}</span></td>
      <td class="ttrunc">${esc(ap.summary)}</td>
      <td>${btns}</td></tr>`;
  }
  html += '</table></div>';

  html += `<div class="card"><h2>Quarantined Events (${esc(quarantineData.count || 0)})</h2>
    <table><tr><th>ID</th><th>Type</th><th>Agent</th><th>Payload</th><th>Action</th></tr>`;
  for (const q of (quarantineData.events || [])) {
    const qp = esc(typeof q.payload === 'object' ? JSON.stringify(q.payload).slice(0, 120) : (q.payload ?? ''));
    html += `<tr><td class="ttrunc">${esc(q.id)}</td>
      <td>${esc(q.type)}</td>
      <td>${esc(q.agent_id || '')}</td>
      <td class="ttrunc">${qp}</td>
      <td><button class="btn btn-ok" data-action="promote" data-id="${esc(q.id)}">Promote</button></td></tr>`;
  }
  html += '</table></div></div>';
  el.innerHTML = html;
}

async function renderGraph() {
  const data = await api('/api/graph');
  const el = document.getElementById('graph');
  let html = '<div class="grid">';
  html += `<div class="card"><h2>Graph</h2>
    <div class="stat"><span>Nodes</span><span class="val">${esc(data.node_count)}</span></div>
    <div class="stat"><span>Edges</span><span class="val">${esc(data.edge_count)}</span></div>
    <div class="stat"><span>Has cycle</span><span class="val">${data.has_cycle ? 'yes' : 'no'}</span></div>
  </div>`;
  html += `<div class="card"><h2>Failed Paths</h2>`;
  for (const p of (data.failed_paths || [])) {
    html += `<div class="stat"><span class="ttrunc">${esc(p)}</span></div>`;
  }
  html += '</div></div>';
  el.innerHTML = html;
}

document.addEventListener('click', async (ev) => {
  const btn = ev.target && ev.target.closest ? ev.target.closest('button[data-action]') : null;
  if (!btn) return;
  const action = btn.dataset.action;
  const id = btn.dataset.id;
  if (!id) return;
  if (action === 'release-lock') {
    await apiPost('/api/locks/release', { lock_id: id });
  } else if (action === 'approve') {
    await apiPost('/api/approvals/decide', { approval_id: id, decision: 'approved' });
  } else if (action === 'reject') {
    await apiPost('/api/approvals/decide', { approval_id: id, decision: 'rejected' });
  } else if (action === 'promote') {
    await apiPost('/api/quarantine/promote', { event_id: id });
  }
  await refresh();
});

refresh();
</script>
</body>
</html>"""


def _normalize_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _session_agent_status(session: Any, now: datetime) -> str:
    if session.status == "active":
        heartbeat = session.last_heartbeat_at or session.started_at
        if heartbeat is not None and _normalize_utc(heartbeat) >= now - _ACTIVE_HEARTBEAT_WINDOW:
            return "active"
        return "stale"
    if session.status == "stale":
        return "stale"
    return "closed"


def _compute_agent_statuses(
    sessions: list[Any],
    event_agents: set[str],
    now: datetime,
) -> list[dict[str, str]]:
    latest_status: dict[str, str] = {}
    active_agents: set[str] = set()
    for sess in sessions:
        name = sess.agent_name or "?"
        computed = _session_agent_status(sess, now)
        if computed == "active":
            active_agents.add(name)
        if name not in latest_status:
            latest_status[name] = computed
    for name in active_agents:
        latest_status[name] = "active"
    for name in event_agents:
        latest_status.setdefault(name, "closed")
    return [{"name": name, "status": latest_status[name]} for name in sorted(latest_status)]


class DashboardHandler(BaseHTTPRequestHandler):
    repo: BrainRepository | None = None
    auth_token: str | None = None
    allowed_origins: set[str] = set()
    db_path: Path | None = None
    _answered = False

    def _send_cors_headers(self) -> bool:
        """Emit ACAO/Vary only for explicitly allowlisted origins; never reflect arbitrary ones."""
        origin = self.headers.get("Origin")
        if origin and origin in self.allowed_origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            return True
        return False

    def _send_json(self, data: Any, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        # CORS: only explicitly allowlisted origins (ALLBRAIN_DASHBOARD_ALLOWED_ORIGINS)
        # get an ACAO header; the bundled HTML page is same-origin and needs none.
        self._send_cors_headers()
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(json.dumps(sanitize_payload(data), default=str, indent=2).encode())

    def _send_security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)

    def send_response(self, code: int, message: str | None = None) -> None:
        self._answered = True
        super().send_response(code, message)

    def _known_host(self) -> bool:
        """Refuse a foreign ``Host`` on a loopback server: a web page could point its own name here (DNS rebinding)."""
        address = getattr(self.server, "server_address", None)
        if not isinstance(address, tuple) or address[0] not in _LOOPBACK_HOSTS:
            return True
        host = self.headers.get("Host")
        if host is None:
            return True
        name = urllib.parse.urlsplit(f"//{host}").hostname
        allowed = {urllib.parse.urlsplit(origin).hostname for origin in self.allowed_origins}
        return name in _LOOPBACK_HOSTS or name in allowed

    def _guarded(self, route: Callable[[], None]) -> None:
        """Answer every request: a bad project path or a failing query must not drop the connection."""
        self._answered = False
        try:
            if not self._known_host():
                return self._send_json({"error": "unknown Host header"}, 421)
            route()
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except (UserInputError, PathTraversalError) as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:
            sys.stderr.write(f"[dashboard] request failed: {type(exc).__name__}\n")
            if self._answered:
                self.close_connection = True  # a second answer would corrupt the first one
            else:
                self._send_json({"error": "internal error"}, 500)

    def _send_html(self, html: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(html.encode())

    def _discard_request_body(self) -> None:
        try:
            remaining = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            remaining = -1
        if remaining < 0 or remaining > _MAX_DISCARD_BODY_BYTES:
            self.close_connection = True
            return
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _authorized(self) -> bool:
        """Bearer-token check for /api endpoints (constant-time comparison).

        Fails closed: a handler without a configured token rejects every request.
        """
        token = self.auth_token
        if not token:
            return False
        supplied = self.headers.get("Authorization", "")
        return supplied.startswith("Bearer ") and _constant_time_eq(supplied[len("Bearer ") :], token)

    def _dashboard_identity(self) -> str:
        fingerprint = hashlib.sha256((self.auth_token or "").encode("utf-8")).hexdigest()[:16]
        return f"dashboard:{fingerprint}"

    def _is_legacy_dashboard_approval(self, project_path: str, approval_id: str) -> bool:
        from sqlmodel import select

        from allbrain.models.entities import ApprovalCheckpointRecord

        if self.repo is None:
            return False
        project = self.repo.get_project_by_path(project_path)
        if project is None:
            return False
        with self.repo.engine.connect() as conn:
            requested_by = conn.execute(
                select(ApprovalCheckpointRecord.requested_by).where(
                    ApprovalCheckpointRecord.id == approval_id,
                    ApprovalCheckpointRecord.project_id == project.id,
                )
            ).scalar_one_or_none()
        return requested_by == "dashboard"

    def _query_params(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    def _selected_project_path(self, explicit: str | None = None) -> str | None:
        candidate = (explicit or "").strip()
        if not candidate:
            candidate = self._query_params().get("project", [""])[0].strip()
        if candidate:
            if self.repo is not None:
                project = self.repo.get_project_by_path(candidate)
                if project is not None:
                    return project.canonical_project_path
            return candidate
        return self._dashboard_project_path()

    def _get_events(self, limit: int = 100, project_path: str | None = None) -> list[dict[str, Any]]:
        from allbrain.models.schemas import EventRead

        if self.repo is None:
            return []
        resolved = project_path if project_path is not None else self._selected_project_path()
        if resolved is None:
            return []
        events = self.repo.list_visible_events(project_path=resolved, limit=limit)
        return [_redacted_event(EventRead.model_validate(e)) for e in events]

    def _dashboard_project_path(self) -> str | None:
        """Resolve the project the dashboard displays.

        The default DB can hold several projects; show the one with the most
        recent event (fallback: newest project). ``stream_position`` is
        per-project, so recency is judged by ``created_at`` (tie-break: id).
        """
        from sqlmodel import col, select

        from allbrain.models.entities import Event, Project

        if self.repo is None:
            return None
        with self.repo.engine.connect() as conn:
            recent = conn.execute(
                select(Project.canonical_project_path)
                .join(Event, col(Event.project_id) == col(Project.id))
                .order_by(col(Event.created_at).desc(), col(Event.id).desc())
                .limit(1)
            ).first()
            if recent is not None:
                return str(recent[0])
            fallback = conn.execute(
                select(Project.canonical_project_path).order_by(col(Project.id).desc()).limit(1)
            ).first()
            return str(fallback[0]) if fallback is not None else None

    def _db_size_mb(self) -> float:
        db_path_attr = getattr(self, "db_path", None)
        if db_path_attr is not None:
            db_file = Path(db_path_attr)
            return db_file.stat().st_size / (1024 * 1024) if db_file.exists() else 0.0
        if self.repo is not None and self.repo.engine.dialect.name == "sqlite":
            database = self.repo.engine.url.database
            if database and database != ":memory:":
                db_file = Path(database)
                return db_file.stat().st_size / (1024 * 1024) if db_file.exists() else 0.0
        return 0.0

    def _read_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._discard_request_body()
            return None, (415, "Content-Type must be application/json")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return None, (400, "Content-Length header is required")
        try:
            length = int(raw_len)
        except ValueError:
            return None, (400, "invalid Content-Length")
        if length < 0:
            return None, (400, "invalid Content-Length")
        if length > _MAX_POST_BODY_BYTES:
            self._discard_request_body()
            return None, (413, "request body too large (max 64 KB)")
        raw = self.rfile.read(length) if length > 0 else b""
        if len(raw) > _MAX_POST_BODY_BYTES:
            return None, (413, "request body too large (max 64 KB)")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, (400, "invalid JSON body")
        if not isinstance(parsed, dict):
            return None, (400, "JSON body must be an object")
        return parsed, None

    def do_GET(self) -> None:
        self._guarded(self._route_get)

    def do_POST(self) -> None:
        self._guarded(self._route_post)

    def _route_get(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send_html(_HTML_PAGE)
        if path == "/health":
            return self._send_json({"status": "ok"})
        if not path.startswith("/api/"):
            return self._send_json({"error": "not found"}, 404)
        if not self._authorized():
            return self._send_json({"error": "unauthorized"}, 401)
        routes = {
            "/api/overview": self._overview,
            "/api/events": self._events,
            "/api/graph": self._graph,
            "/api/metrics": self._metrics,
            "/api/projects": self._projects,
            "/api/tasks": self._tasks,
            "/api/locks": self._locks,
            "/api/approvals": self._approvals,
            "/api/quarantine": self._quarantine,
        }
        handler = routes.get(path)
        if handler is None:
            return self._send_json({"error": "not found"}, 404)
        handler()

    def _route_post(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if not path.startswith("/api/"):
            self._discard_request_body()
            return self._send_json({"error": "not found"}, 404)
        if not self._authorized():
            self._discard_request_body()
            return self._send_json({"error": "unauthorized"}, 401)
        routes = {
            "/api/quarantine/promote": self._post_quarantine_promote,
            "/api/approvals/decide": self._post_approvals_decide,
            "/api/locks/release": self._post_locks_release,
        }
        handler = routes.get(path)
        if handler is None:
            self._discard_request_body()
            return self._send_json({"error": "not found"}, 404)
        body, err = self._read_json_body()
        if err is not None:
            return self._send_json({"error": err[1]}, err[0])
        handler(body or {})

    def do_OPTIONS(self) -> None:
        self._guarded(self._route_options)

    def _route_options(self) -> None:
        """CORS preflight: grant GET/POST + Authorization/Content-Type only to allowlisted origins."""
        self.send_response(204)
        if self._send_cors_headers():
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _overview(self) -> None:
        from sqlalchemy import func, select
        from sqlmodel import col

        from allbrain.storage.repository import Event as EventModel
        from allbrain.storage.repository import Session as SessionModel

        if self.repo is None:
            return self._send_json({"error": "no repo"})
        project_path = self._selected_project_path()
        events = self._get_events(project_path=project_path)
        project = self.repo.get_project_by_path(project_path) if project_path else None
        project_id = project.id if project is not None else None
        if project_id is None:
            session_count = 0
            event_count = 0
        else:
            with self.repo.engine.connect() as conn:
                session_count = conn.execute(
                    select(func.count()).select_from(SessionModel).where(col(SessionModel.project_id) == project_id)
                ).scalar_one()
                event_count = conn.execute(
                    select(func.count())
                    .select_from(EventModel)
                    .where(col(EventModel.project_id) == project_id, col(EventModel.status) == "active")
                ).scalar_one()
        sessions = self.repo.list_sessions(project_path=project_path, limit=500) if project_path else []
        seen: dict[str, int] = {}
        for event in events:
            name = event.get("agent_id") or event.get("agent_name") or "?"
            seen[name] = seen.get(name, 0) + 1
        agents = _compute_agent_statuses(sessions, set(seen.keys()), datetime.now(UTC))
        leaderboard = [{"agent": name, "events": count} for name, count in sorted(seen.items(), key=lambda x: -x[1])]
        db_size_mb = round(self._db_size_mb(), 2)
        self._send_json(
            {
                "project": project_path,
                "event_count": event_count,
                "session_count": session_count,
                "conflict_count": sum(1 for e in events if e.get("type", "").startswith("conflict")),
                "agent_count": len(agents),
                "agents": agents,
                "leaderboard": leaderboard,
                "db_size_mb": db_size_mb,
                "db_file_size_mb": db_size_mb,
            }
        )

    def _projects(self) -> None:
        from sqlmodel import col, select

        from allbrain.models.entities import Project

        if self.repo is None:
            return self._send_json({"projects": [], "active_project": None})
        with self.repo.engine.connect() as conn:
            rows = conn.execute(
                select(Project.id, Project.canonical_project_path, Project.name).order_by(col(Project.id).desc())
            ).all()
        projects = [{"id": row[0], "canonical_project_path": str(row[1]), "name": str(row[2])} for row in rows]
        self._send_json({"projects": projects, "active_project": self._selected_project_path()})

    def _tasks(self) -> None:
        if self.repo is None:
            return self._send_json({"open_tasks": [], "completed_count": 0, "queue_counts": {}})
        project_path = self._selected_project_path()
        if project_path is None:
            return self._send_json({"project": None, "open_tasks": [], "completed_count": 0, "queue_counts": {}})
        events = self.repo.list_visible_events(
            project_path=project_path,
            types=TASK_EVENT_TYPES,
            limit=_MAX_EVENTS_LIMIT,
        )
        state = TaskStateReducer().build(events)
        tasks_map = state.get("tasks", {})
        open_tasks = [tasks_map[tid] for tid in state.get("open_task_ids", []) if tid in tasks_map]
        self._send_json(
            {
                "project": project_path,
                "open_tasks": open_tasks,
                "completed_count": len(state.get("completed_task_ids", [])),
                "queue_counts": self.repo.queue_state_counts(project_path=project_path),
                "total_tasks": len(tasks_map),
            }
        )

    def _locks(self) -> None:
        if self.repo is None:
            return self._send_json({"locks": [], "count": 0})
        project_path = self._selected_project_path()
        if project_path is None:
            return self._send_json({"project": None, "locks": [], "count": 0})
        locks = self.repo.collab.list_active_locks(project_path)
        self._send_json({"project": project_path, "locks": locks, "count": len(locks)})

    def _approvals(self) -> None:
        if self.repo is None:
            return self._send_json({"approvals": [], "count": 0})
        project_path = self._selected_project_path()
        status_filter = self._query_params().get("status", [None])[0]
        if status_filter is not None and status_filter not in VALID_APPROVAL_STATUSES:
            return self._send_json({"error": f"invalid approval status: {status_filter}"}, 400)
        if project_path is None:
            return self._send_json({"project": None, "approvals": [], "count": 0})
        approvals = self.repo.collab.list_approvals(project_path, status=status_filter)
        self._send_json({"project": project_path, "approvals": approvals, "count": len(approvals)})

    def _quarantine(self) -> None:
        if self.repo is None:
            return self._send_json({"events": [], "count": 0})
        project_path = self._selected_project_path()
        if project_path is None:
            return self._send_json({"project": None, "events": [], "count": 0})
        raw_events = self.repo.list_events(project_path=project_path, limit=500)
        promoted_ids = self.repo.get_promoted_event_ids(project_path=project_path)
        quarantined = [_redacted_event(ev) for ev in raw_events if is_effectively_quarantined(ev, promoted_ids)]
        self._send_json({"project": project_path, "events": quarantined, "count": len(quarantined)})

    def _post_quarantine_promote(self, body: dict[str, Any]) -> None:
        if self.repo is None:
            return self._send_json({"error": "no repo"}, 500)
        event_id = body.get("event_id")
        if not isinstance(event_id, str) or not event_id.strip():
            return self._send_json({"error": "event_id must be a non-empty string"}, 400)
        event_id = event_id.strip()
        explicit_project = body.get("project") if isinstance(body.get("project"), str) else None
        project_path = self._selected_project_path(explicit_project)
        if project_path is None:
            return self._send_json({"error": "project not found"}, 404)
        project = self.repo.get_project_by_path(project_path)
        target = self.repo.get_event(event_id)
        if project is None or target is None or target.project_id != project.id:
            return self._send_json({"error": f"event {event_id} not found in selected project"}, 404)
        if not is_effectively_quarantined(target, self.repo.get_promoted_event_ids(project_path=project_path)):
            return self._send_json({"error": f"event {event_id} is not quarantined"}, 409)
        session = self.repo.create_session(project_path, "dashboard-ui")
        try:
            lifted = self.repo.append_event(
                project_path=project_path,
                session_id=session.id or 0,
                type=EventType.QUARANTINE_LIFTED.value,
                source="dashboard_ui",
                agent_id="dashboard-ui",
                payload={"promoted_event_id": event_id, "reason": "dashboard_promotion"},
                caused_by=event_id,
                importance=5,
            )
        finally:
            if session.id is not None:
                self.repo.close_session(session.id, status="closed", reason="dashboard_action")
        self._send_json({"ok": True, "promoted_event_id": event_id, "event_id": lifted.id})

    def _post_approvals_decide(self, body: dict[str, Any]) -> None:
        if self.repo is None:
            return self._send_json({"error": "no repo"}, 500)
        approval_id = body.get("approval_id")
        decision = body.get("decision")
        if not isinstance(approval_id, str) or not approval_id.strip():
            return self._send_json({"error": "approval_id must be a non-empty string"}, 400)
        if not isinstance(decision, str) or decision not in VALID_APPROVAL_DECISIONS:
            return self._send_json({"error": "decision must be 'approved' or 'rejected'"}, 400)
        comment = body.get("comment")
        if comment is not None and not isinstance(comment, str):
            return self._send_json({"error": "comment must be a string"}, 400)
        decided_by = self._dashboard_identity()
        explicit_project = body.get("project") if isinstance(body.get("project"), str) else None
        project_path = self._selected_project_path(explicit_project)
        if project_path is None:
            return self._send_json({"error": "project not found"}, 404)
        clean_approval_id = approval_id.strip()
        from sqlalchemy.exc import SQLAlchemyError

        try:
            legacy_dashboard_approval = self._is_legacy_dashboard_approval(project_path, clean_approval_id)
        except SQLAlchemyError:
            return self._send_json({"error": "approval requester lookup failed"}, 500)
        if legacy_dashboard_approval:
            return self._send_json(
                {
                    "error": "approval requested by the legacy dashboard identity "
                    "must be decided by an agent, not by the dashboard"
                },
                409,
            )
        try:
            resolved = self.repo.collab.resolve_approval(
                project_path,
                approval_id=clean_approval_id,
                decision=decision,
                decided_by=decided_by,
                comment=comment,
            )
        except UserInputError as exc:
            return self._send_json({"error": str(exc)}, 400)
        if resolved is None:
            return self._send_json({"error": "approval not found"}, 404)
        self._send_json({"ok": True, "approval": resolved})

    def _post_locks_release(self, body: dict[str, Any]) -> None:
        if self.repo is None:
            return self._send_json({"error": "no repo"}, 500)
        lock_id = body.get("lock_id")
        owner_agent = body.get("owner_agent")
        clean_lock_id = lock_id.strip() if isinstance(lock_id, str) and lock_id.strip() else None
        clean_owner = owner_agent.strip() if isinstance(owner_agent, str) and owner_agent.strip() else None
        if clean_lock_id is None and clean_owner is None:
            return self._send_json({"error": "lock_id or owner_agent is required"}, 400)
        explicit_project = body.get("project") if isinstance(body.get("project"), str) else None
        project_path = self._selected_project_path(explicit_project)
        if project_path is None:
            return self._send_json({"error": "project not found"}, 404)
        result = self.repo.collab.release_paths(
            project_path,
            owner_agent=clean_owner,
            lock_ids=[clean_lock_id] if clean_lock_id else None,
            force=True,
        )
        self._send_json({"ok": True, **result})

    def _events(self) -> None:
        query = self._query_params()
        raw = query.get("limit", [str(_DEFAULT_EVENTS_LIMIT)])[0]
        try:
            limit = int(raw)
        except (TypeError, ValueError):
            return self._send_json({"error": "invalid limit: must be an integer"}, 400)
        if not 1 <= limit <= _MAX_EVENTS_LIMIT:
            return self._send_json({"error": f"limit must be between 1 and {_MAX_EVENTS_LIMIT}"}, 400)
        events = self._get_events(limit=limit)
        self._send_json({"events": events, "count": len(events)})

    def _graph(self) -> None:
        events = self._get_events(limit=200)
        if not events:
            return self._send_json({"node_count": 0, "edge_count": 0, "has_cycle": False, "failed_paths": []})
        from allbrain.models.schemas import EventRead

        parsed = [EventRead(**e) for e in events]
        graph = GraphExplorer().build(parsed)
        self._send_json(
            {
                "node_count": len(graph.get("nodes", [])),
                "edge_count": len(graph.get("edges", [])),
                "has_cycle": graph.get("has_cycle", False),
                "failed_paths": graph.get("path_traces", {}).get("failed", []),
            }
        )

    def _metrics(self) -> None:
        events = self._get_events(limit=200)
        if not events:
            return self._send_json({})
        from allbrain.models.schemas import EventRead

        parsed = [EventRead(**e) for e in events]
        metrics = MetricsDashboard().build(parsed)
        self._send_json(metrics)

    def log_message(self, format: str, *args: Any) -> None:
        try:
            message = format % args
        except (TypeError, ValueError):
            message = " ".join(str(arg) for arg in args)
        sys.stderr.write(f"[dashboard] {message}\n")


def _redacted_event(event: Any) -> dict[str, Any]:
    """Dump an event; rows written before redaction existed can still hold secrets."""
    data = event.model_dump(mode="json")
    data["payload"] = sanitize_payload(data.get("payload"))
    for key in ("task_hint", "file_path"):
        if isinstance(data.get(key), str):
            data[key] = sanitize_text(data[key])
    return data


def _constant_time_eq(supplied: str, expected: str) -> bool:
    """Constant-time string comparison that tolerates non-ASCII input."""
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


def _safe_write(text: str, *, file: Any) -> None:
    """Write ``text`` plus a newline to ``file`` without raising on narrow consoles.

    If the stream's encoding cannot represent a character (for example the
    ``→`` arrow on a Windows cp1252 console), the offending glyph is replaced
    rather than crashing startup. Tokens and URLs are ASCII and pass through
    unchanged; encoding is never altered globally.
    """
    encoding = getattr(file, "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        text = text.encode(encoding, errors="replace").decode(encoding)
    except (LookupError, TypeError):
        text = text.encode("ascii", errors="replace").decode("ascii")
    try:
        file.write(text + "\n")
    except UnicodeEncodeError:
        text = text.encode("ascii", errors="replace").decode("ascii")
        file.write(text + "\n")
    with contextlib.suppress(OSError, AttributeError):
        file.flush()


def _format_loopback_warning(host: str) -> list[str] | None:
    if host in _LOOPBACK_HOSTS:
        return None
    return [
        "  WARNING: dashboard is bound to a non-loopback interface and serves raw event data.",
        "           Keep the token confidential; prefer an SSH tunnel over direct exposure.",
        "",
    ]


def _format_startup_lines(host: str, port: int, token: str) -> list[str]:
    return [
        "",
        f"  AllBrain Dashboard -> http://{host}:{port}/",
        "",
        f"  Dashboard bearer token: {token}",
        "",
        f"  Example: curl -H 'Authorization: Bearer {token}' http://{host}:{port}/api/overview",
        "",
        "  Press Ctrl+C to stop.",
        "",
    ]


def _print_startup(host: str, port: int, token: str, *, file: Any = None) -> None:
    """Print the dashboard startup announcement to ``file`` (default sys.stdout).

    Decorative glyphs are ASCII-only so a non-UTF8 console never raises.
    """
    out = file if file is not None else sys.stdout
    warning = _format_loopback_warning(host)
    if warning:
        for line in warning:
            _safe_write(line, file=out)
    for line in _format_startup_lines(host, port, token):
        _safe_write(line, file=out)


class HTTPServer(ThreadingMixIn, _BaseHTTPServer):
    """HTTP server that reports a busy port on Windows, where SO_REUSEADDR lets two servers share one.

    Each request has its own thread, so one stalled client cannot block the others.
    """

    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler: Any) -> None:
        if ":" in server_address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler)

    def get_request(self) -> tuple[Any, Any]:
        connection, address = super().get_request()
        connection.settimeout(_STALLED_CLIENT_SECONDS)
        return connection, address

    allow_reuse_address = os.name != "nt"


def start_dashboard(
    host: str = "127.0.0.1",
    port: int = 8080,
    db_path: str | Path | None = None,
    database_url: str | None = None,
) -> None:
    effective_url = (database_url or "").strip() or os.environ.get("ALLBRAIN_DATABASE_URL", "").strip()
    resolved_db = Path(db_path).expanduser() if db_path is not None else default_db_path()
    with clean_startup_errors(db_path=resolved_db, database_url=effective_url or None, emit_mcp_error=False):
        engine = resolve_engine(db_path=resolved_db, database_url=effective_url or None)
        try:
            init_db(engine)
        except Exception:
            engine.dispose()
            raise
    DashboardHandler.repo = BrainRepository(engine)
    if effective_url:
        db_file = (
            engine.url.database
            if engine.dialect.name == "sqlite" and engine.url.database not in {None, ":memory:"}
            else None
        )
        DashboardHandler.db_path = Path(db_file) if db_file else None
    else:
        DashboardHandler.db_path = resolved_db

    # F3 hardening: every dashboard start requires a bearer token. A fresh
    # random token is generated per start (printed below); set
    # ALLBRAIN_DASHBOARD_TOKEN to pin your own for scripted access.
    # All `/api/*` endpoints require an `Authorization: Bearer <token>` header;
    # the query-string `token` fallback has been removed.
    token = os.environ.get("ALLBRAIN_DASHBOARD_TOKEN", "").strip() or secrets.token_urlsafe(24)
    DashboardHandler.auth_token = token
    allowed = os.environ.get("ALLBRAIN_DASHBOARD_ALLOWED_ORIGINS", "")
    DashboardHandler.allowed_origins = {origin.strip() for origin in allowed.split(",") if origin.strip()}

    try:
        server = HTTPServer((host, port), DashboardHandler)
    except (OSError, OverflowError) as exc:
        engine.dispose()
        reason = getattr(exc, "strerror", None) or str(exc)
        _safe_write(
            f"AllBrain dashboard cannot listen on {host}:{port} ({reason}); check --host or try another --port.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    _print_startup(host, port, token)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _safe_write("\nShutting down...", file=sys.stdout)
    finally:
        engine.dispose()
        server.server_close()
