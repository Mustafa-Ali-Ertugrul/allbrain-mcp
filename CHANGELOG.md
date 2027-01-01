# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.3.0] - Unreleased

No database migration. The next automatic snapshot (at the latest after about ten writes of one agent or at the end of its session) replaces the one of the older version; until then calls replay the whole history. Agents that share a database should be upgraded together, because 1.2 ignores `next_step`. If you use the Claude Code hooks, install them again in every project (`allbrain install --claude --hooks`); see *Fixed*.

### Added
- **Where to continue, in one call:** `get_context_pack` and `resume_project` return `resume_point`: the task, its next step, the last progress note with its author, why it is blocked and the reason of the last handoff. A small `max_tokens` shortens it but never removes it.
- **`next_step` is a field of its own:** in the payload of `task_started` and `task_updated` events and as an argument of `update_task`. It changes the step without repeating the goal. Goals that end in `| next: <step>` still work.
- **Forgotten tasks:** `resume_project`, `get_context_pack` and the Claude Code session-start hook name open tasks without activity for 7 days or more (`stale_open_tasks`, `stale_open_task_count`). Nothing is closed by itself; the hook tells the agent to ask you first.
- **Finish a task by its id:** `complete_task`, `fail_task` and `renew_task_lease` accept `task_id` alone when this session holds exactly one lease for the task.
- **Notes tied to a task:** `remember` takes `task_id`; `get_context_pack` shows these notes first when the task is continued.
- **Task kind `bugfix`**, and the allowed kinds of `create_task`, `update_task` and `remember` are part of the tool schema.
- **Edited events are noticed:** every new event carries a digest of its own fields. `allbrain doctor --verify-integrity` lists events whose stored fields no longer match (`row_mismatches`). This finds careless edits, not someone who recomputes the hashes. `allbrain doctor` also warns about rows that point to missing rows.
- **Why a memory ranks where it does:** `retrieve_memory` returns `relevance` for finished work and failures, the number that decides their order. Saved notes (`memories`) are ordered by `score`.
- **Formula or history:** the simulation, scenario, planning and ranking tools return `basis`; `default_formula` means that the numbers come from fixed rules and not from your event log.
- **Installer switches on Windows:** `install-mcp.ps1` accepts `-Hooks`, `-Portable` and `-ToolProfile`.

### Changed
- The Claude Code session-start hook shows up to 200 characters of the next step of the recommended task on a line of its own instead of cutting it off with the goal, and removes control characters from stored text.
- **Shorter answers.** What is stored does not change, and `get_event`, `list_events` and `retrieve_memory` still return whole texts:
  - `save_event`, `save_events`, `create_task`, `update_task`, `assign_task` and `handoff_task` return payload texts over 300 characters and lists over 20 entries shortened, marked with `payload_shortened: true`.
  - `assign_task` and `handoff_task` describe the assignment once, in `assignment`, and no longer repeat it in the returned events.
  - `retrieve_memory` names the 3 newest source events of a hit; `source_event_count` has the total when there are more.
  - `get_context_pack` leaves queue, lease and selection bookkeeping out of `recent_events` (`exclude_audit=false` shows it), shows payload previews for the 10 newest events, 3 events per file and the 5 newest completed tasks, cuts long memory texts, and omits fields without a value in its event lists.
- **Finished queue tasks can be reopened:** `update_task` on a finished task and `assign_task` on a failed or reopened one put its queue row back, and `claim_task` with a `task_id` takes a task that another event reopened. Before, the answer was `not_queued` and nobody could claim it.
- **A returned task stays with its owner:** after `fail_task(requeue=true)` only the owner (or the shared pool) can take the task; `rescue_expired` is for leases that ran out.
- **`claim_task` names the reason** also when called without a `task_id`, for example `waiting_for_dependencies`, if there are tasks for the agent but none can be claimed.
- **Conflicts only when they are recent:** a conflict takes over the next step only when it is at most 24 hours older than the newest event, and `resume_point` is always there. `resume_project` looks for conflicts in the newest 1,000 relevant events; `detail="full"` still reads the whole history.
- **Token budgets count bytes:** `max_tokens` is measured by the size of the text in UTF-8, which is closer to the truth for Turkish and other non-English text. Packs become a little smaller.
- **Approvals say that they are advisory:** approval answers carry `enforced: false` and a note, because AllBrain does not enforce the decision.
- **Suspicious messages are marked:** messages and approvals whose text looks like a prompt injection come with `flagged: true`. `create_task` stores such a task as quarantined and does not queue it.
- `save_event` and `save_events` refuse a `_meta` key in the payload; only the server sets it.
- **Calls with invalid arguments count:** `save_event`, `claim_paths` and the other tools that check their own rate limit are counted once by the middleware before argument validation; a refused call writes no audit row and starts no session.
- **Expired task leases stay in their project:** only the project that owns an expired lease requeues it, with a task event, and `ALLBRAIN_WORKER_LIVENESS_SECONDS` is gone.
- **Failed audit and git records are counted:** the first and every 100th failure is logged, and the counts appear in `get_reliability_status` as `middleware_failure_counts`.

