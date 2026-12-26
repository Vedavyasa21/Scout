"""The assistant panel: one surface for status, request, steps, answer and input.

Pure view code. It knows nothing about the agent; the overlay window feeds it and
listens to its signals.
"""

from __future__ import annotations

import math
from typing import Any

from PyQt6.QtCore import QPointF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

INK = "#10151f"
RAISED = "#1a2230"
LINE = "#2b3649"
TEXT = "#eef2f8"
MUTED = "#9aa7bb"
BLUE = "#4c97ff"
VIOLET = "#8f66f5"
GREEN = "#5fd4a4"
RED = "#ff7d7d"

FONT = "'Segoe UI Variable Text','Segoe UI',sans-serif"
ICON_FONT = "'Segoe Fluent Icons','Segoe MDL2 Assets'"
# Code points shared by both Windows icon fonts.
ICON_MIC, ICON_SEND, ICON_STOP, ICON_HIDE = "\ue720", "\ue724", "\ue71a", "\ue70d"
ICON_SOUND, ICON_MUTED, ICON_COPY, ICON_CHECK = "\ue767", "\ue74f", "\ue8c8", "\ue73e"
ICON_FAIL, ICON_DOT, ICON_POWER = "\ue711", "\ue76c", "\ue7e8"

PANEL_WIDTH = 420
MAX_ANSWER_HEIGHT = 260
MAX_STEPS = 5
EXAMPLES = (
    "Play lo-fi music on YouTube",
    "What's the weather today?",
    "Open Notepad",
)

# Tools that only organise the run; showing them would be noise.
HIDDEN_TOOLS = frozenset({"use_category", "search_tools", "update_plan", "read_skill"})
_STEP_LABELS = {
    "launch_app": "Opening {name}",
    "launch_application": "Opening {application}",
    "switch_app": "Switching to {name}",
    "close_app": "Closing {name}",
    "open_url": "Opening {url}",
    "play_youtube": "Finding “{query}” on YouTube",
    "search_web": "Searching Google for “{query}”",
    "web_search": "Researching “{query}”",
    "fetch_page": "Reading {url}",
    "page_open": "Opening {url}",
    "page_click": "Clicking on the page",
    "page_type": "Typing on the page",
    "page_snapshot": "Looking at the page",
    "ui_elements": "Looking at what is on screen",
    "click_element": "Clicking “{name}”",
    "read_screen_text": "Reading the screen",
    "screenshot": "Taking a screenshot",
    "type_text": "Typing",
    "press_keys": "Pressing {keys}",
    "browser_control": "Using the browser",
    "browser_list_tabs": "Checking your tabs",
    "list_windows": "Checking open windows",
    "window_control": "Window: {action}",
    "set_volume": "Changing the volume",
    "set_brightness": "Changing the brightness",
    "media_control": "Controlling playback",
    "search_files": "Looking for “{query}”",
    "read_file": "Reading a file",
    "write_file": "Writing a file",
    "run_command": "Running a command",
    "delete_path": "Deleting {path}",
    "calendar_cancel": "Cancelling “{title}”",
    "gmail_read": "Reading an email",
    "remember": "Saving that to memory",
    "recall": "Checking memory",
    "set_reminder": "Setting a reminder",
    "list_reminders": "Checking your reminders",
    "cancel_reminder": "Cancelling a reminder",
}


def describe_step(tool: str, arguments: dict[str, Any] | None = None) -> str:
    """A tool call in words a person would use."""
    template = _STEP_LABELS.get(tool)
    if template is None:
        return tool.replace("_", " ").capitalize()
    values = {}
    for key, value in (arguments or {}).items():
        text = "+".join(map(str, value)) if isinstance(value, list) else str(value)
        text = text.removeprefix("https://").removeprefix("http://").removeprefix("www.")
        values[key] = text if len(text) <= 40 else text[:39] + "…"
    try:
        return template.format(**values)
    except KeyError:
        return template.split("{")[0].rstrip(" “:") or tool


