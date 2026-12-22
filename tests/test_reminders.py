"""Reminders: times, storage, and ringing in the overlay until the user has seen them."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import UTC, datetime, timedelta

import pytest
from PyQt6.QtWidgets import QApplication

from scout.memory import MemoryStore
from scout.tools import ToolContext, build_registry
from scout.tools.reminders import due_time
from scout.tools.routing import likely_categories

NOW = datetime(2026, 12, 22, 16, 30, 40).astimezone()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"minutes": 20}, "2026-12-22 16:50:40"),
        ({"minutes": 0.5}, "2026-12-22 16:31:10"),
        ({"at": "18:05"}, "2026-12-22 18:05:00"),
        ({"at": "07:30"}, "2026-12-23 07:30:00"),  # already past today
        ({"at": "16:30"}, "2026-12-23 16:30:00"),
        ({"at": "2027-01-05T09:00"}, "2027-01-05 09:00:00"),
    ],
)
def test_due_time(args, expected) -> None:
    assert f"{due_time(args, NOW):%Y-%m-%d %H:%M:%S}" == expected


@pytest.mark.parametrize(
    "args", [{}, {"minutes": 5, "at": "18:00"}, {"at": "2026-12-22T09:00"}, {"at": "soon"}]
)
def test_unusable_times_are_refused(args) -> None:
    with pytest.raises(ValueError):
        due_time(args, NOW)


def test_set_list_and_cancel(settings) -> None:
    store = MemoryStore(settings.resolved_memory_file)
    context = ToolContext.from_settings(settings, None, memory=store)
    registry = build_registry()

    def call(name: str, **args):
        return registry.execute(name, args, context)

    made = call("set_reminder", text="Drink water", minutes=20)
    assert made.ok and made.data["rings"]
    assert not call("set_reminder", text="x", at="2020-01-01T09:00").ok
    listed = call("list_reminders").data["reminders"]
    assert [row["text"] for row in listed] == ["Drink water"]
    assert store.reminders(due_only=True) == []
    assert call("cancel_reminder", id=made.data["id"]).ok
    assert not call("cancel_reminder", id=made.data["id"]).ok
    assert call("list_reminders").data["reminders"] == []


def test_spoken_requests_load_the_tools() -> None:
    for text in ("remind me to call mom", "set a 10 minute timer", "set an alarm for 7"):
        assert "reminders" in likely_categories(text), text


def test_a_reminder_rings_until_seen_even_after_a_restart(settings) -> None:
    from scout.desktop.overlay import ScoutOverlayWindow

    app = QApplication.instance() or QApplication([])

    def build() -> ScoutOverlayWindow:
        return ScoutOverlayWindow(
            settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
        )

    window = build()
    window.set_listening(False)  # switched off: only the microphone is off
    store = window.agent.memory
    now = datetime.now(UTC)
    store.add_reminder("Later", now + timedelta(hours=1))
    due = store.add_reminder("Drink <b>water</b>", now - timedelta(hours=3))["id"]
    window._check_reminders()
    window._check_reminders()
    assert list(window._ringing) == [due]  # once, not once per check
    box = window._ringing[due][0]
    assert box.isVisible() and box.text().startswith("Drink <b>water</b>") and "due" in box.text()
    window.close()  # closed without OK

    window = build()
    window._check_reminders()
    assert list(window._ringing) == [due]
    window._ringing[due][0].buttons()[0].click()
    app.processEvents()
    assert window._ringing == {}
    assert [row["text"] for row in store.reminders()] == ["Later"]
    window.close()
