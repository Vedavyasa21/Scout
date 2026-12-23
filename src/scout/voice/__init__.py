"""Push-to-talk voice input: record a WAV clip and transcribe it with Gemini."""

from __future__ import annotations

import contextlib
import io
import re
import threading
import time
import wave
from array import array
from collections.abc import Callable
from dataclasses import dataclass

from scout.providers import ModelProvider, ProviderError

SAMPLERATE = 16000
CHANNELS = 1
BLOCK_SECONDS = 0.03
SPEECH_RMS = 500.0  # int16 RMS; normal speech is well above room noise


class VoiceError(Exception):
    """Raised when audio capture is unavailable or fails."""


@dataclass(frozen=True)
class Recording:
    wav: bytes
    duration: float


# Adapted from Freefall (MIT, github.com/walidboulanouar/freefall): audio/utterance.py.
# Non-speech tags speech-to-text writes for noise: [BLANK_AUDIO], (coughing), *laughs*, ♪.
_NOISE_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|[♪♫]+")
_STOP_WORDS = {
    "stop", "stop it", "stop now", "stop that", "stop stop", "cancel", "cancel that",
    "cancel it", "abort", "never mind", "nevermind", "forget it", "nothing",
}  # fmt: skip
# The whole utterance must match, so "close Notepad" stays a task.
_GOODBYE = re.compile(
    r"(?:(?:you can|you may|can you|now|just) )*"
    r"(?:(?:go )?(?:back )?(?:to )?sleep(?: mode)?|(?:good ?)?bye(?: bye)?"
    r"|go away|that'?s all|that is all|we'?re done|dismiss|exit|quit"
    r"|(?:close|hide)(?: (?:the )?(?:scout|yourself|panel|overlay|assistant))?)(?: now)?"
)
# What Whisper writes for silence or room noise; never a real request.
_HALLUCINATIONS = {
    "thank you",
    "thank you very much",
    "thank you so much",
    "thanks for watching",
    "thank you for watching",
    "you",
}
_POLITE = re.compile(r"^(?:(?:hey|ok|okay|please|scout)\s+)+|(?:\s+(?:please|scout))+$")


def clean_transcript(text: str) -> str:
    """The spoken words only; "" when the transcript holds nothing but noise tags."""
    words = " ".join(_NOISE_TAGS.sub(" ", text or "").split())
    return words if any(ch.isalnum() for ch in words) else ""


def _bare(text: str) -> str:
    s = re.sub(r"[^\w' ]", " ", clean_transcript(text).lower())
    s = re.sub(r"^(.+?)(?: \1)+$", r"\1", " ".join(s.split()))  # "close close"
    return _POLITE.sub("", s).strip()


# How speech-to-text spells the wake phrase.
_WAKE_HEAD = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|a)\W+)?(?:scouts?|scott|scoot|scot|malvi|mulvey)\b\W*"
    r"|^.*\bhey\W+(?:scouts?|scott|scoot|scot|malvi|mulvey|claude)\b\W*",
    re.IGNORECASE,
)


def strip_wake(text: str) -> str:
    """The request without its wake phrase: "Hey Scout, open Notepad." -> "open Notepad."."""
    return _WAKE_HEAD.sub("", text, count=1).strip()


# "Scout" itself is already stripped, so "turn off" here was "turn off Scout".
_POWER_OFF = re.compile(
    r"(?:(?:you can|can you|now|just) )*(?:stop listening|(?:turn|switch|power) "
    r"(?:off(?: (?:yourself|the mic|the microphone))?|(?:yourself|scout) off))(?: now)?"
)


def is_power_off(text: str) -> bool:
    """True for "turn off Scout" or "stop listening": the microphone goes off too."""
    return _POWER_OFF.fullmatch(_bare(text)) is not None


# "okay" and "sure" are left out: too common in speech that is not for Scout.
_YES = re.compile(r"(?:yes|yeah|yep)(?: (?:yes|please|scout|do it|go ahead|allow(?: it)?))*|do it|go ahead|allow(?: it)?")  # fmt: skip
_NO = re.compile(r"(?:no|nope)(?: (?:no|thanks|thank you|scout|don'?t(?: do it)?))*|don'?t(?: do it)?|do not|deny")  # fmt: skip


def yes_or_no(text: str) -> bool | None:
    """The answer to an approval question; None when the sentence is not one."""
    bare = _bare(text)
    return True if _YES.fullmatch(bare) else False if _NO.fullmatch(bare) else None


def is_stop(text: str) -> bool:
    """True when the whole utterance is a stop word, so "stop the timer" stays a task."""
    return _bare(text) in _STOP_WORDS


def is_goodbye(text: str) -> bool:
    """True when the user ends a conversation ("goodbye", "that's all", "go to sleep")."""
    return _GOODBYE.fullmatch(_bare(text)) is not None


def is_hallucination(text: str) -> bool:
    """True for what Whisper writes when it hears only noise or a cut-off word."""
    cut_off = text.rstrip().endswith(("...", "…")) and len(text.split()) <= 2  # "To..."
    return cut_off or _bare(text) in _HALLUCINATIONS


