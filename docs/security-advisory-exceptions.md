# Security advisory exceptions

The CI `security` job runs `pip-audit --strict`. The advisories below are
ignored there with `--ignore-vuln` because no fixed release exists. Each entry
must be removed as soon as a fixed version is available.

## orjson (PYSEC-2026-4403, 4404, 4405, 4406)

| ID | Summary (OSV) | Affected |
|---|---|---|
| PYSEC-2026-4403 | Hash collisions in `orjson.loads()` | 2.0.10 – 3.13.0 |
| PYSEC-2026-4404 | Heap buffer overflow (strings followed by numbers) | no fixed version listed |
| PYSEC-2026-4405 | Use-after-free in `orjson.loads()` | 3.5.0 – 3.13.0 |
| PYSEC-2026-4406 | Heap buffer overflow when closing nested arrays | 3.10.6 – 3.13.0 |

- Locked version: orjson 3.13.0, the latest release on PyPI when this
  exception was recorded (2026-12-13). It is inside every affected range.
- Exposure: orjson is imported only by `src/allbrain/storage/_json.py`.
  Every `loads` call site parses JSON that AllBrain itself serialized and
  stored in its database (`payload_json`, `details_json`, `embedding_json`);
  no call site parses JSON received directly from the network or from an MCP
  client. An attacker would need write access to the database file to supply
  crafted input.
- Integrity hashes are computed with the standard library `json` module
  (`src/allbrain/events/integrity.py`), so replacing orjson later does not
  invalidate existing hash chains.
- Exit criteria: when orjson publishes a release outside these ranges, run
  `uv lock --upgrade-package orjson`, remove the four `--ignore-vuln` flags
  from `.github/workflows/ci.yml`, and delete this section. If no fix appears,
  the alternative is switching `_json.py` to the standard library `json`
  module.
