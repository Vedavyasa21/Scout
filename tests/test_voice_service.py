"""Cloud-first voice selection and local fallback behaviour."""

from __future__ import annotations

import pytest

from scout.providers import ModelProvider, ProviderError
from scout.voice import Recording, service
from scout.voice.provider import VoiceError

RECORDING = Recording(wav=b"RIFFfake", duration=0.5)


class FakeModel(ModelProvider):
    def __init__(self, text: str = "from the model") -> None:
        super().__init__(model="fake", api_key="unused")
        self.text = text
        self.calls = 0

    def complete(self, **kwargs):  # pragma: no cover - unused
        raise NotImplementedError

    def transcribe_audio(self, data: bytes, *, mime_type: str = "audio/wav") -> str:
        self.calls += 1
        return self.text


class FakeCloud:
    def __init__(self, *, text: str = "from the cloud", audio: bytes = b"RIFFcloud") -> None:
        self.text = text
        self.audio = audio
        self.transcribe_calls = 0
        self.speak_calls = 0

    def transcribe(self, wav: bytes, *, mime_type: str = "audio/wav") -> str:
        self.transcribe_calls += 1
        return self.text

    def synthesize(self, text: str) -> bytes:
        self.speak_calls += 1
        return self.audio


def test_cloud_transcription_is_used_when_configured(monkeypatch, settings) -> None:
    cloud = FakeCloud()
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: cloud)
    model = FakeModel()
    assert service.transcribe_recording(settings, model, RECORDING) == "from the cloud"
    assert cloud.transcribe_calls == 1
    assert model.calls == 0


def test_cloud_transcription_falls_back_to_the_model(monkeypatch, settings) -> None:
    class BrokenCloud(FakeCloud):
        def transcribe(self, wav: bytes, *, mime_type: str = "audio/wav") -> str:
            raise VoiceError("service down")

    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: BrokenCloud())
    model = FakeModel("gemini transcript")
    assert service.transcribe_recording(settings, model, RECORDING) == "gemini transcript"
    assert model.calls == 1


def test_invalid_voice_config_falls_back_to_the_model(monkeypatch, settings) -> None:
    def boom(_settings):
        raise VoiceError("bad URL")

    monkeypatch.setattr(service, "voice_provider_from_settings", boom)
    model = FakeModel("fallback")
    assert service.transcribe_recording(settings, model, RECORDING) == "fallback"


def test_cloud_speech_plays_audio(monkeypatch, settings) -> None:
    cloud = FakeCloud()
    played: list[bytes] = []
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: cloud)
    monkeypatch.setattr(service, "play_audio", lambda data: played.append(data) or True)
    assert service.speak_reply(settings, "hello") is True
    assert played == [b"RIFFcloud"]
    assert cloud.speak_calls == 1


def test_playback_failure_falls_back_to_os_voice(monkeypatch, settings) -> None:
    spoken: list[tuple[str, int]] = []
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: FakeCloud())
    monkeypatch.setattr(service, "play_audio", lambda data: False)
    monkeypatch.setattr(
        "scout.voice.tts.speak", lambda text, rate=0: spoken.append((text, rate)) or True
    )
    assert service.speak_reply(settings, "hello") is True
    assert spoken == [("hello", settings.speech_rate)]


def test_synthesis_failure_falls_back_to_os_voice(monkeypatch, settings) -> None:
    class BrokenCloud(FakeCloud):
        def synthesize(self, text: str) -> bytes:
            raise VoiceError("no voice")

    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: BrokenCloud())
    monkeypatch.setattr("scout.voice.tts.speak", lambda text, rate=0: True)
    assert service.speak_reply(settings, "hello") is True


def test_no_cloud_config_keeps_local_transcription(monkeypatch, settings) -> None:
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: None)
    model = FakeModel("local")
    assert service.transcribe_recording(settings, model, RECORDING) == "local"
    assert model.calls == 1


def test_empty_speech_is_not_sent(monkeypatch, settings) -> None:
    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: FakeCloud())
    assert service.speak_reply(settings, "   ") is False


def test_groq_is_preferred_for_transcription(monkeypatch, settings) -> None:
    configured = settings.model_copy(update={"groq_api_key": "gsk_key"})
    calls: list[bytes] = []

    def fake_transcribe(self, data, *, mime_type="audio/wav"):
        calls.append(data)
        return "groq transcript"

    monkeypatch.setattr("scout.providers.groq.GroqProvider.transcribe_audio", fake_transcribe)
    model = FakeModel("gemini transcript")
    assert service.transcribe_recording(configured, model, RECORDING) == "groq transcript"
    assert calls == [RECORDING.wav]
    assert model.calls == 0


