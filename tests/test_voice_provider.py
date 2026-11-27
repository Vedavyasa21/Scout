"""Cloud voice API: request shape, auth, decoding and safe errors."""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from scout.voice.provider import HttpVoiceProvider, VoiceError, voice_provider_from_settings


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


def _provider(**overrides) -> HttpVoiceProvider:
    defaults = {
        "base_url": "https://voice.example.com/v1/",
        "api_key": "super-secret-key",
        "voice": "scout",
        "tts_model": "tts-1",
        "stt_model": "whisper-1",
    }
    defaults.update(overrides)
    return HttpVoiceProvider(**defaults)


def test_invalid_base_url_is_rejected() -> None:
    with pytest.raises(VoiceError, match="http"):
        HttpVoiceProvider(base_url="voice.example.com")
    with pytest.raises(VoiceError, match="credentials"):
        HttpVoiceProvider(base_url="https://user:pass@voice.example.com")


def test_factory_is_none_without_a_url() -> None:
    settings = SimpleNamespace(voice_api_url="", voice_api_key="")
    assert voice_provider_from_settings(settings) is None


def test_factory_maps_settings() -> None:
    settings = SimpleNamespace(
        voice_api_url="https://voice.example.com/v1/",
        voice_api_key="key",
        voice_api_voice="alloy",
        voice_api_tts_model="tts",
        voice_api_stt_model="stt",
        voice_api_stt_path="/stt",
        voice_api_tts_path="/tts",
        voice_api_timeout=12.0,
    )
    provider = voice_provider_from_settings(settings)
    assert provider is not None
    assert provider.base_url == "https://voice.example.com/v1"
    assert provider.voice == "alloy"
    assert provider.stt_path == "/stt"
    assert provider.tts_path == "/tts"
    assert provider.timeout == 12.0


def test_transcribe_posts_multipart_and_parses_text(monkeypatch) -> None:
    seen: dict = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["headers"] = dict(request.header_items())
        seen["body"] = request.data
        return FakeResponse(b'{"text": "  open   notepad "}')

    monkeypatch.setattr("scout.voice.provider.urlopen", fake_urlopen)
    assert _provider().transcribe(b"RIFFfakewav") == "open notepad"
    assert seen["url"] == "https://voice.example.com/v1/audio/transcriptions"
    assert seen["headers"]["Authorization"] == "Bearer super-secret-key"
    assert b'name="model"' in seen["body"]
    assert b"whisper-1" in seen["body"]
    assert b'name="file"; filename="audio.wav"' in seen["body"]
    assert b"RIFFfakewav" in seen["body"]


def test_transcribe_accepts_plain_text(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.voice.provider.urlopen",
        lambda request, timeout: FakeResponse(b"  hello  world\n", "text/plain"),
    )
    assert _provider().transcribe(b"RIFF") == "hello world"


def test_empty_transcript_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.voice.provider.urlopen",
        lambda request, timeout: FakeResponse(b'{"text": "   "}'),
    )
    with pytest.raises(VoiceError, match="No speech"):
        _provider().transcribe(b"RIFF")


def test_synthesize_posts_json_and_returns_audio(monkeypatch) -> None:
    seen: dict = {}

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["payload"] = json.loads(request.data.decode())
        return FakeResponse(b"RIFFaudio", "audio/wav")

    monkeypatch.setattr("scout.voice.provider.urlopen", fake_urlopen)
    audio = _provider().synthesize("  Hello   there  ")
    assert audio == b"RIFFaudio"
    assert seen["url"] == "https://voice.example.com/v1/audio/speech"
    assert seen["payload"]["input"] == "Hello there"
    assert seen["payload"]["voice"] == "scout"
    assert seen["payload"]["model"] == "tts-1"
    assert seen["payload"]["response_format"] == "wav"


def test_synthesize_decodes_base64_json(monkeypatch) -> None:
    encoded = base64.b64encode(b"RIFFencoded").decode()
    body = json.dumps({"audio": encoded}).encode()
    monkeypatch.setattr(
        "scout.voice.provider.urlopen",
        lambda request, timeout: FakeResponse(body),
    )
    assert _provider().synthesize("hi") == b"RIFFencoded"


def test_http_error_is_reported_and_key_is_redacted(monkeypatch) -> None:
    def fail(request, timeout):
        raise HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b"invalid key super-secret-key"),
        )

    monkeypatch.setattr("scout.voice.provider.urlopen", fail)
    with pytest.raises(VoiceError) as excinfo:
        _provider().transcribe(b"RIFF")
    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "super-secret-key" not in message
    assert "redacted" in message


def test_missing_audio_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "scout.voice.provider.urlopen",
        lambda request, timeout: FakeResponse(b"{}"),
    )
    with pytest.raises(VoiceError, match="did not contain audio"):
        _provider().synthesize("hi")


def test_doctor_reports_voice_api_configuration(settings) -> None:
    from scout.cli.doctor import FAIL, OK, _check_voice_api

    assert _check_voice_api(settings) is None

    bad = settings.model_copy(update={"voice_api_url": "voice.example.com"})
    assert _check_voice_api(bad).status == FAIL

    good = settings.model_copy(
        update={
            "voice_api_url": "https://voice.example.com/v1",
            "voice_api_voice": "scout",
        }
    )
    check = _check_voice_api(good)
    assert check.status == OK
    assert "voice.example.com" in check.detail
