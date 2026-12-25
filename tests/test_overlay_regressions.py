"""Streaming terminal renderer and overlay worker regressions."""

from __future__ import annotations

import os
import sys
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication
from rich.console import Console

from scout.agent import Agent, AgentCancelled
from scout.cli.streaming import StreamRenderer
from scout.desktop.overlay import AgentWorker, ScoutOverlayWindow
from scout.events import Event, EventType
from scout.providers import AssistantTurn, ModelProvider, ProviderReply, ToolCall, UserTurn
from scout.tools import build_registry
from scout.voice import Recording, VoiceError


def test_stream_renderer_writes_deltas_live() -> None:
    console = Console(record=True, force_terminal=True, width=80)
    renderer = StreamRenderer(console, enabled=True)

    renderer.on_event(Event(EventType.MODEL_CHUNK, data={"text": "Hel"}))
    renderer.on_event(Event(EventType.MODEL_CHUNK, data={"text": "lo"}))
    renderer.on_event(Event(EventType.MODEL_COMPLETED, data={"text": "Hello"}))
    output = console.export_text()

    assert "scout" in output
    assert "Hello" in output
    assert renderer.streamed


def test_stream_renderer_is_silent_when_disabled() -> None:
    console = Console(record=True, force_terminal=False, width=80)
    renderer = StreamRenderer(console, enabled=False)

    renderer.on_event(Event(EventType.MODEL_CHUNK, data={"text": "hidden"}))
    renderer.on_event(Event(EventType.MODEL_COMPLETED, data={"text": "hidden"}))

    assert console.export_text() == ""
    assert not renderer.streamed


class FakeProvider(ModelProvider):
    name = "fake"

    def __init__(self, replies: list[ProviderReply]) -> None:
        super().__init__(model="fake-model", api_key="unused")
        self._replies = list(replies)

    def complete(self, *, system, turns, tools) -> ProviderReply:
        return self._replies.pop(0)


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_agent_worker_reports_tool_names_not_a_count(qt_app, settings) -> None:
    provider = FakeProvider(
        [
            ProviderReply(
                text=None,
                tool_calls=[ToolCall(name="get_os_info", arguments={}, call_id="c1")],
            ),
            ProviderReply(text="done"),
        ]
    )
    agent = Agent(provider=provider, registry=build_registry(), settings=settings)
    worker = AgentWorker(agent)
    worker.set_request("check os", [])

    finished: list[tuple] = []
    errors: list[tuple] = []
    worker.sig_finished.connect(lambda *args: finished.append(args))
    worker.sig_error.connect(lambda *args: errors.append(args))
    worker.run()

    assert errors == []
    assert len(finished) == 1
    title, _text, _duration, tools = finished[0]
    assert "get_os_info" in title
    assert tools == ["get_os_info"]


def test_agent_worker_reports_cancellation_separately(qt_app) -> None:
    class CancelledAgent:
        def run(self, *_args, **_kwargs):
            raise AgentCancelled("The task was cancelled.")

    worker = AgentWorker(CancelledAgent())
    cancelled: list[str] = []
    errors: list[tuple] = []
    worker.sig_cancelled.connect(cancelled.append)
    worker.sig_error.connect(lambda *args: errors.append(args))

    worker.run()

    assert cancelled and "stopped" in cancelled[0].lower()
    assert errors == []


