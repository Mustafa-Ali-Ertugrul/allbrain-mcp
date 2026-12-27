# Migration 0011 rollout — `0011_message_receipts`

**Last Updated:** 2026-12-12
**Scope:** Operator procedure for applying the additive Alembic revision
`0011_message_receipts` to a live AllBrain SQLite database.
**Status of this document:** prepared by reading the code at the revision
named in §8; rehearsed on a synthetic 0010 database on 2026-12-12 (all
databases under `C:\Users\Ali\AppData\Local\Temp\opencode\rehearsal-0011\`;
no real database touched — see rehearsal-log.md). Sections rehearsed, all
passing: §3 guard, §3.1, §3.2, §3.3, §3.4, §3.5, §4 (incl. pytest),
§5 normal path, §6.1, §6.2, §6.3, §7.1, §7.2; §6.4 was substituted with a
repository-level smoke because `allbrain start` blocks on stdio.

> **How to read the labels**
>
> - `[verified-by-reading]` — established from source files at the baseline
>   commit (§8). No command was run against any database to establish it.
> - `[operator-must-run]` — a fact only the operator on the target machine
>   can establish. Do not substitute another machine's values.

---

## 1. What 0011 adds — and what it does not change

Source: [`0011_message_receipts.py`](../src/allbrain/storage/migrations/versions/0011_message_receipts.py),
model: [`entities.py`](../src/allbrain/models/entities.py) (`AgentMessageReceiptRecord`).

`[verified-by-reading]` `revision = "0011_message_receipts"`,
`down_revision = "0010_event_aborted_status"`. `upgrade()`:

1. Creates **one new, empty table** `agentmessagereceiptrecord` if it does
   not already exist:
   - `id` — STRING, primary key
   - `project_id` — INTEGER, NOT NULL, FK → `project.id`
   - `message_id` — STRING, NOT NULL, FK → `agentmessagerecord.id`
   - `agent_id` — STRING, NOT NULL
   - `read_at` — DATETIME, nullable
   - `acked_at` — DATETIME, nullable
   - `created_at` — DATETIME, NOT NULL
   - `UNIQUE(message_id, agent_id)` named
     `uq_agentmessagereceipt_message_agent`
2. Creates each of these indexes if missing (non-unique):
   `ix_agentmessagereceiptrecord_project_id` (`project_id`),
   `…_message_id` (`message_id`), `…_agent_id` (`agent_id`),
   `…_created_at` (`created_at`).

`[verified-by-reading]` What it does **not** do:

- No `ALTER`/`DROP`/`UPDATE`/`INSERT` on any existing table. Existing rows in
  `project`, `agentmessagerecord`, `event`, `session`, etc. are untouched.
- No backfill. The pre-existing single-recipient fields
  `agentmessagerecord.read_at` / `acked_at` are **not** copied into receipts;
  the new table starts with 0 rows.
- Idempotent shape repair only: if the table already exists (e.g. a prior
  partial run), `upgrade()` adds missing indexes but does **not** reconcile
  column definitions. A pre-existing table with the wrong columns is a stop
  condition (§3), not something 0011 fixes.

`[verified-by-reading]` How migrations run in this repo (there is no
`alembic.ini`): `init_db(engine)` in
[`database.py`](../src/allbrain/storage/database.py) builds an Alembic
`Config` programmatically (`_alembic_config`: `script_location` =
`src/allbrain/storage/migrations`, connection passed via
`config.attributes["connection"]` — see `migrations/env.py`), serializes
concurrent starters with a `<db>.init-lock` file, takes an automatic
`backup_sqlite` copy when a versioned DB is behind head, then runs
`command.upgrade(config, "head")`. Server/`start` and the CLI commands that
write call `init_db`.

> ⚠️ **Consequence:** starting the server migrates a behind-head DB as a side
> effect. Since 1.2.0 `allbrain doctor` and `allbrain status` only inspect a
> local SQLite DB: they report a behind-head DB and exit 1 without migrating
> it. **In older versions they migrate it too**, so use the read-only checks
> in §3 unless you are sure which version runs.

---

## 2. Eligibility (stop here if any item fails)

- `[operator-must-run]` Target is **SQLite**. This procedure's WAL/backup/
  checkpoint steps are SQLite-only. A PostgreSQL target
  (`ALLBRAIN_DATABASE_URL`) needs a separate `pg_dump`-based plan — do not
  improvise one from this document.
- `[verified-by-reading]` Current revision is exactly
  `0010_event_aborted_status` (the `down_revision`), **or** already
  `0011_message_receipts` (no-op). Any other revision — including an
  unversioned legacy DB, which `init_db` stamps at `0001`/`0002` and then
  upgrades through every intermediate revision — is out of scope: stop and
  write a plan for that range.
- `[verified-by-reading]` Protected-path guard: `init_db` refuses to migrate
  `C:\ABMCP\.allbrain.db` or any `*.db` inside the repository working tree
  unless `ALLBRAIN_ALLOW_LIVE_MIGRATION=1` is set (an already-at-head
  protected DB opens without migrating). The default path
  `%USERPROFILE%\.allbrain\allbrain.db` (`~/.allbrain/allbrain.db` on
  POSIX; `APP_DIR_NAME`/`DB_FILE_NAME` in `config.py`) is not in the
  protected list. Know which case your target is before §5.

---

## 3. Preflight checks `[operator-must-run]`

Record every output in the rollout log (§8). Abort on any FAIL.

**Path-only procedure — single target.** `[operator-must-run]` This
procedure applies only to a local SQLite **file** target. PostgreSQL and
URL targets (`ALLBRAIN_DATABASE_URL`) are out of scope — stop here if one is
in play; do not improvise a URL-based variant from this document. Every
check below, the §4 dry-run copy source, and the §5 apply command must use
the **same absolute `<LIVE_DB_PATH>`** (fill in the real absolute path once,
reuse it verbatim everywhere):

```powershell
if ($env:ALLBRAIN_DATABASE_URL) { throw "ALLBRAIN_DATABASE_URL is set — this procedure is path-only; unset it or stop" }
```

**Pin the code version.** `[operator-must-run]` Fill in `<REPO_PATH>` once as
the absolute path of the checkout whose code will run against the live DB,
record `git -C "<REPO_PATH>" rev-parse HEAD` in the rollout log (§8), and
use `uv run --project "<REPO_PATH>"` for every `uv run` in this document.
Confirm which worktree the OpenCode runtime actually launches from — it may
be a different worktree (`C:\Users\Ali\AllBrain MCP-runtime`) than
`<REPO_PATH>`. The code that runs against the live DB must contain migration
0011 (`0011_message_receipts`); a worktree without it will refuse to start
against a 0011 database with an Alembic revision error.

### 3.1 Exact target path

Database resolution order (`resolve_engine`, `database.py:175-179`):
1. `database_url` / `--database-url` option — its env-var binding
   `ALLBRAIN_DATABASE_URL` feeds the same parameter.
2. `ALLBRAIN_DATABASE_URL` read directly inside `resolve_engine`
   (relevant if the option was not passed).
3. `--db-path`
4. `default_db_path()` (~/.allbrain/allbrain.db)

`ALLBRAIN_DATABASE_URL` **outranks `--db-path`** — the §3 guard above stops
if it is set, because otherwise `--db-path` is silently ignored and this
path-only procedure would target the wrong database.

```powershell
# PowerShell (Windows): after the §3 guard passes (env var unset), validate
# the raw string BEFORE GetFullPath (GetFullPath roots a relative path
# against the cwd, which would make a later IsPathRooted check meaningless),
# then record the one absolute target path used by every later step.
$rawLiveDbPath = "<LIVE_DB_PATH>"
if (-not ([System.IO.Path]::IsPathRooted($rawLiveDbPath) -and $rawLiveDbPath -match '^(?:[A-Za-z]:\\|\\\\)')) { throw "<LIVE_DB_PATH> must be an absolute drive or UNC path, e.g. C:\path\allbrain.db or \\server\share\allbrain.db" }
$LiveDbPath = [System.IO.Path]::GetFullPath($rawLiveDbPath)
if (-not (Test-Path -LiteralPath $LiveDbPath -PathType Leaf)) { throw "Live DB file not found: $LiveDbPath" }
Get-Item $LiveDbPath |
  Select-Object FullName, Length, LastWriteTime
```

### 3.2 Current Alembic revision — read-only

Open the DB through a `mode=ro` URI (the same technique `_sqlite_at_head`
uses in `database.py`). Do not use `doctor`/`status`/server start here (§1).

```python
# read_revision.py — read-only revision check (fill in <LIVE_DB_PATH>)
import sqlite3
from contextlib import closing
from pathlib import Path

db = Path(r"<LIVE_DB_PATH>").resolve()
uri = db.as_uri() + "?mode=ro"
with closing(sqlite3.connect(uri, uri=True)) as conn:
    try:
        print("alembic_version:", conn.execute(
            "SELECT version_num FROM alembic_version").fetchall())
    except sqlite3.Error as exc:
        print(f"unversioned database — out of scope, stop ({exc})")
        raise SystemExit(1)
    print("integrity_check:", conn.execute(
        "PRAGMA integrity_check").fetchall())
    print("foreign_key_check rows:", conn.execute(
        "PRAGMA foreign_key_check").fetchall())
    print("receipt table present:",
          bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='agentmessagereceiptrecord'").fetchone()))
```

Pass criteria: revision is exactly `[('0010_event_aborted_status',)]`
(proceed) or `[('0011_message_receipts',)]` (already applied — skip to §6
verification); `integrity_check` is `[('ok',)]`; `foreign_key_check` is
empty. If the receipt table already exists while at 0010, dump
`PRAGMA table_info(agentmessagereceiptrecord)` and compare against §1 —
any mismatch is a stop. If the script instead prints
`unversioned database — out of scope, stop`, stop here (§2) — do not stamp,
upgrade, or improvise a range plan from this document.

### 3.3 Writer freeze and process/session drain

- `[verified-by-reading]` `allbrain processes` lists running AllBrain MCP
  processes by pid/cmdline (`list_allbrain_processes` in
  [`clients.py`](../src/allbrain/ops/clients.py); `--dry-run` with `--kill`
  shows without killing), but it cannot tie a process to a specific database
  file — it is supporting evidence only, never proof of quiescence for
  `<LIVE_DB_PATH>`. `doctor --clients` reports client configs, running
  processes, and per-agent event freshness; it does **not** report active
  sessions (the active-session count is in plain `doctor`'s DB checks, which
  call `init_db` and are therefore not read-only preflight, §1). SQLite
  allows one writer; `database.py` serializes in-process writers and relies
  on `PRAGMA busy_timeout=30000` cross-process.
- `[operator-must-run]` Check the client configs for the exact path first:
  every client's `--db-path` (or default, §3.1) must resolve to the same
  absolute `<LIVE_DB_PATH>` before you stop its server. Stop **all** MCP
  servers/agents using this DB, then prove quiescence on the target itself
  with this read-only SQL check (`mode=ro`; column names per `Session` in
  [`entities.py`](../src/allbrain/models/entities.py)) — it must return zero
  rows before you proceed:

```python
# active_sessions.py — read-only quiescence check (fill in <LIVE_DB_PATH>)
import sqlite3
from contextlib import closing
from pathlib import Path

uri = Path(r"<LIVE_DB_PATH>").resolve().as_uri() + "?mode=ro"
with closing(sqlite3.connect(uri, uri=True)) as conn:
    rows = conn.execute(
        "SELECT id, agent_name, status, server_instance_id, last_heartbeat_at "
        "FROM session WHERE status = 'active'").fetchall()
print("active sessions:", rows)
```

  If any row remains, the freeze has not drained — identify the owner from
  `agent_name` / `server_instance_id` / `last_heartbeat_at`, stop that
  writer, and re-check; do not proceed on stale-session assumptions.
  `allbrain processes` empty is supporting evidence only. Confirm no
  `database is locked` errors are accumulating and the `-wal` size stops
  growing between two samples a few seconds apart. The freeze lasts until
  §6 checks pass.

### 3.4 WAL/SHM handling

- `[verified-by-reading]` Connections set `journal_mode=WAL`,
  `synchronous=NORMAL`, `busy_timeout=30000`, `wal_autocheckpoint=1000`
  (`_set_sqlite_pragmas`). Live data may sit in `<db>-wal` (with `<db>-shm`
  posted on top) until checkpointed.
- Never copy the bare `.db` file by hand while `-wal` is non-empty — recent
  commits would be lost or the copy inconsistent. Never delete or rename
  `-wal`/`-shm` while any process holds the DB.
- `[operator-must-run]` With writers frozen, either run a checkpoint via
  `checkpoint_sqlite(engine, mode="FULL")` (`database.py`) or rely on the
  backup API in §3.5, which produces a consistent single file including
  WAL-committed data. Record `-wal` size before and after.

### 3.5 Backup (explicit, verified — do not rely on the automatic one alone)

- `[verified-by-reading]` Existing helpers:
  - CLI: `uv run --project "<REPO_PATH>" allbrain backup --db-path "<LIVE_DB_PATH>" [-o <output>]` (prints
    `Backup saved: <dest>`; output is a copy of the timestamped backup).
  - `backup_sqlite(path)` in `history_repair.py`: SQLite backup API into
    `<db>.bak-YYYYMMDDTHHMMSSZ` beside the DB (one-second timestamp
    resolution — a manual backup and `init_db`'s automatic pre-upgrade
    backup in the same second target the same name; separate them in time
    and confirm both files).
  - `[verified-by-reading]` `init_db` itself calls `backup_sqlite` before
    upgrading a behind-head DB, but you must still make and verify your own
    backup so rollback does not depend on discovering the auto-backup later.
- `[operator-must-run]` Create the backup, then verify the **backup file**
  read-only: `integrity_check` = `ok`, `foreign_key_check` empty,
  `alembic_version` still `0010_event_aborted_status`, and a row count for
  **every** table recorded as a table-name → count map from `sqlite_master`
  (§6.1 compares the live DB against this map). A backup you have not opened
  does not count. Record the map with this read-only snippet (point it at
  the backup file here; reuse it on the live DB in §6.1):

```python
# table_counts.py — read-only row counts for every table
import sqlite3
from contextlib import closing
from pathlib import Path

def table_counts(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {name: conn.execute(
            f'SELECT COUNT(*) FROM "{name}"').fetchone()[0] for name in tables}

print(table_counts(r"<BACKUP_PATH>"))
```

  The §6.1 comparison excludes only `agentmessagereceiptrecord` from this
  map and verifies that new table separately.

### 3.6 Disk space

- `[operator-must-run]` Free space must cover: explicit backup (≈ DB size)
  + `init_db` automatic backup (≈ DB size) + dry-run copy in §4 (≈ DB size)
  + WAL growth margin. Rule of thumb: ≥ 3× (DB + WAL) free on the target
  volume and on the temp volume. This is an operator heuristic, not a
  code-enforced limit.

---

## 4. Dry-run on an isolated copy (must not mutate the live DB)

All steps `[operator-must-run]`, in a temp directory **outside** the repo
(inside-repo `*.db` files are protected, §2) and outside the live DB's
directory tree.

1. **Copy via backup API from a read-only source** (never a raw file copy
   while WAL is hot):

   ```python
   # copy_to_temp.py — fill in <LIVE_DB_PATH> and <TEMP_DIR>
   import sqlite3
   from pathlib import Path

   src_path = Path(r"<LIVE_DB_PATH>").resolve()
   dst_path = Path(r"<TEMP_DIR>") / "dryrun.db"
   src = sqlite3.connect(src_path.as_uri() + "?mode=ro", uri=True)
   dst = sqlite3.connect(str(dst_path))
   try:
       src.backup(dst)
   finally:
       dst.close(); src.close()
   print("copy written:", dst_path, dst_path.stat().st_size)
   ```

2. **Baseline the copy before upgrading:** revision (expect 0010), row
   counts for every table in `sqlite_master`, `integrity_check`,
   `foreign_key_check`, and confirm `agentmessagereceiptrecord` is absent.
3. **Upgrade the copy only**, using this repo's migration path (the command
   asserts the copy file exists first — `create_engine_for_path` creates an
   empty DB for a missing/typo'd path, which would fake a successful run):

   ```powershell
   uv run --project "<REPO_PATH>" python -c "from pathlib import Path; assert Path(r'<TEMP_DIR>\dryrun.db').is_file(), 'dry-run copy not found — create_engine_for_path would create an empty DB'; from allbrain.storage.database import create_engine_for_path, init_db; e = create_engine_for_path(r'<TEMP_DIR>\dryrun.db'); init_db(e); e.dispose()"
   ```

   (There is no standalone `alembic upgrade head` command in this repo —
   no `alembic.ini`, and `env.py` requires the programmatic connection.)
4. **Inspect the upgraded copy:**
   - `alembic_version` is exactly `[('0011_message_receipts',)]`.
   - `PRAGMA table_info(agentmessagereceiptrecord)` matches §1 (names,
     types, NOT-NULL flags, PK); the unique constraint on (`message_id`,
     `agent_id`) is present — check `PRAGMA
     index_list(agentmessagereceiptrecord)` for a unique index with origin
     `u` on those columns (`PRAGMA index_info`), and/or the name
     `uq_agentmessagereceipt_message_agent` in the table's
     `sqlite_master.sql` (SQLite names that index itself
     `sqlite_autoindex_agentmessagereceiptrecord_N`); all four
     `ix_agentmessagereceiptrecord_*` indexes present (`PRAGMA index_list`
     / `index_info`);
     `PRAGMA foreign_key_list` shows FKs to `project.id` and
     `agentmessagerecord.id`.
   - `agentmessagereceiptrecord` row count is 0.
   - Row counts of all pre-existing tables equal the §4.2 baseline.
   - `PRAGMA integrity_check` = `ok`; `PRAGMA foreign_key_check` empty.
   - Re-run step 3 once: second `init_db` is a no-op (idempotence check).
5. **Optional but recommended:** `uv run --project "<REPO_PATH>" pytest
   tests/test_migration_0011_message_receipts.py` (uses throwaway tmp DBs;
   covers fresh-init, 0010→head preservation, missing-index repair,
   duplicate-receipt rejection).
6. **Discard the copy:** after the engine/process has exited, delete the
   whole temp directory including any `dryrun.db-wal`/`-shm`/`-init-lock`
   sidecars. Keep the §4 outputs in the rollout log; keep nothing else.

---

## 5. Apply `[operator-must-run]`

Prerequisites, all recorded: §3 pass, §4 pass, explicit operator approval
for this exact path and this exact window.

1. Confirm the writer freeze still holds: re-run the §3.3 read-only
   active-session query on `<LIVE_DB_PATH>` (must return zero rows) and
   confirm the WAL size is stable. `allbrain processes` empty is supporting
   evidence only. Announce the single-writer window start in the rollout log.
2. Confirm your §3.5 backup still verifies, and note the path of the backup
   `init_db` is about to create automatically (same `<db>.bak-<timestamp>`
   pattern; `init_db` runs it whenever the live DB is not already at head).
3. Run the migration — the same command that was proven on the copy,
   pointed at the live path. **Run exactly one** of the two blocks below,
   depending on whether the path is protected (§2).
   `[verified-by-reading]` `database.py` (`_refuse_protected_db`) treats
   **any non-empty** value of `ALLBRAIN_ALLOW_LIVE_MIGRATION` — including
   `"0"` — as enabling the override. Both commands assert the target file
   exists first (`create_engine_for_path` creates an empty DB for a
   missing/typo'd path).

   Normal path (not protected):

   ```powershell
   uv run --project "<REPO_PATH>" python -c "from pathlib import Path; assert Path(r'<LIVE_DB_PATH>').is_file(), 'live DB not found — create_engine_for_path would create an empty DB'; from allbrain.storage.database import create_engine_for_path, init_db; e = create_engine_for_path(r'<LIVE_DB_PATH>'); init_db(e); e.dispose()"
   ```

   Protected path only (`C:\ABMCP\.allbrain.db` or `*.db` inside the repo) —
   requires `ALLBRAIN_ALLOW_LIVE_MIGRATION=1` for that invocation only, and
   `$previous` must be null before the run (if the variable is already set
   in this shell, stop and investigate where it leaked from instead of
   overwriting it):

   ```powershell
   $previous = $env:ALLBRAIN_ALLOW_LIVE_MIGRATION
   if ($null -ne $previous) { throw "ALLBRAIN_ALLOW_LIVE_MIGRATION is already set in this shell — stop and investigate before running" }
   try {
       $env:ALLBRAIN_ALLOW_LIVE_MIGRATION = "1"
       uv run --project "<REPO_PATH>" python -c "from pathlib import Path; assert Path(r'<LIVE_DB_PATH>').is_file(), 'live DB not found — create_engine_for_path would create an empty DB'; from allbrain.storage.database import create_engine_for_path, init_db; e = create_engine_for_path(r'<LIVE_DB_PATH>'); init_db(e); e.dispose()"
   } finally {
       if ($null -eq $previous) {
           Remove-Item Env:ALLBRAIN_ALLOW_LIVE_MIGRATION -ErrorAction SilentlyContinue
       } else {
           $env:ALLBRAIN_ALLOW_LIVE_MIGRATION = $previous
       }
   }
   # Postcondition: confirm the override did not leak out of this command.
   Write-Host "ALLBRAIN_ALLOW_LIVE_MIGRATION still set after command: $([bool]$env:ALLBRAIN_ALLOW_LIVE_MIGRATION)"
   if ($null -eq $previous -and $env:ALLBRAIN_ALLOW_LIVE_MIGRATION) { throw "ALLBRAIN_ALLOW_LIVE_MIGRATION leaked out of the command — investigate before continuing" }
   ```

   Starting the server (`allbrain start …`) would apply the same migration
   via `init_db`; prefer the explicit one-shot above so the window is
   auditable, then start servers deliberately in step §6.4.
4. Capture raw stdout/stderr and exit code. A non-zero exit is §7 territory —
   do not start servers yet.

---

## 6. Post-migration checks (still frozen until green)

- `[operator-must-run]` **6.1 Read-only verification** (reuse §3.2 script):
  revision is `[('0011_message_receipts',)]`; receipt table columns, unique
  constraint, four indexes, and both FKs match §1; `integrity_check` = `ok`;
  `foreign_key_check` empty; receipt count = 0 (before the §6.4 smoke test);
  and the every-table count map from the §3.5 snippet, run read-only on the
  live DB, matches the §3.5 backup map for every table **excluding only**
  `agentmessagereceiptrecord` (verified separately above).
- `[operator-must-run]` **6.2 Automatic backup present:** confirm the
  `init_db` `<db>.bak-<timestamp>` file exists beside the live DB and opens
  read-only at revision 0010.
- `[operator-must-run]` **6.3 Doctor:** only now is it safe. First re-assert
  `ALLBRAIN_DATABASE_URL` is unset in that shell
  (`if ($env:ALLBRAIN_DATABASE_URL) { throw "ALLBRAIN_DATABASE_URL is set — unset it or stop" }`),
  then run
  `uv run --project "<REPO_PATH>" allbrain doctor --db-path "<LIVE_DB_PATH>" --verify-integrity [--project "<project root>"]`
  (at head doctor does not migrate anything). Expect PASS on
  migrations/integrity. Record output. The hash-chain integrity audit is
  scoped to `--project` (defaults to the cwd project root): pass
  `--project "<project root>"` for a project that exists in `<LIVE_DB_PATH>`;
  otherwise the audit may report "0 events, hash chain verified" even though
  the DB holds events in other projects. Note the scaling policy signal in
  [`database_scaling_policy.md`](database_scaling_policy.md): SQLite
  remains the default backend; do not run migrations concurrently with the
  nightly stress test (p95 ≤ 250 ms / p99 ≤ 1500 ms budgets).
- `[operator-must-run]` **6.4 Restart one server and smoke-test it** before
  unfreezing other writers. Use a **uniquely named dedicated test project**
  (e.g. `migration-0011-smoke-<timestamp-or-guid>`) — never a shared/user
  project. Before sending anything, record in the rollout log: the test
  project id/name, the smoke actions (e.g. broadcast message + per-agent
  read/ack), and the **expected rows created** in each table the smoke
  touches (including `agentmessagerecord` and `agentmessagereceiptrecord`).
  After the smoke, re-run the §6.1 read-only checks (`integrity_check`,
  `foreign_key_check`, every-table counts) and confirm the deltas are
  exactly the recorded expected rows — every other table must still match
  the §3.5 map. Do **not** silently delete the smoke data from this shared
  DB: leave the uniquely named test project's rows in place, recorded by
  id/name in the log, unless the data owner explicitly approves cleanup.
  Then lift the freeze and watch the first minutes of tool errors/
  `database is locked` reports.

---

## 7. Rollback reality, failure, and recovery

### 7.1 Downgrade is **not** a data rollback

`[verified-by-reading]` `downgrade()` in 0011 does exactly one thing: drop
`agentmessagereceiptrecord` (table, its indexes, and its constraint) and
step the revision back to `0010_event_aborted_status`. There is no
downgrade CLI command; it would be run programmatically like §5 with
`command.downgrade(_alembic_config(engine), "0010_event_aborted_status")`.

- Every receipt row written after the upgrade is **destroyed** by downgrade.
- Writes to other tables made after the upgrade are **not** undone.
- Downgrade never implies a full pre-migration restore.
- `[verified-by-reading]` Running the downgrade programmatically bypasses
  `_refuse_protected_db` and `init_db`'s automatic backup (both are called
  only from `init_db` in `database.py`) — no protected-path refusal and no
  `.bak` file is created. Current-head code will re-migrate to 0011 on next
  start via `init_db` (§7.2 step 4).

### 7.2 Safe rollback = restore-from-backup

`[operator-must-run]` Only with writers frozen/drained (§3.3):

1. Keep the current files: rename `<db>`, `<db>-wal`, `<db>-shm` aside with a
   timestamp suffix (do not delete yet), so the failed state stays
   inspectable and no stale WAL can be replayed onto the restored file.
2. Copy (do not move) the verified §3.5 backup onto the exact live path.
3. Verify read-only: revision `0010_event_aborted_status`,
   `integrity_check` = `ok`, `foreign_key_check` empty, baseline counts.
4. Restarting current-head code will immediately re-migrate to 0011 via
   `init_db`. A true rollback therefore also requires running the
   pre-0011 code — decide and record which code version goes with the
   restored DB before starting anything.

### 7.3 Failure/abort during §5

1. Keep the freeze. Do not restart servers "to see if it works".
2. Record the exact error, exit code, and whether an automatic backup was
   created. Check the live revision read-only (§3.2): `0010` = upgrade did
   not commit; `0011` = it committed and the failure is downstream (§6).
   Do not assume — inspect. (`env.py` runs migrations in a transaction, but
   a killed mid-DDL process can still leave an existing-table-but-no-index
   state, which §1's idempotent `upgrade()` is designed to repair on re-run.)
3. Before **any** re-run of §5, validate the receipt table's full shape
   read-only against §1: `PRAGMA table_info(agentmessagereceiptrecord)`
   (names, types, NOT-NULL flags, PK), `PRAGMA
   foreign_key_list(agentmessagereceiptrecord)` (FKs to `project.id` and
   `agentmessagerecord.id`), the unique constraint
   `uq_agentmessagereceipt_message_agent` on (`message_id`, `agent_id`) —
   via `PRAGMA index_list(agentmessagereceiptrecord)` origin `u` +
   `PRAGMA index_info` on those columns and/or the name in
   `sqlite_master.sql` (the index itself is named
   `sqlite_autoindex_agentmessagereceiptrecord_N`), and all four
   `ix_agentmessagereceiptrecord_*` indexes on their §1 columns. Existence
   checks alone are **not** enough: `upgrade()` creates the table only if
   absent and creates missing indexes, but it does not recreate a missing
   unique constraint or repair wrong columns. Any mismatch: stop — restore
   (§7.2) or fix forward; never hand-edit the live schema to force a pass.
   Only if the shape fully matches §1 (or the table is absent and the error
   is understood/transient) is a re-run of §5 safe.
4. If post-checks fail after commit: first preference is fix-forward while
   frozen if no data was lost; use §7.2 only when integrity/FK/count checks
   fail or the cause is unknown. Use downgrade (§7.1) only when you
   explicitly accept losing all receipt state and keeping everything else.

---

## 8. Evidence, limitations, and rollout log

`[verified-by-reading]` Baseline for this document: branch
`feat/cross-project-memory`, HEAD
`0524aec54871c14d6221cf155acae1fbae6745bc` (re-checked with
`git rev-parse HEAD` when the document was finished). Files read:
`src/allbrain/storage/migrations/versions/0011_message_receipts.py` and
`0010_event_aborted_status.py`, `src/allbrain/storage/database.py`
(`init_db`, `_alembic_config`, `_backup_legacy_sqlite`, protected-path and
WAL pragma handling), `src/allbrain/models/entities.py` (`Session` columns;
`AgentMessageReceiptRecord`), `src/allbrain/config.py` (default path), `src/allbrain/storage/history_repair.py`
(`backup_sqlite`), `src/allbrain/cli/main.py` (`backup`, `doctor`,
`processes`, `status`, `_check_migrations`),
`src/allbrain/ops/clients.py` (`doctor --clients` report contents,
`list_allbrain_processes`, client-config DB-path inspection),
`src/allbrain/storage/migrations/env.py`,
`tests/test_migration_0011_message_receipts.py` (read, not executed here),
[`upgrade.md`](upgrade.md), [`rollback-plan.md`](rollback-plan.md),
[`database_scaling_policy.md`](database_scaling_policy.md),
[`data-lifecycle.md`](data-lifecycle.md).

Limitations:

- No live database was checked, opened, or migrated in preparing this
  document, and no test was executed against one. Every `[operator-must-run]`
  item — live path, live revision, sizes, freeze state, backup contents,
  dry-run, apply, post-checks — remains unverified until the operator
  records it on the target machine. The synthetic rehearsal validates the
  procedure, not the state of any real target database.
- SQLite only (§2). PostgreSQL targets (`ALLBRAIN_DATABASE_URL`) are out of
  scope of this procedure.
- The live DB's current distance from head is unknown until §3.2 runs; if
  it is not exactly 0010, this plan does not cover the intervening
  revisions.

Rollout log template — attach raw outputs, do not summarize them away:

```text
date/time (UTC) | operator | code HEAD (git -C "<REPO_PATH>" rev-parse HEAD)
live DB path (no credentials) | size before | free space before/after
revision before (read-only)  | integrity_check / foreign_key_check before
processes before freeze      | WAL size before/after freeze
backup path (§3.5) + its revision/counts/integrity
dry-run: copy path, revision after, schema diff, counts delta, integrity
approval: explicit yes for <path> in window <start>–<end>
apply command + exit code (raw output attached)
revision after | receipt table/index/FK verification | counts after
automatic backup path | doctor --verify-integrity output
smoke result | freeze lifted at | rollback taken? (none / downgrade / restore)
```

Related: [`upgrade.md`](upgrade.md) ·
[`rollback-plan.md`](rollback-plan.md) ·
[`database_scaling_policy.md`](database_scaling_policy.md) ·
[`data-lifecycle.md`](data-lifecycle.md)
