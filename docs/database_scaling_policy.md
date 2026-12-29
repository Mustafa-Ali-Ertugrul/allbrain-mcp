# Database scaling policy

SQLite remains the default local backend. The nightly MCP stress test is the
operational capacity signal and must complete every write with zero lock or
unexpected errors. Its latency budgets are p95 <= 250 ms and p99 <= 1,500 ms.

A PostgreSQL production rollout review is triggered after three consecutive
nightly budget failures. A single failure is investigated as a regression but
does not change the default backend. PostgreSQL is the primary scale-out target;
a time-series store may receive derived telemetry but is not the authoritative
event log because replay, causal links, sessions, and queue leases are relational.

Writes to one PostgreSQL database run one at a time, as on SQLite: task claims,
path locks and the event hash chain need a single writer. Reads are not affected.
A writer that waits longer than 30 seconds gets an error.

AllBrain connects with the startup option `-c timezone=UTC`, whatever the time
zone of the server is. PgBouncer refuses startup options unless it is configured
with `ignore_startup_parameters = options`; it then drops them, so set the time
zone of the database itself to UTC.
