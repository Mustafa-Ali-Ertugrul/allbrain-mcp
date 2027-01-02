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
| Events | `save_event` payloads, tool call records, decisions of `run_decision_pipeline` | `event` |
| Sessions | agent name, project, start/end time | `session` |
| Durable memories | `remember` records and their search index | `memoryrecord`, `memory_fts*` |
| Snapshots | saved project state that makes `resume_project` fast | `snapshotrecord` |
| Coordination | task queue, leases, path locks, messages, approvals | `queueitemrecord`, `workerleaserecord`, `pathlockrecord`, `agentmessagerecord`, `approvalcheckpointrecord` |

## Retention

AllBrain does not delete data automatically. Events, sessions and memories accumulate indefinitely. The database grows with usage.

### When data is written

| Action | Data written |
|---|---|
| `save_event` | One row in `event` |
| `start` (server) | One row in `session` |
| Tool call | One or more rows in `event` |
| `run_decision_pipeline` | Rows in `event` for the decision, its scenarios and evaluations |

### Backup files

`allbrain backup` writes a copy of the database. A schema upgrade, `repair-history --apply` and `import` write one before they change an existing database:

```text
~/.allbrain/allbrain.db.bak-<timestamp>
```

These backups are not cleaned up automatically.

## Cleanup

### Manual cleanup

Stop all running AllBrain servers before cleaning.

**Delete the entire database** (with its `-wal` and `-shm` files, which belong to it):

```bash
rm -f ~/.allbrain/allbrain.db ~/.allbrain/allbrain.db-wal ~/.allbrain/allbrain.db-shm
```

On Windows:

```powershell
Remove-Item -Force "$env:USERPROFILE\.allbrain\allbrain.db", "$env:USERPROFILE\.allbrain\allbrain.db-*"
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

There is no command to delete individual events or sessions. Event history is append-only because deleting a row breaks the hash chain and can invalidate stream cursors, file history, and memory references. Do not delete rows from `event` with an SQLite client.

History grows slowly: the payload of an event is usually below 1 KB, and indexes add a few times that to the database file. `allbrain doctor --verify-integrity` checks the event hash chain and stable row digests. These checks detect accidental or careless edits, not an attacker who can recompute the hashes.

To start a fresh history, close every AllBrain client, point all clients at a new empty database path with `--db-path new.db`, and keep the previous database as an archive. The first `start` call creates the new database.

To continue with one project only, copy it into a new database and keep the old file as an archive:

```shell
allbrain export --output project.jsonl --project . --db-path ~/.allbrain/allbrain.db
allbrain import project.jsonl --project . --db-path new.db
```

## Data sharing

When multiple agents connect to the same database, all events and sessions are visible to every agent. There is no per-agent access control at the database level.

- Shared database (`~/.allbrain/allbrain.db`): every agent sees everything.
- Isolated databases (`--db-path agent-specific.db`): each agent sees only its own data.

One database has one owner: every project attached to that database can read and manage `scope=global` memories.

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

If the database is damaged, `allbrain doctor` says what is wrong, and [upgrade.md](upgrade.md) lists what to do for each state. To restore a backup:

1. Close every client.
2. Move `allbrain.db`, `allbrain.db-wal` and `allbrain.db-shm` to another folder. A `-wal` file left beside the restored database can damage it.
3. Copy the backup to the old name:

   ```bash
   cp ~/.allbrain/allbrain.db.bak-<timestamp> ~/.allbrain/allbrain.db
   ```

To start with an empty database instead, do steps 1 and 2 and start a client.
The database is created again on the first `start` call.
