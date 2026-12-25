"""Groq: OpenAI-compatible turns, tool calls, Whisper upload and key safety."""

from __future__ import annotations

import io
import json
import time
from urllib.error import HTTPError

import pytest

from scout.config import MissingCredentialError
from scout.providers import (
    AssistantTurn,
    ProviderError,
    ToolCall,
    ToolTurn,
    UserTurn,
    create_provider,
)
from scout.providers import groq as groq_module
from scout.providers.groq import GroqProvider, _to_messages


class FakeResponse:
    def __init__(self, body: bytes, content_type: str = "application/json") -> None:
        self._body = body
        self.headers = {"Content-Type": content_type}

    def read(self, amount: int = -1) -> bytes:
        return self._body if amount < 0 else self._body[:amount]

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _provider() -> GroqProvider:
    return GroqProvider(
        model="llama-test",
        api_key="gsk_super_secret",
        stt_model="whisper-large-v3-turbo",
    )


def test_turns_become_openai_messages_with_stable_tool_ids() -> None:
    messages = _to_messages(
        "system prompt",
        [
            UserTurn("check the os"),
            AssistantTurn(
                text=None,
                tool_calls=[ToolCall(name="get_os_info", arguments={}, call_id="call_1")],
            ),
            ToolTurn(call_id="call_1", name="get_os_info", payload={"ok": True}),
            AssistantTurn(text="All good."),
        ],
    )
    assert messages[0] == {"role": "system", "content": "system prompt"}
    assert messages[1] == {"role": "user", "content": "check the os"}
    assistant = messages[2]
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert assistant["tool_calls"][0]["function"]["name"] == "get_os_info"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {}
    assert messages[3]["role"] == "tool"
    assert messages[3]["tool_call_id"] == "call_1"
    assert json.loads(messages[3]["content"]) == {"ok": True}
    assert messages[4] == {"role": "assistant", "content": "All good."}


def test_empty_tool_call_ids_are_filled_in() -> None:
    messages = _to_messages(
        "s",
        [
            AssistantTurn(tool_calls=[ToolCall(name="t", arguments={}, call_id="")]),
            ToolTurn(call_id="", name="t", payload={"ok": True}),
        ],
    )
    assert messages[1]["tool_calls"][0]["id"] == "scout_call_1"
    assert messages[2]["tool_call_id"] == "scout_call_1"


def test_complete_posts_tools_and_parses_a_tool_call(monkeypatch) -> None:
    seen: dict = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = dict(request.header_items()).get("Authorization")
        seen["payload"] = json.loads(request.data.decode())
        return FakeResponse(
            json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "Let me check.",
                                "tool_calls": [
                                    {
                                        "id": "c9",
                                        "type": "function",
                                        "function": {
                                            "name": "get_os_info",
                                            "arguments": '{"x": 1}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ).encode()
        )

    monkeypatch.setattr("scout.providers.groq.urlopen", fake_urlopen)
    reply = _provider().complete(
        system="sys",
        turns=[UserTurn("hi")],
        tools=[
            {
                "name": "get_os_info",
                "description": "os",
                "parameters": {"type": "object", "properties": {}},
            }
        ],
    )
    assert reply.text == "Let me check."
    assert reply.tool_calls[0].name == "get_os_info"
    assert reply.tool_calls[0].arguments == {"x": 1}
    assert reply.tool_calls[0].call_id == "c9"
    assert seen["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert seen["auth"] == "Bearer gsk_super_secret"
    assert seen["payload"]["model"] == "llama-test"
    assert seen["payload"]["tools"][0]["function"]["name"] == "get_os_info"
    assert seen["payload"]["tool_choice"] == "auto"


def test_transcribe_uploads_wav_as_multipart(monkeypatch) -> None:
    seen: dict = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["body"] = request.data
        return FakeResponse(b'{"text": "  open   notepad "}')

    monkeypatch.setattr("scout.providers.groq.urlopen", fake_urlopen)
    assert _provider().transcribe_audio(b"RIFFfake") == "open notepad"
    assert seen["url"] == "https://api.groq.com/openai/v1/audio/transcriptions"
    assert b'filename="audio.wav"' in seen["body"]
    assert b"whisper-large-v3-turbo" in seen["body"]
    assert b"RIFFfake" in seen["body"]


def test_transcribe_empty_response_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.providers.groq.urlopen",
        lambda request, timeout: FakeResponse(b'{"text": "  "}'),
    )
    with pytest.raises(ProviderError, match="No speech"):
        _provider().transcribe_audio(b"RIFF")


def test_http_error_redacts_the_key(monkeypatch) -> None:
    def fail(request, timeout):
        raise HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b"invalid api key gsk_super_secret"),
        )

    monkeypatch.setattr("scout.providers.groq.urlopen", fail)
    with pytest.raises(ProviderError) as excinfo:
        _provider().complete(system="s", turns=[UserTurn("hi")], tools=[])
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "gsk_super_secret" not in message
    assert "redacted" in message


def test_empty_choices_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.providers.groq.urlopen",
        lambda request, timeout: FakeResponse(b'{"choices": []}'),
    )
    with pytest.raises(ProviderError, match="no choices"):
        _provider().complete(system="s", turns=[UserTurn("hi")], tools=[])


def test_factory_builds_groq_and_requires_its_own_key(settings) -> None:
    configured = settings.model_copy(update={"provider": "groq", "groq_api_key": "gsk_own_key"})
    provider = create_provider(configured)
    assert provider.name == "groq"
    assert provider.stt_model == configured.groq_stt_model

    missing = settings.model_copy(
        update={"provider": "groq", "groq_api_key": "", "api_key": "gemini-key"}
    )
    with pytest.raises(MissingCredentialError, match="SCOUT_GROQ_API_KEY"):
        create_provider(missing)


