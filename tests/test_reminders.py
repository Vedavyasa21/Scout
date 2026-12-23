"""Reminders: times, storage, and ringing in the overlay until the user has seen them."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import replace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import UTC, datetime, timedelta

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from scout.memory import MemoryStore
from scout.tools import ToolContext, build_registry
from scout.tools.reminders import DAYS, due_time, next_due, set_reminder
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


@pytest.mark.parametrize(
    ("repeat", "now", "expected"),
    [
        ("daily", "2026-12-22 08:01", "2026-12-23 08:00"),
        ("daily", "2026-12-26 21:00", "2026-12-27 08:00"),  # missed days ring once
        ("daily", "2026-12-22 08:00", "2026-12-23 08:00"),
        ("weekdays", "2026-12-25 09:00", "2026-12-28 08:00"),  # Friday to Monday
        ("weekly", "2026-12-22 08:01", "2026-12-29 08:00"),
        ("weekly", "2027-01-05 07:59", "2027-01-05 08:00"),
        ("hourly", "2026-12-22 11:20", "2026-12-22 12:00"),
    ],
)
def test_next_due(repeat, now, expected) -> None:
    due = datetime(2026, 12, 22, 8).astimezone()  # a Tuesday
    ring = next_due(due.astimezone(UTC), repeat, datetime.fromisoformat(now).astimezone())
    assert f"{ring.astimezone():%Y-%m-%d %H:%M}" == expected


def test_every_monday_first_rings_on_a_monday(settings) -> None:
    ctx = ToolContext.from_settings(settings, memory=MemoryStore(settings.resolved_memory_file))
    for day in range(7):  # whatever day it is today
        args = {"text": "Report", "at": "09:00", "repeat": "weekly", "weekday": DAYS[day]}
        assert set_reminder(args, ctx).ok
        due = datetime.fromisoformat(ctx.memory.reminders()[-1]["due_at"]).astimezone()
        assert (due.weekday(), due.hour) == (day, 9) and due > datetime.now().astimezone()
        ctx.memory.delete_reminder(ctx.memory.reminders()[-1]["id"])
    without_a_day = set_reminder({"text": "Report", "at": "09:00", "repeat": "weekly"}, ctx)
    assert not without_a_day.ok and "day of the week" in without_a_day.error


def test_a_day_or_repeat_the_model_dropped_is_not_lost(settings) -> None:
    memory = MemoryStore(settings.resolved_memory_file)
    plain = ToolContext.from_settings(settings, memory=memory)

    def ask(request: str, **args):
        found = {"text": "Send it", "at": "16:00", **args}
        found = {key: value for key, value in found.items() if value is not None}
        return set_reminder(found, replace(plain, request=request))

    tomorrow = f"{datetime.now() + timedelta(days=1):%Y-%m-%d}T16:00"
    days = (5 - datetime.now().weekday()) % 7 + 7  # a Saturday
    wrong = f"{datetime.now() + timedelta(days=days):%Y-%m-%d}T16:00"
    later = f"{datetime.now() + timedelta(days=9):%Y-%m-%d}T16:00"
    for request, missing, given in (
        ("on Friday at 4 pm", {}, {"weekday": "friday"}),
        ("on Friday at 4 pm", {"at": later}, {"weekday": "friday"}),  # it miscounted the date
        ("tomorrow at 4 pm", {}, {"at": tomorrow}),
        ("tomorrow at 4 pm", {"at": later}, {"at": tomorrow}),
        ("the day after tomorrow at 4 pm", {}, {"at": later}),
        ("on the 28th at 4 pm", {}, {"at": later}),
        ("on 3 March at 4 pm", {}, {"at": later}),
        ("on Friday at 4 pm", {"at": None, "minutes": 90}, {"weekday": "friday"}),
        ("on Friday at 4 pm", {"at": wrong, "weekday": "friday"}, {"weekday": "friday"}),
        ("tomorrow to prepare for Monday's meeting", {}, {"at": tomorrow}),
        ("in 20 minutes to read Friday's report", {}, {"at": None, "minutes": 20}),
        ("every day at 4 pm", {}, {"repeat": "daily"}),
        ("at 4 pm to read the daily news", {}, {"repeat": "once"}),
    ):
        refused = ask(request, **missing)
        assert not refused.ok and "said" in refused.error, request
        assert ask(request, **given).ok, request
    assert ask("at 4 pm").ok
    assert [row["repeat"] for row in memory.reminders()].count("daily") == 1


def test_reminders_from_an_older_scout_survive(tmp_path) -> None:
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE reminders (id INTEGER PRIMARY KEY, text TEXT NOT NULL, due_at TEXT)")
    old.execute("INSERT INTO reminders VALUES (4, 'Old one', '2026-12-22T08:00:00+00:00')")
    old.commit()
    old.close()
    for _ in range(2):  # the upgrade runs once
        store = MemoryStore(path)
    assert store.reminders()[0]["text"] == "Old one" and store.reminders()[0]["repeat"] == ""
    assert store.add_reminder("New", datetime.now(UTC), "daily")["repeat"] == "daily"


def test_a_repeating_reminder_moves_on_until_stopped(settings) -> None:
    from scout.desktop.overlay import ScoutOverlayWindow

    app = QApplication.instance() or QApplication([])
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    store, now = window.agent.memory, datetime.now(UTC)
    due = store.add_reminder("Pills", now - timedelta(minutes=1), "daily")["id"]
    window._check_reminders()
    window._ringing[due][0].buttons()[0].click()
    app.processEvents()
    assert store.reminders()[0]["due_at"] > now.isoformat() and window._ringing == {}

    for dismiss in (lambda box: QTest.keyClick(box, Qt.Key.Key_Escape), lambda box: box.close()):
        store.move_reminder(due, now)
        window._check_reminders()
        dismiss(window._ringing[due][0])
        app.processEvents()
        assert store.reminders()[0]["due_at"] > now.isoformat()  # only the button ends it

    store.move_reminder(due, now)
    window._check_reminders()
    buttons = {b.text(): b for b in window._ringing[due][0].buttons()}
    buttons["Stop repeating"].click()
    app.processEvents()
    assert store.reminders() == []
    window.close()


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
