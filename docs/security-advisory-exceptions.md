# Security advisory exceptions

The CI `security` job runs `pip-audit --strict`. When an advisory has no fixed
release, it can be ignored there with `--ignore-vuln`, and the reason, the
exposure and the exit criteria are recorded here.

There are no exceptions at the moment.

The four `orjson` advisories (PYSEC-2026-4403 to 4406) were listed here until
the dependency was removed: two of them are buffer overflows in
`orjson.dumps()`, which AllBrain called on lists sent by MCP clients.
`src/allbrain/storage/_json.py` now uses the standard library and writes the
same text.
