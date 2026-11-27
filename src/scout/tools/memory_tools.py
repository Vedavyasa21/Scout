"""Tools for Scout's durable memory."""

from __future__ import annotations

from typing import Any

from scout.tools.base import (
    PermissionLevel,
    Tool,
    ToolContext,
    ToolRegistry,
    ToolResult,
)

KINDS = ("note", "preference", "fact", "task")


def _store(ctx: ToolContext):
    if ctx.memory is None:
        return None
    return ctx.memory


def remember(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    store = _store(ctx)
    if store is None:
        return ToolResult(ok=False, error="Memory is disabled for this run.")
    try:
        result = store.remember(
            str(args["text"]),
            kind=str(args.get("kind", "note")),
            tags=str(args.get("tags", "")),
        )
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not save the memory: {exc}")
    return ToolResult(ok=True, data=result)


def recall(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    store = _store(ctx)
    if store is None:
        return ToolResult(ok=False, error="Memory is disabled for this run.")
    query = str(args["query"]).strip()
    limit = int(args.get("limit", 5))
    try:
        notes = store.search(query, limit=limit)
        conversations = store.search_exchanges(query, limit=min(limit, 3))
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not search memory: {exc}")
    # Keep the tool result small enough to be useful in a prompt.
    bounded_notes = [{**note, "text": note["text"][:1000]} for note in notes]
    bounded_conversations = [
        {
            **exchange,
            "user_text": exchange["user_text"][:400],
            "assistant_text": exchange["assistant_text"][:600],
        }
        for exchange in conversations
    ]
    return ToolResult(
        ok=True,
        data={
            "query": query,
            "notes": bounded_notes,
            "conversations": bounded_conversations,
            "count": len(bounded_notes) + len(bounded_conversations),
        },
    )


def forget_memory(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    store = _store(ctx)
    if store is None:
        return ToolResult(ok=False, error="Memory is disabled for this run.")
    try:
        removed = store.forget(int(args["memory_id"]))
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not delete the memory: {exc}")
    if not removed:
        return ToolResult(ok=False, error="No memory with that id.")
    return ToolResult(ok=True, data={"deleted": int(args["memory_id"])})


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="remember",
            description=(
                "Save one durable note, preference, fact or task for later sessions. "
                "Use it when the user asks you to remember something or states a lasting "
                "preference."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 4000,
                        "description": "The fact or preference, written as a standalone note.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": list(KINDS),
                        "description": "Memory kind (default 'note').",
                    },
                    "tags": {
                        "type": "string",
                        "maxLength": 300,
                        "description": "Optional comma-separated keywords.",
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=remember,
            tags=("memory",),
            category="memory",
        )
    )
    registry.register(
        Tool(
            name="recall",
            description=(
                "Search durable notes and past conversations by keyword. Use it when the "
                "user refers to something from an earlier session."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.READ,
            handler=recall,
            tags=("memory",),
            category="memory",
        )
    )
    registry.register(
        Tool(
            name="forget_memory",
            description="Delete one durable memory by id. Requires confirmation.",
            parameters={
                "type": "object",
                "properties": {"memory_id": {"type": "integer", "minimum": 1}},
                "required": ["memory_id"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.WRITE,
            handler=forget_memory,
            requires_confirmation=True,
            tags=("memory",),
            category="memory",
        )
    )