def test_overlay_forwards_model_chunks_to_the_hud(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    window._stream_buffer = ""

    window.sig_agent_chunk.emit("Hello ")
    window.sig_agent_chunk.emit("world")
    qt_app.processEvents()

    assert window._stream_buffer == "Hello world"
    assert "Hello world" in window.panel.answer_lbl.text()
    window.close()


def test_panel_opens_on_screen_and_returns_to_the_pill(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    area = qt_app.primaryScreen().availableGeometry()
    window.move(area.right() - window.width(), area.bottom() - window.height())
    pill_size = window.size()

    for mode in ("expanded", "drawer"):
        window.set_view_mode(mode)
        assert not window.panel.isHidden() and window.pill.isHidden()
        assert area.contains(window.geometry())  # grows up and left from the corner

    window.panel.start_task("open notepad")
    window._on_tool_start(ToolCall("launch_app", {"name": "notepad"}))
    window._on_tool_start(ToolCall("use_category", {"category": "desktop"}))  # not shown
    qt_app.processEvents()
    assert len(window.panel._steps) == 1
    window.panel.set_answer("word " * 2000)
    assert area.contains(window.geometry())

    window.set_view_mode("compact")
    assert window.panel.isHidden() and window.size() == pill_size
    window.close()


def test_overheard_speech_is_dropped_and_does_not_extend_listening(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    window._conversation = True
    window.worker.request_text = "Salam Aya. Salam Alex."
    window._on_worker_finished("title", "[Ignore].", 0.2, [])
    assert window.history == [] and window.panel.answer == ""
    assert not window._conv_timer.isActive()

    window._on_worker_finished("title", "Opened Chrome.", 0.2, [])
    assert window.panel.answer == "Opened Chrome." and window._conv_timer.isActive()
    window.close()


@pytest.mark.parametrize("phrase", ["Go to sleep mode.", "Close.", "Bye."])
def test_a_close_command_hides_scout_instead_of_becoming_a_task(
    qt_app, settings, monkeypatch, phrase
) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=True
    )
    monkeypatch.setattr(window.worker, "start", lambda: pytest.fail("ran as a task"))
    for say in (window._on_utterance_text, window._start_agent_request):
        window.start_voice = lambda: None  # no microphone in tests
        window._do_wake_and_listen()
        assert window.isVisible() and window.companion.isVisible()
        window._conversation = True
        say(phrase)
        assert not window.isVisible() and not window._conversation
        window._on_worker_finished("title", "Late answer.", 0.2, [])  # a task still running
        qt_app.processEvents()
        assert not window.isVisible() and not window.companion.isVisible()
    window.close()


def test_off_switch_frees_the_microphone_and_survives_a_restart(qt_app, settings) -> None:
    def build() -> tuple[ScoutOverlayWindow, list[str]]:
        window = ScoutOverlayWindow(
            settings, enable_wake_word=False, enable_hotkey=False, enable_companion=True
        )
        calls: list[str] = []
        window.wake_listener = SimpleNamespace(
            start=lambda: calls.append("start"), stop=lambda: calls.append("stop"),
            resume=lambda: None, pause=lambda: None, end_conversation=lambda: None,
            start_conversation=lambda *_a: calls.append("talk"),
            continuous=True, available=True, status="ok",
        )  # fmt: skip
        return window, calls

    window, calls = build()
    window._conversation = True
    window._on_utterance_text("Turn off Scout.")
    assert calls == ["stop"] and not window.isVisible() and not window.companion.isVisible()
    window.close()

    window, calls = build()  # the next sign-in: still off, nothing on screen
    assert not window.listening_on
    assert not window.isVisible() and not window.companion.isVisible()
    window._do_wake_and_listen()  # tray click or hotkey
    assert calls == ["start", "talk"] and window.listening_on and window.isVisible()
    window.close()

    window, _calls = build()
    assert window.listening_on
    window.close()


def test_provider_json_is_never_shown_to_the_user() -> None:
    from scout.desktop.overlay import plain_error

    assert "{" not in plain_error('Groq returned HTTP 429. {"error":{"message":"Limit 10"}}')
    assert plain_error('Groq returned HTTP 400. {"error":{}}') == "Groq returned HTTP 400."
    assert plain_error("microphone unavailable") == "microphone unavailable"


def test_an_error_in_a_callback_does_not_end_scout(qt_app, monkeypatch, caplog) -> None:
    from PyQt6.QtCore import QTimer

    from scout.desktop import overlay

    monkeypatch.setattr(sys, "excepthook", overlay._log_callback_error)
    monkeypatch.setattr(overlay.logger, "propagate", True)
    monkeypatch.setattr(overlay.logger, "handlers", [caplog.handler])
    QTimer.singleShot(0, lambda: 1 / 0)
    qt_app.processEvents()  # aborts the whole test run if the hook does not hold
    assert "error in a UI callback" in caplog.text


def test_hiding_scout_keeps_the_wake_word_listening(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    calls: list[str] = []
    window.wake_listener = SimpleNamespace(
        end_conversation=lambda: calls.append("end"), stop=lambda: calls.append("stop")
    )
    window.panel.hide_clicked.emit()
    assert window.isHidden() and "stop" not in calls
    window.close()
    assert "stop" in calls


def test_ui_state_signal_updates_the_interface(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )

    window.sig_ui_state.emit("speaking", "")
    qt_app.processEvents()

    assert window.state == "speaking"
    assert "Speaking" in window.status_lbl.text()
    window.close()


def test_speaking_state_lasts_until_tts_finishes(qt_app, settings, monkeypatch) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    window.settings = settings.model_copy(update={"speak_replies": True})
    started = threading.Event()
    release = threading.Event()

    def fake_speak(_settings, _text) -> bool:
        started.set()
        release.wait(2.0)
        return True

    monkeypatch.setattr("scout.desktop.overlay.speak_reply", fake_speak)
    window._on_worker_finished("title", "answer", 0.2, [])

    assert started.wait(2.0)
    assert window.state == "speaking"

    release.set()
    for _ in range(100):
        qt_app.processEvents()
        if window.state == "success":
            break
        time.sleep(0.01)

    assert window.state == "success"
    window.close()


def test_typed_text_is_kept_while_a_run_is_active(qt_app, settings, monkeypatch) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    monkeypatch.setattr(window.worker, "isRunning", lambda: True)
    window.set_view_mode("drawer")
    window.input_entry.setText("do not lose this")

    window._on_entry_submit()

    assert window.input_entry.text() == "do not lose this"
    window.close()


def test_voice_worker_reports_errors_through_a_signal(qt_app, settings, monkeypatch) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    monkeypatch.setattr(
        "scout.desktop.overlay.record_wav",
        lambda **_kwargs: Recording(wav=b"RIFFfake", duration=0.5),
    )

    def boom(*_args, **_kwargs):
        raise VoiceError("microphone unavailable")

    monkeypatch.setattr("scout.desktop.overlay.transcribe_recording", boom)
    errors: list[tuple] = []
    window.sig_ui_error.connect(lambda *args: errors.append(args))

    window._voice_record_worker(window._stop_epoch)
    qt_app.processEvents()

    assert errors == [("Voice Error", "microphone unavailable")]
    window.close()


def test_completion_handler_records_a_real_assistant_turn(qt_app) -> None:
    summary_calls: list[tuple] = []
    stub = SimpleNamespace(
        history=[],
        worker=SimpleNamespace(request_text="hello"),
        wake_listener=None,
        settings=SimpleNamespace(speak_replies=False),
        _speech_epoch=0,
        _set_state=lambda *_args: None,
        _settle_timer=SimpleNamespace(start=lambda *_args: None, stop=lambda: None),
        geometry=lambda: None,
        _start_next_queued=lambda: None,
        panel=SimpleNamespace(set_answer=lambda *args: summary_calls.append(args)),
        _conversation=True,
        _conv_timer=SimpleNamespace(start=lambda *_a: None),
    )

    ScoutOverlayWindow._on_worker_finished(stub, "title", "answer", 0.2, [])

    assert len(stub.history) == 2
    assert isinstance(stub.history[0], UserTurn)
    assert isinstance(stub.history[1], AssistantTurn)
    assert stub.history[1].text == "answer"
    assert summary_calls


def test_overlay_restores_saved_position(qt_app, settings) -> None:
    pos_file = settings.data_dir / "overlay_position_qt.json"
    pos_file.write_text('{"x": 40, "y": 50}', encoding="utf-8")

    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    assert (window.x(), window.y()) == (40, 50)
    window.close()


def test_overlay_voiceover_toggle_and_barge_in(qt_app, settings, monkeypatch) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    assert window.settings.speak_replies is False

    window.toggle_speak_replies()
    assert window.settings.speak_replies is True
    assert "on" in window.panel.voice_btn.toolTip()

    stopped: list[bool] = []
    monkeypatch.setattr("scout.desktop.overlay.stop_speaking", lambda: stopped.append(True))
    monkeypatch.setattr(
        "scout.desktop.overlay.record_wav",
        lambda **_kwargs: None,
    )
    window._set_state("speaking", "")
    window.start_voice()

    assert stopped == [True]
    assert window.state == "listening"
    window.close()


def test_wake_from_a_plain_thread_reaches_the_gui_thread() -> None:
    """QTimer.singleShot silently drops calls made off the GUI thread; signals do not."""
    import threading

    from PyQt6.QtCore import QCoreApplication, QObject, Qt, QTimer, pyqtSignal

    app = QCoreApplication.instance() or QCoreApplication([])

    class Box(QObject):
        sig = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.hits = 0
            self.sig.connect(self._hit, Qt.ConnectionType.QueuedConnection)

        def _hit(self) -> None:
            self.hits += 1

    box = Box()
    threading.Thread(target=box.sig.emit).start()
    QTimer.singleShot(300, app.quit)
    app.exec()
    assert box.hits == 1


def test_conversation_queues_tasks_said_while_busy_and_runs_them_next(qt_app) -> None:
    started: list[str] = []
    running = [True]
    stub = SimpleNamespace(
        _conversation=True,
        _task_queue=[],
        _approval_open=False,
        _conv_timer=SimpleNamespace(start=lambda *_a: None),
        worker=SimpleNamespace(isRunning=lambda: running[0]),
        _start_agent_request=started.append,
        _show_queue=lambda: None,
        _handle_close_command=lambda _text: False,
        emergency_stop=lambda: started.append("STOPPED"),
    )
    stub._start_next_queued = lambda: ScoutOverlayWindow._start_next_queued(stub)

    ScoutOverlayWindow._on_utterance_text(stub, "open notepad")
    ScoutOverlayWindow._on_utterance_text(stub, "open calculator")
    assert stub._task_queue == ["open notepad", "open calculator"] and not started

    running[0] = False
    stub._start_next_queued()
    assert started == ["open notepad"] and stub._task_queue == ["open calculator"]

    running[0] = True
    ScoutOverlayWindow._on_utterance_text(stub, "stop")  # clears the queue, stops the task
    assert stub._task_queue == [] and started[-1] == "STOPPED"


def test_a_spoken_answer_decides_an_open_question(qt_app, settings) -> None:
    from PyQt6.QtCore import QTimer

    from scout.security.permissions import PermissionLevel
    from scout.security.policy import ApprovalDecision, ApprovalRequest

    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    mic: list[str] = []
    window.wake_listener = SimpleNamespace(
        start=lambda: None, stop=lambda: None, resume=lambda: None, pause=lambda: None,
        start_conversation=lambda *_a: mic.append("open"),
        end_conversation=lambda: mic.append("closed"),
        expect_answer=lambda _on: None, continuous=True, available=True, status="ok",
    )  # fmt: skip
    request = ApprovalRequest(
        tool="delete_path", permission=PermissionLevel.HIGH_RISK,
        arguments={"path": "<b>a.txt</b>"}, description="d", risky=True,
    )  # fmt: skip

    def ask(action) -> ApprovalDecision:
        window.approver._answered.clear()
        labels: list[str] = []

        def act() -> None:
            labels.extend(b.text() for b in window._approval_box.buttons())
            action()

        QTimer.singleShot(30, act)
        QTimer.singleShot(3000, window._close_approval)  # never hang the suite
        window._on_approval_requested(request)
        assert "Yes, for this session" not in labels and window._approval_box is None
        return window.approver._decision

    say = window._on_spoken_answer
    assert ask(lambda: say("Yes.", window._approval_id)) is ApprovalDecision.ALLOW_ONCE
    assert ask(lambda: say("No.", window._approval_id)) is ApprovalDecision.DENY
    assert mic == ["open", "closed"] * 2  # a typed task only borrows the microphone

    def stale() -> None:
        say("Yes.", window._approval_id - 1)  # meant for an earlier question
        assert window._approval_box is not None
        window._on_utterance_text("yes that video was great")
        assert window._approval_box is not None
        window.dismiss()

    assert ask(stale) is ApprovalDecision.DENY

    # Speech that began before the question appeared is not tied to it.
    heard: list[int] = []
    window._transcribe_utterance = lambda _pcm, question=0: heard.append(question)
    window._approval_open, window._approval_since = True, time.monotonic()
    window._on_utterance_audio(b"\0" * 32000)
    window._approval_since -= 5
    window._on_utterance_audio(b"\0" * 32000)
    deadline = time.monotonic() + 2
    while len(heard) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(heard) == [0, window._approval_id]
    window._approval_open = False
    window.close()


def test_typed_requests_are_never_treated_as_overheard(qt_app, settings, monkeypatch) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )
    monkeypatch.setattr(window.worker, "start", lambda: None)

    window._start_agent_request("salam alex")
    assert window.agent.open_microphone
    window.input_entry.setText("salam alex")
    window._on_entry_submit()
    assert not window.agent.open_microphone
    window.close()
