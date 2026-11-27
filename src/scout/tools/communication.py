"""Outbound messaging tools."""

from __future__ import annotations

import re
import webbrowser
from typing import Any
from urllib.parse import quote

from scout.security.egress import EgressDeniedError, EgressPolicy
from scout.tools.base import (
    PermissionLevel,
    Tool,
    ToolContext,
    ToolRegistry,
    ToolResult,
)


def send_whatsapp(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Open a WhatsApp Web chat with the message prefilled.

    Scout does not claim to have sent the message: the browser opens the chat
    and the user presses Send. This avoids driving a private web app with
    fragile automation while still making the action one click.
    """
    digits = re.sub(r"\D", "", str(args["phone"]))
    if not 7 <= len(digits) <= 15:
        return ToolResult(
            ok=False,
            error="A phone number needs 7-15 digits including the country code.",
        )
    message = str(args.get("message", "")).strip()
    url = f"https://wa.me/{digits}"
    if message:
        url += f"?text={quote(message)}"
    try:
        EgressPolicy(ctx.settings.egress_allowlist).check(url)
    except EgressDeniedError as exc:
        return ToolResult(ok=False, error=str(exc))
    try:
        opened = webbrowser.open(url, new=2)
    except Exception as exc:
        return ToolResult(ok=False, error=f"Could not open WhatsApp Web: {exc}")
    if not opened:
        return ToolResult(ok=False, error="No browser accepted the WhatsApp URL.")
    return ToolResult(
        ok=True,
        data={
            "opened": url,
            "recipient_digits": digits,
            "prefilled": bool(message),
            "note": "WhatsApp Web opened with the chat and message prefilled; press Send.",
        },
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        Tool(
            name="send_whatsapp",
            description=(
                "Open a WhatsApp Web chat for a phone number and prefill a message. "
                "The user presses Send. Requires confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "minLength": 7,
                        "maxLength": 30,
                        "description": "Number with country code, e.g. +15551234567.",
                    },
                    "message": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 2000,
                    },
                },
                "required": ["phone", "message"],
                "additionalProperties": False,
            },
            permission=PermissionLevel.EXECUTE,
            handler=send_whatsapp,
            requires_confirmation=True,
            tags=("communication", "whatsapp"),
            category="communication",
        )
    )
