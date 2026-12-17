from contextvars import ContextVar

tool_call_id: ContextVar[str | None] = ContextVar("allbrain_tool_call_id", default=None)