### Fixed
- Secrets that are already stored are masked in every answer: tools, resources, prompts, dashboard, hooks and the command line. Numbers, lists and objects stored under names like `db_password` are masked too; counters like `max_token` stay readable. The file that `allbrain export` writes is a backup and keeps the stored text as it is.
- Long texts are masked before they are shortened, so that no part of a secret is left at the cut, and previews mask the stored fields before they become one line.
- Text masking knows the same names as field masking (also `credential`), names after a hyphen (`agent-dbPassword=...`, `--db-password=...`) and quotes that are escaped with backslashes.
- The command line masks secrets in the project path (`status`, `export`, `import`, `verify`, `doctor --clients`, `restart`, start message of the server) and in the command lines that `processes` and `restart` show.
- Masking finds an assignment inside another one (`note=password=...`), stays fast on very long texts, and hidden instructions are masked in place without changing the rest of the text.
- Repositories without commits: staged files are recorded, and `git add` or the first commit no longer writes false "deleted" events.
- The Claude session-start hook shows the open tasks, and the server starts, also on a computer without git.
- `resume_project` and `get_context_pack` read each row once per call and copy only the tasks that changed, so that the new fields do not make them slower than in 1.2.1.
- When the project folder or its `.git` disappears during a session, no false "deleted" events are written; when it is back, the real changes are recorded.
- A git program that never answers no longer blocks the start of the server; it then works as on a computer without git.
- Claude Code hooks treat input that is not valid UTF-8 like other broken input instead of ending with a traceback.
- When git fails or runs out of time while changes are recorded, no false "deleted" or "added" events are written; the last complete state is kept and the next complete read records the real changes.
- Session start, work summaries and other reads that need several git commands share one 10-second limit.
- Claude session-start hook: a failed read is no longer reported as "no open tasks", stored text and tracebacks stay out of stderr, and the hook no longer runs git.
- Hooks on Windows keep their time limit while another process creates the database, and the pre-edit check reads the path locks before it writes anything.
- `allbrain uninstall` goes on when one client's settings are broken or read-only, names the client, path and reason, exits with code 1, and leaves no temporary files behind.
- `allbrain uninstall` removes a client's AllBrain hooks even when the same client's server configuration is broken or read-only, and reports every part that failed.
- Hooks wait at most about 4 seconds for a locked database and then give a neutral answer; before, they stopped the agent for about 35 seconds or ended with an error.
- `allbrain uninstall` also removes the hooks and hook templates of AllBrain; hooks of other programs and the stored data stay.
- A git command that hangs is ended together with the programs it started, and recording git changes takes at most 10 seconds in total, so a session is closed with its summary even when git hangs.
- When the project folder no longer exists, git calls fail instead of reading the repository of the current folder.
- Reading tools keep working during many parallel calls while another process holds the database lock.
- After a session was closed as stale, the next call starts a new session instead of writing into the closed one.
- When one step of a task failed, a new claim or assignment reopens only the failed step; completed steps stay completed and deleted queue rows are never brought back.
- **Old snapshots were kept:** after an upgrade that changes the snapshot format, `create_snapshot` returned the unusable old snapshot, and automatic snapshots waited for enough new events. Until then every call replayed the whole history.
- **Suspicious text in handoffs and updates:** `handoff_task` and `update_task` now quarantine text that looks like a prompt injection, as `save_event` does. The task is still handed over; only the note is hidden. A later handoff no longer shows the note of an earlier one.
- **Suspicious text in labels:** `remember` and `supersede_memory` also check tags, files and `task_id`, and `handoff_task` refuses agent names that look like an instruction.
- **A finished step came back:** reopening a completed task showed the next step from before it was finished.
- **Claude Code hooks ran in the wrong mode:** `allbrain install --hooks` left out `--claude`. So no open tasks were shown at session start, all sessions shared one row, and every turn closed it. Installing again replaces the old entries and keeps your own hooks.
- **Finished work that memory did not find:** `retrieve_memory` and `get_context_pack` looked at the newest 500 events of any kind, so tool calls and file changes pushed finished tasks out. They now read the events that memories are made of, and the knowledge graph of a pack uses the whole history.
- **Secrets in plain text:** `password=...`, `token: ...` and `Authorization: Basic ...` inside notes, commands and diffs are masked, also in events stored by older versions when they are read. Ordinary code such as `password = get_password()` stays as it is. Passwords made only of letters, and several words with spaces, are mostly not recognised, because they look like ordinary text or code.
- **Secrets at the edge of a diff:** diffs are masked before they are shortened. Instructions hidden in code marks, with look-alike letters or between hidden control characters are found.
- **Stored text in the server log:** a failed database write no longer prints the values it tried to write.
- **Queue and tasks disagreed:** a lease that ran out left the task "failed" or "in progress", deleted tasks kept their queue rows, leases and path locks, and a deleted task blocked the tasks that waited for it. `create_task` with `enqueue=true` now stores the task and its queue row together or not at all.
- **Path locks ran out during long work:** `renew_task_lease` also extends the agent's locks for that task.
- **Snapshots with outdated content:** a snapshot is rebuilt when an event before it was withdrawn or released from quarantine.
- **Different status in different places:** memories, the task list and history replay now take the status of a task from the same code.
- **Imports and merges** keep the time zone of events and the row digest.
- **The server stays responsive:** a slow git command or a locked database no longer blocks other tool calls, and git recording no longer deadlocks with a write transaction.
- **One session summary:** a session closed by several callers or a hook gets exactly one summary; a call after `close_session` starts a new session with its own session-start event and git baseline.
- **Git commands have a time limit:** a git command that runs longer than 10 seconds is stopped with an error instead of blocking the call.
- **Finished steps stay finished:** reopening a task does not reopen a completed step while another step of the same task is open.
- **`handoff_task` checks every step's lease:** a handoff is refused while another agent holds an unexpired lease on any step of the task.
- **Credential names in any spelling:** `dbPassword`, `PGPASSWORD`, `passPhrase` and similar names are masked, and every tool answer masks credentials stored by older versions.

### Removed
- Internal modules that only tests used: `allbrain.reducers`, `allbrain.utils`, `allbrain.core.reducer`, `allbrain.models.constants`, and the snapshot helpers for compression, conflicts, diffs, merging and triggers. Five unused scripts are gone too. [ARCHITECTURE.md](docs/ARCHITECTURE.md) lists what 2.0 will remove.

## [1.2.1] - 2027-01-01

No database change: 1.2.0 and 1.2.1 can open the same database.

### Changed
- **Notes in another language:** agents are told to write a `retrieve_memory` question in both languages in one query. `search.hint` gives the same advice.
- **A small `max_tokens` keeps the important parts:** `get_context_pack` shortens long texts first (now also `rationale`) and then gives up search results, pinned memories, open tasks and, last, path locks. Before, one step removed all of them, so a pack could come back almost empty with room to spare.
- **One `uv` version:** CI, the stress tests and the publish workflow all use uv 0.14.0. Releases were built with an older version than the one CI tested. The publish workflow also checks the checksum of uv and no longer reuses a cache from an earlier release.

### Fixed
- **Taking over work found no memories:** `get_context_pack` without a task or a query searched for the words "continue task" and the task's id. It now searches with the goal and next step of that task. Event previews show short facts such as the reason of a handoff before long nested data.
- **Path locks stayed behind:** `handoff_task`, `complete_task`, `fail_task` and a saved `task_completed` event now release the agent's own locks for that task. The answer lists them in `released_locks`; `save_event` adds the field only when a lock was released, and `save_events` does not add it. Locks of other agents, and locks claimed without a `task_id`, stay; a handoff names the latter in `untagged_locks_kept`.
- **No reason when nothing happened:** `release_paths` lists in `skipped` what it did not release and why. When `claim_task` claims nothing, `data` is still null, and `reason` next to it says why (for example leased, assigned to another agent, waiting for other tasks, or unknown).
- **Slow search:** a long run of capital letters in one event could block `retrieve_memory` and `get_context_pack` for minutes.
- **The result given to `complete_task` could not be found:** its `output` is now part of the task's memory.
- **Examples that failed:** the README demo and the community examples used event types that do not exist. They are now tested.
- **Links and images on PyPI:** the README used relative links, which do not work on the PyPI project page. The page also gets links to the repository, documentation, changelog and issues. The test count and coverage figure that went out of date are gone.
- **Internal reports in the source distribution:** the sdist shipped the whole `docs` folder, including internal reports with folder paths from a developer's computer. It now ships only the user guides, and the paths are removed from the repository's docs too. The wheel was not affected.

