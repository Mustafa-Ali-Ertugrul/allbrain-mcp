# Security Review Report

**File/Component:** `src/allbrain/server/tools/memory.py`, `src/allbrain/storage/memory_repository.py`
**Reviewed:** 2026-11-30
**Reviewer:** security-reviewer agent

## Summary

- **Critical Issues:** 1 (fixed)
- **High Issues:** 0
- **Medium Issues:** 0
- **Low Issues:** 0
- **Risk Level:** RESOLVED

## Confirmed Gaps (Now Fixed)

### Gap 1 — Durable-memory ingestion did not scan prompt injection (previously fixed)
Durable-memory ingestion (`remember`) redacted secrets but did not scan for prompt injection / quarantine, while event ingestion (`save_event`) did. Injection-bearing durable memories were stored `active` and returned by normal `retrieve_memory` / `get_context_pack`, allowing memory-poisoning via injected durable memory.

### Gap 2 — `supersede_memory` could turn a quarantined record active without guard
`supersede_memory` mutated any non-forgotten record to `active`/`superseded`, including `quarantined` records. A quarantined (injected) memory could be resurrected to `active` via supersede without any quarantine guard.

### Gap 3 — `manage_memory` pin/forget could mutate quarantined records
`pin_memory` and `forget_memory` only blocked `forgotten` status; `quarantined` records were mutable via pin/unpin/forget, bypassing quarantine isolation.

### Gap 4 — Global-scope promotion lacked origin project / reviewer binding
`promote_memory` allowed any in-scope quarantined memory to be promoted by any non-creator agent. For `scope="global"`, `_check_record_ownership` returns `True` unconditionally, so no origin-project binding existed; a reviewer from an unrelated project could promote a global quarantined memory.

## Changes

### `src/allbrain/storage/memory_repository.py`
- `create_memory(...)`: for `scope="global"`, the origin project is now resolved and stored in `project_id` so global-scope promotion can be bound to the origin project (no new columns; schema/provenance preserved).
- `supersede_memory`: raises `UserInputError` when the target memory is `quarantined` (fail-closed; quarantined records cannot be superseded).
- `pin_memory` / `unpin`: returns `None` (no-op) when the record is `quarantined` or `forgotten`.
- `forget_memory`: returns `None` (no-op) when the record is `quarantined` (only `active`/`superseded` can be forgotten).
- `promote_memory`: added origin-project binding for `scope="global"` — the calling context's project must be the memory's origin project; fail-closed (`None`) when the origin cannot be bound. Retains existing reviewer (non-self-promotion) and in-scope checks.

### `src/allbrain/server/tools/memory.py`
- `remember_impl` scans **raw** `kwargs` (content/title/rationale) with `scan_prompt_injection` **before** `model_validate`/`sanitize_input_value` can mask injection patterns (mirrors `save_event_impl` §1). On match, logs `prompt_injection_detected` and passes `quarantined=True` to `create_memory`.
- Secret redaction preserved by existing `sanitize_text` in `_validate_memory_fields`; no raw secrets stored.
- Reviewer tools `list_quarantined_memories` and `promote_memory` (no self-promotion). Registered in `register_tools`.
- Normal `retrieve_memory` → `search_memories` only returns `status="active"`/`"superseded"`, so quarantined memories are excluded from retrieve and `get_context_pack`. No raw secrets leak.

## Regression Tests (`tests/test_memory_quarantine.py`)

14 tests, all green:

