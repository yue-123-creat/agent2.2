"""External / retrieval / system tools — single Registry + ToolBroker."""

from app.tools.broker import (
    BillingRecord,
    CircuitBreaker,
    ToolBilling,
    ToolBroker,
    ToolCache,
    ToolCallRecord,
    build_broker,
)
from app.tools.registry import (
    TOOLS,
    SpotIndex,
    ToolContext,
    ToolSpec,
    dispatch,
    dispatcher_for,
    ensure_registered,
    openai_tools,
    register,
    reserve,
    tool_names,
)

# Side-effect: populate TOOLS.
ensure_registered()

__all__ = [
    "BillingRecord",
    "CircuitBreaker",
    "SpotIndex",
    "TOOLS",
    "ToolBilling",
    "ToolBroker",
    "ToolCache",
    "ToolCallRecord",
    "ToolContext",
    "ToolSpec",
    "build_broker",
    "dispatch",
    "dispatcher_for",
    "ensure_registered",
    "openai_tools",
    "register",
    "reserve",
    "tool_names",
]
