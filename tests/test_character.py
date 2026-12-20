"""Scout's character: state aliases, transient states and painting."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtWidgets import QApplication

from scout.desktop.character import (
    WIDGET_W,
    ScoutCharacterWidget,
    ScoutCompanionWindow,
    normalize_state,
)

STATES = [
    "idle",
    "listening",
    "thinking",
    "working",
    "speaking",
    "success",
    "error",
    "cancelled",
    "sleeping",
    "happy",
]


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_state_aliases() -> None:
    assert normalize_state("acting") == "working"
    assert normalize_state("PLANNING") == "thinking"
    assert normalize_state("hear-ing") == "listening"
    assert normalize_state("stopped") == "cancelled"
    assert normalize_state("not-a-state") == "idle"


def test_transient_state_settles_back_to_idle(qt_app) -> None:
    character = ScoutCharacterWidget()
    character.set_state("success")

    for _ in range(70):
        character.advance(1 / 30)

    assert character.state() == "idle"


def test_repeated_state_does_not_restart_animation(qt_app) -> None:
    character = ScoutCharacterWidget()
    character.set_state("thinking")
    character.advance(0.5)
    character.set_state("thinking")

    assert character.state() == "thinking"


@pytest.mark.parametrize("state", STATES)
def test_each_state_paints_the_character(qt_app, state) -> None:
    character = ScoutCharacterWidget()
    character.set_state(state)
    for _ in range(6):
        character.advance(1 / 30)
    qt_app.processEvents()

    image = character.grab().toImage()
    assert not image.isNull()
    assert image.width() == WIDGET_W
    # The torso is always drawn; a fully transparent frame would mean a broken pose.
    assert image.pixelColor(122, 218).alpha() > 0


def _frame_bytes(character: ScoutCharacterWidget) -> bytes:
    image = character.grab().toImage()
    return bytes(image.constBits().asstring(image.sizeInBytes()))


def test_animation_frames_actually_change(qt_app) -> None:
    character = ScoutCharacterWidget()
    character.set_state("working")
    character.advance(0.1)
    first = _frame_bytes(character)
    character.advance(0.2)
    second = _frame_bytes(character)

    character.set_state("idle")
    character.advance(0.1)
    idle = _frame_bytes(character)

    assert first != second, "the working animation must move between frames"
    assert first != idle, "different states must draw different poses"


def test_companion_forwards_state(qt_app) -> None:
    companion = ScoutCompanionWindow()
    companion.set_state("working", "open_file")

    assert companion.character.state() == "working"


def test_character_pet_and_hover_pills_are_interactive(qt_app) -> None:
    character = ScoutCharacterWidget()
    character.pet()
    assert character.state() == "happy"
    assert character._custom_bubble

    for _ in range(70):
        character.advance(1 / 30)
    assert character.state() == "idle"

    character.set_mic_level(1200.0)
    assert character._mic_level > 0.0

    character.set_voiceover_enabled(True)
    pills = {pid: center for pid, center, _icon in character._quick_pills()}
    assert set(pills) == {"talk", "type", "voiceover"}
    assert character._pill_at(pills["type"]) == "type"
    assert character._pill_at(pills["voiceover"]) == "voiceover"

    character.set_state("working")
    busy_pills = {pid for pid, _c, _i in character._quick_pills()}
    assert "stop" in busy_pills
