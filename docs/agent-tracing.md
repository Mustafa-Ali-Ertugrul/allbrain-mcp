# Subagent call tracing

AllBrain can correlate MCP tool outcomes with a subagent run. The client opts in per `tools/call` request through MCP `_meta`; ordinary requests keep their existing behavior.

```json
{
  "_meta": {
    "run_id": "run-42",
    "subagent_id": "reviewer-3",
    "parent_run_id": "run-41"
  }
}
```

`run_id` and `subagent_id` are optional independently. `parent_run_id` may link a child run to its parent. Each value must be a string of at most 128 characters containing only letters, digits, `.`, `_`, `:`, or `-`. Invalid values are ignored rather than failing the tool call.

Labels are observability metadata, not identities or permissions. They do not select a project, change task ownership, or grant access. OpenCode does not automatically supply these labels; its integration must forward them for each subagent call.

For a labeled read-only call, AllBrain records a best-effort `tool_call_outcome` containing the call ID, tool name, outcome, duration, and trace labels. The trace-only path does not add tool arguments or tool results. Failures use the same bounded, sanitized error handling as the existing audit path. An audit storage failure does not turn a successful tool call into an error.

When `ALLBRAIN_AUDIT_READ_TOOLS` is enabled, the normal read-tool start and outcome auditing remains in effect and outcomes include any supplied labels. `save_events` retains its separate transactional start audit; trace metadata does not change that transaction or add raw batch arguments.

To inspect a run, use `list_events` with `include_audit=true`, `types=["tool_call_outcome"]`, and the relevant session or time bounds, then match `payload.trace_labels.run_id` and `payload.trace_labels.subagent_id`.