class Dial(QWidget):
    """Scout's compass: ticks rise with your voice, the needle hunts while it thinks."""

    def __init__(self, size: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.state = "idle"
        self.level = 0.0
        self.phase = 0.0
        self.angle = 0.0

    def set_level(self, rms_level: float) -> None:
        target = max(0.0, min(1.0, (rms_level - 120.0) / 1800.0)) ** 0.6
        self.level += (0.6 if target > self.level else 0.2) * (target - self.level)

    def advance(self) -> None:
        self.phase += 0.05
        if self.state in ("thinking", "acting"):
            goal = 70.0 * math.sin(self.phase * 1.1) + 25.0 * math.sin(self.phase * 2.3)
        else:
            goal = 4.0 * math.sin(self.phase * 0.5)
        self.angle += 0.12 * (goal - self.angle)
        if self.state != "listening":
            self.level *= 0.85
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        radius = self.width() / 2.0
        painter.translate(radius, radius)

        color = {"error": RED, "cancelled": RED, "success": GREEN}.get(self.state, BLUE)
        idle = self.state == "idle"
        ticks = 28 if self.width() >= 40 else 18
        for i in range(ticks):
            turn = i / ticks
            wave = 0.5 + 0.5 * math.sin(self.phase * 3.0 + i * 1.7)
            if self.state == "listening":
                lift = 0.12 + self.level * (0.45 + 0.55 * wave)
            elif self.state == "speaking":
                lift = 0.15 + 0.55 * wave
            elif self.state in ("thinking", "acting"):
                lift = 0.75 * max(0.0, 1.0 - ((turn - self.phase * 0.16) % 1.0) * 3.0) + 0.08
            else:
                lift = 0.10
            tick = QColor(color)
            tick.setAlphaF(0.35 if idle else min(1.0, 0.45 + lift))
            pen = QPen(tick, max(1.4, radius * 0.07))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            direction = 2 * math.pi * turn
            inner = radius * 0.70
            outer = inner + radius * (0.04 + 0.24 * lift)
            painter.drawLine(
                QPointF(inner * math.cos(direction), inner * math.sin(direction)),
                QPointF(outer * math.cos(direction), outer * math.sin(direction)),
            )

        painter.rotate(24.0 + self.angle)
        reach = radius * 0.52
        gradient = QLinearGradient(0, -reach, 0, reach)
        gradient.setColorAt(0.0, QColor(BLUE))
        gradient.setColorAt(1.0, QColor(VIOLET))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(gradient)
        painter.drawPolygon(
            QPolygonF(
                [
                    QPointF(0, -reach),
                    QPointF(reach * 0.62, reach * 0.8),
                    QPointF(0, reach * 0.42),
                    QPointF(-reach * 0.62, reach * 0.8),
                ]
            )
        )


OFF_TIP = "Turn Scout off (microphone too)"


def icon_button(icon: str, tip: str, size: int = 32) -> QPushButton:
    button = QPushButton(icon)
    button.setFixedSize(size, size)
    button.setToolTip(tip)
    button.setAccessibleName(tip)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setStyleSheet(
        f"QPushButton {{ background: transparent; color: {MUTED}; border: 1px solid transparent;"
        f" border-radius: 8px; font-family: {ICON_FONT}; font-size: {size * 15 // 32}px; }}"
        f"QPushButton:hover {{ background: {RAISED}; color: {TEXT}; }}"
        f"QPushButton:focus {{ border-color: {BLUE}; }}"
    )
    return button


def _label(size: int, color: str, weight: int = 400) -> QLabel:
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)  # model and web text is never markup
    label.setStyleSheet(
        f"background: transparent; font-family: {FONT}; font-size: {size}px;"
        f" font-weight: {weight}; color: {color};"
    )
    return label


