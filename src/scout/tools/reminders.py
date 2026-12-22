"""Reminders and timers. The overlay rings them; see `_check_reminders` there."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_AHEAD = timedelta(days=3660)
_OFF = "Reminders need SCOUT_MEMORY_ENABLED=true."


def due_time(args: dict[str, Any], now: datetime) -> datetime:
    """When to ring, from `minutes` or a local `at`. `now` must know its time zone."""
    minutes, at = args.get("minutes"), str(args.get("at") or "").strip()
    if (minutes is None) == (not at):
        raise ValueError("Give either minutes or at, not both.")
    if minutes is not None:
        due = now + timedelta(minutes=float(minutes))
    elif len(at) <= 5:  # "07:30" is the next time the clock shows that
        clock = datetime.strptime(at, "%H:%M")
        local = now.replace(tzinfo=None, hour=clock.hour, minute=clock.minute, second=0)
        due = local.astimezone()
        if due <= now:
            due = (local + timedelta(days=1)).astimezone()
    else:
        due = datetime.fromisoformat(at).astimezone()
    if due <= now:
        raise ValueError(f"{at} is already past. It is now {now:%Y-%m-%d %H:%M}.")
    if due - now > MAX_AHEAD:
        raise ValueError("That is more than ten years away.")
    return due


def spoken_time(due_at: str) -> str:
    return f"{datetime.fromisoformat(due_at).astimezone():%A %d %B, %H:%M}"


# shortcut: one-time only, no "every day"; add a repeat column when that is needed.
def set_reminder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, error=_OFF)
    try:
        due = due_time(args, datetime.now().astimezone())
    except (ValueError, OverflowError) as exc:
        return ToolResult(ok=False, error=f"Reminder not set: {exc}")
    row = ctx.memory.add_reminder(str(args["text"]), due.astimezone(UTC))
    row["rings"] = spoken_time(row.pop("due_at"))
    return ToolResult(ok=True, data=row)


def list_reminders(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, error=_OFF)
    rows = [
        {"id": row["id"], "text": row["text"], "rings": spoken_time(row["due_at"])}
        for row in ctx.memory.reminders()
    ]
    return ToolResult(ok=True, data={"reminders": rows})


def cancel_reminder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, error=_OFF)
    if not ctx.memory.delete_reminder(int(args["id"])):
        return ToolResult(ok=False, error="No reminder with that id. Call list_reminders.")
    return ToolResult(ok=True, data={"cancelled": int(args["id"])})


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="set_reminder",
            description=(
                "Set a reminder, timer or alarm that rings on this laptop once. Give "
                "`minutes` from now (0.5 is 30 seconds) or a local time `at`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 300,
                        "description": "What to show, e.g. 'Drink water' or '10 minute timer'.",
                    },
                    "minutes": {"type": "number", "minimum": 0.05},
                    "at": {
                        "type": "string",
                        "maxLength": 40,
                        "description": "24-hour 'HH:MM' (next occurrence) or 'YYYY-MM-DDTHH:MM'.",
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=set_reminder,
            category="reminders",
        )
    )
    registry.register(
        Tool(
            name="list_reminders",
            description="List the reminders and timers that have not rung yet.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            permission=PermissionLevel.READ,
            handler=list_reminders,
            category="reminders",
        )
    )
    registry.register(
        Tool(
            name="cancel_reminder",
            description="Cancel one reminder by the id from list_reminders.",
            parameters={
                "type": "object",
                "properties": {"id": {"type": "integer", "minimum": 1}},
                "required": ["id"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.LOW_RISK,
            handler=cancel_reminder,
            category="reminders",
        )
    )