## [1.2.0] - 2026-12-30

Read [docs/upgrade.md](docs/upgrade.md) before upgrading: the first start migrates the database, and older versions cannot open it afterwards. 1.1.1 was never published to PyPI, so its changes reach PyPI users with this release.

### Added
- **21 new tools (74 in total):** durable memories (`remember`, `supersede_memory`, `manage_memory`, `upsert_relation`, `query_knowledge_graph`, `list_quarantined_memories`, `promote_memory`), path locks (`claim_paths`, `release_paths`, `list_locks`), messages between agents (`send_message`, `read_inbox`, `ack_message`, `wait_for_events`), approvals (`request_approval`, `resolve_approval`, `list_approvals`), and `save_events` (atomic batches), `get_event`, `get_file_history` and `preview_claimable_tasks`.
- **Tool profiles `coding` and `research`:** `allbrain install` writes `--tool-profile coding` (29 tools) for a new client. Existing entries keep their profile.
- **CLI commands:** `events`, `processes`, `export`, `import` and `hook`; `--version`, `status --json`, `install --portable` and `install --hooks` (lifecycle hooks for Claude Code, Cursor and Codex), and `start --sandbox` (temporary database).
- **PostgreSQL by URL:** `--database-url` or `ALLBRAIN_DATABASE_URL`.
- **More filters:** `list_events` takes `types`, `exclude_types`, `file_path`, `text_query`, `order` and `include_audit`; `retrieve_memory` takes `all_projects`, `scope`, `kind`, `file_path` and `since`; `get_context_pack` takes `max_tokens`; `claim_task` can claim a chosen task or one from the shared pool.
- **Optional dense retrieval:** the `semantic` extra ranks memories with a local Sentence Transformers model (`ALLBRAIN_MEMORY_BACKEND=dense`). Nothing is downloaded automatically.
- **`allbrain install --db-path`:** put every selected client on one shared database, with a warning when other configured clients use a different file.
- **Database-safe restarts:** `allbrain restart --all` reuses the existing shared database, refuses ambiguous database choices before stopping servers, and accepts `--db-path` explicitly.

