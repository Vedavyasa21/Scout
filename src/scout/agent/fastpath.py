"""Skip the model for plain one-step requests: open, close, play, search, volume,
brightness, reminders, the time and the date.

A model round trip costs 3-25s; launching a known app takes well under one.
Only unambiguous single-target commands are handled here. Anything else, or any
failed attempt, falls through to the normal agent loop, so nothing is lost.
Calls still go through the registry, so the permission policy applies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote_plus

from scout.tools import ToolContext, ToolRegistry, ToolResult
from scout.voice import strip_wake

_OPEN = re.compile(
    r"^\s*(?:(?:please|can you|could you|just)\s+)*(?:open|launch|start)\s+(?:up\s+)?"
    r"(?:the\s+|my\s+)?(.+?)(?:\s+(?:app|application|please))*\s*[.!?]*\s*$",
    re.IGNORECASE,
)
# Anything that smells like a multi-step or contextual request goes to the model.
_COMPOUND = re.compile(
    r"\b(and|then|in|on|with|for|to|from|after|before|that|which|where)\b|[,;:]", re.IGNORECASE
)
# Not a name: which tab, file or video is meant depends on the screen.
_UNNAMED = re.compile(
    r"^(?:it|this|that|these|those|them|here|there|any|some|another|all|every|everything|both)\b"
    r"|^(?:new |a |an |first |last )?(?:tab|app|application|window|file|folder|video|link|page|one)s?$",
    re.IGNORECASE,
)
_DOMAIN = re.compile(r"^(?:https?://)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?$", re.IGNORECASE)
_SITES = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "google maps": "https://maps.google.com",
    "google drive": "https://drive.google.com",
}


_POLITE = re.compile(
    r"^(?:(?:please|can you|could you|would you|just|now|ok|okay|and|then|so)\b[\s,]*)+"
    r"|[\s,]*(?:\bplease|\bfor me|\bnow)?[\s.!?]*$",
    re.IGNORECASE,
)
_YT = r"(?:on|in|from) (?:the )?you ?tube"
# "play" needs the model when it points at something on screen or at another app.
_CONTEXTUAL = re.compile(
    r"^(?:it|this|that|them|one|again)\b"
    r"|\b(?:first|second|third|fourth|last|next|previous|this|that) (?:one|video|song|result)\b"
    r"|\b(?:spotify|netflix|vlc|game|prime)\b|\band (?:then )?(?:open|close|send|write|tell|search)\b",
    re.IGNORECASE,
)
_VAGUE_MUSIC = re.compile(r"^(?:a|an|some|any|the)?\s*(?:songs?|music|videos?|something)$", re.I)
_PLAY = re.compile(
    rf"^(?:open (?:up )?you ?tube (?:and|then|and then) )?(?:play|put on) (.+?)(?: {_YT})?$", re.I
)
_YT_SEARCH = re.compile(
    rf"^open (?:up )?you ?tube (?:and|then|and then) search (?:for )?(.+)$"
    rf"|^search (?:for )?(.+?) {_YT}$|^search you ?tube for (.+)$",
    re.I,
)
_WEB_SEARCH = re.compile(
    r"^(?:open (?:up )?(?:google|chrome|the browser) (?:and|then|and then) )"
    r"(?:search|google|look up) (?:for )?(.+)$"
    r"|^google (.+)$|^search (?:for )?(.+?) (?:on|in) (?:google|chrome|the web|the internet)$"
    r"|^search (?:google|the web|the internet) for (.+)$",
    re.I,
)
_CLOSE = re.compile(
    r"^(?:close|quit|exit) (?:the |my )?(.+?)(?: (?:app|application|window))?$", re.I
)
_SWITCH = re.compile(r"^(?:switch|go back|go) to (?:the |my )?(.+?)(?: window| app)?$", re.I)
_FIXED: list[tuple[re.Pattern[str], str, dict[str, Any], str]] = [
    (re.compile(pattern, re.I), tool, arguments, reply)
    for pattern, tool, arguments, reply in (
        (
            r"^(?:(?:turn|put) (?:the )?)?(?:volume|sound) up$|^turn up (?:the )?(?:volume|sound)$"
            r"|^(?:increase|raise) (?:the )?(?:volume|sound)$|^(?:make it )?louder$",
            "set_volume",
            {"action": "up", "steps": 5},
            "Volume up.",
        ),
        (
            r"^(?:(?:turn|put) (?:the )?)?(?:volume|sound) down$"
            r"|^turn down (?:the )?(?:volume|sound)$"
            r"|^(?:decrease|lower|reduce) (?:the )?(?:volume|sound)$|^(?:make it )?quieter$",
            "set_volume",
            {"action": "down", "steps": 5},
            "Volume down.",
        ),
        (
            r"^mute(?: (?:the )?(?:volume|sound|computer|laptop))?$",
            "set_volume",
            {"action": "mute"},
            "Muted.",
        ),
        (
            r"^unmute(?: (?:the )?(?:volume|sound|computer|laptop))?$",
            "set_volume",
            {"action": "unmute"},
            "Sound is on.",
        ),
        (
            r"^(?:(?:turn|put) (?:the )?)?brightness up$|^turn up (?:the )?brightness$"
            r"|^(?:increase|raise) (?:the )?(?:screen )?brightness$",
            "set_brightness",
            {"change": 20},
            "Brightness {brightness}%.",
        ),
        (
            r"^(?:(?:turn|put) (?:the )?)?brightness down$|^turn down (?:the )?brightness$"
            r"|^(?:decrease|lower|reduce) (?:the )?(?:screen )?brightness$",
            "set_brightness",
            {"change": -20},
            "Brightness {brightness}%.",
        ),
        (
            r"^(?:pause|resume|play|continue)(?: (?:the |this )?(?:song|music|video|it))?$",
            "media_control",
            {"action": "play_pause"},
            "Done.",
        ),
        (
            r"^(?:play (?:the )?)?next (?:song|track)$|^skip (?:this )?(?:song|track)$",
            "media_control",
            {"action": "next_track"},
            "Next track.",
        ),
        (
            r"^(?:play (?:the )?)?previous (?:song|track)$",
            "media_control",
            {"action": "previous_track"},
            "Previous track.",
        ),
    )
]


_NUMBERS = {
    word: value
    for value, word in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
        ]
    )
} | {
    word: 10 * value
    for value, word in enumerate(
        ["twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"], 2
    )
}
_NUM = rf"(?:\d+(?:\.\d+)?|an?|(?:{'|'.join(_NUMBERS)})(?:[ -](?:{'|'.join(_NUMBERS)}))?)"
_LEVEL = re.compile(
    # "increase the volume 10" is a step, not a level: those words need a "to".
    r"^(?:(?:set|put|change) )?(?:the )?(?:(?:turn|increase|decrease|raise|lower|reduce) (?:the )?"
    r"(?=.* to ))?(?:screen )?(volume|sound|brightness)(?: level)? (?:(?:up |down )?to |at )?"
    rf"(\d{{1,3}}|max|maximum|full|half|{'|'.join(_NUMBERS)}"
    rf"|(?:{'|'.join(_NUMBERS)})[ -](?:{'|'.join(_NUMBERS)})) ?(?:%|percent)?$",
    re.I,
)
_TIME = re.compile(r"^(?:what(?:'?s| is) the time|what time is it|tell me the time)$", re.I)
_DATE = re.compile(
    r"^(?:what(?:'?s| is) (?:the |today'?s )date(?: today)?"
    r"|what (?:day|date) is (?:it|today|it today))$",
    re.I,
)
_PART = rf"{_NUM}[ -](?:second|minute|hour)s?"
_DURATION = rf"half an hour|an hour and a half|{_PART}(?:(?: and)? {_PART})?"
_CLOCK = r"\d{1,2}(?:[:.]\d\d)? ?[ap]\.?m\b\.?"
_EVERY = r"every ?day|daily|every weekday|every hour"
_TIMER = re.compile(
    rf"^(?:set|start) (?:a |an )?(?:timer (?:for |of )?({_DURATION})|({_DURATION}) timer)$", re.I
)
_ALARM = re.compile(
    rf"^(?:set (?:an )?alarm (?:for|at)|wake me up at) ({_CLOCK})(?: ({_EVERY}))?$", re.I
)
_ASK = r"(?:remind me|set a reminder)"
_REMIND = [
    re.compile(pattern, re.I)
    for pattern in (
        rf"^{_ASK} (?:to|about) (?P<text>.+?) in (?P<wait>{_DURATION})$",
        rf"^{_ASK} in (?P<wait>{_DURATION}) (?:to|about) (?P<text>.+)$",
        rf"^{_ASK} (?:to|about) (?P<text>.+?)(?: (?P<every>{_EVERY}))? at (?P<at>{_CLOCK})$",
        rf"^{_ASK} (?:to|about) (?P<text>.+?) at (?P<at>{_CLOCK}) (?P<every>{_EVERY})$",
        rf"^{_ASK} (?:(?P<every>{_EVERY}) )?at (?P<at>{_CLOCK}) (?:to|about) (?P<text>.+)$",
    )
]
# A day or a second time inside the text: the model has to work out the date.
_OTHER_DAY = re.compile(
    r"\b(?:today|tomorrow|tonight|morning|afternoon|evening|week|weekend|month|every|daily|next"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)days?|at \d|in an?|in \d)\b|\band (?:then )?"
    r"(?:open|close|play|send|set|remind)\b",
    re.I,
)


def _level(said: str) -> int:
    """ "50" -> 50, "seventy five" -> 75, "max" -> 100."""
    words = {"max": 100, "maximum": 100, "full": 100, "half": 50}
    if said.isdigit():
        return int(said)
    return words.get(said) or sum(_NUMBERS[word] for word in re.split(r"[ -]", said))


def _minutes(duration: str) -> float:
    """ "twenty five minutes" -> 25, "1 hour 30 minutes" -> 90."""
    text = duration.lower()
    if text == "half an hour":
        return 30
    if text == "an hour and a half":
        return 90
    total = 0.0
    for amount, unit in re.findall(rf"({_NUM})[ -](second|minute|hour)", text):
        words = re.split(r"[ -]", amount)
        value = (
            float(amount)
            if amount[0].isdigit()
            else sum(1 if word in ("a", "an") else _NUMBERS[word] for word in words)
        )
        total += value * {"second": 1 / 60, "minute": 1, "hour": 60}[unit]
    return total


def _clock(text: str) -> str:
    """ "7.30 pm" -> "19:30"; "" when there is no such time."""
    hour, minute, half = re.match(r"(\d+)(?:[:.](\d\d))? ?([ap])", text.lower()).groups()
    if not 1 <= int(hour) <= 12 or int(minute or 0) > 59:
        return ""
    return f"{int(hour) % 12 + (12 if half == 'p' else 0):02}:{minute or '00'}"


def _plan_reminder(text: str) -> dict[str, Any] | None:
    if match := _TIMER.match(text):
        duration = match.group(1) or match.group(2)
        found = {"text": f"Timer: {duration}", "wait": duration}
    elif match := _ALARM.match(text):
        found = {"text": "Alarm", "at": match.group(1), "every": match.group(2)}
    else:
        match = next((m for pattern in _REMIND if (m := pattern.match(text))), None)
        if match is None or _OTHER_DAY.search(match["text"]):
            return None
        found = match.groupdict()
    plan: dict[str, Any] = {"text": found["text"][0].upper() + found["text"][1:]}
    if found.get("wait"):
        plan["minutes"] = _minutes(found["wait"])
        return plan if plan["minutes"] >= 0.05 else None
    plan["at"] = _clock(found["at"])
    if every := (found.get("every") or "").lower():
        plan["repeat"] = {"every hour": "hourly", "every weekday": "weekdays"}.get(every, "daily")
    return plan if plan["at"] else None


@dataclass
class FastCall:
    tool: str
    arguments: dict[str, Any]
    result: ToolResult


@dataclass
class FastResult:
    text: str
    calls: list[FastCall]


def parse_open_target(message: str) -> tuple[str, str] | None:
    """Return ("url", url) or ("app", name) for a plain open command, else None."""
    match = _OPEN.match(message)
    if not match:
        return None
    target = match.group(1).strip().strip("\"'")
    if not target or len(target.split()) > 4 or _UNNAMED.match(target):
        return None
    if _DOMAIN.match(target):
        return ("url", target if target.lower().startswith("http") else f"https://{target}")
    if target.lower() in _SITES:
        return ("url", _SITES[target.lower()])
    if _COMPOUND.search(target):
        return None
    return ("app", target)


def _clean(message: str) -> str:
    text = _POLITE.sub("", strip_wake(" ".join(message.split()))).strip()
    return re.sub(r"\byour tube\b", "YouTube", text, flags=re.IGNORECASE)  # a common mishearing


def plan_fast(message: str) -> tuple[list[tuple[str, dict[str, Any]]], str] | None:
    """Return (tool attempts in order, reply) for a one-step command, else None.

    The reply may contain {name}, the name the tool reports, {summary}, its own words, or
    {brightness}. Without attempts the reply is the whole answer.
    """
    text = _clean(message)
    now = datetime.now()
    if _TIME.match(text):
        return [], f"It's {now:%I:%M %p}.".replace(" 0", " ")
    if _DATE.match(text):
        return [], f"It's {now:%A}, {now.day} {now:%B %Y}."
    if (match := _LEVEL.match(text)) and (level := _level(match.group(2).lower())) <= 100:
        if match.group(1).lower() == "brightness":
            return [("set_brightness", {"level": level})], f"Brightness {level}%."
        return [("set_volume", {"action": "set", "level": level})], f"Volume {level}%."
    for pattern, tool, arguments, reply in _FIXED:
        if pattern.match(text):
            return [(tool, arguments)], reply
    if reminder := _plan_reminder(text):
        return [("set_reminder", reminder)], "{summary}"
    match = _CLOSE.match(text)
    if match and not _UNNAMED.match(match.group(1)) and not _COMPOUND.search(match.group(1)):
        name = match.group(1)
        if len(name.split()) <= 3 and name.lower() not in _SITES:
            return [("close_app", {"name": name})], "{summary}"
    match = _YT_SEARCH.match(text)
    query = next((g for g in match.groups() if g), "") if match else ""
    if query and not _CONTEXTUAL.search(query):
        url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
        return [("open_url", {"url": url})], f"Searching YouTube for {query}."
    if (match := _PLAY.match(text)) and not _CONTEXTUAL.search(match.group(1)):
        query = match.group(1).strip()
        if _VAGUE_MUSIC.match(query):
            query = "popular songs playlist"
        return [("play_youtube", {"query": query})], f"Playing {query} on YouTube."
    match = _WEB_SEARCH.match(text)
    query = next((g for g in match.groups() if g), "") if match else ""
    if query and not _CONTEXTUAL.search(query):
        return [("search_web", {"query": query})], f"Searching Google for {query}."
    match = _SWITCH.match(text)
    if match and not _COMPOUND.search(match.group(1)) and len(match.group(1).split()) <= 3:
        return [("switch_app", {"name": match.group(1)})], f"Switched to {match.group(1)}."
    parsed = parse_open_target(text)
    if parsed is None:
        return None
    kind, target = parsed
    if kind == "url":
        return [("open_url", {"url": target})], f"Opened {target}."
    return [
        ("launch_application", {"application": target}),
        ("launch_app", {"name": target}),
    ], "Opened {name}."


async def try_fast_path(
    message: str, registry: ToolRegistry, context: ToolContext
) -> FastResult | None:
    planned = plan_fast(message)
    if planned is None:
        return None
    attempts, reply = planned
    if not attempts:
        return FastResult(reply, [])
    calls: list[FastCall] = []
    for tool, arguments in attempts:
        if tool not in registry:
            continue
        result = await registry.execute_async(tool, arguments, context)
        calls.append(FastCall(tool, arguments, result))
        if result.ok:
            data = result.data if isinstance(result.data, dict) else {}
            name = data.get("application") or arguments.get("name") or ""
            text = reply.replace("{name}", str(name))
            for key in ("summary", "brightness"):
                text = text.replace(f"{{{key}}}", str(data.get(key, "")))
            return FastResult(text, calls)
    return None
