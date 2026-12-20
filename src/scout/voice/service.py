"""Cloud-first voice with the local engines as fallback.

`SCOUT_VOICE_API_URL` turns on the cloud provider. If it is unset, Scout behaves
exactly as before: Gemini transcribes and the OS speaks. If it is set but a call
fails, the local engine takes over and the failure is logged, so a voice API
outage never leaves the assistant mute or deaf.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from scout.logging import get_logger
from scout.providers import ProviderError
from scout.providers.groq import NoSpeechError
from scout.voice.playback import play_audio, stop_playback
from scout.voice.provider import VoiceError, voice_provider_from_settings

if TYPE_CHECKING:
    from scout.config import Settings
    from scout.providers import ModelProvider
    from scout.voice import Recording

logger = get_logger("voice")


def transcription_provider(settings: Settings, primary: ModelProvider) -> ModelProvider:
    """The provider Scout should use for speech-to-text.

    `SCOUT_STT_PROVIDER=auto` picks Groq when a Groq key exists, because hosted
    Whisper is fast and keeps the reasoning brain unchanged. `groq` forces it
    and `gemini` keeps the primary provider. A missing Groq key never breaks
    listening: the primary provider is used. When the primary already is Groq,
    it is returned unchanged.
    """
    # A hybrid brain led by Groq transcribes with Groq, then with its fallback.
    if getattr(getattr(primary, "primary", primary), "name", "") == "groq":
        return primary
    if settings.stt_provider == "gemini":
        return primary
    key = settings.groq_key
    if not key:
        if settings.stt_provider == "groq":
            logger.warning(
                "SCOUT_STT_PROVIDER=groq but no Groq API key is configured; "
                "using %s for transcription",
                getattr(primary, "name", "the primary provider"),
            )
        return primary
    from scout.providers.groq import GroqProvider

    return GroqProvider(
        model=settings.groq_model,
        api_key=key,
        stt_model=settings.groq_stt_model,
        stt_language=settings.stt_language,
        base_url=settings.groq_base_url,
        request_timeout=settings.request_timeout,
        max_retries=settings.max_retries,
    )


def transcribe_recording(
    settings: Settings,
    provider: ModelProvider,
    recording: Recording,
) -> str:
    """Transcribe with the best configured engine, falling back safely.

    Order: the optional voice API, then Groq Whisper when configured, then the
    primary provider (Gemini). A failure at either cloud step falls through to
    the next one instead of failing the request.
    """
    cloud = None
    try:
        cloud = voice_provider_from_settings(settings)
    except VoiceError as exc:
        logger.warning("voice API configuration is invalid: %s", exc)

    if cloud is not None:
        try:
            return cloud.transcribe(recording.wav)
        except VoiceError as exc:
            logger.warning("voice API transcription failed, using the next engine: %s", exc)

    stt = transcription_provider(settings, provider)
    if stt is not provider:
        try:
            return stt.transcribe_audio(recording.wav, mime_type="audio/wav")
        except NoSpeechError:
            raise
        except ProviderError as exc:
            logger.warning(
                "Groq transcription failed, using %s: %s",
                getattr(provider, "name", "the primary provider"),
                exc,
            )

    from scout.voice import transcribe_wav

    return transcribe_wav(provider, recording)


def stop_speaking() -> None:
    """Interrupt any active cloud or local spoken reply."""
    from scout.voice.tts import stop_speaking as stop_tts

    stop_playback()
    stop_tts()


def speak_reply(settings: Settings, text: str) -> bool:
    """Speak with the voice API when configured, else with the OS engine."""
    from scout.voice import tts

    cleaned = tts.prepare_speech_text(text)
    if not cleaned:
        return False

    cloud = None
    try:
        cloud = voice_provider_from_settings(settings)
    except VoiceError as exc:
        logger.warning("voice API configuration is invalid: %s", exc)

    if cloud is not None:
        try:
            audio = cloud.synthesize(cleaned)
        except VoiceError as exc:
            logger.warning("voice API speech failed, using the OS voice: %s", exc)
        else:
            if play_audio(audio):
                return True
            logger.warning("voice API audio could not be played, using the OS voice")

    voice = getattr(settings, "speech_voice", "").strip()
    if voice:
        return tts.speak(cleaned, rate=settings.speech_rate, voice=voice)
    return tts.speak(cleaned, rate=settings.speech_rate)
