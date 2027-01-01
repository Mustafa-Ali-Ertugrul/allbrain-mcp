# AllBrain Agent Onboarding Quickstart

Ten-minute walkthrough for an agent (or a human guiding an agent) joining a
project that uses AllBrain. All commands are MCP tool calls made from your
client. `allbrain onboard` offers a guided setup instead of step 1.

## Before you start

1. Install AllBrain for your client (one of):

   ```shell
   uvx allbrain-agent-runtime install --codex   # Codex
   uvx allbrain-agent-runtime install --claude   # Claude Code
   uvx allbrain-agent-runtime install --opencode # OpenCode
   ```

   See the [install section of the README](../README.md#install-for-one-client)
   for every supported client and `--all` / `--db-path` options.

2. Restart your client so the new MCP server configuration loads.

3. Confirm `get_context_pack` appears in your client's tool list (it is in
   the `memory`, `core`, and `full` tool profiles).

   Exact per-profile tool counts: `minimal` 3, `memory` 8, `core` 11,
   `collaboration` 13, `reasoning` 17, `coding` 29, `research` 24,
   `full` 74 (see the profile table in the README).

   Queue lifecycle tools (`claim_task`, `preview_claimable_tasks`,
   `renew_task_lease`, `fail_task`) are not in the default `core`
   profile; new installs default to the `coding` profile and you can use
   the `coding` or `full` tool profile when the agent needs them. The
   `core` profile contract is intentionally narrow and is not changed by
   this.

## Flow 1: Resume — return to a project

A returning agent opens with one focused call:

```text
get_context_pack(window_hours=168)
```

The pack combines:

- `resume_point`: where to continue (see below)
- slim project resume: goal, open/blocked/completed tasks, `next_step`,
  working files, git branch/head
- pinned durable memories and memory hits for the query
- active path locks (`active_locks`) claimed by other agents
- unread inbox and pending approval counts
- staleness indicators (latest event age, window fallback) and recent sessions
- recent meaningful events and per-file `file_history`
- temporal knowledge graph and source audit flags (`sources`)

Use it to continue from where the last agent stopped instead of repeating
discovery work.

`resume_point` describes one task: the one the project's `next_step`
recommends, the task that was blocked last when there are blockers, or the
task given as `task_id`. `resume_project` returns it too. It is `null` when
there is nothing to continue. Empty fields are left out:

| field | meaning |
|---|---|
| `task_id`, `goal`, `status`, `owner` | the task |
| `next_step` | what to do next |
| `progress`, `progress_by`, `progress_at` | the last `done` note, who wrote it and when |
| `blocked_reason` | why the task is blocked |
| `handoff` | the last handoff: `from_agent`, `to_agent`, `reason`, `at`, and the `commit_sha` and lists given to `handoff_task` |

Record your own progress the same way. The goal does not have to be repeated:

```text
save_event(
    type="task_updated",
    payload={
        "task_id": "task_csv",
        "done": "found the cause: cp1254 bytes in the header",
        "next_step": "add the fallback in csv.py and a test",
    },
)
```

`update_task(task_id=..., next_step=...)` changes only the step; an empty
string removes it. The older form, a goal ending in `| next: <step>`, still
works. Agents that share a database should run the same AllBrain version:
1.2 ignores `next_step`.

Three more helpers for work that spans sessions:

- `project.stale_open_tasks` names open tasks without activity for 7 days or
  more. Ask the user before closing any of them.
- `remember(..., task_id="task_csv")` ties a note to a task. The pack shows it
  first when that task is continued.
- After `claim_task`, `complete_task(task_id="task_csv", output="...")` is
  enough; the queue item and lease ids are only needed when the session holds
  several leases for the task.
- After `fail_task(requeue=true)` the task waits for its owner. Other agents can
  take a task with `rescue_expired=true` only when its lease ran out.
- A finished task that gets new work can be claimed again with
  `claim_task(task_id="task_csv")` after `update_task`; the attempts start at 0.

Answers repeat long texts only in part (`payload_shortened: true`);
`get_event(event_id)` and `list_events` return stored events as a whole.

## Flow 2: Human-selected handoff

1. A human reviews the trail with `list_events()` and picks the session or
   event to continue from.
2. The next agent resumes from exactly that point:

   ```text
   get_context_pack(task_id="<task-id>", window_hours=168)
   ```

   or, without a task id:

   ```text
   get_context_pack(query="csv parser encoding", window_hours=168)
   ```

