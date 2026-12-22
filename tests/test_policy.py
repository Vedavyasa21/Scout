"""Approval policy: auto-allow reads, confirm everything that changes state."""

from __future__ import annotations

import pytest

from scout.security.policy import (
    ApprovalDecision,
    ApprovalRequest,
    PermissionDecision,
    PolicyEngine,
)
from scout.tools import PermissionLevel


class FakeTool:
    def __init__(self, name: str, permission: PermissionLevel) -> None:
        self.name = name
        self.permission = permission


@pytest.mark.parametrize("level", [PermissionLevel.READ, PermissionLevel.LOW_RISK])
def test_read_and_low_risk_are_automatic(level: PermissionLevel) -> None:
    assert PolicyEngine().requires_approval(FakeTool("x", level)) is False


@pytest.mark.parametrize(
    "level", [PermissionLevel.WRITE, PermissionLevel.EXECUTE, PermissionLevel.HIGH_RISK]
)
def test_state_changing_tools_need_approval(level: PermissionLevel) -> None:
    assert PolicyEngine().requires_approval(FakeTool("x", level)) is True


def test_session_allow_is_remembered() -> None:
    engine = PolicyEngine()
    tool = FakeTool("type_text", PermissionLevel.EXECUTE)
    assert engine.requires_approval(tool)
    engine.remember("type_text")
    assert engine.requires_approval(tool) is False
    assert engine.session_allowed() == frozenset({"type_text"})


def test_full_access_bypasses_approval() -> None:
    engine = PolicyEngine(full_access=True)
    tool = FakeTool("danger", PermissionLevel.HIGH_RISK)
    assert engine.requires_approval(tool) is False
    assert engine.requires_approval(tool, full_access=True) is False


def test_request_carries_context() -> None:
    request = ApprovalRequest(
        tool="type_text",
        permission=PermissionLevel.EXECUTE,
        arguments={"text": "hello"},
        description="type",
    )
    assert request.is_high_risk is False
    assert request.arguments["text"] == "hello"


def test_risky_calls_ask_even_with_full_access_or_a_session_grant() -> None:
    engine = PolicyEngine(full_access=True)
    tool = FakeTool("run_command", PermissionLevel.EXECUTE)
    engine.remember("run_command")
    assert engine.evaluate(tool, risky=True) is PermissionDecision.ASK
    assert engine.evaluate(tool) is PermissionDecision.AUTO
    engine.configure(auto_approve=["run_command"])  # named by the user in the settings
    assert engine.evaluate(tool, risky=True) is PermissionDecision.AUTO
    engine.configure(deny=["run_command"])
    assert engine.evaluate(tool, risky=True) is PermissionDecision.DENY


def test_which_calls_are_risky(monkeypatch) -> None:
    from scout import perception
    from scout.tools.base import is_risky

    def risky(
        tool: str, process: str = "notepad.exe", title: str = "Untitled", /, **arguments
    ) -> bool:
        monkeypatch.setattr(
            perception, "active_window_info", lambda: {"process": process, "title": title}
        )
        return is_risky(tool, arguments)

    assert risky("delete_path", path="a") and risky("run_command", command="git")
    assert risky("gmail_send", to="a@b.c")
    assert risky("write_file", path="a", overwrite=True) and not risky("write_file", path="a")
    assert risky("click_element", name="Send") and not risky("click_element", name="Search")
    assert risky("press_keys", keys=["shift", "delete"])
    assert risky("type_text", "WindowsTerminal.exe", text="dir")
    assert risky("type_text", "", "Administrator: Windows PowerShell", text="dir")
    assert risky("type_text", "explorer.exe", "Run", text="cmd")
    assert risky("press_keys", "WhatsApp.exe", "WhatsApp", keys=["enter"])
    assert not risky("type_text", "WhatsApp.exe", "WhatsApp", text="hello")
    assert not risky("type_text", text="hello\n") and not risky("press_keys", keys=["ctrl", "s"])
    assert not risky("launch_app", name="Notepad") and not risky("open_url", url="x")


def test_full_access_delete_waits_for_a_yes(settings, workspace) -> None:
    from scout.tools import ToolContext, build_registry

    target = workspace / "keep.txt"
    target.write_text("x")
    registry = build_registry()
    asked: list[ApprovalRequest] = []

    class SayNo:
        def approve(self, request: ApprovalRequest) -> ApprovalDecision:
            asked.append(request)
            return ApprovalDecision.DENY

    full = settings.model_copy(update={"full_access": True})
    for approver in (SayNo(), None):
        context = ToolContext.from_settings(full, approver)
        assert not registry.execute("delete_path", {"path": str(target)}, context).ok
    assert target.exists() and len(asked) == 1 and asked[0].is_high_risk
