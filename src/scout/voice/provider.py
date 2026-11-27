"""Pluggable speech-to-text and text-to-speech provider.

Scout can speak and listen entirely locally (Gemini transcription, OS voice).
This module adds an optional HTTP voice API in front of both: when
`SCOUT_VOICE_API_URL` is set, recordings are transcribed by that API and final
answers are synthesized there. The local engines stay as a fallback, so a voice
API outage degrades instead of disabling Scout.

The default contract is the widely used OpenAI-compatible one:

    POST {base}/audio/transcriptions   multipart: file, model, response_format
                                       -> {"text": "..."}   (or plain text)

    POST {base}/audio/speech           json: input, voice, model, response_format
                                       -> audio bytes       (or JSON + base64)

Both paths, the models and the voice are configurable, so a service with a
different route layout works without code changes. A service with a different
payload shape needs one small adapter method.
"""

from __future__ import annotations

import base64
import json
from abc import ABC, abstractmethod
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from scout.multipart import multipart_body
from scout.security import redact_secrets

MAX_SPEECH_CHARS = 1_200
MAX_ERROR_BODY = 300
MAX_RESPONSE_BYTES = 25_000_000


class VoiceError(Exception):
    """Raised when the voice API is misconfigured or a request fails."""


class VoiceProvider(ABC):
    """The two capabilities Scout needs from any voice backend."""

    name = "voice"

    @abstractmethod
    def transcribe(self, wav: bytes, *, mime_type: str = "audio/wav") -> str:
        """Return the spoken text, or raise VoiceError."""

    @abstractmethod
    def synthesize(self, text: str) -> bytes:
        """Return audio bytes (WAV preferred), or raise VoiceError."""


class HttpVoiceProvider(VoiceProvider):
    """OpenAI-compatible voice API over plain HTTP(S)."""

    name = "http"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        voice: str = "",
        tts_model: str = "",
        stt_model: str = "",
        stt_path: str = "/audio/transcriptions",
        tts_path: str = "/audio/speech",
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self.voice = voice.strip()
        self.tts_model = tts_model.strip()
        self.stt_model = stt_model.strip()
        self.stt_path = stt_path.strip() or "/audio/transcriptions"
        self.tts_path = tts_path.strip() or "/audio/speech"
        self.timeout = timeout
        self._validate_base_url()

    def _validate_base_url(self) -> None:
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise VoiceError(
                "SCOUT_VOICE_API_URL must be a full http:// or https:// base URL, "
                "for example https://voice.example.com/v1."
            )
        if parsed.username or parsed.password:
            raise VoiceError("SCOUT_VOICE_API_URL must not contain embedded credentials.")

    def _endpoint(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _headers(self, content_type: str) -> dict[str, str]:
        headers = {"Content-Type": content_type, "Accept": "application/json, audio/*"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _request(self, request: Request) -> tuple[bytes, str]:
        try:
            with urlopen(  # noqa: S310 - user-configured API
                request, timeout=self.timeout
            ) as response:
                body = response.read(MAX_RESPONSE_BYTES + 1)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise VoiceError("The voice API response was larger than 25 MB; refused.")
                content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
                return body, content_type.lower()
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(MAX_ERROR_BODY + 1).decode("utf-8", errors="replace")
            except Exception:  # pragma: no cover - error body is best effort
                detail = ""
            detail = redact_secrets(detail[:MAX_ERROR_BODY].strip(), [self._api_key])
            suffix = f" {detail}" if detail else ""
            raise VoiceError(f"The voice API returned HTTP {exc.code}.{suffix}") from exc
        except URLError as exc:
            raise VoiceError(f"Could not reach the voice API: {exc.reason}") from exc
        except (OSError, ValueError) as exc:
            raise VoiceError(f"The voice API request failed: {exc}") from exc

    def transcribe(self, wav: bytes, *, mime_type: str = "audio/wav") -> str:
        if not wav:
            raise VoiceError("There is no audio to transcribe.")
        fields = {"response_format": "json"}
        if self.stt_model:
            fields["model"] = self.stt_model
        body, content_type = multipart_body(
            fields,
            filename="audio.wav",
            file_bytes=wav,
            file_type=mime_type,
        )
        request = Request(
            self._endpoint(self.stt_path),
            data=body,
            headers=self._headers(content_type),
            method="POST",
        )
        payload, response_type = self._request(request)
        text = ""
        if "json" in response_type:
            try:
                parsed = json.loads(payload.decode("utf-8", errors="replace"))
            except ValueError as exc:
                raise VoiceError("The voice API returned invalid JSON for transcription.") from exc
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or parsed.get("transcript") or "")
        else:
            text = payload.decode("utf-8", errors="replace")
        cleaned = " ".join(text.split())
        if not cleaned:
            raise VoiceError("No speech was detected in the recording.")
        return cleaned

    def synthesize(self, text: str) -> bytes:
        cleaned = " ".join(str(text).split()).strip()
        if not cleaned:
            raise VoiceError("There is no text to speak.")
        payload: dict[str, str] = {
            "input": cleaned[:MAX_SPEECH_CHARS],
            "response_format": "wav",
        }
        if self.voice:
            payload["voice"] = self.voice
        if self.tts_model:
            payload["model"] = self.tts_model
        request = Request(
            self._endpoint(self.tts_path),
            data=json.dumps(payload).encode("utf-8"),
            headers=self._headers("application/json"),
            method="POST",
        )
        body, response_type = self._request(request)
        if not body:
            raise VoiceError("The voice API returned no audio.")
        if "json" in response_type:
            try:
                parsed = json.loads(body.decode("utf-8", errors="replace"))
            except ValueError as exc:
                raise VoiceError("The voice API returned invalid JSON for speech.") from exc
            if not isinstance(parsed, dict):
                raise VoiceError("The voice API returned an unexpected speech payload.")
            encoded = parsed.get("audio") or parsed.get("audio_base64") or parsed.get("data")
            if not encoded:
                raise VoiceError("The voice API response did not contain audio.")
            try:
                return base64.b64decode(encoded)
            except (ValueError, TypeError) as exc:
                raise VoiceError("The voice API audio was not valid base64.") from exc
        return body


def voice_provider_from_settings(settings: object) -> HttpVoiceProvider | None:
    """Build the configured cloud voice provider, or None when unset."""
    url = str(getattr(settings, "voice_api_url", "") or "").strip()
    if not url:
        return None
    return HttpVoiceProvider(
        base_url=url,
        api_key=str(getattr(settings, "voice_api_key", "") or ""),
        voice=str(getattr(settings, "voice_api_voice", "") or ""),
        tts_model=str(getattr(settings, "voice_api_tts_model", "") or ""),
        stt_model=str(getattr(settings, "voice_api_stt_model", "") or ""),
        stt_path=str(getattr(settings, "voice_api_stt_path", "") or "/audio/transcriptions"),
        tts_path=str(getattr(settings, "voice_api_tts_path", "") or "/audio/speech"),
        timeout=float(getattr(settings, "voice_api_timeout", 30.0) or 30.0),
    )
