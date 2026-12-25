"""Model-free open commands, wake-phrase parsing and the cached app lookups."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest
from tests.test_async_agent import StreamProvider

from scout.agent import Agent
from scout.agent.fastpath import parse_open_target, plan_fast, try_fast_path
from scout.providers import ProviderError
from scout.tools import PermissionLevel, Tool, ToolContext, ToolResult, build_registry, desktop
from scout.voice.sapi_wake import build_script, parse_wake_line


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("open notepad", ("app", "notepad")),
        ("Please launch the Calculator app.", ("app", "Calculator")),
        ("open youtube", ("url", "https://www.youtube.com")),
        ("open example.com", ("url", "https://example.com")),
        ("open chrome and search for cats", None),
        ("open the pod bay doors in the ship now", None),
        ("what time is it", None),
    ],
)
def test_parse_open_target(text: str, expected) -> None:
    assert parse_open_target(text) == expected


@pytest.mark.parametrize(
    ("text", "tool", "argument"),
    [
        ("Hey Scout, open YouTube.", "open_url", "https://www.youtube.com"),
        ("Open YouTube and play Shape of You.", "play_youtube", "Shape of You"),
        ("Play Rock and Roll on YouTube", "play_youtube", "Rock and Roll"),
        ("Okay, play a song", "play_youtube", "popular songs playlist"),
        ("open chrome and search for flights to Hyderabad", "search_web", "flights to Hyderabad"),
        ("Can you turn the volume up please?", "set_volume", "up"),
        ("Open your tube and play jazz", "play_youtube", "jazz"),
        ("pause the video", "media_control", "play_pause"),
        ("switch to chrome", "switch_app", "chrome"),
        ("Close the calculator app.", "close_app", "calculator"),
        ("Set a timer for ten minutes.", "set_reminder", 10),
        ("set a timer for 1 hour 30 minutes", "set_reminder", 90),
        ("remind me to drink water in twenty five minutes", "set_reminder", "Drink water"),
        ("Remind me to take my pills every day at 8 a.m.", "set_reminder", "daily"),
        ("remind me at 12:15 pm to call Ravi", "set_reminder", "12:15"),
        ("wake me up at 12 am", "set_reminder", "00:00"),
        # These depend on the screen or need several steps: the model decides.
        ("play the first video", None, None),
        ("play it on spotify", None, None),
        ("play despacito and then open notepad", None, None),
        ("search for my resume", None, None),
        ("play the second one", None, None),
        ("what is twelve times twelve", None, None),
        ("open the tab", None, None),
        ("open them up", None, None),
        ("close the tab", None, None),
        ("close all windows", None, None),
        ("close chrome and notepad", None, None),
        ("close youtube", None, None),  # a tab, not an app
        ("remind me to call Ravi at 7", None, None),  # morning or evening?
        ("remind me to call Ravi tomorrow at 5 pm", None, None),
        ("remind me to stretch in 10 minutes and open notepad", None, None),
        ("set an alarm for 13 pm", None, None),
    ],
)
def test_one_step_commands_are_planned_without_the_model(text, tool, argument) -> None:
    planned = plan_fast(text)
    if tool is None:
        assert planned is None
        return
    assert planned is not None
    name, arguments = planned[0][0]
    assert name == tool and argument in arguments.values()


def _agent_with_launcher(settings, launched: list[str], ok: bool = True) -> Agent:
    registry = build_registry()
    registry.policy.configure(auto_approve=["launch_application"])

    def handler(args, _ctx):
        launched.append(args["application"])
        return ToolResult(
            ok=ok, data={"application": args["application"]}, error=None if ok else "no"
        )

    registry._tools["launch_application"] = Tool(
        name="launch_application",
        description="x",
        parameters={"type": "object", "properties": {"application": {"type": "string"}}},
        permission=PermissionLevel.LOW_RISK,
        handler=handler,
    )
    return Agent(provider=StreamProvider([]), registry=registry, settings=settings)


def test_open_command_skips_the_model(settings) -> None:
    launched: list[str] = []
    agent = _agent_with_launcher(settings, launched)
    result = asyncio.run(agent.run_async("open notepad"))
    assert result.completed and result.text == "Opened notepad." and result.model_ms == 0
    assert launched == ["notepad"]


def test_failed_open_falls_back_to_the_model(settings) -> None:
    agent = _agent_with_launcher(settings, [], ok=False)
    agent.registry._tools.pop("launch_app", None)
    with pytest.raises(ProviderError):  # the (empty) scripted model was consulted
        asyncio.run(agent.run_async("open notepad"))


def test_fast_path_can_be_disabled(settings) -> None:
    settings.fast_path = False
    launched: list[str] = []
    agent = _agent_with_launcher(settings, launched)
    with pytest.raises(ProviderError):
        asyncio.run(agent.run_async("open notepad"))
    assert launched == []


def test_wake_line_needs_phrase_and_confidence() -> None:
    words = ("hey scout", "hey claude", "malvi")
    assert parse_wake_line("HEARD|Hey Claude|0.91", words, 0.75) == "hey claude"
    assert parse_wake_line("HEARD|hey claude|0.40", words, 0.75) is None
    assert parse_wake_line("HEARD|hey google|0.99", words, 0.75) is None  # decoy
    assert parse_wake_line("READY", words, 0.75) is None
    assert "'malvi'" in build_script(words)


def test_shortcut_lookup_is_cached(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "Spotify.lnk").write_text("")
    calls = {"n": 0}

    def roots() -> list[Path]:
        calls["n"] += 1
        return [tmp_path]

    monkeypatch.setattr(desktop, "start_menu_roots", roots)
    monkeypatch.setattr(desktop.Path, "home", lambda: tmp_path / "nohome")
    monkeypatch.setattr(desktop, "_SHORTCUT_CACHE", (0.0, []))
    assert [p.name for p in desktop.find_shortcuts("spot")] == ["Spotify.lnk"]
    assert [p.name for p in desktop.find_shortcuts("spot")] == ["Spotify.lnk"]
    assert calls["n"] == 1


def test_groq_failed_tool_call_is_recovered() -> None:
    import json

    from scout.providers.groq import _recover_failed_tool_call

    body = {
        "error": {
            "code": "tool_use_failed",
            "failed_generation": '{"name": "launch_application", "arguments": {"application":"notepad"}}',
        }
    }
    exc = ProviderError("Groq returned HTTP 400.")
    exc.detail = json.dumps(body)
    reply = _recover_failed_tool_call(exc)
    assert reply is not None
    assert reply.tool_calls[0].name == "launch_application"
    assert reply.tool_calls[0].arguments == {"application": "notepad"}
    assert _recover_failed_tool_call(ProviderError("other")) is None


def test_groq_rate_limit_wait_is_read_from_the_message() -> None:
    from scout.providers.groq import _retry_delay

    assert _retry_delay(429, "Please try again in 6.5s. Need more", 1) == pytest.approx(6.8)
    assert _retry_delay(429, "try again in 1m2s", 1) == pytest.approx(25.0)
    assert _retry_delay(503, "", 2) == 2


def test_custom_detector_does_not_disable_offline_wake(monkeypatch) -> None:
    from scout.voice import wake

    monkeypatch.setattr(wake.SapiWakeDetector, "available", staticmethod(lambda: True))
    listener = wake.WakeWordListener(lambda: None, custom_detector=lambda pcm: False)
    assert listener._sapi is not None


def test_vosk_match_finds_phrase_inside_a_longer_utterance() -> None:
    from scout.voice.vosk_wake import match_wake

    wake = {"hey scout", "scout"}
    assert match_wake([("hey", 1.0), ("scout", 0.9)], wake, 0.7) == ("hey scout", 1)
    # "... hey scout open notepad": the phrase ends at index 2, the command follows
    assert match_wake(
        [("[unk]", 1.0), ("hey", 1.0), ("scout", 1.0), ("[unk]", 1.0)], wake, 0.7
    ) == ("hey scout", 2)
    assert match_wake([("hey", 1.0), ("scout", 0.4)], wake, 0.7) is None  # unsure
    assert match_wake([("hey", 1.0), ("[unk]", 1.0)], wake, 0.7) is None


def test_stop_words_and_noise_tags_are_not_tasks() -> None:
    from scout.voice import clean_transcript, is_stop

    assert clean_transcript("[BLANK_AUDIO]") == ""
    assert clean_transcript(" (coughing) open notepad ") == "open notepad"
    assert is_stop("Stop.") and is_stop("never mind") and is_stop("hey scout, cancel")
    assert not is_stop("stop the timer")


def test_wake_listener_stop_stops_its_engine_and_closes_the_mic(monkeypatch) -> None:
    import time

    from scout.voice import wake
    from scout.voice.vosk_wake import VoskWakeDetector

    closed: list[bool] = []

    class FakeStream:
        def __init__(self, **_kwargs) -> None: ...
        def __enter__(self):
            return self

        def __exit__(self, *_a) -> bool:
            closed.append(True)
            return False

    monkeypatch.setattr(VoskWakeDetector, "available", lambda self: True)
    monkeypatch.setattr(VoskWakeDetector, "_run", lambda self: _fake_loop(self, FakeStream))

    def _fake_loop(self, stream_cls) -> None:
        with stream_cls():
            while not self._stop.is_set():
                time.sleep(0.02)

    listener = wake.WakeWordListener(lambda: None, custom_detector=None)
    listener.custom_detector = None
    assert listener.continuous and listener.status == "Wake word: Vosk (offline)"
    listener.start()
    time.sleep(0.1)
    listener.stop()
    assert closed == [True] and not listener._sapi._thread.is_alive()


def test_segmenter_keeps_a_short_pause_and_ends_on_a_long_one() -> None:
    from scout.voice.vosk_wake import Segmenter

    seg = Segmenter(silence_seconds=0.9)
    loud, quiet = (b"L" * 1600, 2000.0), (b"q" * 1600, 60.0)
    # "open youtube" <0.5 s pause> "and play jazz" <long pause>
    stream = [quiet] * 20 + [loud] * 12 + [quiet] * 10 + [loud] * 12 + [quiet] * 30
    ended = [u for u in (seg.feed(*block) for block in stream) if u]
    assert len(ended) == 1
    pcm, voiced = ended[0]
    assert pcm.count(b"L") == 24 * 1600 and voiced == pytest.approx(1.2, abs=0.05)


def test_plain_app_name_beats_profile_shortcuts() -> None:
    items = [(n, n) for n in ("Google Chrome", "Work - Chrome", "Work - Chrome-Beast")]
    assert desktop._pick_best_match("chrome", items) == ("Google Chrome", "Google Chrome")


def test_cut_off_words_are_not_requests() -> None:
    from scout.voice import is_hallucination

    assert is_hallucination("To...") and is_hallucination("Thank you very much.")
    assert not is_hallucination("Open Chrome")


def test_wake_phrase_is_removed_from_the_request() -> None:
    from scout.voice import strip_wake

    assert strip_wake("Hey Scout, open Notepad.") == "open Notepad."
    assert strip_wake("Hey, Scott.") == ""
    assert strip_wake("so anyway hey scout play jazz") == "play jazz"
    assert strip_wake("open the Claude desktop app") == "open the Claude desktop app"


def test_wake_engine_reopens_a_dead_microphone(monkeypatch) -> None:
    import sys
    import types

    from scout.voice import vosk_wake

    made: list[tuple] = []
    monkeypatch.setitem(
        sys.modules,
        "vosk",
        types.SimpleNamespace(
            Model=lambda _p: object(),
            SetLogLevel=lambda _n: None,
            KaldiRecognizer=lambda *a: made.append(a) or types.SimpleNamespace(SetWords=bool),
        ),
    )
    monkeypatch.setattr(vosk_wake, "_refresh_audio_devices", lambda: None)
    detector = vosk_wake.VoskWakeDetector(lambda _p: None, ("hey scout",))
    monkeypatch.setattr(detector._stop, "wait", lambda _t: False)
    opened: list[int] = []

    def listen(_model) -> None:
        opened.append(1)
        if len(opened) == 3:
            detector._stop.set()
            return
        raise OSError("device unplugged")

    monkeypatch.setattr(detector, "_listen", listen)
    detector._run()
    assert len(opened) == 3
    detector._run()  # switched off and on again
    assert len(made) == 1  # recreating it can crash the whole process


def test_close_commands_leave_real_tasks_alone() -> None:
    from scout.voice import is_goodbye, is_hallucination

    for text in ("Go to sleep mode.", "sleep", "Close Scout", "Hide the panel", "You can go to sleep now", "Bye"):  # fmt: skip
        assert is_goodbye(text) and not is_hallucination(text), text
    for text in ("close Notepad", "close the window", "put the laptop to sleep", "close it", "Exit Chrome"):  # fmt: skip
        assert not is_goodbye(text), text


def test_overheard_speech_cannot_open_a_website(settings, monkeypatch) -> None:
    from dataclasses import replace

    from scout.tools import ToolContext, build_registry

    registry = build_registry()
    registry.policy.configure(full_access=True)
    opened: list[str] = []
    monkeypatch.setattr(
        desktop.webbrowser, "open", lambda url, *_a, **_k: opened.append(url) or True
    )
    base = ToolContext.from_settings(settings.model_copy(update={"full_access": True}))

    def call(heard: str) -> bool:
        arguments = {"url": "https://www.youtube.com"}
        return registry.execute("open_url", arguments, replace(base, heard=heard)).ok

    for heard in ("Now, where's your video?", "You can play the video.", "Give it a pleasure."):
        assert not call(heard), heard
    assert opened == []
    for heard in ("Open YouTube", "can you play some jazz", "show me cat videos", ""):
        assert call(heard), heard


def test_turn_off_is_for_scout_only() -> None:
    from scout.voice import is_goodbye, is_power_off

    for text in ("turn off Scout", "Turn yourself off.", "Stop listening", "power off", "switch scout off"):  # fmt: skip
        assert is_power_off(text) and not is_goodbye(text), text
    for text in ("turn off the lights", "turn off Bluetooth", "shut down the laptop", "turn the volume down"):  # fmt: skip
        assert not is_power_off(text), text


def test_every_default_wake_phrase_has_two_words() -> None:
    from scout.config import DEFAULT_WAKE_WORDS

    assert all(len(phrase.split()) >= 2 for phrase in DEFAULT_WAKE_WORDS)


def test_yes_or_no_needs_a_clear_answer() -> None:
    from scout.voice import yes_or_no

    for text in ("Yes.", "yes please", "Yeah, do it", "Go ahead."):
        assert yes_or_no(text) is True, text
    for text in ("No.", "Nope", "no thanks", "Don't do it"):
        assert yes_or_no(text) is False, text
    for text in ("yes that video was great", "no one knows", "okay", "sure", "thank you", ""):
        assert yes_or_no(text) is None, text


@pytest.mark.parametrize(
    ("said", "tool", "arguments"),
    [
        ("Hey Scout, set the volume to 50%.", "set_volume", {"action": "set", "level": 50}),
        ("volume seventy five percent", "set_volume", {"action": "set", "level": 75}),
        ("turn the volume down to 20", "set_volume", {"action": "set", "level": 20}),
        ("unmute", "set_volume", {"action": "unmute"}),
        ("mute the sound", "set_volume", {"action": "mute"}),
        ("set the brightness to max", "set_brightness", {"level": 100}),
        ("increase the brightness", "set_brightness", {"change": 20}),
    ],
)
def test_exact_levels_need_no_model(said, tool, arguments) -> None:
    assert plan_fast(said)[0] == [(tool, arguments)]


@pytest.mark.parametrize(
    "said",
    [
        "increase the volume 10",
        "set the volume to 150",
        "what time is it in London",
        "what is the date of the match",
    ],
)
def test_unclear_levels_and_times_go_to_the_model(said) -> None:
    assert plan_fast(said) is None


def test_time_and_date_are_answered_at_once(settings) -> None:
    now = datetime.now()
    context = ToolContext.from_settings(settings)

    time_said = asyncio.run(try_fast_path("Hey Scout, what time is it?", build_registry(), context))
    date_said = asyncio.run(try_fast_path("what's the date today", build_registry(), context))

    assert time_said.text.endswith(("AM.", "PM."))
    assert not time_said.calls
    assert f"{now:%B %Y}" in date_said.text
