"""A sleek, professional always-on-top Scout overlay built with PyQt6.

Features:
- True 32-bit ARGB per-pixel alpha transparency with hardware anti-aliasing and Gaussian drop-shadows.
- Reference Image 2: Compact floating capsule pill (320x56) with semicircular ends,
  compass badge, live status typography, animated purple waveform bars, and close button.
- Reference Image 3: Expanded Assistant HUD with 4 framing reticles, holographic 3D glowing sphere,
  animated white flowing sine wave, and bottom dock (Keyboard, Glowing Mic, Capabilities).
- Reference Image 1: Capabilities Orbit view with concentric orbital rings, central compass disc,
  and 5 capability squircle tiles (Files, Desktop, Web, Apps, System).
- Executive Summary Card: Properly shaped floating card with anti-aliased rounded corners,
  tool chips, formatted typography, copy-to-clipboard, and quick-action chips.
- Mobile-Assistant Wake: Saying "Hey Scout" or pressing Ctrl+Alt+S immediately brings the HUD
  to the foreground on top of all windows and begins voice interaction.
- Smooth asynchronous QThread agent execution with zero UI lag or freezing.
"""

from __future__ import annotations

import contextlib
import ctypes
import getpass
import json
import logging
import os
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from PyQt6.QtCore import (
    QEvent,
    QLockFile,
    QObject,
    QPoint,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QIcon,
)
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QMenu,
    QMessageBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from scout.agent import Agent, AgentCancelled, AgentHooks
from scout.agent.prompt import IGNORED, is_ignored
from scout.config import Settings
from scout.control import EMERGENCY_STOP
from scout.desktop.character import ScoutCompanionWindow
from scout.desktop.panel import (
    FONT,
    HIDDEN_TOOLS,
    INK,
    LINE,
    RAISED,
    TEXT,
    ScoutPanel,
    ScoutPill,
    describe_step,
)
from scout.providers import (
    AssistantTurn,
    ProviderError,
    Turn,
    UserTurn,
    create_provider,
)
from scout.providers.groq import NoSpeechError
from scout.security.policy import ApprovalDecision, ApprovalRequest
from scout.tools import build_registry
from scout.tools.reminders import next_due
from scout.voice import (
    SAMPLERATE,
    GlobalHotkeyListener,
    Recording,
    VoiceError,
    WakeWordListener,
    clean_transcript,
    encode_wav,
    is_goodbye,
    is_hallucination,
    is_power_off,
    is_stop,
    mic_device,
    record_wav,
    strip_wake,
    yes_or_no,
)
from scout.voice.service import (
    speak_reply,
    stop_speaking,
    transcribe_recording,
    transcription_provider,
)

# Conversation mode: back to wake-word only after this long with nothing to do.
CONVERSATION_IDLE_MS = 30_000
# Ignore speech this soon after Scout stops talking: it is its own echo.
ECHO_GUARD_SECONDS = 1.5
# Tasks said while Scout is busy wait in order, up to this many.
MAX_QUEUED_TASKS = 5
SHADOW = 18  # transparent margin around the card for its drop shadow

logger = logging.getLogger("scout.overlay")

ASSETS_DIR = Path(__file__).resolve().parent
ICON_PNG_PATH = ASSETS_DIR / "scout_icon.png"
ICO_PATH = ASSETS_DIR / "scout_icon.ico"


def raise_window(win_id: int) -> None:
    """Show a window above everything without taking the keyboard focus.

    Scout types into whatever the user had focused, so it must not steal focus
    when it merely appears.
    """
    if os.name != "nt":
        return
    with contextlib.suppress(Exception):
        # HWND_TOPMOST; NOSIZE | NOMOVE | NOACTIVATE | SHOWWINDOW
        ctypes.windll.user32.SetWindowPos(win_id, -1, 0, 0, 0, 0, 0x1 | 0x2 | 0x10 | 0x40)


def force_foreground_window(win_id: int) -> None:
    """Force window to the absolute front on Windows regardless of focus lock."""
    if os.name != "nt":
        return
    with contextlib.suppress(Exception):
        user32 = ctypes.windll.user32
        user32.ShowWindow(win_id, 9)  # SW_RESTORE
        user32.SetWindowPos(
            win_id, -1, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0040
        )  # HWND_TOPMOST | SWP_SHOWWINDOW
        user32.BringWindowToTop(win_id)
        user32.SetForegroundWindow(win_id)


# ----------------------------------------------------------------------
# 3. Asynchronous Agent Worker Thread
# ----------------------------------------------------------------------


