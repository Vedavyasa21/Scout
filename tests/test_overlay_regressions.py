"""Streaming terminal renderer and overlay worker regressions."""

from __future__ import annotations

import os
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
    assert "Hello world" in window.hud_subtitle.text()
    window.close()


def test_overlay_view_modes_switch_cleanly(qt_app, settings) -> None:
    window = ScoutOverlayWindow(
        settings, enable_wake_word=False, enable_hotkey=False, enable_companion=False
    )

    expected = {
        "compact": (352, 88),
        "drawer": (352, 136),
        "expanded": (372, 362),
        "orbit": (372, 362),
    }
    for mode, (width, height) in expected.items():
        window.set_view_mode(mode)
        assert window.view_mode == mode
        assert (window.width(), window.height()) == (width, height)
        assert window.compact_widget.isHidden() is (mode not in {"compact", "drawer"})
        assert window.drawer_widget.isHidden() is (mode != "drawer")
        assert window.expanded_widget.isHidden() is (mode != "expanded")
        assert window.orbit_widget.isHidden() is (mode != "orbit")

    labels = [node[0] for node in window.orbit_canvas.nodes]
    assert labels == ["Files", "Desktop", "Web", "Apps", "System"]
    assert "Terminal" not in labels
    assert "Approvals enabled" in window.orbit_desc_lbl.text()

    window.close()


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
        summary_win=SimpleNamespace(
            show_summary=lambda *args, **kwargs: summary_calls.append((args, kwargs))
        ),
    )

    ScoutOverlayWindow._on_worker_finished(stub, "title", "answer", 0.2, [])

    assert len(stub.history) == 2
    assert isinstance(stub.history[0], UserTurn)
    assert isinstance(stub.history[1], AssistantTurn)
    assert stub.history[1].text == "answer"
    assert summary_calls