### Fixed
- **Current OpenCode configs were not recognized:** OpenCode moved its server entries from `mcp` to `mcp.servers`. `doctor`, `install`, `restart` and `uninstall` now read both places; an install writes to the new table when the file has one, with the fields that table allows, and leaves no second entry in the old place.
- **SDK ignored `ALLBRAIN_ALLOWED_PROJECT_ROOTS`:** the server it starts did not receive the variable, so a project outside the home folder was refused even after setting it.
- **Redis queue adapter (experimental):** with a real Redis, `qsize`, `empty` and `recover_expired` crashed, `dequeue` ignored its timeout and stopped at the first item that was not waiting, and the item of a crashed worker was never handed out again. The adapter now behaves like the local simulation, and a worker whose lease ended cannot finish an item that another one took over.
- **Import and repair broke the hash chain:** `allbrain import` and `repair-history --apply` copied events into a project that already had history with their old hashes, so integrity checks reported tampering from then on. Copied events now continue the target's chain; a replaced hash is kept in `_meta.source_integrity_hash`. Rolled-back events also stay rolled back instead of becoming active again.
- **Exports that could not be imported:** import refused files over 50 MB or 100,000 records and any stored NUL character. The limits are now 2 GB, 5 million records and 16 MB per line, and stored NUL text is accepted. `allbrain export` for a project without history exits with 1 and no longer empties an existing file; it replaces the file only when the new one is complete. Import refuses rows whose payload is not an object, accepts a UTF-8 BOM, and reports a bad file in one line.
- **Interrupted upgrades:** a killed process or full disk during a schema upgrade could leave a SQLite database that never started again. The whole upgrade is now one transaction, which also keeps live writers out until it is done.
- **Healthy databases refused:** a new database inside the user's own git repository was treated as an AllBrain developer database when AllBrain was installed in that repository's virtualenv, a package installed with `pip install --target /app` refused every `.db` file on the disk, and two separate folders such as `Strasse` and `Straße` blocked the upgrade to 0014.
- **`repair-history` stopped halfway** when another project lay outside the allowed roots; it now skips and counts it.
- **`processes --kill` and `restart` could stop unrelated programs** whose command line only mentioned "allbrain start", such as an agent prompt. Whole arguments are compared now.
- **`resume_project` pointed at old work:** a stored snapshot returned tasks in alphabetical order, so `next_step` could name a months-old task. Open and completed tasks are now ordered from least to most recently active, and `next_step` picks the most recent one among equal priorities. The slim view keeps the newest entries when it shortens a list (it kept the oldest working files), lists each open task once with its ID in `open_task_ids`, and moves open tasks without a usable goal to `invalid_open_task_ids`. The Claude session-start hook and `get_context_pack` trimming follow the same order. `detail="full"` still returns every task.
- **Heartbeats failed under write load:** `touch_session` read the session row inside a `BEGIN DEFERRED` transaction and then updated it, so SQLite refused the read-to-write upgrade with an immediate `database is locked` whenever a bulk append held the writer lock. The conditional update is now the first statement, letting `busy_timeout` wait for the writer instead of logging `Session heartbeat failed`.
- **Verification passed broken installs:** `allbrain verify` ignored `--db-path` and `--agent`, counted tool responses with `ok: false` as passing, and never checked that the saved event was read back. The probe is now `allbrain.install.probe`; it launches the same entry written to client configs, requires `ok: true`, and reads the saved event back by id.
- **Client smoke test rewrote real configs:** `scripts/smoke_client.py` installed desktop clients (Claude Desktop, Antigravity, Windsurf, Zed) into their real global configs with a temporary project and never restored them. It now restores every config it may touch and keeps its database inside the test directory.
- **Context pack dropped recent events:** `get_context_pack` treated the paginated `list_events` envelope as a bare list. It now reads the latest visible events directly, applying the time window before the visible-record limit.
- **Recorded solutions were not recallable:** task memory summaries only carried goal, status, agents, and failure reason. `root_cause`, `solution`, `decision`, `outcome`, `verification`, `summary`, and `result` fields are now included, so `retrieve_memory` can surface how a problem was actually solved.
- **Session summaries were unreachable:** `retrieve_memory` only ranked `workflow` and `failure_pattern` items. General recall now covers `workflow`, `session`, and `goal` items while agent-selection policy uses workflow-only experience.
- **Turkish token fragmentation:** the tokenizer kept only `[a-z0-9_]`, so `çğıöşü` broke words apart (`hafıza` → `haf`, `za`). Query and content normalization now preserve equivalent spellings, and recall requires a shared query token instead of relying solely on hash-vector similarity.
- **Mixed task outcomes:** summaries use the latest terminal event instead of merging outcome fields across attempts; later task-state transitions invalidate obsolete outcomes. Tool audit events no longer create workflow memories.
- **Quarantine visibility:** transformed event quarantine flags are honored by the shared filter; session summaries exclude quarantined source content while respecting project-scoped promotions.
- **Policy recommendation quarantine leak:** `recommend_policy` built its memory index from unfiltered events; it now uses the visible-event path, so quarantined and unsafe-summary content cannot appear in policy memory.
- **Event pagination through quarantine:** page cursors advance over hidden records, and promotion checks use complete project-scoped history without a stale process cache.
- **Session-summary provenance:** invalid or cross-project source session IDs are rejected; source-session safety checks are reused only within each read to avoid repeatedly scanning the same history.
- **Resume quarantine bypass:** snapshot and intent resume now filter event history consistently, reject snapshots covering hidden source records, and replay safe history instead of reusing contaminated state.
- **Intent history with snapshots:** intent extraction keeps safe pre-snapshot history instead of considering only the incremental delta.
- **Portable snapshot resume:** SQLite JSON inspection is restricted to SQLite; other storage dialects use safe full replay.
- **Duplicate session summaries in recall:** session memory kept every `stale` → `closed` summary pair for the same session. Recall now indexes only the latest summary per session id, so duplicate hits and wasted result slots are removed.
- **Session metadata outranked real workflows:** session items carried long file and tool inventories into token matching, so a summary that merely mentioned `project_repository.py` could beat the workflow that solved the task. Session files and tools remain in the displayed content but are excluded from match coverage; word relevance is weighted by workflow → goal → session priority. `retrieve_memory`'s `similar_workflows` results expose `match_coverage`; `score` remains cosine similarity.
- **Latest session summary ignored stream position:** read-side deduplication now orders summaries by database stream position first and normalizes naive/aware timestamps, so a later summary from a clock-skewed host is not discarded.
- **Missing progress and open issues in recall:** workflow memory now indexes the latest `task_updated.done` progress note from the current attempt and `open_issues` values (including lists; non-string items are skipped). `retrieve_memory` also returns up to three `outcome_hints` entries when matching workflows lack `root_cause`, `solution`, or `verification`; `all_projects` hints carry `project`, so the closing record can be completed.
- **Task queue:** a claim and its `task_started` event are one transaction, so a failed claim no longer uses up an attempt. A claim keeps the task's current goal, and one task cannot be leased twice. `change_task_priority` and `assign_task` reach rows that already wait in the queue. A reopened prerequisite blocks its dependents again, and a task that used all attempts is recorded as failed.
- **Task tools accepted anything:** updating, prioritizing or deleting an unknown task created an empty one; dependencies could point to missing tasks or form a cycle; `update_task` without a change was stored. These calls are refused now. A handoff of a task another agent is working on is refused unless `from_agent` is that agent.
- **Task tools under concurrent use:** `add_task_dependency`, `assign_task` and `handoff_task` checked the task before they took the write lock. Two agents could store a dependency cycle, a handoff could end the lease of an agent that had just claimed the task, and a task deleted at that moment was still assigned. The checks are now part of the write, and a handoff and its queue change are saved together or not at all.
- **Same database, different answers:** full replay and snapshot replay now give the same tasks, failures and blockers. Blockers and failures end when their task does, and one malformed event no longer breaks every later resume.
- **Search:** Turkish, accented, Cyrillic and CJK text and common words such as `json` or `lock` are found again, also through `list_events(text_query=...)`. A file filter matches every spelling of the same path. Deleted tasks, forgotten memories and old progress notes no longer outrank or replace the current record.
- **`list_events`:** `since` and `until` compare in UTC and the summary counts the whole history.
- **Conflicts:** `resolve_conflicts(persist=True)` had no effect on later calls; a conflict with a winner is not reported again. Two spellings of one path are the same file.
- **Planning tools:** `explain_decision` and `estimate_confidence` could describe an older run with the same `plan_id`; they use the newest one. A small `max_horizon` returned an error, `scenario_recommendation_threshold` was ignored, bad scenario values were internal errors, and the world state came from the server's folder instead of the project.
- **PostgreSQL with several agents:** two processes writing at the same moment could both claim one task or lock one file, and the event hash chain could break. Writers now take turns, as they do on SQLite. Connections always use UTC: with another server time zone, locks and leases ended hours too early or too late. A heartbeat that arrives during the cleanup of stale sessions keeps its session open.
- **NUL characters:** `retrieve_memory` and `promote_memory` refuse them in every text argument, like the other tools; on PostgreSQL they caused an internal error.
- **Path locks:** `SRC` and `src/auth.py`, `src/./auth.py` and `src/auth.py`, `src/**/*.py` and `src/app.py`, and on Windows `src./app.py` and `src/app.py`, or `src/...` and `src`, now overlap, so two agents cannot lock the same file.
- **Dashboard:** one stalled client no longer blocks every other one, errors are JSON answers, `--host ::1` works, and a blank `ALLBRAIN_DASHBOARD_TOKEN` counts as unset. Promoting an event that is not quarantined answers 409.
- **Bad arguments:** lone surrogates, integers beyond 64 bits and similar values are `user_input_error` instead of an internal error.
- **Client config files** keep their comments, BOM, line endings and permissions when `allbrain install` or `uninstall` edits them.
- **Task and graph writes could run out of database connections:** they opened further connections while holding the write lock, so several busy agents could block each other until a timeout. They now read through the open write session. `add_task_dependency` refuses a dependency on a deleted task.
- **File filters on Windows:** `list_events` on PostgreSQL, `retrieve_memory` and `get_file_history` now ignore case in paths, as SQLite event searches already did.
- **`PGOPTIONS` was dropped** when the PostgreSQL URL set no `options` parameter.

