"""Local spoken replies: engine selection and failure isolation."""

from __future__ import annotations

from scout.voice import tts


def test_empty_text_is_not_spoken() -> None:
    assert tts.speak("   ") is False


def test_windows_engine_receives_truncated_text(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(tts.os, "name", "nt")
    monkeypatch.setattr(tts, "_speak_windows", lambda text, rate: seen.append(text) or True)

    assert tts.speak("x" * 5000, rate=2) is True
    assert len(seen[0]) == tts.MAX_SPEECH_CHARS


def test_posix_engine_is_used_off_windows(monkeypatch) -> None:
    monkeypatch.setattr(tts.os, "name", "posix")
    monkeypatch.setattr(tts, "_speak_command", lambda text, rate: text == "hello")
    assert tts.speak("hello") is True
    assert tts.speak("different") is False