1. `test_remember_injected_content_is_quarantined` — injected content → `status == "quarantined"`.
2. `test_remember_injected_content_redacts_secrets` — secret still redacted (`sk-ant-...` absent), status quarantined.
3. `test_normal_retrieve_excludes_quarantined_memory` — quarantined id absent from `retrieve_memory` results.
4. `test_safe_content_still_works` — safe content stays `active` and is retrievable.
5. `test_quarantined_memory_excluded_from_list_memories` — absent from `list_memories(status="active")`, present in `list_quarantined_memories`.
6. `test_promote_memory_activates_and_retrieve_includes` — reviewer promotion → `active`, then retrievable.
7. `test_no_self_promotion_of_quarantined_memory` — same-agent promotion refused; different agent (reviewer) succeeds.
8. `test_context_pack_excludes_quarantined_memory` — quarantined absent from `get_context_pack`, safe present.
9. `test_supersede_memory_refuses_quarantined_target` — supersede refuses a quarantined target (fail-closed).
10. `test_manage_memory_pin_refuses_quarantined` — manage_memory pin refuses a quarantined memory.
11. `test_manage_memory_forget_refuses_quarantined` — manage_memory forget refuses a quarantined memory.
12. `test_global_promotion_requires_origin_project_reviewer` — global promotion refused from non-origin project path.
13. `test_profile_count_72_to_74` — full profile registers exactly 74 unique tools (was stale 72).
14. `test_tool_profile_no_duplicates` — full profile has no duplicate tool names.

## Generic Secret Claim Tests (`tests/test_redaction.py`)

- `test_generic_key_value_not_redacted_without_secret_pattern` — generic key=value NOT redacted when value matches no secret pattern (honest limitation).
- `test_generic_key_value_redacted_when_value_matches_secret_pattern` — generic key redacted when value matches a known secret pattern.
- `test_generic_query_param_not_redacted_without_secret_pattern` — non-sensitive query param value not redacted without secret pattern.
- `test_generic_query_param_redacted_when_value_matches_secret_pattern` — non-sensitive query param value redacted when it matches a secret pattern.

## Test & Lint Results (exact commands)

```
.venv\Scripts\python.exe -m pytest tests/test_memory_quarantine.py tests/test_quarantine.py tests/test_redaction.py tests/test_event_visibility_pagination.py tests/test_context_pack_visibility.py tests/test_context_pack_onboarding.py tests/test_mcp_tool_profiles.py tests/test_wave2c_profiles_dx_sdk.py
-> 125 passed, 0 failed

.venv\Scripts\python.exe -m pytest tests/test_wave2a_memory_retrieval_ux.py tests/test_memory_visibility.py tests/test_memory_review_regressions.py tests/test_memory_recall.py tests/test_dense_memory.py tests/test_agent_memory_pilot.py tests/memory/ tests/test_quarantine.py tests/test_redaction.py tests/test_event_visibility_pagination.py tests/test_context_pack_visibility.py tests/test_context_pack_onboarding.py
-> 236 passed, 0 failed

.venv\Scripts\python.exe -m ruff check src/allbrain/storage/memory_repository.py src/allbrain/server/tools/memory.py tests/test_memory_quarantine.py tests/test_redaction.py tests/test_mcp_tool_profiles.py tests/test_wave2c_profiles_dx_sdk.py
-> All checks passed (clean)
```

## Honest Known Limitations

- **Generic key=value redaction is NOT unconditional.** The redaction layer masks values under sensitive field names (e.g. `api_key`, `password`) unconditionally, and masks generic keys (`key`, `keys`, `token`) **only when the value matches a known secret pattern**. A generic `{"key": "plain-non-secret-value"}` is NOT redacted. The SECURITY_REVIEW_REPORT claim "no raw secrets stored" refers to known secret patterns; generic non-pattern secrets in generic keys may remain in plaintext. This is unverified/generic key=value redaction — it is value-pattern dependent, not key-name dependent.
- **Query params named `token`/`auth`/`signature`/`sig` are redacted unconditionally** (treated as sensitive query names); other query param names are value-pattern dependent.
- No new database schema was introduced; global-scope origin binding reuses the existing `project_id` field. No raw secrets are logged — only redaction summaries.
- Tests run offline (no network, no model downloads), use `tmp_path` + `make_context`/`make_repo` helpers, and close repos after each test.

## Verification Notes

- Backward-compatible: `quarantined` defaults to `False`; existing `create_memory` callers unaffected; no comments added.
- Promotion remains reviewer-bound (non-self-promotion) and re-indexes FTS via `upsert_memory_fts`.
- Safe content / reviewer semantics preserved; no self-promote.
