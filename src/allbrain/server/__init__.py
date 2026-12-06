from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from allbrain.server.app import create_mcp_server
    from allbrain.server.context import BrainContext

__all__ = ["BrainContext", "create_mcp_server"]


def __getattr__(name: str) -> Any:
    # Lazy: importing allbrain.server.app pulls in fastmcp and mcp (seconds of startup).
    # Submodules such as allbrain.server.context stay cheap to import on their own.
    if name == "create_mcp_server":
        from allbrain.server.app import create_mcp_server

        return create_mcp_server
    if name == "BrainContext":
        from allbrain.server.context import BrainContext

        return BrainContext
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