### Security
- **Dependencies of the optional extras:** `multidict` 6.9.1 (PYSEC-2026-4244, `distributed`) and `transformers` 5.25.0 (CVE-2026-145808, `semantic`) in the lock file.
- **Prompt-injection quarantine:** quarantined events could still reach other agents through `wait_for_events`, session summaries, snapshots, graphs and the decision pipeline, and an agent could release its own event by saving `quarantine_lifted` itself. Object keys and JSON strings are scanned as well.
- **Secret redaction** covers more key formats, credentials in URLs, object keys, and fields other than the payload. Ordinary prose and code in backticks are no longer masked or quarantined.
- **Git:** repository-defined filters could run a command when AllBrain read the diff; they are switched off, and Git older than 2.31 is refused in repositories that define one. `git_info(paths=...)` refuses paths outside the project.
- **Planted programs (Windows, high):** opening an agent in a repository that holds a file named `git.exe` ran that file instead of Git. Programs are no longer looked up in the current folder.
- **`orjson` removed:** its encoder could write past its buffer on lists sent by an MCP client (PYSEC-2026-4404, PYSEC-2026-4406; no fixed release). The standard library now writes the same text.
- **Imports are checked:** `allbrain import` skipped the prompt-injection scan and secret redaction, and took over approvals (`quarantine_lifted`) from the file. Suspicious records are now quarantined, and approvals have to be given again after an import.
- **Hidden directives:** text written with invisible, full-width or look-alike letters is recognized by the prompt-injection scan.
- **Stalled server:** a payload with thousands of blank lines, spaces or one very long word kept the scan or the redaction busy for minutes. Tool arguments over 5 million characters are refused.
- **Project identity:** a folder with a forged `.git` file could read and write another project's history; Git's own worktree registration is checked now.
- **Self-approval:** an agent could store a quarantined event under another agent's session and then release it with `promote_event`. Such events now stay with the session that wrote them.
- **Session-start hook:** a line break in a task name could look like an AllBrain rule in the text Claude Code reads. Every task takes one line now.
- **`repair-history`** screens the events of merged databases like `import` does, and skips damaged ones: a single one made every later read fail.
- **Installer:** backups, the config hash and temporary files no longer follow a link that a repository planted; `doctor --clients` prints names from config files without markup or control characters.
- **Git fingerprint:** a link in the repository is no longer read through to a file outside it.
- **More wordings** of "ignore previous instructions" are recognized, and the server instructions tell agents that returned text is data. Exports are readable only by their owner (Linux, macOS).
- **CI:** GitHub Actions are pinned to commits, and every workflow has read-only permissions by default.
- **Network:** the server no longer contacts `github.com:443` to see whether the machine is online. Set `ALLBRAIN_ALLOW_NETWORK_PROBES=1` to allow it.
- **Dashboard:** requests with a foreign `Host` header are refused, and pages carry a content security policy and `no-store`.
- **MCP prompts** mark stored text as untrusted data.
- **One bad stored event could end a tool for good:** a payload with the wrong type (for example a list where a name belongs) made the replay view fail on every later call, kept a session from closing, or hid a plan from `explain_decision`. Such events are now skipped, with a line in the log. A damaged `_meta` field no longer stops an import halfway.
- **Many events on one file or task could stall tools for minutes:** `detect_conflicts`, snapshots, `extract_intents`, `detect_contradictions`, `resume_with_intent` and the replay views now stay within a few seconds on 5000 events. Conflicts return the newest 1000, contradictions compare the newest 200 steps per file or goal (50 per agent), and a replay returns at most its newest 200 frames (`frames_omitted` counts the rest; the final state still covers everything).

### Removed
- `allbrain.core.merge` (`StateMerger`). It was internal; snapshots now store the complete state.

### Changed
- **Better memory ranking:** `retrieve_memory` ranks by BM25 word relevance, weighted by kind and by finished work, and ignores function words such as "the" or "ve" in the query. `match_coverage` counts the remaining query words.
- **Hint for weak matches:** when hardly any query word matches the stored notes, `retrieve_memory` returns `search.hint`, which suggests searching again in the language of the notes. The server instructions and the tool description give the same advice.
- **Database schema 0014:** databases from 1.1.0 are at 0003, from 1.1.1 at 0004. The first start backs a SQLite file up as `<db>.bak-<timestamp>` and migrates it. A database whose history fails the integrity check is left unchanged, and the server says why it does not start.
- **`doctor` and `status` no longer migrate:** they only read a local SQLite file, and exit with 1 when it still needs an upgrade.
- **Commands use the git root:** a command started in a subfolder binds to the repository, not to the subfolder.
- **`task_updated` on a completed task reopens it,** with a warning in the response.
- **Dependencies:** `fastmcp` 3.4.10 and `GitPython` 3.1.58 are the new minimums.
- **Faster everyday tools:** git information is read with parallel commands, and word splitting, event types and the JSON decoder are reused between events. On a project with 7,600 events, `git_info`, `resume_project`, `get_context_pack` and `retrieve_memory` take about half the time or less.
- **`database_busy`:** a tool call that could not get the database lock now has this `error_code` and can be retried.
- `request_approval` and `resolve_approval` say that another agent may decide, not only a human.
- **Tool errors set `isError`:** tool results with `ok: false` now carry MCP `isError=true`; the JSON body is unchanged. fastmcp Python clients that call with the default `raise_on_error=True` now raise `ToolError` for these results. The bundled `allbrain-sdk` passes `raise_on_error=False` and still raises `AllBrainToolError`.
- **Payload cap counts UTF-8 bytes:** the `save_event` payload size limit is measured on the compact UTF-8 JSON, so non-ASCII text (Turkish letters, emoji) counts at its real size instead of as `\uXXXX` escapes. The default, environment override, and clamp values are unchanged.
- `build_memory` tool text no longer claims it is a prerequisite for `retrieve_memory`; retrieval builds the index on demand.
- README documents the recall workflow (`get_context_pack` → targeted `retrieve_memory`), the outcome fields to record at task completion, and the `outcome_hints` response.

## [1.1.1] - 2026-09-24

