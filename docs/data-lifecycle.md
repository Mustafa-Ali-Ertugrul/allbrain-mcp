# Data lifecycle

This document describes how AllBrain MCP stores, retains, and cleans up data.

## Storage location

By default, AllBrain stores all data in a single SQLite database:

```text
~/.allbrain/allbrain.db       (Linux / macOS)
%USERPROFILE%\.allbrain\allbrain.db   (Windows)
```

The location can be overridden with `--db-path` or the `ALLBRAIN_DATABASE_URL` environment variable.

## What is stored

| Category | Examples | Table(s) |
|---|---|---|
| Events | `save_event`, `list_events` payloads | `events` |
| Sessions | agent name, project path, start/end time | `sessions` |
| Project state | `resume_project`, `observe_world` snapshots | `projections`, `memory_embeddings` |
| Audit trail | tool call logs, rate-limit violations | `audit_log` |
| Decisions | `run_decision_pipeline` inputs and outputs | `decisions` |

## Retention

AllBrain does not delete data automatically. Events, sessions, and decisions accumulate indefinitely. The database grows with usage.

### When data is written

| Action | Data written |
|---|---|
| `save_event` | One row in `events` |
| `start` (server) | One row in `sessions` |
| Tool call | One or more rows in `audit_log` |
| `run_decision_pipeline` | Decision record + scenarios + evaluations |

### Backup files

`repair-history --apply` creates a backup copy before applying changes:

```text
~/.allbrain/allbrain.db.bak.<timestamp>
```

These backups are not cleaned up automatically.

## Cleanup

### Manual cleanup

Stop all running AllBrain servers before cleaning.

**Delete the entire database:**

```bash
rm -f ~/.allbrain/allbrain.db
```

On Windows:

```powershell
Remove-Item -Force "$env:USERPROFILE\.allbrain\allbrain.db"
```

**Delete the entire data directory:**

```bash
rm -rf ~/.allbrain
```

**Delete only backup files:**

```bash
rm -f ~/.allbrain/*.bak*
```

### Selective cleanup

There is no built-in command to delete individual events or sessions. To selectively remove data, use any SQLite client:

```bash
sqlite3 ~/.allbrain/allbrain.db
```

```sql
-- Delete events older than 90 days
DELETE FROM events WHERE created_at < datetime('now', '-90 days');

-- Delete sessions that ended more than 30 days ago
DELETE FROM sessions WHERE ended_at < datetime('now', '-30 days');

-- Delete audit logs older than 7 days
DELETE FROM audit_log WHERE created_at < datetime('now', '-7 days');

-- Vacuum to reclaim space
VACUUM;
```

## Data sharing

When multiple agents connect to the same database, all events and sessions are visible to every agent. There is no per-agent access control at the database level.

- Shared database (`~/.allbrain/allbrain.db`): every agent sees everything.
- Isolated databases (`--db-path agent-specific.db`): each agent sees only its own data.

## Export / data portability

Event and memory data can be moved out of AllBrain without touching the running server:

```shell
# Read-only export of sessions, events, and optional memories to JSONL
allbrain export --output export.jsonl --project . --db-path ~/.allbrain/allbrain.db

# Events and sessions only
allbrain export --output events.jsonl --project . --no-memories

# Re-import into another project or database
allbrain import export.jsonl --project ../other-project --db-path ../other-project/.allbrain.db
```

- `allbrain export` writes one JSON object per line with `record_type` of `session`, `event`, or `memory` and never writes to the source database. Memories are included by default; pass `--no-memories` to exclude them. The result includes `exported_sessions`, `exported_events`, and `exported_memories`.
- `allbrain import` re-hydrates records into a target project/database: duplicate event ids are skipped, missing session references fall back to an import session, and stream positions are reassigned.
- `allbrain import --dry-run` validates the JSONL and reports `would_import_sessions`, `would_import_events`, and `would_import_memories`, with unknown record types counted as `ignored_records`. It writes nothing and creates no database; its note states that records already present in the target are skipped during a real import and are not reflected in these counts.
- A real `allbrain import` into an existing SQLite database — given by `--db-path` or a `sqlite://` URL — runs `backup_sqlite` before any write and reports the backup path. If the backup fails, the import aborts with exit code 1.
- This CLI pair is the supported contract for event/memory data portability. There is no MCP-server export tool, and no importer exists for external providers. AllBrain does not send data to external services.
- Acceptance criteria: export produces valid JSONL covering every session and event of the project (plus optional memories) with an accurate count summary; import preserves event order by stream position and is safe to re-run (duplicate ids are skipped).

## Security boundaries

- All data is stored locally in SQLite.
- AllBrain does not send data to external services.
- Credential-like values in event payloads are redacted in audit logs and structured output.
- Database files are not encrypted at rest. Protect `~/.allbrain/` with filesystem permissions.

## Recovery

If the database becomes corrupted, restore from a backup:

```bash
cp ~/.allbrain/allbrain.db.bak.<timestamp> ~/.allbrain/allbrain.db
```

Or reinitialize by deleting the database and running `start`:

```bash
rm -f ~/.allbrain/allbrain.db
uv run allbrain start --project . --agent recovery
```

The database is recreated on the first `start` call.