The pack's `next_step_provenance` tells you where the next-step suggestion
comes from:

| scope | source | meaning |
|---|---|---|
| `task` | `task_graph` | an explicit task is in scope (`explicit_task` holds its id) |
| `missing_task` | `unknown` | the requested `task_id` has no task and no matching events |
| `project` | `resume_project` | the resume project state drives the suggestion |
| `project` | `unknown` | no project state is available |

`blocker` is only set when it truly applies: `"task is blocked"` for the
explicit task itself, or `"project has blockers"` when no task is in scope.
A project-wide blocker is never attributed to an explicit task.

`event_id` inside `next_step_provenance` is only set when a real, observable
event id is certain — ids are never fabricated. When there is no event, it
is `null`.

## Flow 3: Evidence + complete

When a task finishes, record evidence for the next agent:

```text
save_event(
    type="task_completed",
    payload={
        "task_id": "task_csv",
        "root_cause": "cp1254 decoding raised UnicodeDecodeError",
        "solution": "decode utf-8-sig with cp1254 fallback",
        "verification": "pytest tests/test_csv.py passed",
        "open_issues": ["Windows-only fallback remains untested"],
    },
)
```

The next `get_context_pack(task_id="task_csv")` carries
`verification.evidence_event_id`, `evidence_source`, and
`evidence_created_at` pointing at the latest real `task_completed` or
`evidence_recorded` event for exactly that task, so the resumed work is
evidence-based, not memory-based. Completions recorded for other tasks never
count as evidence, and without an explicit `task_id` the pack reports no
verification evidence instead of guessing.

## File history and path locks

- `file_history` — up to 8 files, most recently touched first, each with up
  to 3 latest events (`id`, `type`, `source`, `created_at`, `task_hint`) and
  `latest_event_id`. Derived from visible events only; ids are real and no
  raw payload content is exposed.
- `active_locks` — path locks claimed with `claim_paths` (`path_pattern`,
  `owner_agent`, `task_id`, `expires_at`). Use these to avoid stepping on
  another agent's open file.

## Token budget

Pass `max_tokens` (e.g. `max_tokens=1500`) to trim the pack to a budget.
The budget is a heuristic: pack size is estimated at roughly four characters
per token, not measured with an exact tokenizer. The response always reports
`token_budget`, `token_count`, `trimmed`, `trimmed_sections` (the sections
dropped or shortened, in alphabetical order) and `token_budget_exceeded`. If even full
trimming cannot reach the budget, `token_budget_exceeded` is `true` and
`budget_exceeded_reason` says whether nothing was trimmable
(`no_trimmable_sections`) or the trimmable sections were exhausted
(`trimmable_sections_exhausted`). Without `max_tokens`, `token_budget` is
`null` and no trimming is applied. The same input yields the same trimming
decision; `generated_at` changes on every call, so the full response is not
byte-identical. Trimming never removes `next_step_provenance` or
`verification`; recent-event previews are dropped before per-file history is
capped. Long texts are shortened before entries are dropped. Events, file history
and search results go first; pinned memories, open tasks and, last of all, path
locks go only when nothing else is left. `resume_point` is shortened but never
removed. About 1,100 to 1,300 tokens of the pack are fixed, so a smaller `max_tokens` may
be reported as exceeded.

## Status notes

- **Global memories:** one database has one owner, so every project attached
  to that database can read and manage `scope=global` notes.
- **Approvals are advisory:** any agent other than the requester can resolve
  an approval, AllBrain does not enforce the decision, and approval answers
  carry `enforced: false` with a short note. Suspicious text in messages and
  approvals is replaced with `[REDACTED]` and marked `flagged: true`; the rest
  of the text is still delivered.
- **Sandbox:** `allbrain start --sandbox` uses a fresh temporary SQLite
  database with synthetic examples and cleans it up on exit. It is database
  isolation, not an operating-system sandbox.
- **Subagent tracing:** see [agent-tracing.md](agent-tracing.md) for the
  opt-in `_meta` labels, privacy boundaries, and example queries.
- **Guided setup:** `allbrain onboard` walks through client selection, install,
  verification and a first event.

## What this quickstart is not

- Not a replacement for [setup.md](setup.md) (manual client
  configuration, shared vs isolated databases, troubleshooting).
- Not an SLA or effectiveness claim: synthetic fixtures and pilots do not
  establish general effectiveness.