### Fixed
- **MCP prompt compatibility (OpenCode crash):** prompts now return `PromptResult([Message(...), ...])` instead of plain dicts, fixing fastmcp's `messages[0] must be Message or str, got dict` error.
- **Prompt placeholder arguments:** numeric prompt parameters (`resume_project(limit)`, `investigate_conflict(session_id)`) accept strings and coerce safely via `_as_int()`, so clients that prefetch prompts with literal placeholders (e.g. OpenCode's `"$1"`) no longer crash with `Could not convert argument`; invalid session ids return a clear in-prompt error instead of an exception.
- **Zombie-session resurrection (sessions 355/356 incident):** `touch_session` now refuses to update heartbeats on terminal session rows. A hung process that wakes up after another instance reconciled its session can no longer push `last_heartbeat_at` past `ended_at` (observed drift: 10–12 h), which corrupted staleness accounting.
- **Live sessions marked stale after laptop sleep (root cause of 355/356):** on wake from sleep the cleanup loop fired before any heartbeat and reconciled every live session whose heartbeat was hours old. The loop now detects that it woke far later than scheduled and skips reconciliation for that round, giving heartbeats time to catch up.
- **Duplicate session summaries:** `finalize_active_session` re-reads the authoritative DB row before writing a summary. A zombie process receiving stdio EOF after a cross-process stale reconciliation no longer appends a second `session_summary` claiming `status=closed` while the row stays `stale`.
- **Heartbeat writes into dead sessions:** the heartbeat loop now touches first and skips git-change recording for terminal rows; it also detaches a session closed or reconciled elsewhere so the next tool call starts a fresh session instead of writing events into a dead one.
- **Manual `close_session` alignment:** closing the current session via the tool detaches it from the process context immediately, so subsequent tool calls no longer attribute events to the closed row.
- **Dashboard API 500s:** `_get_events` omitted the required `project_path` argument of `list_events`, breaking every `/api/*` endpoint. The dashboard now resolves the project with the most recent event (fallback: newest project).

### Security
- **GitPython 3.1.50 → 3.1.62** (F1, HIGH): closes 15 known advisories incl. a CVSS 9.3 conditional RCE via `clone_from` option-injection (`uv lock --upgrade-package gitpython`).
- **cryptography 49.0.0 → 50.0.1** (F2, MEDIUM): closes CVE-2026-69247 / PYSEC-2026-3552 (Bleichenbacher-style PKCS#7 EnvelopedData decryption oracle; transitive via keyring).
- **Dashboard authentication (F3, MEDIUM):** `allbrain ui` now requires a bearer token on all `/api/*` endpoints. A fresh random token is generated per start and printed in the URL; set `ALLBRAIN_DASHBOARD_TOKEN` to pin your own. `/` and `/health` stay open (no data). Non-loopback binds print an explicit warning.
- **Dashboard CORS (F3):** the blanket `Access-Control-Allow-Origin: *` header is removed. Cross-origin access is only granted to origins allowlisted via `ALLBRAIN_DASHBOARD_ALLOWED_ORIGINS` (comma-separated); the bundled page is same-origin and needs none.
- **Dashboard `limit` validation (F4, LOW):** `/api/events?limit=` rejects non-integer and out-of-range values (valid range 1–1000) with a 400 response instead of crashing the request handler.

### Changed
- Version bumped to 1.1.1 via `bump-my-version` (patch).

## [1.1.0] - 2026-07-22

### Security (Threat-Model Remediation)
- **§B1 Fail-Closed Sanitization:** Depth-32 bypass closed; `ALLBRAIN_SANITIZE_MAX_DEPTH` env var (1–256); payload size cap (250KB default).
- **§D gitbrain RCE Sandbox:** All git calls use no-shell argv + `GIT_CONFIG_NOSYSTEM`/`GLOBAL`/`SYSTEM` isolation + `core.fsmonitor`/`protocol.ext`/`filter.lfs` overrides.
- **§E1 SQLite Permissions:** DB `0o600`, directory `0o700`, umask `0o077` (WAL/SHM); Windows best-effort + NTFS ACL documented.
- **§1 Memory Poisoning Defense:** Event-sourced quarantine (`quarantined=True` metadata, `quarantine_lifted` event for promote); `include_quarantined=False` default; untrusted boundary (`<untrusted_event_history>` wrapping); `review_quarantined` + `promote_event` tools.
- **§C1 Safe `.mcp.json` Install:** Existing files are not silently overwritten; `.bak` backup; merge; interactive confirm / `--force`; `.allbrain/mcp.json.sha256` hash.
- **§C2 Windows Path Hardening:** `normcase` + `realpath`; case-insensitive root containment; TOCTOU limitation documented.
- **§A2 Lightweight Event Hash-Chain:** `sha256(prev_hash + payload)`; genesis start; legacy-compatible; tamper-evidence (not full cryptographic signing).

### Changed
- `list_events_default_limit`: 50 → 1000
- Tool count: 51 → 53 (`promote_event`, `review_quarantined` added)
- CI: Python 3.12 & 3.13 matrix, coverage threshold 85%

## [1.0.0] - 2026-07-21

### Added
- **Production GA Release (v1.0.0):** Production-ready release of AllBrain MCP event-sourced memory and multi-agent runtime.
- **Complete Bounded Context Architecture:** All 73 domain modules migrated into canonical namespace `allbrain.domains.*` across 6 Bounded Contexts:
  - `allbrain.domains.reasoning` (10 modules: `decision`, `counterfactual`, `scenarios`, `foresight`, `uncertainty`, `meta_reasoning`, `tradeoff_engine`, `information_seeking`, `intent`, `objective_system`)
  - `allbrain.domains.analysis` (17 modules: `world`, `belief`, `causal`, `contradiction`, `semantic`, `attention`, `attribution`, `compression`, `dynamics`, `episodic`, `evidence`, `failure_memory`, `fusion`, `graph`, `predictive_failure`, `context`, `drift`)
  - `allbrain.domains.learning` (12 modules: `learning`, `capabilities`, `meta_policy`, `calibration`, `evolution`, `coevolution`, `self_play`, `learning_graph`, `learning_safety`, `meta_optimizer`, `meta_scoring`, `meta_meta_scoring`)
  - `allbrain.domains.governance` (12 modules: `policy`, `governance`, `reliability`, `resilience`, `self_repair`, `soft_repair`, `adaptive_recovery`, `recovery_consensus`, `mitigation_learning`, `policy_competition`, `policy_routing`, `value_alignment`)
  - `allbrain.domains.memory` (12 modules: `memory`, `replay`, `resume`, `gitbrain`, `telemetry`, `observability`, `metrics`, `foundations`, `runtime_core`, `revision`, `ui`, `api`)
  - `allbrain.domains.collaboration` (10 modules: `collaboration`, `conflict`, `merge`, `arbitration`, `reputation`, `distributed`, `workflow`, `workspace`, `agents`, `routing`)
- **Performance Benchmark Suite (`scripts/benchmark_performance.py`):**
  - Cold startup time: **0.109s** (target $\le 5.0$s)
  - Event throughput: **451–604 eps** across small, medium, and large payloads (target $\ge 400$ eps)
  - Snapshot generation: **0.091s** for 10k events (target $\le 10.0$s)
  - Memory footprint: **~150 MB RSS** (target $\le 512$ MB)
  - Auto-generated benchmark report in `docs/performance_benchmarks.md`.
- **Comprehensive Functional Verification Suite (`scripts/verify_functional_requirements.py`):**
  - MCP Tool Completeness (51/51 registered tools verified against FastMCP JSON-RPC schemas)
  - 4-step E2E Decision Pipeline (Preparation → Reasoning → Feedback → Learning)
  - Multi-agent Conflict Resolution (`ConflictDetector` + `ConflictResolver`)
  - Event Sourcing & Snapshot Restore Integrity
  - Session Management & Worker Lease Lifecycle (`QueueCoordinator`)
  - Auto-generated functional report in `docs/functional_verification.md`.
- **Security Audit & Hardening Report (`docs/security_audit.md`):**
  - 0 High/Critical vulnerabilities across 48,521 LOC (Bandit SAST scan).
  - Multi-layer secret redaction (13+ high-entropy regexes, field denylists, ReDoS guards, Pydantic error masking).
  - Strict input validation via Pydantic `BaseInputModel` (`extra='forbid'`, strict mode, null-byte rejection, size caps).
  - Filesystem sandboxing via `canonicalize_project_path()` and `ALLBRAIN_ALLOWED_PROJECT_ROOTS`.
  - Process-local thread-safe dual-window rate limiting (`SlidingWindowCounter`).
- **Comprehensive v1.0 Documentation:**
  - `docs/ARCHITECTURE.md`: Updated 4-tier cognitive architecture and canonical bounded context reference.
  - `docs/upgrade.md`: Step-by-step v0.4.x → v1.0 migration guide.

### Changed
- Promoted package classifier to `Development Status :: 5 - Production/Stable`.
- Standardized environment variables:
  - `ALLBRAIN_ALLOWED_PROJECT_ROOTS` (replaces deprecated `ALLOWED_PROJECT_ROOTS`).
  - `ALLBRAIN_RATE_LIMIT_RPM` (default: 100,000 requests/min).
  - `ALLBRAIN_RATE_LIMIT_RPS` (default: 1,000 requests/sec).

### Deprecated
- Legacy root package imports (`allbrain.<module>`) emit `DeprecationWarning` via `_compat.shim_package`.
- **Legacy root shims will be completely removed in v2.0.0.** All callers should migrate to `allbrain.domains.<context>.<module>`.

## [0.4.1] - 2026-07-20

### Changed
- Migrated 17 analysis-domain packages to `allbrain.domains.analysis`:
  `attention`, `attribution`, `belief`, `causal`, `compression`, `context`,
  `contradiction`, `drift`, `dynamics`, `episodic`, `evidence`, `failure_memory`,
  `fusion`, `graph`, `predictive_failure`, `semantic`, `world`.
- Legacy analysis package imports remain available via `allbrain._compat.shim_package` shims.
- Submodule imports like `allbrain.world.manager` continue to resolve seamlessly via shims.

### Deprecated
- Legacy top-level analysis imports (e.g., `allbrain.world`, `allbrain.causal`) emit `DeprecationWarning`.
- Legacy analysis paths will be removed in `v2.0.0`.
- Use canonical imports from `allbrain.domains.analysis` instead.

### Fixed
- Fixed pre-existing ruff issues (UP037 and E501) in `src/allbrain/world/manager.py`.

## [0.4.0] - 2026-07-20

### Changed
- **BREAKING (0.x semver):** Migrated all 10 reasoning modules to `allbrain.domains.reasoning.*`:
  `counterfactual`, `scenarios`, `foresight`, `meta_reasoning`, `uncertainty`, `decision`, `information_seeking`, `intent`, `objective_system`, `tradeoff_engine`.
- **Backward-Compatible Shims:** Top-level `allbrain.<mod>` files re-export public APIs with `DeprecationWarning` (slated for removal in v2.0.0).
- **Internal Imports Migrated:** `server/tools/`, `snapshot/`, `contradiction/`, `predictive_failure/`, `replay/`, `runtime_core/`, `reducers/`, and `tests/` now import directly from `allbrain.domains.reasoning.*`.
- **Reasoning Context Facade:** `allbrain.domains.reasoning.__init__.py` re-exports all 10 modules and declares them in `__all__`.

### Added
- `WorldModel.from_events()` classmethod: rebuild WorldModel state from event history for pipeline warm-starting (API surface, pipeline integration ships in v0.4.1).
- `WorldModel.serialize_transitions()` method: serialize learned transition/prediction state for event-store persistence.
- `docs/ARCHITECTURE.md` **Design Philosophy** section: 5-layer cognitive architecture (Bayesian Epistemology → Metacognition → World Modeling → Decision → Memory).
- `docs/adr/` — 6 Architecture Decision Records (ADR-001 through ADR-006) documenting key migration, compatibility, and infrastructure decisions.
- `tests/test_domains_migration.py`: 4 regression tests verifying new-path imports, shim deprecation warnings, context facade re-exports, and Golden Rule isolation.

## [0.3.0] - 2026-07-19

### Added
- **Bounded Context Scaffold:** New `allbrain.domains.*` namespace with 6 contexts (`reasoning`, `governance`, `learning`, `collaboration`, `analysis`, `memory`) documenting the v0.4.0 module-consolidation target. No module moves yet — Phase 1 is scaffold + docs.
- **Architecture Doc:** `docs/architecture.md` with the full 73-module → 6-context mapping table, a Mermaid dependency diagram, and a coupling ranking for v0.4.0 cleanup candidates.

### Deprecated
- `allbrain.drift` and `allbrain.learning_graph` now emit `DeprecationWarning` at import time. Both are reducer-only (no server-tool, CLI, or public-API importers) and are slated for removal in v0.4.0.



### Changed
- **SnapshotEngine Iterable Acceptance:** `SnapshotEngine.build_snapshot()` now accepts `Iterable[EventRecord]` and materializes it once internally; `_snapshot.py` switched from `load_events_through_cursor()` (eager list) to the lazy `iter_events_through_cursor()` generator. Closes the v0.2.5 backlog TODO.
- **Deprecated Facade Re-exports:** Public re-exports in `_shared.py` now emit `DeprecationWarning` via a `__getattr__` lazy loader, prompting direct imports from `_events`, `_snapshot`, and `_tasks`. Internal tool modules migrated to direct imports. These re-exports will be removed in v0.3.0.
- **README Consistency:** Full-profile tool count corrected to 51 (was inconsistently 50/51), matching the authoritative registration count.

### Fixed
- **Test `test_git_fingerprint_computed_outside_lock`:** Replaced the `RLock._is_owned()` call (absent on some Python builds → `AttributeError`) with a lock-depth tracking wrapper that verifies `GitBrain.build_fingerprint()` runs outside the session mutex.



### Added
- 14 regression tests in `tests/test_v024_fixes.py` protecting performance, safety, and concurrency changes.

### Changed
- **StateEngine Single-Pass Loop:** Merged `final_machine` and `delta_machine` loops in `StateEngine.apply_events()` to eliminate redundant iteration ($O(2n) \to O(n)$).
- **QueueCoordinator claim() Locking:** Switched `claim()` from `open_session` to `open_write_session` to enforce SQLite `BEGIN IMMEDIATE` transaction locking and prevent concurrent double-assignments.
- **Redaction Value-Based Fallback:** Removed generic `"key"` and `"keys"` from `_SAFE_KEY_DENYLIST` to evaluate them dynamically. If the value matches a secret pattern, the value is masked; safe values remain untouched.
- **Lazy Event Streaming:** Added `iter_events_through_cursor()` generator for batched, memory-efficient event streaming without full list materialization.
- **Interruptible DB Backoff:** Replaced `time.sleep` with `threading.Event().wait()` in the database retry loop (then reverted to honest `time.sleep` with clear retry purpose following code review).
- **Subprocess Lock Scope Reduction:** Moved the blocking `GitBrain.build_fingerprint()` subprocess call out of the `_session_lock` mutex in `record_git_changes()`.
- **Shared Facade Decomposition:** Split the 460-line monolithic `_shared.py` file into four focused domain submodules: `_events.py` (cursor batching), `_snapshot.py` (lease management), `_tasks.py` (selection decisions & metrics), and `_shared.py` (facade with core tool utilities). Removed unused private re-exports.
- **SnapshotEngine Iterable Acceptance:** `SnapshotEngine.build_snapshot()` now accepts `Iterable[EventRecord]` and materializes it once internally; `_snapshot.py` switched from `load_events_through_cursor()` (eager list) to the lazy `iter_events_through_cursor()` generator. Closes the v0.2.5 backlog TODO.
- **Deprecated Facade Re-exports:** Public re-exports in `_shared.py` now emit `DeprecationWarning` via a `__getattr__` lazy loader, prompting direct imports from `_events`, `_snapshot`, and `_tasks`. Internal tool modules migrated to direct imports. These re-exports will be removed in v0.3.0.

## [0.2.3] - 2026-07-19

### Added

- `get_context_pack` compact agent context tool.
- Multi-agent claim loop: `create_task(enqueue=…)` and queue coordinator wiring.
- Ops: `allbrain doctor --clients` and `allbrain restart --all`.
- MCP contract polish: event type aliases, `ToolResult.error_code`, slim resume/orchestrate detail mode.
- **Env Variable Prefixing:** `ALLBRAIN_ALLOWED_PROJECT_ROOTS` eklendi, eski değişken için `DeprecationWarning` eklendi.

### Changed (Glama)

- Glama evaluation now uses the balanced 10-tool `core` profile instead of the 3-tool `minimal` profile.
- Added the required `maintainers` metadata so Glama recognizes `glama.json`.
- Glama's public tool surface is reduced from the full profile to a focused core set for reliable tool selection.
- README'ye "Glama MCP Portal" bölümü eklendi.
- `tests/test_mcp_tool_profiles.py`'a `test_minimal_tool_profile_is_exact_and_unique` regression testi eklendi.

### Fixed

- Production hardening: event stream unique invariant on ORM model; redaction key normalize (headers/query); independent snapshot check interval.
- **Security Hardening (M7 & M8):** OpenAI key redaction pattern tightened to `{40,}`, recursive payload redaction depth limit (`_MAX_SANITIZE_DEPTH = 32`) to prevent stack overflow.
- **Queue Coordinator Concurrency:** `QueueCoordinator.enqueue_task` rewritten to use `open_write_session` and catch `IntegrityError` to resolve concurrent idempotency races.
- **Session Lock Optimization:** `ensure_session_started` kilit süresi daraltıldı. Git fingerprinting ve veritabanı yazımları kilit dışına çıkarıldı.
- **Git Observer Cache:** `record_git_changes` için `context._recorded_git_keys` cache'i eklenerek her tool çağrısında oluşan O(n) disk okuma yükü kaldırıldı.
- **Telemetry Dict Outcome:** `_result_outcome` telemetry parsing'i dict sonuçları düzgün okuyacak şekilde güncellendi.
- Restart ops: process match no longer treats `restart` as `start`; installer resolves real package repo root.

## [0.2.1] - 2026-07-03

### Added

- `update_task` and `delete_task` tools for complete CRUD on task objects.
- `TASK_UPDATED` and `TASK_DELETED` event types with stable event-sourcing.
- TaskStateReducer now handles `TASK_UPDATED` (goal/kind/files) and `TASK_DELETED` (soft-delete + exclusions).
- Glama MCP server profile (`glama.json`) for improved discovery.

### Changed

- **Consolidated tools** for better Glama Server Coherence: Git 3→1 (`git_info`), Workflow 3→1 (`workflow_info`), UI 4→1 (`ui_view`). Total tools: 50.
- All 50+ tool docstrings enriched with TDQS-quality descriptions (goal, contract, errors, examples, edge cases, relations).
- `SemanticEventType` expanded to include `TASK_UPDATED` and `TASK_DELETED`.

### Fixed

- Pre-commit test constant fixture now uses `tqdm.write()` to avoid pytest stdout capturing deadlock.

## [0.2.0] - 2026-07-03

### Added

- MIT License added.
- Docstrings added to all 50+ MCP tool wrappers for better discoverability.
- Causal graph cycle detection via Tarjan SCC and weakest-edge pruning.
- `build_causal_graph(..., resolve_cycles=True)` for guaranteed DAG output.
- Counterfactual alternative pruning by risk, confidence, and cost thresholds.
- `CounterfactualEngine.analyze(...)` now accepts `risk_threshold`, `confidence_threshold`, `cost_threshold`.
- Constraint engine live-lock protection with consecutive-failure escalation (attention → supervisor).
- Alignment score oscillation detection in `AlignmentScoreTracker`.
- Self-modification repetitive rejection guard (`SelfModificationGuard`) with configurable window and threshold.

### Changed

- README updated to reflect 2077+ tests, 80%+ coverage, and new Layer 1 / Layer 3 capabilities.
- `pyproject.toml` now declares `license = "MIT"` and `license-files = ["LICENSE"]`.
- `AlternativeGenerator` now accepts an optional simulator and offers `generate_with_pruning()`.
- `CounterfactualEngine` now wires the simulator into the generator for pruning support.

### Fixed

- Causal graph self-loops are now detected and pruned correctly.
- `AlignmentResult` now carries `consecutive_failures`, `escalation_level`, and `oscillation_detected`.

## [0.1.1] - 2026-07-02

### Added

- Stage 4 confidence decay and early exit in foresight simulator.
- Weighted cumulative risk/cost in plan evaluator.

## [0.1.0] - 2026-06-15

### Added

- Initial release with event-sourced memory, task orchestration, and MCP stdio server.
- FastMCP tool definitions for events, tasks, conflicts, sessions, snapshots, and UI views.
- Deterministic replay, scenario generation, counterfactual reasoning, and decision pipelines.
- Observability dashboards, workflow traces, and system metrics.