class AgentWorker(QThread):
    """Executes agent runs in a dedicated background thread with zero UI blocking."""

    sig_status = pyqtSignal(str, str)  # (state, detail)
    sig_finished = pyqtSignal(str, str, float, list)  # (title, text, duration_s, tools)
    sig_error = pyqtSignal(str, str)  # (title, error_message)
    sig_cancelled = pyqtSignal(str)  # (message)

    def __init__(self, agent: Agent, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.agent = agent
        self.request_text = ""
        self.history: list[Turn] = []

    def set_request(self, text: str, history: list[Turn]) -> None:
        self.request_text = text
        self.history = history

    def run(self) -> None:
        self.sig_status.emit("thinking", "")
        try:
            result = self.agent.run(self.request_text, history=self.history)
            tool_names = [step.tool for step in result.steps if step.ok]
            title = f"Scout · {result.duration_ms / 1000:.1f}s"
            if tool_names:
                title += f" · {', '.join(tool_names[:2])}"
            self.sig_finished.emit(title, result.text, result.duration_ms / 1000.0, tool_names)
        except AgentCancelled:
            self.sig_cancelled.emit("Stopped before the task finished.")
        except ProviderError as exc:
            self.sig_error.emit("Scout Provider Error", str(exc))
        except Exception as exc:
            self.sig_error.emit("Execution Error", str(exc))


class OverlayApprover(QObject):
    """Approval dialog bridge between the agent worker and the GUI thread.

    `approve()` runs on the agent's worker thread. It emits a request that is
    delivered to the overlay window on the GUI thread and waits for the answer.
    Without an answer (window closed, timeout, stop) the call is denied.
    """

    requested = pyqtSignal(object)
    withdrawn = pyqtSignal()  # stopped or hidden: the open question must close

    def __init__(self, parent: QObject | None = None, *, timeout: float = 120.0) -> None:
        super().__init__(parent)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._answered = threading.Event()
        self._decision = ApprovalDecision.DENY

    def approve(self, request: ApprovalRequest) -> ApprovalDecision:
        with self._lock:
            self._decision = ApprovalDecision.DENY
        self._answered.clear()
        self.requested.emit(request)
        if not self._answered.wait(self.timeout):
            return ApprovalDecision.DENY
        with self._lock:
            return self._decision

    def resolve(self, decision: ApprovalDecision) -> None:
        with self._lock:
            self._decision = decision
        self._answered.set()

    @property
    def answered(self) -> bool:
        return self._answered.is_set()

    def cancel_pending(self) -> None:
        self.resolve(ApprovalDecision.DENY)
        self.withdrawn.emit()


# ----------------------------------------------------------------------
# 4. Main Scout Overlay Application Window
# ----------------------------------------------------------------------


class ScoutOverlayWindow(QWidget):
    """Master Scout Overlay with 4 reference views, wake-word pop-up, and flawless edges."""

    sig_agent_chunk = pyqtSignal(str)
    sig_proactive = pyqtSignal(str, str)
    sig_wake = pyqtSignal()
    # Background threads must never touch widgets directly. These queued
    # signals are the only path from the voice worker / agent hooks to the UI.
    sig_ui_state = pyqtSignal(str, str)
    sig_ui_error = pyqtSignal(str, str)
    sig_agent_request = pyqtSignal(str, int)
    sig_speech_done = pyqtSignal(int)
    sig_mic_level = pyqtSignal(float)
    sig_utterance = pyqtSignal(str)
    sig_answer = pyqtSignal(str, int)  # speech that began while question N was open
    sig_step = pyqtSignal(str)
    sig_step_done = pyqtSignal(bool)

    def __init__(
        self,
        settings: Settings,
        *,
        opacity: float | None = None,
        auto_listen: bool = False,
        enable_wake_word: bool = True,
        enable_hotkey: bool = True,
        enable_companion: bool = True,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.label = settings.overlay_label.capitalize() if settings.overlay_label else "Scout"
        self.opacity = 0.98 if opacity is None else opacity

        # Translucent Frameless Window setup
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowOpacity(self.opacity)

        # State
        self.view_mode = "compact"  # compact, expanded, drawer (expanded with the input focused)
        self.state = "idle"  # idle, listening, thinking, acting, success, error, cancelled
        self.active_tool = ""
        # The on/off switch. Kept on disk, so "off" survives restarts and sign-ins.
        self.listening_on = not self._off_file().exists()
        self.history: list[Turn] = []
        self._drag_pos = QPoint()
        self._dragged = False
        self._stream_buffer = ""
        # Incremented by Stop so voice work started before the stop is discarded.
        self._stop_epoch = 0
        # Invalidates a late TTS completion when a newer run or stop happens.
        self._speech_epoch = 0
        self._record_cancel: threading.Event | None = None
        self._command_history: list[str] = []
        self._history_index = -1

        # Approver & Agent: confirmations are shown in the overlay by default.
        self.approver = OverlayApprover(self)
        self.approver.requested.connect(
            self._on_approval_requested, Qt.ConnectionType.QueuedConnection
        )
        self.approver.withdrawn.connect(self._close_approval)
        self.provider = create_provider(settings)
        self.agent = Agent(
            provider=self.provider,
            registry=build_registry(),
            settings=settings,
            hooks=AgentHooks(
                on_model_call=lambda _step: self.sig_ui_state.emit("thinking", ""),
                on_tool_start=self._on_tool_start,
                on_tool_result=self._on_tool_result,
                on_model_chunk=self.sig_agent_chunk.emit,
            ),
            approver=self.approver,
        )
        self.sig_agent_chunk.connect(self._on_agent_chunk, Qt.ConnectionType.QueuedConnection)
        self.sig_ui_state.connect(self._set_state, Qt.ConnectionType.QueuedConnection)
        self.sig_step.connect(
            lambda text: self.panel.add_step(text), Qt.ConnectionType.QueuedConnection
        )
        self.sig_step_done.connect(
            lambda ok: self.panel.finish_step(ok), Qt.ConnectionType.QueuedConnection
        )
        self.sig_ui_error.connect(self._on_worker_error, Qt.ConnectionType.QueuedConnection)
        self.sig_agent_request.connect(self._on_voice_request, Qt.ConnectionType.QueuedConnection)
        self.sig_speech_done.connect(self._on_speech_done, Qt.ConnectionType.QueuedConnection)
        self.sig_mic_level.connect(self._on_mic_level, Qt.ConnectionType.QueuedConnection)

        # Agent background worker thread
        self.worker = AgentWorker(self.agent, self)
        self.worker.sig_status.connect(self._set_state)
        self.worker.sig_finished.connect(self._on_worker_finished)
        self.worker.sig_error.connect(self._on_worker_error)
        self.worker.sig_cancelled.connect(self._on_worker_cancelled)

        # Desktop character. It only listens to state changes; if it fails the
        # assistant keeps working.
        self.companion: ScoutCompanionWindow | None = None
        if enable_companion:
            with contextlib.suppress(Exception):
                self.companion = ScoutCompanionWindow(settings.data_dir)
                self.companion.set_voiceover_enabled(bool(settings.speak_replies))
                self.companion.summon_requested.connect(self.wake_and_listen)
                self.companion.quit_requested.connect(self.close)
                self.companion.stop_requested.connect(self.emergency_stop)
                self.companion.type_requested.connect(self._open_type_drawer)
                self.companion.voiceover_toggled.connect(self.toggle_speak_replies)
                self.companion.off_requested.connect(lambda: self.set_listening(False))

        # Returns transient success/error states to rest without disturbing a new run.
        self._settle_timer = QTimer(self)
        self._settle_timer.setSingleShot(True)
        self._settle_timer.timeout.connect(lambda: self._set_state("idle", ""))

        # Build UI Structure
        self._build_ui()

        # Animation timer (60 FPS)
        self.anim_timer = QTimer(self)
        self.anim_timer.timeout.connect(self._on_anim_frame)
        self.anim_timer.start(16)

        # System Tray setup
        self._setup_tray()

        # Position window
        self._place_window()

        self.sig_wake.connect(self._do_wake_and_listen, Qt.ConnectionType.QueuedConnection)

        # Conversation mode: after the wake phrase the mic stays open and every
        # sentence is a task; tasks said while Scout works wait in a queue.
        self._conversation = False
        self._task_queue: list[str] = []
        self._approval_open = False
        self._approval_box: QMessageBox | None = None
        self._approval_id = 0
        self._approval_since = 0.0
        self._wake_warned = False
        self._speech_quiet_at = 0.0
        self._conv_timer = QTimer(self)
        self._conv_timer.setSingleShot(True)
        self._conv_timer.timeout.connect(self._on_conversation_idle)
        self.sig_answer.connect(self._on_spoken_answer, Qt.ConnectionType.QueuedConnection)
        self.sig_utterance.connect(self._on_utterance_text, Qt.ConnectionType.QueuedConnection)

        # Background Listeners (Wake Word & Hotkey)
        self.hotkey_listener: GlobalHotkeyListener | None = None
        self.wake_listener: WakeWordListener | None = None
        if enable_hotkey:
            with contextlib.suppress(Exception):
                self.hotkey_listener = GlobalHotkeyListener(self.wake_and_listen)
                self.hotkey_listener.start()
        if enable_wake_word:
            with contextlib.suppress(Exception):
                self.wake_listener = WakeWordListener(
                    self.wake_and_listen,
                    provider=transcription_provider(self.settings, self.provider),
                    wake_words=tuple(self.settings.wake_words),
                    min_confidence=self.settings.wake_min_confidence,
                    is_busy=lambda: self.state == "speaking",
                    local_only=not self.settings.wake_cloud_fallback,
                    device=mic_device(self.settings.mic_device),
                    silence_seconds=self.settings.voice_silence_seconds,
                )
                if self.listening_on:
                    self.wake_listener.start()
        # Say plainly whether the wake phrase can work; recheck once the mic has opened.
        self._report_wake_status()
        self._wake_status_timer = QTimer(self)
        self._wake_status_timer.setSingleShot(True)
        self._wake_status_timer.timeout.connect(self._report_wake_status)
        self._wake_status_timer.start(4000)

        # Reminders ring even while Scout is off or hidden; off only closes the mic.
        self._ringing: dict[int, list] = {}  # id -> [message box, beeps left]
        self._reminder_timer = QTimer(self)
        self._reminder_timer.timeout.connect(self._check_reminders)
        self._reminder_timer.start(2000)

        # Opt-in proactive monitor. It samples on its own daemon thread and
        # reports through a queued signal, so screen OCR never blocks the UI.
        self.monitor = None
        if settings.monitor_enabled and settings.monitor_keywords:
            with contextlib.suppress(Exception):
                from scout.monitor import BackgroundMonitor

                self.sig_proactive.connect(
                    self._on_proactive_alert, Qt.ConnectionType.QueuedConnection
                )
                self.monitor = BackgroundMonitor.from_settings(settings)
                self.monitor.start(lambda alert: self.sig_proactive.emit(alert.title, alert.text))

        if auto_listen:
            QTimer.singleShot(400, self.wake_and_listen)

    # ------------------------------------------------------------------ UI Layout

    def _build_ui(self) -> None:
        # The margin leaves room for the drop shadow.
        self.master_layout = QVBoxLayout(self)
        self.master_layout.setContentsMargins(SHADOW, SHADOW, SHADOW, SHADOW)
        self.card = QFrame(self)
        self.card.setObjectName("scoutCard")
        self.card.setStyleSheet(
            f"QFrame#scoutCard {{ background: {INK}; border: 1px solid {LINE};"
            " border-radius: 18px; }"
        )
        shadow = QGraphicsDropShadowEffect(self.card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 120))
        self.card.setGraphicsEffect(shadow)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(0, 0, 0, 0)

        self.pill = ScoutPill(self.card)
        self.pill.stop_clicked.connect(self.emergency_stop)
        self.pill.hide_clicked.connect(self.dismiss)
        self.pill.off_clicked.connect(lambda: self.set_listening(False))
        self.status_lbl = self.pill.status_lbl
        card_layout.addWidget(self.pill)

        self.panel = ScoutPanel(self.card)
        self.panel.hide()
        self.panel.submitted.connect(self._on_entry_submit)
        self.panel.example_chosen.connect(lambda text: self._start_agent_request(text, typed=True))
        self.panel.mic_clicked.connect(self.start_voice)
        self.panel.stop_clicked.connect(self.emergency_stop)
        self.panel.hide_clicked.connect(self.dismiss)
        self.panel.off_clicked.connect(lambda: self.set_listening(False))
        self.panel.voice_toggled.connect(self.toggle_speak_replies)
        self.panel.read_requested.connect(self._speak_text)
        self.panel.content_changed.connect(self._fit)
        self.panel.set_voice(bool(self.settings.speak_replies))
        self.input_entry = self.panel.input_entry
        self.input_entry.installEventFilter(self)
        card_layout.addWidget(self.panel)

        self.master_layout.addWidget(self.card)
        self._set_state("idle", "")

    # ------------------------------------------------------------------ View Mode Transitions

    def set_view_mode(self, mode: str) -> None:
        """Switch between the compact pill and the panel ("drawer" also focuses the input)."""
        self.view_mode = mode
        self.pill.setVisible(mode == "compact")
        self.panel.setVisible(mode != "compact")
        self._fit()
        if mode == "drawer":
            self.input_entry.setFocus()

    def _fit(self) -> None:
        """Size the window to its content, growing away from the nearest screen edge."""
        content = self.pill if self.view_mode == "compact" else self.panel
        content.ensurePolished()
        content.layout().activate()
        width = content.width()
        height = (
            content.height()
            if self.view_mode == "compact"
            else max(
                content.layout().heightForWidth(width), content.layout().minimumSize().height()
            )
        )
        old = self.geometry()
        area = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        self.setFixedSize(width + 2 * SHADOW + 2, height + 2 * SHADOW + 2)
        x, y = old.x(), old.y()
        if old.center().x() > area.center().x():
            x = old.right() + 1 - self.width()
        if old.center().y() > area.center().y():
            y = old.bottom() + 1 - self.height()
        x = max(area.left(), min(x, area.right() + 1 - self.width()))
        y = max(area.top(), min(y, area.bottom() + 1 - self.height()))
        self.move(x, y)

    def _toggle_expand(self) -> None:
        self.set_view_mode("expanded" if self.view_mode == "compact" else "compact")

    def dismiss(self) -> None:
        """Hide to the tray. The wake phrase keeps listening; only Quit ends Scout."""
        self.approver.cancel_pending()  # an open question counts as "no"
        self._end_conversation()
        self.hide()
        if self.companion is not None:
            self.companion.hide()

    def _off_file(self) -> Path:
        return self.settings.data_dir / "listening.off"

    def set_listening(self, on: bool) -> None:
        """The on/off switch. Off stops the current task, hides Scout and frees the mic."""
        self.listening_on = on
        with contextlib.suppress(OSError):
            if on:
                self._off_file().unlink(missing_ok=True)
            else:
                self._off_file().touch()
        if not on:
            self.emergency_stop()
            self.dismiss()
        if self.wake_listener is not None:
            (self.wake_listener.start if on else self.wake_listener.stop)()
        self._report_wake_status()
        tray = getattr(self, "tray", None)
        if tray is not None and not on:
            tray.showMessage(
                "Scout is off",
                "The microphone is off. Click this icon or press Ctrl+Alt+S to turn Scout on.",
            )

    def _handle_close_command(self, text: str) -> bool:
        """ "Turn off" and "close" are for Scout itself, never a task for the model."""
        if is_power_off(text):
            self.set_listening(False)
        elif is_goodbye(text):
            self.dismiss()
        else:
            return False
        return True

    def _toggle_companion(self) -> None:
        if self.companion is None:
            return
        if self.companion.isVisible():
            self.companion.hide()
        else:
            self.companion.show()
            self.companion.raise_()

    # ------------------------------------------------------------------ Pop-Up On Wake & Hotkey

    def wake_and_listen(self) -> None:
        """Summon Scout prominently to the front and begin active voice listening.

        Called from the wake-word and hotkey threads. QTimer.singleShot never
        fires from a thread without a Qt event loop, so go through a queued
        signal, which Qt delivers on the GUI thread.
        """
        self.sig_wake.emit()

    def _do_wake_and_listen(self) -> None:
        if not self.worker.isRunning() and not self._conversation:
            self.panel.clear_task()  # a fresh start, not the previous answer
        self.set_view_mode("expanded")
        self.show()
        raise_window(int(self.winId()))
        if self.companion is not None:
            self.companion.show()
        self.start_voice()

    def _open_type_drawer(self) -> None:
        self.show()
        force_foreground_window(int(self.winId()))
        self.set_view_mode("drawer")

    def toggle_speak_replies(self) -> None:
        """Toggle spoken voiceover replies on or off without restarting Scout."""
        enabled = not bool(getattr(self.settings, "speak_replies", False))
        self.settings = self.settings.model_copy(update={"speak_replies": enabled})
        if not enabled:
            self._stop_active_speech()
        self.panel.set_voice(enabled)
        if self.companion is not None:
            self.companion.set_voiceover_enabled(enabled)
        self.panel.hint_lbl.setText(f"Answers read aloud: {'on' if enabled else 'off'}")

    def _stop_active_speech(self) -> None:
        self._speech_epoch += 1
        with contextlib.suppress(Exception):
            stop_speaking()

    def _speak_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or cleaned == "(no response)":
            return
        self._stop_active_speech()
        self._settle_timer.stop()
        self._set_state("speaking", "")
        epoch = self._speech_epoch
        threading.Thread(
            target=self._speak_worker,
            args=(cleaned, epoch),
            daemon=True,
        ).start()

    def _on_mic_level(self, level: float) -> None:
        if self.state == "listening":
            self.panel.dial.set_level(level)
            self.pill.dial.set_level(level)
            if self.companion is not None:
                self.companion.set_mic_level(level)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is getattr(self, "input_entry", None) and event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Up and self._command_history:
                if self._history_index == -1:
                    self._history_index = len(self._command_history) - 1
                elif self._history_index > 0:
                    self._history_index -= 1
                self.input_entry.setText(self._command_history[self._history_index])
                return True
            if key == Qt.Key.Key_Down and self._command_history:
                if self._history_index == -1:
                    return False
                if self._history_index < len(self._command_history) - 1:
                    self._history_index += 1
                    self.input_entry.setText(self._command_history[self._history_index])
                else:
                    self._history_index = -1
                    self.input_entry.clear()
                return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------------ Voice & Execution

    def start_voice(self) -> None:
        """Start microphone recording and pass to agent (interrupts active speech)."""
        if not self.listening_on:  # only a click or the hotkey gets here while off
            self.set_listening(True)
        if self.wake_listener and self.wake_listener.continuous:
            # One always-open mic: no recorder to switch on and off per request.
            if self.state == "speaking":
                self._stop_active_speech()
            self._begin_conversation()
            return
        if self.worker.isRunning():
            return
        if self.state == "speaking":
            # Allow seamless barge-in: silence Scout before recording the user.
            self._stop_active_speech()
        self._settle_timer.stop()
        if self.wake_listener:
            self.wake_listener.pause()
        if self._record_cancel is not None:
            self._record_cancel.set()
        cancel_event = threading.Event()
        self._record_cancel = cancel_event
        self._set_state("listening", "")
        epoch = self._stop_epoch
        threading.Thread(
            target=self._voice_record_worker,
            args=(epoch, cancel_event),
            daemon=True,
        ).start()

    def _report_wake_status(self) -> None:
        listener = self.wake_listener
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(self, "_tray_icon"):
            off_look = QIcon(self._tray_icon.pixmap(32, 32, QIcon.Mode.Disabled))
            tray.setIcon(self._tray_icon if self.listening_on else off_look)
        if not self.listening_on:
            logger.info("Scout is off; the microphone is closed")
            if tray is not None:
                tray.setToolTip("Scout is off · click to turn on")
            return
        status = listener.status if listener else "Wake word off · hotkey Ctrl+Alt+S"
        logger.info("%s", status)
        if tray is not None:
            tray.setToolTip(f"Scout · {status}")
        if listener is not None and not listener.available and not self._wake_warned:
            self._wake_warned = True
            self.panel.hint_lbl.setText(status)
            self.status_lbl.setText("Wake word is off")
            if tray is not None:
                tray.showMessage("Scout can't hear its wake word", status)

    def _begin_conversation(self) -> None:
        if self.wake_listener is None:
            return
        self._conversation = True
        self.wake_listener.start_conversation(self._on_utterance_audio, self.sig_mic_level.emit)
        self._conv_timer.start(CONVERSATION_IDLE_MS)
        if not self.worker.isRunning() and self.state != "speaking":
            self._settle_timer.stop()
            self._set_state("listening", "")

    def _end_conversation(self) -> None:
        """Back to waiting for the wake phrase; the mic stream stays open for it."""
        self._conversation = False
        self._conv_timer.stop()
        self._task_queue.clear()
        if self.wake_listener:
            self.wake_listener.end_conversation()
        if not self.worker.isRunning():
            self._set_state("idle", "")
        self.set_view_mode("compact")

    def _on_conversation_idle(self) -> None:
        busy = self.worker.isRunning() or self.state == "speaking" or self._task_queue
        if busy or self.underMouse() or self.input_entry.text():
            self._conv_timer.start(CONVERSATION_IDLE_MS)
            return
        self._end_conversation()

    def _on_utterance_audio(self, pcm: bytes) -> None:
        """A sentence from the always-open mic (detector thread)."""
        if self.state == "speaking" or time.monotonic() < self._speech_quiet_at:
            return  # Scout's own voice coming back through the speakers
        began = time.monotonic() - len(pcm) / (SAMPLERATE * 2)
        # Words said before the question appeared must never answer it.
        question = self._approval_id if self._approval_open and began >= self._approval_since else 0
        threading.Thread(
            target=self._transcribe_utterance, args=(pcm, question), daemon=True
        ).start()

    def _transcribe_utterance(self, pcm: bytes, question: int = 0) -> None:
        try:
            recording = Recording(wav=encode_wav(pcm), duration=len(pcm) / (SAMPLERATE * 2))
            text = clean_transcript(transcribe_recording(self.settings, self.provider, recording))
        except NoSpeechError:
            return
        except Exception as exc:
            logger.warning("utterance transcription failed: %s", exc)
            self.sig_ui_error.emit("I could not hear that", str(exc))
            return
        text = strip_wake(text)
        if text and question and yes_or_no(text) is not None:
            self.sig_answer.emit(text, question)
        elif text and not is_hallucination(text):
            self.sig_utterance.emit(text)

    def _on_spoken_answer(self, text: str, question: int) -> None:
        box = self._approval_box
        if box is None or question != self._approval_id:
            return  # that question is already closed
        logger.info("approval answered by voice: %s", text)
        role = QMessageBox.ButtonRole
        wanted = role.AcceptRole if yes_or_no(text) else role.RejectRole
        next(b for b in box.buttons() if box.buttonRole(b) == wanted).click()

    def _close_approval(self) -> None:
        if self._approval_box is not None:
            self._approval_box.reject()

    def _on_utterance_text(self, text: str) -> None:
        if not self._conversation:
            return
        busy = self.worker.isRunning()
        if self._handle_close_command(text):
            return
        if is_stop(text):
            self._task_queue.clear()
            if busy:
                self.emergency_stop()
            self._show_queue()
            return
        if self._approval_open:
            return  # only a clear yes or no counts while a question is open
        if busy:
            if len(self._task_queue) >= MAX_QUEUED_TASKS:
                self.panel.hint_lbl.setText(f"Queue is full. Not added: “{text}”")
                return
            self._task_queue.append(text)
            self._show_queue()
            return
        self._start_agent_request(text)

    def _show_queue(self) -> None:
        self._set_state(self.state, self.active_tool)

    def _on_tool_start(self, call) -> None:  # noqa: ANN001 - agent thread
        if call.name not in HIDDEN_TOOLS:
            label = describe_step(call.name, call.arguments)
            self.sig_step.emit(label)
            self.sig_ui_state.emit("acting", label)

    def _on_tool_result(self, call, result) -> None:  # noqa: ANN001 - agent thread
        if call.name not in HIDDEN_TOOLS:
            self.sig_step_done.emit(bool(result.ok))

    def _start_next_queued(self) -> None:
        if not self._task_queue:
            return
        if self.worker.isRunning():  # the finished thread may still be winding down
            QTimer.singleShot(200, self._start_next_queued)
            return
        text = self._task_queue.pop(0)
        self._start_agent_request(text)

    def _voice_record_worker(self, epoch: int, cancel_event: threading.Event | None = None) -> None:
        try:
            recording = record_wav(
                max_seconds=self.settings.voice_max_seconds,
                silence_seconds=self.settings.voice_silence_seconds,
                cancel_event=cancel_event,
                on_level=self.sig_mic_level.emit,
                device=mic_device(self.settings.mic_device),
            )
            if epoch != self._stop_epoch:
                return
            if recording is None:
                self.sig_ui_state.emit("idle", "")
                if self.wake_listener:
                    self.wake_listener.resume()
                return

            self.sig_ui_state.emit("thinking", "")
            text = clean_transcript(transcribe_recording(self.settings, self.provider, recording))
            if epoch != self._stop_epoch:
                return
            if not text or is_stop(text):
                # Noise or "never mind": nothing to do, go back to waiting.
                self.sig_ui_state.emit("idle", "")
                if self.wake_listener:
                    self.wake_listener.resume()
                return
            self.sig_agent_request.emit(text, epoch)
        except NoSpeechError:  # only noise: nothing went wrong
            if epoch == self._stop_epoch:
                self.sig_ui_state.emit("idle", "")
                if self.wake_listener:
                    self.wake_listener.resume()
        except VoiceError as exc:
            if epoch == self._stop_epoch:
                self.sig_ui_error.emit("Voice Error", str(exc))
        except ProviderError as exc:
            if epoch == self._stop_epoch:
                self.sig_ui_error.emit("Transcription Error", str(exc))
        except Exception as exc:
            if epoch == self._stop_epoch:
                self.sig_ui_error.emit("Error", str(exc))

    def _on_entry_submit(self) -> None:
        query = self.input_entry.text().strip()
        if not query:
            return
        if self.worker.isRunning():
            # Keep the text in the box instead of silently dropping it while a
            # previous run is still working.
            self.panel.hint_lbl.setText("Still working. Press Enter again when it is done.")
            return
        if not self._command_history or self._command_history[-1] != query:
            self._command_history.append(query)
            self._command_history = self._command_history[-25:]
        self._history_index = -1
        self.input_entry.clear()
        self._start_agent_request(query, typed=True)

    def _on_voice_request(self, text: str, epoch: int) -> None:
        """Accept a transcribed request only if Stop has not intervened."""
        if epoch != self._stop_epoch:
            return
        self._start_agent_request(text)

    def _start_agent_request(self, text: str, *, typed: bool = False) -> None:
        if self.worker.isRunning():
            return
        if self._handle_close_command(text):  # typed, or said without an open conversation
            return
        # A new request outranks any sentence still being spoken.
        self._speech_epoch += 1
        self._settle_timer.stop()
        self._stream_buffer = ""
        if self.wake_listener:
            self.wake_listener.pause()
        self.panel.start_task(text)
        if self.view_mode == "compact":
            self.set_view_mode("expanded")
        self._set_state("thinking", "")
        # Only speech can be overheard; what is typed is always meant for Scout.
        self.agent.open_microphone = not typed
        self.worker.set_request(text, self.history)
        self.worker.start()

    def _on_agent_chunk(self, text: str) -> None:
        """Render streamed model text in the HUD without stealing focus."""
        if not text:
            return
        self._stream_buffer = (self._stream_buffer + text)[-4000:]
        if not IGNORED.startswith(self._stream_buffer.strip()[: len(IGNORED)].lower()):
            self.panel.set_answer(self._stream_buffer, final=False)

    # ------------------------------------------------------------------ Approvals & Emergency Stop

    def _on_approval_requested(self, request: ApprovalRequest) -> None:
        # Stop may have dismissed the request before the queued signal arrived.
        if self.approver.answered:
            return
        decision = ApprovalDecision.DENY
        before = ctypes.windll.user32.GetForegroundWindow() if os.name == "nt" else 0
        listener = self.wake_listener
        # A typed task has no open microphone: listen for the answer only.
        borrow_mic = bool(
            listener and listener.continuous and self.listening_on and not self._conversation
        )
        try:
            self.show()
            self.raise_()
            force_foreground_window(int(self.winId()))
            self._approval_id += 1
            self._approval_since = time.monotonic()
            self._approval_open = True
            if listener:
                listener.expect_answer(True)
            if borrow_mic:
                self._conversation = True
                listener.start_conversation(self._on_utterance_audio, self.sig_mic_level.emit)
            decision = self._ask_for_approval(request)
        except Exception:
            decision = ApprovalDecision.DENY
        finally:
            self._approval_open = False
            if listener:
                listener.expect_answer(False)
            if borrow_mic and self._conversation:
                self._conversation = False
                listener.end_conversation()
            if before and before != int(self.winId()):
                # Approved typing must land in the user's window, not in Scout's.
                ctypes.windll.user32.SetForegroundWindow(before)
            self.approver.resolve(decision)

    def _ask_for_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        arguments = "\n".join(f"{key}: {value}" for key, value in request.arguments.items())
        if len(arguments) > 900:
            arguments = arguments[:899] + "…"
        box = QMessageBox(self)
        box.setWindowTitle("Scout needs your OK")
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)  # arguments may contain markup
        spoken = self._conversation and self.wake_listener and self.wake_listener.continuous
        box.setText(
            f"{describe_step(request.tool, request.arguments)}. Is that OK?\n\n{arguments}\n\n"
            + ("Say “yes” or “no”, or click." if spoken else "Click Yes or No.")
        )
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        role = QMessageBox.ButtonRole
        yes = box.addButton("Yes", role.AcceptRole)
        session = None
        if not request.is_high_risk:
            session = box.addButton("Yes, for this session", role.ActionRole)
        no = box.addButton("No", role.RejectRole)
        stop = box.addButton("Stop Scout", role.DestructiveRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        timeout = QTimer(box)  # approve() has given up by then; a late Yes must not linger
        timeout.setSingleShot(True)
        timeout.timeout.connect(box.reject)
        timeout.start(int(self.approver.timeout * 1000))
        self._approval_box = box
        try:
            box.exec()
        finally:
            self._approval_box = None
            timeout.stop()
        if self.approver.answered:  # stopped or hidden meanwhile
            return ApprovalDecision.DENY

        clicked = box.clickedButton()
        if clicked is yes:
            return ApprovalDecision.ALLOW_ONCE
        if session is not None and clicked is session:
            return ApprovalDecision.ALLOW_SESSION
        if clicked is stop:
            EMERGENCY_STOP.stop_all()
        return ApprovalDecision.DENY

    def emergency_stop(self) -> None:
        """Cancel the active run, stop voiceover, dismiss approvals and discard pending voice."""
        self._stop_epoch += 1
        record_cancel = getattr(self, "_record_cancel", None)
        if record_cancel is not None:
            record_cancel.set()
        stop_speech_fn = getattr(self, "_stop_active_speech", None)
        if stop_speech_fn is not None:
            stop_speech_fn()
        else:
            self._speech_epoch += 1
            with contextlib.suppress(Exception):
                stop_speaking()
        EMERGENCY_STOP.stop_all()
        self.approver.cancel_pending()
        if hasattr(self, "_task_queue"):
            self._task_queue.clear()
        running = self.worker.isRunning()
        self._set_state("cancelled", "")
        if running:
            self.status_lbl.setText("Stopping…")
            self.panel.state_lbl.setText("Stopping…")
        else:
            self._settle_timer.start(1800)
            if self.wake_listener:
                self.wake_listener.resume()

    def _on_worker_cancelled(self, message: str) -> None:
        self._stream_buffer = ""
        self._set_state("cancelled", "")
        self._settle_timer.start(2200)
        if self.wake_listener:
            self.wake_listener.resume()
        self.panel.set_answer(message or "Stopped before the task finished.")

    def _on_worker_finished(
        self, title: str, text: str, duration_s: float, tools: list[str]
    ) -> None:
        self._stream_buffer = ""
        if self.wake_listener:
            self.wake_listener.resume()

        if is_ignored(text):
            # Overheard, not a request. The listening window is not extended, so a
            # video playing nearby cannot keep the conversation open.
            self.panel.clear_task()
            self._set_state("idle", "")
            self._start_next_queued()
            return

        # Update history
        self.history.append(UserTurn(text=self.worker.request_text))
        self.history.append(AssistantTurn(text=text))
        self.history = self.history[-40:]

        self.panel.set_answer(text or "Done.")
        self._conv_timer.start(CONVERSATION_IDLE_MS)  # time for a follow-up, then fold away

        if self.settings.speak_replies and text.strip():
            # Keep the character in its speaking animation until playback ends.
            self._settle_timer.stop()
            self._set_state("speaking", "")
            self._speech_epoch += 1
            epoch = self._speech_epoch
            threading.Thread(
                target=self._speak_worker,
                args=(text, epoch),
                daemon=True,
            ).start()
        else:
            self._set_state("success", "")
            self._settle_timer.start(2200)
        self._start_next_queued()

    def _speak_worker(self, text: str, epoch: int) -> None:
        """Synthesize off the GUI thread, then hand control back by signal."""
        try:
            speak_reply(self.settings, text)
        except Exception:  # a voice failure must never escape the thread
            logger.exception("spoken reply failed")
        finally:
            self.sig_speech_done.emit(epoch)

    def _on_speech_done(self, epoch: int) -> None:
        self._speech_quiet_at = time.monotonic() + ECHO_GUARD_SECONDS
        if epoch != self._speech_epoch:
            return
        self._set_state("success", "")
        self._settle_timer.start(2200)

    def _check_reminders(self) -> None:
        store = self.agent.memory
        if store is None:
            return
        try:
            due = store.reminders(due_only=True)
        except Exception as exc:  # a locked database: try again in two seconds
            logger.warning("reminders could not be read: %s", exc)
            return
        for row in due:
            if row["id"] not in self._ringing:
                self._ring(row)
        for entry in self._ringing.values():
            if entry[1]:
                entry[1] -= 1
                QApplication.beep()

    def _ring(self, row: dict) -> None:
        """Stays on screen, and stored, until the user clicks OK."""
        due = datetime.fromisoformat(row["due_at"]).astimezone()
        late = (datetime.now().astimezone() - due).total_seconds() > 120
        logger.info("reminder %s rings%s", row["id"], " late" if late else "")
        box = QMessageBox(self)
        box.setWindowTitle("Scout reminder")
        box.setIcon(QMessageBox.Icon.Information)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(row["text"] + (f"\n\nThis was due {due:%A at %H:%M}." if late else ""))
        ok = box.addButton("OK", QMessageBox.ButtonRole.AcceptRole)
        stop = box.addButton("Stop repeating", box.ButtonRole.RejectRole) if row["repeat"] else None
        box.setEscapeButton(ok)  # else Esc or the X would press "Stop repeating"
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        # Never take the keyboard: a key typed elsewhere must not dismiss it.
        box.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        box.setModal(False)
        box.finished.connect(
            lambda _result: self._reminder_seen(
                row, repeat=stop is None or box.clickedButton() is not stop
            )
        )
        self._ringing[row["id"]] = [box, 3]
        box.show()
        if self.settings.speak_replies:  # do not hear our own voice as a request
            self._speech_quiet_at = time.monotonic() + 3 + len(row["text"]) * 0.1
        self._on_proactive_alert("Reminder", row["text"])

    def _reminder_seen(self, row: dict, *, repeat: bool = True) -> None:
        self._ringing.pop(row["id"])[0].deleteLater()  # first: if saving fails, it rings again
        if row["repeat"] and repeat:
            now = datetime.now().astimezone()
            due = next_due(datetime.fromisoformat(row["due_at"]), row["repeat"], now)
            self.agent.memory.move_reminder(row["id"], due.astimezone(UTC))
        else:
            self.agent.memory.delete_reminder(row["id"])

    def _on_proactive_alert(self, title: str, text: str) -> None:
        """Show a monitor alert in the tray and speak it when enabled."""
        with contextlib.suppress(Exception):
            self.tray.showMessage(
                title,
                text,
                QSystemTrayIcon.MessageIcon.Information,
                8000,
            )
        settings = getattr(self, "settings", None)
        if settings is not None and settings.speak_replies:
            threading.Thread(
                target=speak_reply,
                args=(settings, text),
                daemon=True,
            ).start()

    def _on_worker_error(self, title: str, message: str) -> None:
        message = plain_error(message)
        self._stream_buffer = ""
        self._set_state("error", message)
        self._settle_timer.start(2800)
        if self.wake_listener:
            self.wake_listener.resume()
        self.panel.set_answer(f"{title}: {message}"[:600], error=True)
        self._start_next_queued()

    def _set_state(self, state: str, detail: str = "") -> None:
        conversation = getattr(self, "_conversation", False)
        if state == "idle" and conversation:
            state = "listening"  # the mic is still open for the next request
        self.state = state
        self.active_tool = detail

        # Update status labels
        title, hint = {
            "listening": (
                "Listening",
                "Say a task, or “go to sleep”" if conversation else "Go ahead",
            ),
            "thinking": ("Thinking", ""),
            "acting": (detail or "Working", ""),
            "speaking": ("Speaking", ""),
            "success": ("Done", ""),
            "error": ("That did not work", ""),
            "cancelled": ("Stopped", ""),
        }.get(state, (f"{self.label} is ready", "Say “Hey Scout” or press Ctrl+Alt+S"))
        queued = len(getattr(self, "_task_queue", []))
        if queued and state in ("thinking", "acting", "speaking"):
            hint = f"{queued} more waiting"
        elif conversation and not hint:
            hint = "Ready for the next task"
        if state == "acting" and len(title) > 34:
            title = title[:33] + "…"
        self.pill.set_state(state, title)
        self.panel.set_state(state, title, hint)
        if self.companion is not None:
            self.companion.set_state(state, detail)

    def _on_anim_frame(self) -> None:
        if self.isVisible():
            (self.pill if self.view_mode == "compact" else self.panel).dial.advance()

    # ------------------------------------------------------------------ Window Positioning & Mouse Dragging

    def _position_file(self) -> Path:
        return self.settings.data_dir / "overlay_position_qt.json"

    def _place_window(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        x = max(screen.x() + 20, screen.x() + screen.width() - self.width() - 40)
        y = max(screen.y() + 20, screen.y() + screen.height() - self.height() - 100)
        try:
            saved = json.loads(self._position_file().read_text(encoding="utf-8"))
            sx, sy = int(saved["x"]), int(saved["y"])
            max_x = screen.x() + screen.width() - self.width()
            max_y = screen.y() + screen.height() - self.height()
            if screen.x() <= sx <= max_x and screen.y() <= sy <= max_y:
                x, y = sx, sy
        except Exception:
            pass
        self.set_view_mode("compact")
        self.move(x, y)
        if not self.listening_on:
            return  # switched off earlier: only the tray icon
        self.show()
        if self.companion is not None:
            self.companion.show()
            self.companion.raise_()

    def _save_position(self) -> None:
        with contextlib.suppress(OSError):
            self._position_file().write_text(
                json.dumps({"x": self.x(), "y": self.y()}),
                encoding="utf-8",
            )

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._dragged = False
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if event.buttons() != Qt.MouseButton.LeftButton or self._drag_pos.isNull():
            return
        target = event.globalPosition().toPoint() - self._drag_pos
        if self._dragged or (target - self.pos()).manhattanLength() > 6:
            self._dragged = True
            self.move(target)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._dragged:
            self._save_position()
        elif self.view_mode == "compact":
            self.set_view_mode("expanded")
        self._drag_pos = QPoint()

    def _build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {INK}; color: {TEXT}; border: 1px solid {LINE}; padding: 6px;"
            f" font-family: {FONT}; font-size: 13px; }}"
            f"QMenu::item {{ padding: 7px 22px; border-radius: 6px; }}"
            f"QMenu::item:selected {{ background: {RAISED}; }}"
            f"QMenu::separator {{ height: 1px; background: {LINE}; margin: 5px 8px; }}"
        )
        power = menu.addAction("Scout is on")
        power.setCheckable(True)
        power.setChecked(self.listening_on)
        power.triggered.connect(self.set_listening)
        menu.addSeparator()
        menu.addAction("Talk to Scout", self.wake_and_listen)
        menu.addAction("Type a request", self._open_type_drawer)
        menu.addAction("Stop the current task", self.emergency_stop)
        menu.addSeparator()
        speak = menu.addAction("Read answers aloud", self.toggle_speak_replies)
        speak.setCheckable(True)
        speak.setChecked(bool(self.settings.speak_replies))
        menu.addAction("Show or hide the character", self._toggle_companion)
        menu.addAction("Hide Scout (keeps listening)", self.dismiss)
        menu.addSeparator()
        menu.addAction("Quit Scout", self.close)
        # A menu built once must still show the current setting.
        menu.aboutToShow.connect(lambda: speak.setChecked(bool(self.settings.speak_replies)))
        menu.aboutToShow.connect(lambda: power.setChecked(self.listening_on))
        return menu

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        self._build_menu().exec(event.globalPos())

    # ------------------------------------------------------------------ System Tray

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        icon = QIcon(str(ICO_PATH)) if ICO_PATH.exists() else self.windowIcon()
        self._tray_icon = icon
        self.tray = QSystemTrayIcon(icon, self)
        self.tray.setToolTip("Scout")
        self._tray_menu = self._build_menu()
        self.tray.setContextMenu(self._tray_menu)
        self.tray.activated.connect(
            lambda r: (
                self.wake_and_listen() if r == QSystemTrayIcon.ActivationReason.Trigger else None
            )
        )
        self.tray.show()

    # ------------------------------------------------------------------ Lifecycle

    def close(self) -> None:
        self.closeEvent(None)
        app = QApplication.instance()
        if app:
            app.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        app = QApplication.instance()
        if event is not None and event.spontaneous() and app and not app.isSavingSession():
            event.ignore()  # Alt+F4 hides Scout; the wake phrase must keep working
            self.dismiss()
            return
        self._wake_status_timer.stop()
        self._reminder_timer.stop()
        for box, _beeps in self._ringing.values():  # unseen ones ring again next start
            box.blockSignals(True)
            box.close()
        if self._record_cancel is not None:
            self._record_cancel.set()
        self._stop_active_speech()
        EMERGENCY_STOP.stop_all()
        with contextlib.suppress(Exception):
            self.approver.cancel_pending()
        with contextlib.suppress(Exception):
            if self.worker.isRunning():
                self.worker.wait(2000)
        if self.hotkey_listener:
            with contextlib.suppress(Exception):
                self.hotkey_listener.stop()
        if self.wake_listener:
            with contextlib.suppress(Exception):
                self.wake_listener.stop()
        monitor = getattr(self, "monitor", None)
        if monitor is not None:
            with contextlib.suppress(Exception):
                monitor.stop()
        if hasattr(self, "tray") and self.tray:
            self.tray.hide()
        if self.companion is not None:
            self.companion.close()
        self._save_position()
        if event:
            event.accept()


# ----------------------------------------------------------------------
# 5. Entry Point Function
# ----------------------------------------------------------------------


def _instance_name() -> str:
    return f"scout-overlay-{getpass.getuser()}"


def _summon_running_instance() -> bool:
    """Ask the Scout that is already running to open; False when it does not answer."""
    socket = QLocalSocket()
    socket.connectToServer(_instance_name())
    if not socket.waitForConnected(1500):
        return False
    socket.write(b"wake")
    socket.waitForBytesWritten(1000)
    socket.disconnectFromServer()
    return True


def plain_error(message: str) -> str:
    """What to show instead of a provider's raw JSON; the log keeps the original."""
    if "HTTP 429" in message:
        return "Too many requests this minute on the free plan. Try again in a few seconds."
    return message.split(' {"error"')[0]


def _log_callback_error(kind, error, trace) -> None:
    """Without a hook PyQt ends the process on any error in a callback, silently."""
    logger.error("error in a UI callback", exc_info=(kind, error, trace))


def run_overlay(
    settings: Settings,
    *,
    opacity: float | None = None,
    auto_listen: bool = False,
    enable_wake_word: bool = True,
    enable_hotkey: bool = True,
    enable_companion: bool = True,
) -> None:
    """Launch the professional PyQt6 Scout Overlay."""
    # Ensure Windows taskbar grouping uses AppUserModelID
    if os.name == "nt":
        with contextlib.suppress(Exception):
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Scout.Agent.Overlay.v1")

    app = QApplication.instance()
    owns_app = False
    if app is None:
        app = QApplication(sys.argv)
        owns_app = True
        sys.excepthook = _log_callback_error

    # Two copies would both hear "Hey Scout" and run every task twice.
    lock = QLockFile(str(settings.data_dir / "overlay.lock"))
    lock.setStaleLockTime(0)  # stale only when the owning process is gone
    if not lock.tryLock(200):
        logger.info("Scout is already running; opening it instead of starting a second copy")
        _summon_running_instance()
        return
    app._scout_lock = lock  # type: ignore[attr-defined]
    app.setQuitOnLastWindowClosed(False)  # hidden in the tray, Scout keeps listening

    if ICO_PATH.exists():
        app.setWindowIcon(QIcon(str(ICO_PATH)))

    window = ScoutOverlayWindow(
        settings,
        opacity=opacity,
        auto_listen=auto_listen,
        enable_wake_word=enable_wake_word,
        enable_hotkey=enable_hotkey,
        enable_companion=enable_companion,
    )
    # Keep the Python wrapper alive for the application's lifetime, even when
    # run_overlay does not own the QApplication (tests, embedded callers).
    app._scout_window = window  # type: ignore[attr-defined]

    server = QLocalServer(app)
    QLocalServer.removeServer(_instance_name())
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    server.newConnection.connect(
        lambda: (server.nextPendingConnection().deleteLater(), window.wake_and_listen())
    )
    if not server.listen(_instance_name()):
        logger.warning("a second launch cannot reach this one: %s", server.errorString())

    autoclose = os.environ.get("SCOUT_OVERLAY_AUTOCLOSE_MS", "").strip()
    if autoclose.isdigit():
        QTimer.singleShot(int(autoclose), app.quit)

    if owns_app:
        app.exec()