def mic_device(value: str) -> int | str | None:
    """SCOUT_MIC_DEVICE as sounddevice takes it: an index, part of a name, or default."""
    value = value.strip()
    return int(value) if value.isdigit() else (value or None)


def encode_wav(pcm: bytes, samplerate: int = SAMPLERATE, channels: int = CHANNELS) -> bytes:
    """Wrap raw 16-bit PCM in a mono WAV container."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(samplerate)
        handle.writeframes(pcm)
    return buffer.getvalue()


def rms(pcm: bytes) -> float:
    """Root-mean-square level of little-endian int16 samples."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    total = sum(sample * sample for sample in samples)
    return (total / len(samples)) ** 0.5


def record_wav(
    *,
    max_seconds: float = 15.0,
    silence_seconds: float = 1.2,
    start_timeout: float = 6.0,
    threshold: float = SPEECH_RMS,
    samplerate: int = SAMPLERATE,
    device: int | str | None = None,
    cancel_event: threading.Event | None = None,
    on_level: Callable[[float], None] | None = None,
    adaptive: bool = True,
) -> Recording | None:
    """Record until the speaker pauses. Returns None when nobody speaks or cancelled.

    Stops after `max_seconds`, once `silence_seconds` of quiet follows speech,
    or immediately when `cancel_event` is set. Adaptive noise tracking adjusts
    the trigger threshold to the room's ambient level so both quiet mics and
    noisier environments work smoothly.
    """
    try:
        import sounddevice as sd
    except Exception as exc:  # pragma: no cover - optional dependency
        raise VoiceError("Voice input needs sounddevice. Run: pip install sounddevice") from exc

    block = int(samplerate * BLOCK_SECONDS)
    pre_roll: list[bytes] = []
    captured: list[bytes] = []
    speech_started = False
    silence_for = 0.0
    waited = 0.0
    noise_floor = threshold * 0.35
    started_at = time.perf_counter()

    try:
        with sd.InputStream(
            samplerate=samplerate,
            channels=CHANNELS,
            dtype="int16",
            blocksize=block,
            device=device,
        ) as stream:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                data, _overflowed = stream.read(block)
                chunk = bytes(data)
                elapsed = time.perf_counter() - started_at
                level = rms(chunk)
                if on_level is not None:
                    with contextlib.suppress(Exception):
                        on_level(level)

                if not speech_started:
                    if adaptive:
                        noise_floor = 0.92 * noise_floor + 0.08 * min(level, threshold * 2.0)
                        trigger = max(180.0, min(threshold, noise_floor * 2.2))
                    else:
                        trigger = threshold
                    loud = level >= trigger

                    pre_roll.append(chunk)
                    pre_roll = pre_roll[-10:]
                    waited += BLOCK_SECONDS
                    if loud:
                        speech_started = True
                        captured.extend(pre_roll)
                        silence_for = 0.0
                    elif waited >= start_timeout:
                        return None
                    continue

                trigger = (
                    max(140.0, min(threshold * 0.9, noise_floor * 1.8)) if adaptive else threshold
                )
                loud = level >= trigger
                captured.append(chunk)
                silence_for = 0.0 if loud else silence_for + BLOCK_SECONDS
                if silence_for >= silence_seconds or elapsed >= max_seconds:
                    break
    except VoiceError:
        raise
    except Exception as exc:
        raise VoiceError(f"Microphone capture failed: {exc}") from exc

    if cancel_event is not None and cancel_event.is_set():
        return None
    if not captured:
        return None
    pcm = b"".join(captured)
    duration = len(pcm) / (samplerate * 2)
    if duration < 0.2:
        return None
    return Recording(wav=encode_wav(pcm, samplerate), duration=duration)


def transcribe_wav(provider: ModelProvider, recording: Recording) -> str:
    """Transcribe a recording using the configured provider."""
    try:
        text = provider.transcribe_audio(recording.wav, mime_type="audio/wav")
    except ProviderError:
        raise
    except Exception as exc:  # defensive: never leak audio internals
        raise ProviderError(f"Voice transcription failed: {exc}") from exc
    transcript = " ".join(text.split())
    if not transcript:
        raise ProviderError("No speech was detected in the recording.")
    return transcript


from scout.voice.wake import (  # noqa: E402 - circular import guarded by module init order
    GlobalHotkeyListener,
    WakeWordListener,
    get_custom_enable_hook,
    get_custom_wake_detector,
    load_custom_code_feature,
    register_custom_enable_hook,
    register_custom_wake_detector,
    trigger_custom_enable_hook,
)

__all__ = [
    "BLOCK_SECONDS",
    "CHANNELS",
    "GlobalHotkeyListener",
    "Recording",
    "SAMPLERATE",
    "SPEECH_RMS",
    "VoiceError",
    "WakeWordListener",
    "encode_wav",
    "get_custom_enable_hook",
    "get_custom_wake_detector",
    "load_custom_code_feature",
    "record_wav",
    "register_custom_enable_hook",
    "register_custom_wake_detector",
    "rms",
    "strip_wake",
    "transcribe_wav",
    "trigger_custom_enable_hook",
]
