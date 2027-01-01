# AllBrain MCP Upgrade & Migration Guide

- [Upgrading to 1.2.0](#upgrading-to-120) from 1.1.x or 1.0
- [Upgrading to 1.0](#1-compatibility-matrix) from 0.4.x or earlier

---

## Upgrading to 1.2.0

### What to know first

- **The first start migrates the database** to schema 0014 (1.0 and 1.1.0 use 0003, 1.1.1 uses 0004). A SQLite file is backed up beside the original first, as `<db>.bak-<timestamp>`.
- **Older versions cannot open a migrated database.** They stop with `Can't locate revision identified by '0014_merge_preflight_guard'`, and 1.1.x leaves one more backup file at every attempt. Update every client that shares the database together.
- **1.1.1 was not published to PyPI.** Coming from 1.1.0, you also get the changes listed under 1.1.1 in the [changelog](../CHANGELOG.md).

### Steps

1. Close every client that uses AllBrain, so that no old server keeps writing.
2. Install the new version:

   ```shell
   uvx --refresh --from allbrain-agent-runtime allbrain --version   # clients started through uvx
   pip install --upgrade allbrain-agent-runtime                     # pip
   git pull && uv sync                                              # source checkout
   ```

3. Check the database without changing it:

   ```shell
   allbrain doctor
   ```

   Add `--db-path <file>` if your clients do not use `~/.allbrain/allbrain.db`. `State: pending` is expected, and so is exit code 1: the database is healthy and waits for its upgrade. For any other state see [If the database is refused](#if-the-database-is-refused).
4. Start one client and wait until its AllBrain tools answer. This runs the migration.
5. Check the result, then start the other clients:

   ```shell
   allbrain doctor --verify-integrity
   ```

### What changes for you

- **Tool errors:** a result with `ok: false` now also sets MCP `isError=true`. A fastmcp client that calls with the default `raise_on_error=True` gets a `ToolError`; pass `raise_on_error=False` to keep reading the JSON body.
- **Stricter tasks:** updating, prioritizing or deleting an unknown task is refused instead of creating an empty one. So are dependencies on missing tasks, and handing off a task that another agent is working on.
- **Tool profile:** `allbrain install` gives a new client the `coding` profile (29 tools). Existing entries keep theirs; `--tool-profile full` brings all 74 tools.
- **Subfolders:** a command started in a subfolder of a git repository uses the history of the repository. History that an older version saved for the subfolder stays under that path.
- **Scripts:** `doctor` and `status` no longer migrate a database and exit with 1 while it waits for its upgrade.
- **Payload size** is counted in UTF-8 bytes, so text with many non-ASCII letters has more room.
- **Removed:** `allbrain.core.merge` (internal) and the `orjson` dependency.

### If the database is refused

AllBrain changes nothing when it refuses a database. `allbrain doctor --db-path <file> --json` names the state and lists the problems.

| State | Meaning | What to do |
|---|---|---|
| `pending` | Healthy, not upgraded yet | Start AllBrain |
| `unversioned` | From before versioned schemas, or empty | Start AllBrain |
| `newer_than_code` | A newer AllBrain has upgraded it | Upgrade AllBrain, never downgrade the database |
| `broken_chain` | Stored events do not match their hash chain, or two projects cannot be merged safely | [Copy the history into a new database](#copy-the-history-into-a-new-database) |
| `blocked` | The schema or a stored value is not as expected | Read `problems`. If you changed the file by hand, restore a backup; otherwise copy the history into a new database |
| `unreadable` | Locked, damaged, or not a SQLite file | Close every client and try again, then restore a backup |

`doctor` can also say that a database is protected: it lies inside the AllBrain source checkout. Set `ALLBRAIN_ALLOW_LIVE_MIGRATION=1` for one start if you do want to migrate that file.

#### Copy the history into a new database

`broken_chain` means that events were edited or deleted outside AllBrain, that the file was damaged, or that an old upgrade (schemas 0008/0009) merged two projects without linking their histories, leaving one event that starts a new chain in the middle. The hashes are not keyed, so AllBrain cannot tell this from tampering and cannot promise that the content is intact. Before repairing, look at the events around the reported position (session, time) or compare them with another backup. The copy gets a new, valid chain, whatever the events say.

1. Close every client.
2. Copy the sessions and events of every project into a new file:

   ```shell
   allbrain repair-history --db-path new.db --source-db ~/.allbrain/allbrain.db --apply
   ```

   The old file is only read. Damaged events are skipped, so compare `merged.events` in the output with `sources[].events`. The hash an event had before is kept in `_meta.source_integrity_hash`.
3. Check the copy with `allbrain doctor --db-path new.db --verify-integrity`.
4. Move the old `allbrain.db` and its `-wal` and `-shm` files to another folder, then put `new.db` in its place under the name `allbrain.db`.

Durable memories (`remember`), queue entries, path locks, messages and approvals are not copied. Keep the old file until you know that you do not need them.

### Going back to 1.1.x

A migrated database cannot be downgraded. Going back means using the backup, and losing what was saved after the upgrade:

1. Close every client.
2. Move `allbrain.db`, `allbrain.db-wal` and `allbrain.db-shm` to another folder. Do not delete them, and do not leave the `-wal` file beside the restored database.
3. Copy the `allbrain.db.bak-<timestamp>` file from the upgrade to `allbrain.db`. If there are several, take the oldest one from the day of the upgrade: later ones may already hold the new schema.
4. Install the old version again before you start a client, because 1.2.0 would migrate the restored file.

---

# Upgrading from v0.4.x to v1.0

This part details the breaking changes, architectural reorganizations, and migration steps when upgrading from **v0.4.x** (or earlier) to **AllBrain MCP v1.0**.

---

## 1. Compatibility Matrix

| Component | Minimum Version | Recommended / Validated | Notes |
|---|---|---|---|
| **Python** | `3.12` | `3.13.14` | Validated in CI across all test suites |
| **OS** | Windows 10/11, macOS, Linux | Cross-platform | Platform-agnostic SQLite WAL engine |
| **SQLite** | `>= 3.35.0` | `>= 3.40.0` | Requires window functions & `RETURNING` clause |
| **FastMCP** | `>= 0.4.0` | Latest | Standard stdio JSON-RPC protocol |
| **MCP Clients** | Claude Code, Codex, Cursor, VS Code, OpenCode, Zed, Windsurf, Kiro | — | Centralized state at `~/.allbrain/allbrain.db` |

---

## 2. Key Breaking Changes in v1.0

### A. 73 Domain Modules Reorganized into 6 Bounded Contexts
All 73 domain modules have been migrated into the canonical `allbrain.domains.*` namespace to enforce modular boundaries and prevent circular dependencies.

```text
allbrain.domains/
├── reasoning/      (10 modules: counterfactual, scenarios, foresight, decision, etc.)
├── analysis/       (17 modules: world, belief, causal, contradiction, semantic, etc.)
├── learning/       (12 modules: learning, capabilities, meta_policy, calibration, etc.)
├── governance/     (12 modules: policy, value_alignment, governance, resilience, etc.)
├── memory/         (12 modules: memory, replay, resume, gitbrain, telemetry, ui, etc.)
└── collaboration/  (10 modules: collaboration, conflict, merge, arbitration, etc.)
```

### B. Legacy Root Shims Deprecation & v2.0.0 Removal Timeline
To maintain backward compatibility during the v0.4.x → v1.0 transition, backward-compatible shims are maintained at the package root (`allbrain/<module>/__init__.py`). 

* **Behavior in v1.0:** Importing from `allbrain.<module>` still works but emits a `DeprecationWarning`.
* **Removal Target:** All legacy root shims will be **completely removed in v2.0.0**. All imports must be updated to `allbrain.domains.<context>.<module>`.

### C. Standardized Environment Variables
* **Path Traversal Root Restriction:**
  * *Deprecated:* `ALLOWED_PROJECT_ROOTS` (emits `DeprecationWarning`)
  * *Canonical (v1.0):* `ALLBRAIN_ALLOWED_PROJECT_ROOTS`
* **Sliding-Window Rate Limiting:**
  * `ALLBRAIN_RATE_LIMIT_RPM`: Requests per minute ceiling (default: `100000`)
  * `ALLBRAIN_RATE_LIMIT_RPS`: Burst requests per second ceiling (default: `1000`)

### D. Event Type Normalization (`WEIGHTS_ADAPATED` → `WEIGHTS_ADAPTED`)
Historical event streams and specifications contained a minor typo in the adaptation event key (`WEIGHTS_ADAPATED`). 
* **Canonical v1.0:** `EventType.WEIGHTS_ADAPTED` (`"weights_adapted"`).
* **Backward Compatibility:** `allbrain.events.schemas._EVENT_TYPE_ALIASES` transparently normalizes `"WEIGHTS_ADAPATED"` to `"weights_adapted"`. Existing SQLite event stores require no manual data migrations.

---

## 3. Step-by-Step Migration Guide

### For Python Developers & Library Consumers

#### Step 1: Update Domain Module Imports
Replace all legacy root module imports with their bounded context equivalents:

```python
# ❌ Legacy (Deprecated in v1.0, removed in v2.0.0):
from allbrain.decision import DecisionEngine
from allbrain.world import WorldModel
from allbrain.conflict import ConflictDetector
from allbrain.memory import MemoryBuilder

# ✅ Canonical v1.0:
from allbrain.domains.reasoning.decision import DecisionEngine
from allbrain.domains.analysis.world import WorldModel
from allbrain.domains.collaboration.conflict import ConflictDetector
from allbrain.domains.memory.memory import MemoryBuilder
```

#### Step 2: Update Infrastructure Imports
Infrastructure components remain at their top-level locations:
```python
# Unchanged infrastructure imports:
from allbrain.server.context import BrainContext
from allbrain.storage import BrainRepository, create_engine_for_path, init_db
from allbrain.models.schemas import SaveEventInput, ToolResult
from allbrain.security.redaction import sanitize_payload
```

#### Step 3: Run Architecture & Import Verification
Use the provided architecture check script. It fails on a cross-context import that is not in `scripts/architecture_edge_baseline.txt`:
```bash
uv run python scripts/check_architecture.py
```

---

### For MCP Server Operators & Client Configs

#### Step 1: Update Server Startup Command
Ensure your MCP client configuration uses the updated CLI entry point:
```json
{
  "mcpServers": {
    "allbrain": {
      "command": "uv",
      "args": [
        "run",
        "--project",
        "/path/to/allbrain-mcp",
        "allbrain",
        "start",
        "--project",
        "."
      ]
    }
  }
}
```

#### Step 2: Database Schema Upgrade
Database migrations are managed automatically via Alembic. Upon starting the v1.0 server, any pending database migrations will be applied automatically without data loss.

---

## 4. Verification & Validation

After completing the upgrade, run the functional and benchmark suites:

```bash
# 1. Run all unit and integration tests
uv run pytest

# 2. Run functional requirements verification
uv run python scripts/verify_functional_requirements.py

# 3. Run performance benchmarks
uv run python scripts/benchmark_performance.py
```