class ScoutPanel(QFrame):
    """The expanded assistant."""

    submitted = pyqtSignal()
    example_chosen = pyqtSignal(str)
    mic_clicked = pyqtSignal()
    stop_clicked = pyqtSignal()
    hide_clicked = pyqtSignal()
    voice_toggled = pyqtSignal()
    off_clicked = pyqtSignal()
    read_requested = pyqtSignal(str)
    content_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedWidth(PANEL_WIDTH)
        self._busy = False
        self.answer = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # Status: what Scout is doing right now.
        header = QHBoxLayout()
        header.setSpacing(12)
        self.dial = Dial(52, self)
        header.addWidget(self.dial)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        titles.addStretch(1)
        self.state_lbl = _label(17, TEXT, 600)
        self.hint_lbl = _label(13, MUTED)
        titles.addWidget(self.state_lbl)
        titles.addWidget(self.hint_lbl)
        titles.addStretch(1)
        header.addLayout(titles, 1)
        self.voice_btn = icon_button(ICON_MUTED, "Read answers aloud: off")
        self.voice_btn.clicked.connect(self.voice_toggled)
        self.hide_btn = icon_button(ICON_HIDE, "Hide. “Hey Scout” brings me back")
        self.hide_btn.clicked.connect(self.hide_clicked)
        off_btn = icon_button(ICON_POWER, OFF_TIP)
        off_btn.clicked.connect(self.off_clicked)
        header.addWidget(self.voice_btn, alignment=Qt.AlignmentFlag.AlignTop)
        header.addWidget(off_btn, alignment=Qt.AlignmentFlag.AlignTop)
        header.addWidget(self.hide_btn, alignment=Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        # What you said.
        self.request_lbl = _label(16, TEXT, 600)
        self.request_lbl.setWordWrap(True)
        self.request_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.request_lbl)

        # What Scout did about it.
        self.steps_box = QWidget(self)
        self.steps_layout = QVBoxLayout(self.steps_box)
        self.steps_layout.setContentsMargins(0, 0, 0, 0)
        self.steps_layout.setSpacing(6)
        self._steps: list[tuple[QWidget, QLabel]] = []
        layout.addWidget(self.steps_box)

        # The answer.
        self.answer_box = QWidget(self)
        answer_layout = QVBoxLayout(self.answer_box)
        answer_layout.setContentsMargins(0, 0, 0, 0)
        answer_layout.setSpacing(4)
        self.answer_lbl = _label(15, TEXT)
        self.answer_lbl.setTextFormat(Qt.TextFormat.MarkdownText)
        self.answer_lbl.setWordWrap(True)
        self.answer_lbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.answer_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            "QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }"
            "QScrollBar:vertical { background: transparent; width: 8px; }"
            f"QScrollBar::handle:vertical {{ background: {LINE}; border-radius: 4px;"
            " min-height: 24px; }"
            "QScrollBar::add-line, QScrollBar::sub-line { height: 0; }"
        )
        self.scroll.setWidget(self.answer_lbl)
        answer_layout.addWidget(self.scroll)
        self.answer_actions = QWidget(self.answer_box)
        actions = QHBoxLayout(self.answer_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(2)
        self.copy_btn = icon_button(ICON_COPY, "Copy the answer", 28)
        self.copy_btn.clicked.connect(self._copy)
        read_btn = icon_button(ICON_SOUND, "Read the answer aloud", 28)
        read_btn.clicked.connect(lambda: self.read_requested.emit(self.answer))
        actions.addStretch(1)
        actions.addWidget(self.copy_btn)
        actions.addWidget(read_btn)
        answer_layout.addWidget(self.answer_actions)
        layout.addWidget(self.answer_box)

        # Before the first request: things that work, ready to click.
        self.examples_box = QWidget(self)
        examples = QVBoxLayout(self.examples_box)
        examples.setContentsMargins(0, 0, 0, 0)
        examples.setSpacing(6)
        for text in EXAMPLES:
            button = QPushButton(text)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setStyleSheet(
                f"QPushButton {{ background: {RAISED}; color: {TEXT}; border: 1px solid {RAISED};"
                f" border-radius: 10px; padding: 9px 12px; text-align: left;"
                f" font-family: {FONT}; font-size: 14px; }}"
                f"QPushButton:hover, QPushButton:focus {{ border-color: {BLUE}; }}"
            )
            button.clicked.connect(lambda _checked, t=text: self.example_chosen.emit(t))
            examples.addWidget(button)
        layout.addWidget(self.examples_box)

        # Input: always there, for when talking is not an option.
        self.input_frame = QFrame(self)
        self.input_frame.setObjectName("inputFrame")
        self.input_frame.setStyleSheet(
            f"QFrame#inputFrame {{ background: {RAISED}; border: 1px solid {LINE};"
            " border-radius: 12px; }"
        )
        row = QHBoxLayout(self.input_frame)
        row.setContentsMargins(12, 5, 5, 5)
        row.setSpacing(6)
        self.input_entry = QLineEdit()
        self.input_entry.setPlaceholderText("Say it, or type it here")
        self.input_entry.setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; color: {TEXT};"
            f" font-family: {FONT}; font-size: 15px; selection-background-color: {BLUE}; }}"
        )
        palette = self.input_entry.palette()
        palette.setColor(palette.ColorRole.PlaceholderText, QColor(MUTED))
        self.input_entry.setPalette(palette)
        self.input_entry.returnPressed.connect(self.submitted)
        self.input_entry.textChanged.connect(lambda _text: self._refresh_action())
        row.addWidget(self.input_entry, 1)
        self.action_btn = QPushButton()
        self.action_btn.setFixedSize(QSize(34, 34))
        self.action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.action_btn.clicked.connect(self._on_action)
        row.addWidget(self.action_btn)
        layout.addWidget(self.input_frame)

        self._refresh_action()
        self.clear_task()

    # -------------------------------------------------------------- status

    def set_state(self, state: str, title: str, hint: str) -> None:
        self.dial.state = state
        self.state_lbl.setText(title)
        self.hint_lbl.setText(hint)
        self._busy = state in ("thinking", "acting", "speaking")
        self._refresh_action()

    def set_voice(self, enabled: bool) -> None:
        tip = f"Read answers aloud: {'on' if enabled else 'off'}"
        self.voice_btn.setText(ICON_SOUND if enabled else ICON_MUTED)
        self.voice_btn.setToolTip(tip)
        self.voice_btn.setAccessibleName(tip)

    def _refresh_action(self) -> None:
        """One button, always the useful one: stop, send or talk."""
        if self._busy and not self.input_entry.text().strip():
            icon, tip, color = ICON_STOP, "Stop", RED
        elif self.input_entry.text().strip():
            icon, tip, color = ICON_SEND, "Send", BLUE
        else:
            icon, tip, color = ICON_MIC, "Talk to Scout", BLUE
        self.action_btn.setText(icon)
        self.action_btn.setToolTip(tip)
        self.action_btn.setAccessibleName(tip)
        self.action_btn.setStyleSheet(
            f"QPushButton {{ background: {color}; color: {INK}; border: 2px solid {color};"
            f" border-radius: 9px; font-family: {ICON_FONT}; font-size: 16px; }}"
            f"QPushButton:hover, QPushButton:focus {{ border-color: {TEXT}; }}"
        )

    def _on_action(self) -> None:
        if self.action_btn.text() == ICON_STOP:
            self.stop_clicked.emit()
        elif self.action_btn.text() == ICON_SEND:
            self.submitted.emit()
        else:
            self.mic_clicked.emit()

    # -------------------------------------------------------------- task

    def clear_task(self) -> None:
        """Back to the opening view with examples."""
        self.start_task("")
        self.examples_box.show()
        self.content_changed.emit()

    def start_task(self, request: str) -> None:
        while self._steps:
            self._drop_oldest_step()
        self.steps_box.hide()
        self.answer_box.hide()
        self.answer = ""
        self.answer_lbl.setText("")
        self.examples_box.hide()
        self.request_lbl.setText(request)
        self.request_lbl.setVisible(bool(request))
        self.content_changed.emit()

    def _drop_oldest_step(self) -> None:
        row, _mark = self._steps.pop(0)
        row.hide()  # deletion happens later; until then it would still be painted
        self.steps_layout.removeWidget(row)
        row.deleteLater()

    def add_step(self, text: str) -> None:
        row = QWidget(self.steps_box)
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(9)
        mark = QLabel(ICON_DOT)
        mark.setFixedWidth(16)
        mark.setStyleSheet(f"font-family: {ICON_FONT}; font-size: 13px; color: {BLUE};")
        label = _label(14, MUTED)
        label.setText(text)
        line.addWidget(mark)
        line.addWidget(label, 1)
        self.steps_layout.addWidget(row)
        self._steps.append((row, mark))
        while len(self._steps) > MAX_STEPS:
            self._drop_oldest_step()
        row.show()
        self.steps_box.show()
        self.steps_layout.activate()  # so the new row counts in this pass's height
        self.content_changed.emit()

    def finish_step(self, ok: bool) -> None:
        for _row, mark in self._steps:
            if mark.text() == ICON_DOT:
                mark.setText(ICON_CHECK if ok else ICON_FAIL)
                mark.setStyleSheet(
                    f"font-family: {ICON_FONT}; font-size: 13px; color: {GREEN if ok else RED};"
                )
                return

    def set_answer(self, text: str, *, error: bool = False, final: bool = True) -> None:
        self.answer = text.strip()
        # Models write light markdown; escaping "<" keeps any HTML in the text inert.
        self.answer_lbl.setText(self.answer.replace("<", "&lt;"))
        self.answer_lbl.setStyleSheet(
            f"background: transparent; font-family: {FONT}; font-size: 15px;"
            f" color: {RED if error else TEXT};"
        )
        margins = self.layout().contentsMargins()
        width = PANEL_WIDTH - margins.left() - margins.right()
        height = self.answer_lbl.heightForWidth(width) + 2
        self.scroll.setFixedHeight(min(MAX_ANSWER_HEIGHT, height))
        self.copy_btn.setText(ICON_COPY)
        self.answer_actions.setVisible(final and bool(text.strip()))
        self.answer_box.setVisible(bool(text.strip()))
        self.examples_box.hide()
        bar = self.scroll.verticalScrollBar()
        bar.setValue(0 if final else bar.maximum())
        self.content_changed.emit()

    def _copy(self) -> None:
        QApplication.clipboard().setText(self.answer)
        self.copy_btn.setText(ICON_CHECK)


