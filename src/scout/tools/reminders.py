"""Reminders and timers. The overlay rings them; see `_check_reminders` there."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from scout.tools.base import PermissionLevel, Tool, ToolContext, ToolRegistry, ToolResult

MAX_AHEAD = timedelta(days=3660)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
REPEATS = ("hourly", "daily", "weekdays", "weekly")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
_WEEKDAY_SAID = re.compile(rf"\b(?:{'|'.join(DAYS)})s?\b", re.IGNORECASE)
_DATE_SAID = re.compile(
    rf"\b(?:tomorrow|next (?:week|month)|\d+(?:st|nd|rd|th)|{_MONTH} \d+|\d+ {_MONTH})\b",
    re.IGNORECASE,
)
_DURATION_SAID = re.compile(r"\b(?:second|minute|hour)s?\b", re.IGNORECASE)
_TOMORROW_SAID = re.compile(r"(?<!after )\btomorrow\b", re.IGNORECASE)
_REPEAT_SAID = re.compile(
    r"\b(?:(?:every|each) (?:day|morning|afternoon|evening|night|week|weekday|hour"
    rf"|{'|'.join(DAYS)})|daily|weekly|hourly)\b",
    re.IGNORECASE,
)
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


def next_due(due: datetime, repeat: str, now: datetime) -> datetime:
    """The first ring after `now`; missed ones are skipped. Keeps the local clock time."""
    if repeat == "hourly":
        return due + timedelta(hours=(now - due) // timedelta(hours=1) + 1)
    local, step = due.astimezone().replace(tzinfo=None), 7 if repeat == "weekly" else 1
    behind = (now.astimezone().replace(tzinfo=None) - local).days
    local += timedelta(days=max(0, behind // step) * step)
    while local.astimezone() <= now or (repeat == "weekdays" and local.weekday() > 4):
        local += timedelta(days=step)
    return local.astimezone()


def spoken_time(due_at: str) -> str:
    return f"{datetime.fromisoformat(due_at).astimezone():%A %d %B, %H:%M}"


def _check_against_request(
    args: dict[str, Any], request: str, due: datetime, now: datetime
) -> None:
    """The model sometimes drops the day or the repeat, then says it is all set."""
    if not args.get("repeat") and (said := _REPEAT_SAID.search(request)):
        raise ValueError(f"The user said '{said.group()}'. Give `repeat`, 'once' if it is not one.")
    date, weekday = _DATE_SAID.search(request), _WEEKDAY_SAID.search(request)
    if "minutes" in args:
        if args.get("weekday"):
            raise ValueError("Give `at` with `weekday`, not `minutes`.")
        if (said := date or weekday) and not _DURATION_SAID.search(request):
            raise ValueError(f"The user said '{said.group()}'. Give `at`, not `minutes`.")
        return
    if args.get("weekday"):
        return
    only_a_clock = len(str(args["at"]).strip()) <= 5
    if date:  # a weekday next to it may belong to the text: "tomorrow ... Monday's meeting"
        if only_a_clock:
            raise ValueError(
                f"The user said '{date.group()}'. Give the full date in `at`; today is {now:%Y-%m-%d}."
            )
        tomorrow = (now + timedelta(days=1)).date()
        if _TOMORROW_SAID.search(request) and due.date() != tomorrow:
            raise ValueError(f"The user said 'tomorrow', which is {tomorrow}.")
    elif weekday:
        raise ValueError(
            f"The user said '{weekday.group()}'. Give `weekday`, the day it should ring."
        )
    elif only_a_clock and args.get("repeat") == "weekly":
        raise ValueError("Which day of the week? Give `weekday`.")


def set_reminder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, error=_OFF)
    try:
        now = datetime.now().astimezone()
        due = due_time(args, now)
        repeat = str(args.get("repeat") or "")
        _check_against_request(args, ctx.request, due, now)
        repeat = "" if repeat == "once" else repeat
        if day := str(args.get("weekday") or ""):
            if DAYS[due.weekday()] != day and len(str(args["at"]).strip()) > 5:
                raise ValueError(
                    f"{due:%d %B} is a {due:%A}, but you said {day}. Give only HH:MM in `at`."
                )
            while DAYS[due.weekday()] != day:
                due = (due.replace(tzinfo=None) + timedelta(days=1)).astimezone()
        if repeat == "weekdays" and due.weekday() > 4:
            due = next_due(due, repeat, now)
    except (ValueError, OverflowError) as exc:
        return ToolResult(ok=False, error=f"Reminder not set: {exc}")
    row = ctx.memory.add_reminder(str(args["text"]), due.astimezone(UTC), repeat)
    row["rings"] = spoken_time(row.pop("due_at"))
    row["summary"] = f"I'll remind you: {row['text']}. {row['rings']}" + (
        f", then {repeat}." if repeat else "."
    )
    return ToolResult(ok=True, data=row)


def list_reminders(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if ctx.memory is None:
        return ToolResult(ok=False, error=_OFF)
    rows = [
        {
            "id": row["id"],
            "text": row["text"],
            "rings": spoken_time(row["due_at"]),
            "repeat": row["repeat"],
        }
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
                "Set a reminder, timer or alarm that rings on this laptop. Give `minutes` "
                "from now (0.5 is 30 seconds) or a local time `at`, the first ring. It rings "
                "once unless `repeat` is given; no other intervals exist, so say so if asked. "
                "For several days, call it once per day."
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
                    "repeat": {"type": "string", "enum": ["once", *REPEATS]},
                    "weekday": {
                        "type": "string",
                        "enum": list(DAYS),
                        "description": "'Friday at 4 pm' is at='16:00' and weekday='friday'.",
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
