# allbrain-sdk

Typed asynchronous Python client for a local AllBrain MCP stdio server.

## Quickstart (`core` tool profile — default)

By default `AllBrainClient` connects with `tool_profile="core"`, which exposes the
curated 10-tool day-to-day agent surface (`save_event`, `list_events`,
`retrieve_memory`, `get_context_pack`, `resume_project`, `create_task`,
`get_task_graph`, `git_info`, `orchestrate_project`, `create_snapshot`):

```python
import asyncio
from allbrain_sdk import AllBrainClient

async def main():
    async with AllBrainClient(project=".", agent="code-agent", db_path=".allbrain.db") as client:
        await client.save_event("task_started", {"task": "implement auth"})
        created = await client.create_task("implement auth", priority=4)
        memories = await client.retrieve_memory("auth flow")
        state = await client.resume_project()
        return created, memories, state

asyncio.run(main())
```

## Tool Profiles

`AllBrainClient` supports multiple tailored tool profiles via `tool_profile=...`:
- `"core"` (default): 11 foundational day-to-day tools (`save_event`, `list_events`, `retrieve_memory`, `git_info`, `create_task`, `get_task_graph`, `orchestrate_project`, `run_decision_pipeline`, `create_snapshot`, `resume_project`, `get_context_pack`).
- `"coding"`: 27 essential tools for coding agents (durable memory via `remember` / `supersede_memory` / `manage_memory`, file history & path locking via `claim_paths` / `release_paths`, inbox messaging, tasks, and batched `save_events`).
- `"research"`: Reasoning tools combined with environment observation, simulation, and policy recommendation.
- `"collaboration"`: Task orchestration, path locking, and conflict resolution.
- `"memory"`: Durable and episodic memory retrieval and context packaging.
- `"minimal"`: Lightweight event logging and project resume (3 tools).
- `"full"`: All registered MCP tools.

### Durable Memory & Multi-Agent Collaboration

```python
import asyncio
from allbrain_sdk import AllBrainClient

async def main():
    async with AllBrainClient(project=".", agent="coder-1", tool_profile="coding") as client:
        # Acquire advisory locks before editing
        await client.claim_paths(["src/auth.py"], reason="JWT refactor")

        # Store durable decisions and gotchas
        await client.remember("decision", "JWT auth", "Migrated auth to RS256 JWT tokens")

        # Communicate with peer agents
        await client.send_message("verifier", "JWT refactor ready for verification")
        inbox = await client.read_inbox(unread_only=True)

        # Release lock when done
        await client.release_paths(paths=["src/auth.py"])

asyncio.run(main())
```

You can also invoke any server tool directly via `await client.call_tool(name, arguments)`.

## Resources and prompts

The server also exposes read-only MCP resources and reusable prompts. The SDK
wraps them with typed helpers:

```python
import asyncio
from allbrain_sdk import AllBrainClient, PromptMessage, ResourceRead

async def main():
    async with AllBrainClient(project=".", agent="codex") as client:
        resume: ResourceRead = await client.project_resume_raw()
        print(resume.uri, resume.text)

        prompts = await client.list_prompts()
        handoff = await client.task_handoff_prompt("task-1", "codex", reason="blocked")
        for message in handoff.messages:  # type: PromptMessage
            print(message.role, message.content)

asyncio.run(main())
```

- `read_resource(uri)` / typed shortcuts (`project_resume_raw`, `tasks_graph_raw`,
  `git_fingerprint_raw`, `session_summary`, `event_by_id`) read the server's
  read-only resources.
- `get_prompt(name, **arguments)` / typed shortcuts (`resume_project_prompt`,
  `task_handoff_prompt`, `investigate_conflict_prompt`) fetch reusable
  user/assistant prompt messages.
- `list_resources`, `list_resource_templates`, and `list_prompts` introspect
  what the server exposes.

This package is intentionally thin: it owns stdio lifecycle, validates AllBrain's response envelope, and exposes Pydantic response models. Domain logic remains in the server.