def test_doctor_reports_the_transcription_engine(settings) -> None:
    from scout.cli.doctor import OK, WARN, _check_transcription

    native = _check_transcription(settings)
    assert native.status == OK
    assert "gemini" in native.detail.lower()

    groq = settings.model_copy(update={"groq_api_key": "gsk"})
    check = _check_transcription(groq)
    assert check.status == OK
    assert "Groq" in check.detail

    forced_without_key = settings.model_copy(update={"stt_provider": "groq"})
    assert _check_transcription(forced_without_key).status == WARN


def _scripted(monkeypatch, replies):
    """A Groq provider whose HTTP layer answers from `replies`; records the models used."""
    import json as _json

    from scout.providers import groq as groq_module

    used: list[str] = []

    def fake_request(self, request, *, wait_on_limit=True):
        body = request.data
        used.append(_json.loads(body)["model"] if body[:1] == b"{" else "audio")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(groq_module.GroqProvider, "_request", fake_request)
    return groq_module.GroqProvider(model="openai/gpt-oss-20b", api_key="k"), used


@pytest.mark.parametrize(
    ("status", "detail"), [(429, ""), (400, "Failed to parse tool call arguments as JSON")]
)
def test_limited_or_confused_model_hands_over_to_the_next_one(monkeypatch, status, detail) -> None:
    limited = ProviderError("Groq refused.")
    limited.status, limited.detail = status, detail
    answer = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
    provider, used = _scripted(monkeypatch, [limited, answer])
    assert provider.complete(system="s", turns=[UserTurn(text="x")], tools=[]).text == "hi"
    assert used == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]


def test_unclear_audio_is_rejected_instead_of_becoming_a_task(monkeypatch) -> None:
    from scout.providers.groq import NoSpeechError

    noise = {"text": "Thank you.", "segments": [
        {"text": " Thank you.", "avg_logprob": -0.8, "no_speech_prob": 0.9}]}  # fmt: skip
    clear = {"text": "x", "segments": [
        {"text": " Open YouTube.", "avg_logprob": -0.2, "no_speech_prob": 0.01}]}  # fmt: skip
    provider, _used = _scripted(monkeypatch, [noise, clear])
    with pytest.raises(NoSpeechError):
        provider.transcribe_audio(b"RIFF")
    assert provider.transcribe_audio(b"RIFF") == "Open YouTube."


def test_tool_schemas_keep_an_argument_named_like_a_keyword() -> None:
    from scout.providers.groq import _slim

    schema = {"type": "object", "additionalProperties": False, "required": ["maximum"],
              "properties": {"maximum": {"type": "integer", "maximum": 5}}}  # fmt: skip
    assert _slim(schema) == {
        "type": "object", "required": ["maximum"], "properties": {"maximum": {"type": "integer"}}
    }  # fmt: skip


def test_a_limited_model_is_skipped_until_its_limit_resets(monkeypatch) -> None:
    limited = ProviderError("Groq refused.")
    limited.status, limited.detail = 429, "Please try again in 1h2m3.5s."
    answer = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
    provider, used = _scripted(monkeypatch, [limited, answer, answer, answer])

    def ask() -> None:
        provider.complete(system="s", turns=[UserTurn(text="x")], tools=[])

    ask()
    ask()
    assert used == ["openai/gpt-oss-20b", "openai/gpt-oss-120b", "openai/gpt-oss-120b"]
    groq_module._LIMITED_UNTIL["openai/gpt-oss-20b"] = 0.0  # the limit has reset
    ask()
    assert used[-1] == "openai/gpt-oss-20b"


def test_when_every_model_is_limited_the_soonest_is_tried(monkeypatch) -> None:
    from scout.providers.groq import CHAT_STAND_INS

    answer = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
    provider, used = _scripted(monkeypatch, [answer])
    later = time.monotonic() + 100
    groq_module._LIMITED_UNTIL.update({m: later + i for i, m in enumerate(CHAT_STAND_INS)})

    provider.complete(system="s", turns=[UserTurn(text="x")], tools=[])

    assert used == [CHAT_STAND_INS[0]]


@pytest.mark.parametrize(
    ("said", "seconds"), [("6.9s", 6.9), ("250ms", 0.25), ("7m12s", 432), ("1h2m3s", 3723)]
)
def test_rate_limit_waits_are_understood(said, seconds) -> None:
    from scout.providers.groq import _limit_wait

    assert _limit_wait(f"Rate limit reached. Please try again in {said}.") == seconds


def test_speech_remembers_a_limited_whisper_model_between_recordings(settings, monkeypatch) -> None:
    from scout.voice import Recording, service

    asked: list[str] = []

    def fake_request(self, request, *, wait_on_limit=True):
        model = "turbo" if b"whisper-large-v3-turbo" in request.data else "large"
        asked.append(model)
        if model == "large":
            limited = ProviderError("Groq refused.")
            limited.status, limited.detail = 429, "Please try again in 9m0s."
            raise limited
        return {"text": "open chrome"}

    monkeypatch.setattr(GroqProvider, "_request", fake_request)
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: None)
    spoken = settings.model_copy(update={"stt_provider": "groq", "groq_api_key": "k"})
    recording = Recording(wav=b"RIFF", duration=1.0)

    for _ in range(2):
        assert service.transcribe_recording(spoken, object(), recording) == "open chrome"

    assert asked == ["large", "turbo", "turbo"]