class ScoutPill(QWidget):
    """The resting state: a small strip that shows Scout is there and what it is doing."""

    stop_clicked = pyqtSignal()
    hide_clicked = pyqtSignal()
    off_clicked = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(320, 52)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to open Scout")
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 6, 8, 6)
        row.setSpacing(10)
        self.dial = Dial(36, self)
        row.addWidget(self.dial)
        self.status_lbl = _label(14, TEXT, 600)
        self.status_lbl.setFont(QFont("Segoe UI"))
        row.addWidget(self.status_lbl, 1)
        self.stop_btn = icon_button(ICON_STOP, "Stop", 30)
        self.stop_btn.clicked.connect(self.stop_clicked)
        row.addWidget(self.stop_btn)
        off_btn = icon_button(ICON_POWER, OFF_TIP, 30)
        off_btn.clicked.connect(self.off_clicked)
        row.addWidget(off_btn)
        hide_btn = icon_button(ICON_HIDE, "Hide. “Hey Scout” brings me back", 30)
        hide_btn.clicked.connect(self.hide_clicked)
        row.addWidget(hide_btn)

    def set_state(self, state: str, text: str) -> None:
        self.dial.state = state
        metrics = self.status_lbl.fontMetrics()
        self.status_lbl.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, 150))
        self.stop_btn.setVisible(state in ("thinking", "acting", "speaking"))
