"""Google Workspace tools against a fake Apps Script bridge."""

from __future__ import annotations

from typing import Any

import pytest

from scout.integrations.google.apps_script import WorkspaceBridge, WorkspaceError
from scout.tools import AllowAllApprover, ToolContext, build_registry
from scout.tools import workspace as workspace_module

URL = "https://script.google.com/macros/s/example/exec"


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, action: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append((action, dict(params or {})))
        return {"action": action, "ok": True}


def _configure(settings, monkeypatch, bridge: FakeBridge):
    configured = settings.model_copy(update={"google_script_url": URL})
    monkeypatch.setattr(workspace_module, "bridge_from_settings", lambda _settings: bridge)
    return configured


def test_configured_read_tool_forwards_the_action(settings, monkeypatch) -> None:
    bridge = FakeBridge()
    configured = _configure(settings, monkeypatch, bridge)
    registry = build_registry()
    context = ToolContext.from_settings(configured, AllowAllApprover())

    result = registry.execute("gmail_search", {"query": "is:unread", "max_results": 3}, context)

    assert result.ok
    assert bridge.calls == [("gmail_search", {"query": "is:unread", "max_results": 3})]


def test_sheets_append_maps_range_key(settings, monkeypatch) -> None:
    bridge = FakeBridge()
    configured = _configure(settings, monkeypatch, bridge)
    registry = build_registry()
    context = ToolContext.from_settings(configured, AllowAllApprover())

    result = registry.execute(
        "sheets_append",
        {
            "spreadsheet_id": "spreadsheet-id-123",
            "range": "Sheet1!A1",
            "values": [["a", "b"]],
        },
        context,
    )

    assert result.ok
    action, params = bridge.calls[0]
    assert action == "sheets_append"
    assert params["range_"] == "Sheet1!A1"
    assert params["values"] == [["a", "b"]]


def test_unconfigured_bridge_explains_what_to_do(settings) -> None:
    registry = build_registry()
    result = registry.execute(
        "calendar_list", {}, ToolContext.from_settings(settings, AllowAllApprover())
    )
    assert not result.ok
    assert "not configured" in (result.error or "")


def test_send_requires_approval(settings, monkeypatch) -> None:
    _configure(settings, monkeypatch, FakeBridge())
    registry = build_registry()
    result = registry.execute(
        "gmail_send",
        {"to": "a@b.com", "subject": "Hi", "body": "Hello"},
        ToolContext.from_settings(settings),
    )
    assert not result.ok
    assert "confirmation" in (result.error or "").lower()


def test_bridge_rejects_non_https_url() -> None:
    with pytest.raises(WorkspaceError, match="https"):
        WorkspaceBridge("http://example.com/exec")


class _FakeResponse:
    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return b'{"ok": true, "result": {"status": "ready"}}'


def test_bridge_parses_a_successful_payload(monkeypatch) -> None:
    from scout.integrations.google import apps_script

    monkeypatch.setattr(
        apps_script.urllib.request, "urlopen", lambda *_args, **_kwargs: _FakeResponse()
    )
    assert WorkspaceBridge(URL).call("ping") == {"status": "ready"}
