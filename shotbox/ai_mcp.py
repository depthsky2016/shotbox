"""Shotbox MCP adapter for the local Personal Input Layer.

Launch with an environment-specific bearer token:
    SHOTBOX_CONTEXT_TOKEN=... python -m shotbox.ai_mcp

The adapter never accepts a token as a tool parameter, so an AI client cannot
accidentally reveal a credential in a conversation transcript.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from shotbox import ai_context

mcp = MCPServer(
    "Shotbox Personal Input",
    instructions=(
        "Use Shotbox as the user's local personal input layer. Read the inbox "
        "incrementally, request detail only when necessary, and use only "
        "reversible, auditable management actions."
    ),
)


def _client() -> dict[str, Any]:
    token = os.environ.get("SHOTBOX_CONTEXT_TOKEN", "").strip()
    client = ai_context.authenticate(token)
    if not client:
        raise PermissionError(
            "Shotbox MCP requires a valid SHOTBOX_CONTEXT_TOKEN supplied by the host configuration."
        )
    return client


@mcp.tool(
    title="Read Shotbox inbox",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def shotbox_today_inbox(limit: int = 50) -> dict[str, Any]:
    """Read the first page of new personal inputs recorded by Shotbox."""
    return ai_context.inbox(_client(), cursor=0, limit=limit)


@mcp.tool(
    title="Read new Shotbox inputs",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def shotbox_changes_since(cursor: int, limit: int = 50) -> dict[str, Any]:
    """Read inputs created after a previously returned Input Journal cursor."""
    return ai_context.inbox(_client(), cursor=cursor, limit=limit)


@mcp.tool(
    title="Search Shotbox context",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def shotbox_search(query: str, limit: int = 25) -> dict[str, Any]:
    """Search permitted screenshots and clipboard history without returning bodies."""
    return ai_context.search(_client(), query=query, limit=limit)


@mcp.tool(
    title="Read a Shotbox item",
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
)
def shotbox_get_item(item_type: str, item_id: int) -> dict[str, Any]:
    """Read the explicitly selected screenshot OCR or clipboard body if the client scope permits it."""
    return ai_context.get_item(_client(), item_type=item_type, item_id=item_id)


@mcp.tool(
    title="Apply reversible Shotbox management",
    annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False, open_world_hint=False),
)
def shotbox_apply_management(
    target_type: str,
    target_id: int,
    action: str,
    values: dict[str, Any],
    reason: str = "",
    event_cursor: int | None = None,
    automatic: bool = False,
) -> dict[str, Any]:
    """Apply an allowlisted, reversible tag, category, collection, or archive-state action."""
    return ai_context.apply_management(
        _client(),
        target_type=target_type,
        target_id=target_id,
        action=action,
        values=values,
        reason=reason,
        event_cursor=event_cursor,
        automatic=automatic,
    )


@mcp.tool(
    title="Undo Shotbox management",
    annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False, open_world_hint=False),
)
def shotbox_undo_management(operation_id: int) -> dict[str, Any]:
    """Undo one management operation previously created by this same AI client."""
    return ai_context.undo_management(_client(), operation_id)


if __name__ == "__main__":
    mcp.run()
