"""Local spoken replies: engine selection and failure isolation."""

from __future__ import annotations

import os

import pytest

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


def test_prepare_speech_text_cleans_markdown_and_urls() -> None:
    raw = (
        "## Summary\n"
        "- Check **config** in `src/app.py`.\n"
        "- Visit [the docs](https://example.com/guide) or https://github.com/org/repo\n"
        "```python\nprint('secret')\n```"
    )
    cleaned = tts.prepare_speech_text(raw)
    assert "**" not in cleaned
    assert "`" not in cleaned
    assert "https://" not in cleaned
    assert "the docs" in cleaned
    assert "github.com" in cleaned
    assert "code snippet omitted" in cleaned


def test_prepare_speech_text_truncates_at_sentence_boundary() -> None:
    text = "First sentence is complete. " + ("word " * 80)
    short = tts.prepare_speech_text(text, max_chars=60)
    assert len(short) <= 60
    assert short.endswith("complete.") or not short.endswith(" ")


def test_speak_passes_voice_when_specified(monkeypatch) -> None:
    calls: list[tuple[str, int, str]] = []
    monkeypatch.setattr(tts.os, "name", "nt")
    monkeypatch.setattr(
        tts,
        "_speak_windows",
        lambda text, rate, voice="": calls.append((text, rate, voice)) or True,
    )
    assert tts.speak("Hello there", rate=1, voice="Zira") is True
    assert calls == [("Hello there", 1, "Zira")]


@pytest.mark.skipif(os.name != "nt", reason="Windows speech")
def test_every_character_reaches_the_windows_voice(tmp_path, monkeypatch) -> None:
    said, run = tmp_path / "said.txt", tts._run_cancellable

    def write_instead(command, **options):
        script = command[-1].replace("$s.Speak($text)", f"[IO.File]::WriteAllText('{said}',$text)")
        return run([*command[:-1], script], **options)

    monkeypatch.setattr(tts, "_run_cancellable", write_instead)

    assert tts.speak("That\u2019s \u20b9500 \u2014 \u0c28\u0c2e")  # used to stay silent
    assert said.read_text(encoding="utf-8") == "That\u2019s \u20b9500 \u2014 \u0c28\u0c2e"