def test_groq_failure_falls_back_to_the_primary(monkeypatch, settings) -> None:
    configured = settings.model_copy(update={"groq_api_key": "gsk_key"})

    def fail(self, data, *, mime_type="audio/wav"):
        raise ProviderError("groq down")

    monkeypatch.setattr("scout.providers.groq.GroqProvider.transcribe_audio", fail)
    model = FakeModel("gemini fallback")
    assert service.transcribe_recording(configured, model, RECORDING) == "gemini fallback"
    assert model.calls == 1


def test_stt_provider_gemini_disables_groq(monkeypatch, settings) -> None:
    configured = settings.model_copy(update={"groq_api_key": "gsk_key", "stt_provider": "gemini"})
    model = FakeModel("gemini transcript")
    assert service.transcribe_recording(configured, model, RECORDING) == "gemini transcript"
    assert model.calls == 1


def test_primary_groq_provider_is_not_wrapped_twice(settings) -> None:
    configured = settings.model_copy(update={"provider": "groq", "groq_api_key": "gsk"})

    class GroqModel(FakeModel):
        name = "groq"

    primary = GroqModel("groq direct")
    assert service.transcription_provider(configured, primary) is primary


def test_model_transcription_error_is_not_swallowed(monkeypatch, settings) -> None:
    class FailingModel(FakeModel):
        def transcribe_audio(self, data: bytes, *, mime_type: str = "audio/wav") -> str:
            raise ProviderError("model unavailable")

    monkeypatch.setattr(service, "voice_provider_from_settings", lambda _settings: None)
    with pytest.raises(ProviderError, match="model unavailable"):
        service.transcribe_recording(settings, FailingModel(), RECORDING)


def test_speech_falls_back_when_groq_is_rate_limited(settings) -> None:
    from scout.providers.groq import NoSpeechError
    from scout.providers.hybrid import HybridProvider

    class Engine:
        model, request_timeout = "m", 5.0

        def __init__(self, name, result) -> None:
            self.name, self.result, self.calls = name, result, 0

        def transcribe_audio(self, _data, *, mime_type="audio/wav") -> str:
            self.calls += 1
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    configured = settings.model_copy(update={"groq_api_key": "k"})
    limited = Engine("groq", ProviderError("Groq returned HTTP 429."))
    hybrid = HybridProvider(primary=limited, fallback=Engine("gemini", "open notepad"))
    assert service.transcribe_recording(configured, hybrid, RECORDING) == "open notepad"
    assert limited.calls == 1  # asking again would only use up more of the limit

    silent = HybridProvider(primary=Engine("groq", NoSpeechError("x")), fallback=limited)
    with pytest.raises(NoSpeechError):
        service.transcribe_recording(configured, silent, RECORDING)
    assert limited.calls == 1


def test_offline_model_takes_over_when_the_cloud_cannot(monkeypatch, settings) -> None:
    from types import SimpleNamespace

    from scout.providers.groq import NoSpeechError
    from scout.voice import vosk_wake

    monkeypatch.setattr(vosk_wake, "transcribe_local", lambda _wav: "open notepad")

    class Failing(FakeModel):
        error: Exception = ProviderError("Groq returned HTTP 429")

        def transcribe_audio(self, data: bytes, *, mime_type: str = "audio/wav") -> str:
            self.calls += 1
            raise self.error

    model = Failing()
    assert service.transcribe_recording(settings, model, RECORDING) == "open notepad"
    model.error = NoSpeechError("silence")  # the cloud listened: nothing was said
    with pytest.raises(NoSpeechError):
        service.transcribe_recording(settings, model, RECORDING)

    offline = FakeModel()
    offline.monitor = SimpleNamespace(is_online=lambda: False)
    assert service.transcribe_recording(settings, offline, RECORDING) == "open notepad"
    private = settings.model_copy(update={"stt_provider": "local"})
    assert service.transcribe_recording(private, FakeModel(), RECORDING) == "open notepad"
    assert offline.calls == 0

    def missing(_wav: bytes) -> str:
        raise RuntimeError("no model")

    monkeypatch.setattr(vosk_wake, "transcribe_local", missing)
    model.error = ProviderError("Groq returned HTTP 429")
    with pytest.raises(ProviderError, match="429"):
        service.transcribe_recording(settings, model, RECORDING)
