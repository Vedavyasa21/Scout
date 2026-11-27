"""Outbound messaging: WhatsApp deep links and approval."""

from __future__ import annotations

from scout.tools import AllowAllApprover, ToolContext, build_registry
from scout.tools import communication as communication_module


def test_send_whatsapp_builds_a_normalized_link(settings, monkeypatch) -> None:
    opened: list[str] = []

    def fake_open(url: str, new: int = 0) -> bool:
        opened.append(url)
        return True

    monkeypatch.setattr(communication_module.webbrowser, "open", fake_open)
    registry = build_registry()
    result = registry.execute(
        "send_whatsapp",
        {"phone": "+1 (555) 123-4567", "message": "see you at 5"},
        ToolContext.from_settings(settings, AllowAllApprover()),
    )

    assert result.ok
    assert opened == ["https://wa.me/15551234567?text=see%20you%20at%205"]
    assert result.data["prefilled"] is True


def test_send_whatsapp_needs_approval(settings) -> None:
    registry = build_registry()
    result = registry.execute(
        "send_whatsapp",
        {"phone": "+15551234567", "message": "hi"},
        ToolContext.from_settings(settings),
    )
    assert not result.ok
    assert "confirmation" in (result.error or "").lower()


def test_send_whatsapp_rejects_a_bad_number(settings) -> None:
    registry = build_registry()
    result = registry.execute(
        "send_whatsapp",
        {"phone": "abc-def-gh", "message": "hi"},
        ToolContext.from_settings(settings, AllowAllApprover()),
    )
    assert not result.ok
    assert "7-15 digits" in (result.error or "")
