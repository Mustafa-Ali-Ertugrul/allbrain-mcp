"""MCP probe behind ``allbrain verify``.

Run as ``python -m allbrain.install.probe SERVER_JSON`` where ``SERVER_JSON`` is
the launcher entry written into client configs (command, args, cwd, env).
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from allbrain.security.redaction import mask_before_cut, sanitize_text

CheckResult = tuple[str, str, bool, str]


def _envelope(result: Any) -> dict[str, Any]:
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        data = getattr(result, "structured_content", None)
    return data if isinstance(data, dict) else {}


def _envelope_data(result: Any) -> dict[str, Any]:
    data = _envelope(result).get("data")
    return data if isinstance(data, dict) else {}


def envelope_ok(result: Any) -> tuple[bool, str]:
    """Pass only when the MCP call succeeded and the AllBrain envelope says ``ok``."""
    if getattr(result, "is_error", False):
        return False, mask_before_cut(str(getattr(result, "content", result)), 200)
    payload = _envelope(result)
    if payload.get("ok") is not True:
        return False, mask_before_cut(str(payload.get("error") or "tool returned ok=false"), 200)
    return True, "ok"


def readback_query(saved: Any) -> dict[str, Any]:
    """Filter ``list_events`` to the probe's own session; pages are oldest-first."""
    query: dict[str, Any] = {"type": "file_modified", "limit": 50}
    session_id = _envelope_data(saved).get("session_id")
    if isinstance(session_id, int):
        query["session_id"] = session_id
    return query


def readback_ok(saved: Any, listed: Any) -> tuple[bool, str]:
    """Pass only when ``list_events`` returns the event ``save_event`` just wrote."""
    event_id = _envelope_data(saved).get("id")
    if event_id is None:
        return False, "save_event returned no event id"
    events = _envelope_data(listed).get("events")
    if isinstance(events, list) and any(isinstance(event, dict) and event.get("id") == event_id for event in events):
        return True, f"event {event_id} read back"
    return False, f"event {event_id} missing from list_events"


async def run_checks(client: Any, *, expect_context_pack: bool = True) -> list[CheckResult]:
    results: list[CheckResult] = []

    async def call(name: str, arguments: dict[str, Any]) -> tuple[Any, bool, str]:
        try:
            result = await client.call_tool(name, arguments)
        except Exception as exc:
            return None, False, mask_before_cut(str(exc), 200)
        return result, *envelope_ok(result)

    try:
        names = {getattr(tool, "name", None) for tool in await client.list_tools()}
        results.append(("tools", "list_tools", bool(names), f"{len(names)} tool(s)"))
    except Exception as exc:
        names = set()
        results.append(("tools", "list_tools", False, mask_before_cut(str(exc), 200)))

    test_event = {"type": "file_modified", "source": "verify", "payload": {"check": "product_verify", "test": True}}
    saved, saved_ok, detail = await call("save_event", test_event)
    results.append(("events", "save_event", saved_ok, detail))
    listed, listed_ok, detail = await call("list_events", readback_query(saved))
    if listed_ok:
        listed_ok, detail = readback_ok(saved, listed)
    results.append(("events", "list_events", listed_ok, detail))
    _, ok, detail = await call("resume_project", {})
    results.append(("session", "resume_project", ok, detail))
    if not expect_context_pack:
        return results
    if "get_context_pack" in names:
        _, ok, detail = await call("get_context_pack", {"window_hours": 24, "include_git": False, "limit": 100})
    else:
        ok, detail = False, "tool not registered"
    results.append(("session", "get_context_pack", ok, detail))
    return results


async def _probe(server: dict[str, Any], results: list[CheckResult]) -> None:
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport

    from allbrain.ops.clients import _extract_from_args

    # ``minimal`` is the only profile that does not register get_context_pack.
    profile = _extract_from_args(server["args"]).get("tool_profile")
    transport = StdioTransport(server["command"], server["args"], env=server.get("env"), cwd=server.get("cwd"))
    async with Client(transport, timeout=30) as client:
        results.extend(await run_checks(client, expect_context_pack=profile != "minimal"))


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m allbrain.install.probe SERVER_JSON")
        return 2
    server = json.loads(args[0])
    results: list[CheckResult] = []
    error: str | None = None
    try:
        asyncio.run(_probe(server, results))
    except Exception as exc:
        error = mask_before_cut(str(exc), 300) or type(exc).__name__
    print("Component Check Result Detail")
    print("-" * 60)
    failed = 0
    for component, name, ok, detail in results:
        failed += 0 if ok else 1
        print(f"{component:<12} {name:<18} {'PASS' if ok else 'FAIL':<6} {sanitize_text(str(detail))}")
    if error is not None:
        stage = "after the checks" if results else "before any check ran"
        print(f"\nFAIL: probe error {stage} (server did not start or the connection dropped): {sanitize_text(error)}")
        return 1
    print(f"\n{'PASS' if failed == 0 else 'FAIL'}: {len(results) - failed}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
