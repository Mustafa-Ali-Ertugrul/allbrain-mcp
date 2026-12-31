# Community Examples

> Share your AllBrain setup! Open a PR or issue to add your example.

## Example 1: First install and verify

After running `uvx allbrain-agent-runtime install --codex` and restarting the client, a user's first terminal output looks like:

```text
$ uvx allbrain-agent-runtime install --codex --verify

✓ Codex config written to ~/.codex/config.json
✓ AllBrain MCP server found
✓ Handshake successful (74 tools available)
✓ Test event saved
✓ Event read back — content matches
✓ List events returns recorded event
✓ Resume project returns project state
✓ Shared memory is working
```

## Example 2: Two-agent handoff workflow

User opens two terminals, starts an agent in each, and observes shared memory:

**Terminal 1 — Agent A (codex):**

```text
save_event(type="task_started", payload={"task_id": "shop:auth", "goal": "implement auth"})
→ {"ok": true, "data": {"id": "01J5...", "type": "task_started", ...}}
```

**Terminal 2 — Agent B (claude):**

```text
list_events()
→ {"ok": true, "data": {"events": [{"type": "task_started", "agent_id": "codex", "payload": {"task_id": "shop:auth", "goal": "implement auth"}, ...}], ...}}

resume_project()
→ {"ok": true, "data": {"open_tasks": ["implement auth"], "next_step": "continue task shop:auth", ...}}
```

The event written by Agent A (Codex) is immediately visible to Agent B (Claude Code) without any export, file sharing, or manual handoff.

## Example 3: Conflict detection in action

```text
# Agent A changes a file
save_event(type="file_modified", file_path="src/auth.py", payload={"task_id": "shop:auth", "change": "use Passport.js"})

# Agent B changes the same file for another task
save_event(type="file_modified", file_path="src/auth.py", payload={"task_id": "shop:sso", "change": "use Auth0"})

# Either agent checks for conflicts
detect_conflicts()
→ {"ok": true, "data": {"count": 1, "conflicts": [{"file": "src/auth.py", "agents": ["claude", "codex"], ...}], ...}}
```

## Share your example

Submit a PR adding your terminal output, screenshot, or gist link. Guidelines:

- Anonymize any sensitive data (paths, tokens, project names).
- Include the AllBrain version (`allbrain --version` output).
- Describe your setup: single client, multi-agent, isolated vs shared database.
