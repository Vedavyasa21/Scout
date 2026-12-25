"""Groq provider adapter (OpenAI-compatible chat + Whisper transcription).

Groq speaks the OpenAI chat-completions shape, so this adapter translates
Scout's vendor-neutral turns to that format with a small amount of code and no
extra dependency (`urllib` is enough). The same provider also transcribes audio
with Groq's hosted Whisper models, which is how Scout can listen through Groq
while keeping Gemini as its reasoning brain.

Groq is a cloud service: it receives every message and any audio sent to it.
Use it only when that is acceptable, and keep audio local otherwise.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from scout.logging import get_logger
from scout.multipart import multipart_body
from scout.providers.base import (
    AssistantTurn,
    ModelProvider,
    ProviderCapabilities,
    ProviderError,
    ProviderReply,
    ToolCall,
    ToolTurn,
    Turn,
    UserTurn,
)
from scout.security import redact_secrets

logger = get_logger("providers.groq")

DEFAULT_BASE_URL = "https://api.groq.com/openai/v1"
MAX_ERROR_BODY = 500
MAX_RESPONSE_BYTES = 4_000_000
MAX_LIMIT_SKIP_SECONDS = 600.0  # daily limits free up bit by bit, so look again now and then
# Model -> when its rate limit resets. Shared: every recording gets a new provider object.
_LIMITED_UNTIL: dict[str, float] = {}


def _redacted(exc: Exception, api_key: str) -> str:
    return redact_secrets(str(exc), [api_key])


def _friendly_error(exc: Exception, api_key: str) -> str:
    message = _redacted(exc, api_key)
    lowered = message.lower()
    if "401" in lowered or "invalid api key" in lowered or "unauthorized" in lowered:
        return "Groq rejected the API key. Check SCOUT_GROQ_API_KEY."
    if "404" in lowered or "model" in lowered and "not found" in lowered:
        return "The configured Groq model was not found. Check SCOUT_GROQ_MODEL."
    if "429" in lowered or "rate limit" in lowered or "quota" in lowered:
        return "Groq rate limit or quota reached. Wait and retry."
    if "timeout" in lowered or "timed out" in lowered:
        return "The Groq request timed out. Check your connection or raise SCOUT_REQUEST_TIMEOUT."
    return f"Groq request failed: {message}"


OLD_RESULT_CHARS = 600


def _to_messages(system: str, turns: Sequence[Turn]) -> list[dict[str, Any]]:
    """Translate Scout turns into OpenAI-compatible chat messages."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    pending_ids: list[str] = []
    generated = 0
    # Results from earlier steps were already acted on; only recent ones go in full.
    recent = {id(t) for t in [t for t in turns if isinstance(t, ToolTurn)][-2:]}

    for turn in turns:
        if isinstance(turn, UserTurn):
            pending_ids = []
            messages.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            message: dict[str, Any] = {"role": "assistant"}
            if turn.text:
                message["content"] = turn.text
            else:
                message["content"] = None
            if turn.tool_calls:
                calls: list[dict[str, Any]] = []
                ids: list[str] = []
                for call in turn.tool_calls:
                    generated += 1
                    call_id = call.call_id or f"scout_call_{generated}"
                    ids.append(call_id)
                    calls.append(
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments, ensure_ascii=False),
                            },
                        }
                    )
                message["tool_calls"] = calls
                pending_ids = ids
            messages.append(message)
        elif isinstance(turn, ToolTurn):
            call_id = turn.call_id or (pending_ids.pop(0) if pending_ids else "")
            content = json.dumps(turn.payload, ensure_ascii=False, default=str)
            if id(turn) not in recent and len(content) > OLD_RESULT_CHARS:
                content = content[:OLD_RESULT_CHARS] + "… (shortened)"
            messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
    return messages


# The registry validates these limits on every call, so the model need not read them:
# the free tier allows 8,000 tokens a minute and every step resends the schemas.
_LOCAL_ONLY_KEYS = frozenset(
    {"minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "additionalProperties"}
)


def _slim(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            key: (
                {name: _slim(spec) for name, spec in value.items()}  # argument names, not keywords
                if key == "properties"
                else _slim(value)
            )
            for key, value in schema.items()
            if key not in _LOCAL_ONLY_KEYS and not (key == "required" and not value)
        }
    return schema


def _tool_specs(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec.get("description", ""),
                "parameters": _slim(spec.get("parameters", {"type": "object", "properties": {}})),
            },
        }
        for spec in tools
    ]


def _parse_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _limit_wait(detail: str) -> float | None:
    """Seconds until a rate limit resets: "try again in 6.9s", "7m12s" or "1h2m3s"."""
    found = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)(ms|s)", detail)
    if found is None:
        return None
    seconds = float(found.group(3)) / (1000 if found.group(4) == "ms" else 1)
    return int(found.group(1) or 0) * 3600 + int(found.group(2) or 0) * 60 + seconds


def _retry_delay(code: int, detail: str, attempt: int) -> float:
    """Back-off seconds. A 429 names its own reset; honour it."""
    if code == 429 and (wait := _limit_wait(detail)) is not None:
        return min(wait + 0.3, 25.0)
    return min(2 ** (attempt - 1), 4)


def _recover_failed_tool_call(exc: ProviderError) -> ProviderReply | None:
    """Groq rejects a call to a tool outside this request's tool list (HTTP 400)
    but returns what the model wanted. Use it, so a not-yet-loaded category does
    not abort the run; the registry still validates and authorizes the call."""
    try:
        error = json.loads(getattr(exc, "detail", ""))["error"]
        if error.get("code") != "tool_use_failed":
            return None
        call = json.loads(error["failed_generation"])
        name, arguments = str(call["name"]), call.get("arguments") or {}
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(arguments, dict) or not name:
        return None
    return ProviderReply(
        text=None,
        tool_calls=[ToolCall(name=name, arguments=arguments, call_id="recovered")],
        raw=None,
        finish_reason="tool_calls",
    )


class NoSpeechError(ProviderError):
    """The clip held no usable speech. Not an outage: do not try another engine."""


# Free-tier limits count per model, so a busy model has a ready stand-in.
CHAT_STAND_INS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b")
SEARCH_MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
STT_STAND_INS = ("whisper-large-v3", "whisper-large-v3-turbo")
# Whisper follows the vocabulary and style of this text (224 tokens at most).
STT_PROMPT = (
    "Hey Scout, open YouTube and play a song. Open Chrome, Notepad, WhatsApp, Spotify, "
    "ChatGPT, Telegram, Discord, Calculator, Microsoft Edge, VS Code, Gmail, File Explorer or the Claude desktop app. Play the first video. "
    "Search Google. Close the tab. Turn the volume up. Take a screenshot."
)


def _confident_text(payload: dict[str, Any]) -> str:
    """Join the segments Whisper was sure about; noise comes back as invented words."""
    segments = payload.get("segments")
    if not isinstance(segments, list):
        return str(payload.get("text") or "")
    kept = []
    for part in segments:
        logprob = float(part.get("avg_logprob") or 0.0)
        silence = float(part.get("no_speech_prob") or 0.0)
        if logprob < -1.0 or (silence > 0.5 and logprob < -0.5):
            logger.info("ignored unclear speech (confidence %.2f, silence %.2f)", logprob, silence)
            continue
        kept.append(str(part.get("text") or ""))
    return "".join(kept)


class GroqProvider(ModelProvider):
    """Groq chat completions plus hosted Whisper transcription."""

    name = "groq"

    def __init__(
        self,
        *,
        model: str,
        api_key: str,
        stt_model: str = "whisper-large-v3",
        stt_language: str = "en",
        base_url: str = DEFAULT_BASE_URL,
        request_timeout: float = 120.0,
        max_retries: int = 2,
    ) -> None:
        super().__init__(model=model, api_key=api_key, request_timeout=request_timeout)
        self.stt_model = stt_model
        self.stt_language = stt_language
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=False,
            tool_calling=True,
            audio_input=True,
        )

    def _endpoint(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _with_stand_ins(
        self, model: str, stand_ins: tuple[str, ...], call: Callable[[str, bool], dict[str, Any]]
    ) -> dict[str, Any]:
        """Run call(model, last_choice); a rate-limited or confused model hands over."""
        models = [model, *(m for m in stand_ins if m != model)] if model in stand_ins else [model]
        now = time.monotonic()
        # A limited model only answers "wait": skip it until its limit resets.
        ready = [m for m in models if _LIMITED_UNTIL.get(m, 0.0) <= now]
        models = ready or [min(models, key=lambda m: _LIMITED_UNTIL[m])]
        for candidate in models:
            last = candidate is models[-1]
            try:
                return call(candidate, last)
            except ProviderError as exc:
                detail = getattr(exc, "detail", "")
                limited = getattr(exc, "status", 0) == 429
                if limited:
                    wait = min(_limit_wait(detail) or 5.0, MAX_LIMIT_SKIP_SECONDS)
                    _LIMITED_UNTIL[candidate] = time.monotonic() + wait
                # A garbled tool call is the model's slip: another one usually gets it right.
                if last or not (limited or "parse tool call arguments" in detail):
                    raise
                logger.info(
                    "%s %s; using the next Groq model",
                    candidate,
                    "is rate limited" if limited else "wrote a broken tool call",
                )
        raise ProviderError("No Groq model is configured.")  # pragma: no cover

    def _request(self, request: Request, *, wait_on_limit: bool = True) -> dict[str, Any]:
        attempts = self.max_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                with urlopen(request, timeout=self.request_timeout) as response:  # noqa: S310
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ProviderError("The Groq response exceeded 4 MB; refused.")
                try:
                    return json.loads(raw.decode("utf-8", errors="replace"))
                except ValueError as exc:
                    raise ProviderError("Groq returned invalid JSON.") from exc
            except HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read(MAX_ERROR_BODY).decode("utf-8", errors="replace")
                except Exception:  # pragma: no cover - best effort only
                    detail = ""
                detail = redact_secrets(detail.strip(), [self._api_key])
                message = f"Groq returned HTTP {exc.code}."
                if detail:
                    message += f" {detail[:MAX_ERROR_BODY]}"
                delay = _retry_delay(exc.code, detail, attempt)
                # A long rate-limit wait is worse than failing over to the fallback model.
                retryable = exc.code in {500, 502, 503, 504} or (exc.code == 429 and wait_on_limit)
                if retryable and attempt < attempts and delay <= 8:
                    time.sleep(delay)
                    continue
                error = ProviderError(message)
                error.detail = detail  # type: ignore[attr-defined]
                error.status = exc.code  # type: ignore[attr-defined]
                raise error from exc
            except URLError as exc:
                if attempt < attempts:
                    time.sleep(min(2 ** (attempt - 1), 4))
                    continue
                raise ProviderError(f"Could not reach Groq: {exc.reason}") from exc
            except (OSError, ValueError, HTTPException) as exc:  # e.g. cut off mid-reply
                raise ProviderError(_friendly_error(exc, self._api_key)) from exc
        raise ProviderError("The Groq request failed without a response.")  # pragma: no cover

    def _headers(self, content_type: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": content_type,
            "Accept": "application/json",
            "User-Agent": "scout",
        }

    def complete(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> ProviderReply:
        payload: dict[str, Any] = {
            "messages": _to_messages(system, turns),
            "temperature": 0.2,
        }
        if self.model in CHAT_STAND_INS:
            # Reasoning tokens count against the reply budget and the 8k TPM limit.
            payload["reasoning_effort"] = "low"
            payload["max_completion_tokens"] = 4096
        if tools:
            payload["tools"] = _tool_specs(tools)
            payload["tool_choice"] = "auto"

        def send(model: str, last: bool) -> dict[str, Any]:
            request = Request(
                self._endpoint("/chat/completions"),
                data=json.dumps({"model": model, **payload}, ensure_ascii=False).encode("utf-8"),
                headers=self._headers("application/json"),
                method="POST",
            )
            return self._request(request, wait_on_limit=last)

        try:
            data = self._with_stand_ins(self.model, CHAT_STAND_INS, send)
        except ProviderError as exc:
            recovered = _recover_failed_tool_call(exc)
            if recovered is None:
                raise
            return recovered
        usage = data.get("usage") or {}
        logger.info(
            "groq %s: %s prompt tokens (%s cached), %s reply tokens, %.2fs",
            data.get("model", self.model),
            usage.get("prompt_tokens"),
            (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            usage.get("completion_tokens"),
            float(usage.get("total_time") or 0.0),
        )
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("Groq returned no choices for the request.")
        choice = choices[0]
        message = choice.get("message") or {}
        text = message.get("content")
        if isinstance(text, list):
            text = "".join(str(part.get("text", "")) for part in text if isinstance(part, dict))
        text = (text or "").strip() or None

        calls: list[ToolCall] = []
        for item in message.get("tool_calls") or []:
            function = item.get("function") or {}
            calls.append(
                ToolCall(
                    name=str(function.get("name") or ""),
                    arguments=_parse_arguments(function.get("arguments")),
                    call_id=str(item.get("id") or ""),
                )
            )
        finish = choice.get("finish_reason")
        if not calls and not text:
            raise ProviderError(f"Groq returned an empty response (finish: {finish}).")
        return ProviderReply(
            text=text,
            tool_calls=calls,
            raw=None,
            finish_reason=finish,
        )

    def search_web(self, query: str) -> tuple[str, list[str]]:
        """Answer from a live web search run by Groq; returns (answer, source URLs)."""

        def send(model: str, last: bool) -> dict[str, Any]:
            body = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": "Search the web and report the facts that answer this, with "
                        f"numbers, dates and site names, in at most 120 words: {query}",
                    }
                ],
                "tools": [{"type": "browser_search"}],
                "tool_choice": "required",
                "reasoning_effort": "low",
                "max_completion_tokens": 2048,
            }
            request = Request(
                self._endpoint("/chat/completions"),
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers=self._headers("application/json"),
                method="POST",
            )
            return self._request(request, wait_on_limit=last)

        # Only the gpt-oss models have the built-in search tool.
        data = self._with_stand_ins(SEARCH_MODELS[0], SEARCH_MODELS, send)
        message = ((data.get("choices") or [{}])[0]).get("message") or {}
        answer = re.sub(r"【[^】]*】", "", str(message.get("content") or "")).strip()
        if not answer:
            raise ProviderError("Groq's web search returned no answer.")
        urls = re.findall(
            r"https?://[^\s\"'<>)\]]+", json.dumps(message.get("executed_tools") or [])
        )
        return answer, list(dict.fromkeys(u.rstrip("\\.,") for u in urls))[:5]

    def transcribe_audio(self, data: bytes, *, mime_type: str = "audio/wav") -> str:
        """Transcribe a WAV clip with Groq's hosted Whisper model."""
        if not data:
            raise ProviderError("There is no audio to transcribe.")
        fields = {"response_format": "verbose_json", "temperature": "0"}
        if self.stt_language:
            fields["language"] = self.stt_language
        if self.stt_language in ("", "en"):
            fields["prompt"] = STT_PROMPT

        def send(model: str, last: bool) -> dict[str, Any]:
            body, content_type = multipart_body(
                {"model": model, **fields},
                filename="audio.wav",
                file_bytes=data,
                file_type=mime_type,
            )
            request = Request(
                self._endpoint("/audio/transcriptions"),
                data=body,
                headers=self._headers(content_type),
                method="POST",
            )
            return self._request(request, wait_on_limit=last)

        payload = self._with_stand_ins(self.stt_model, STT_STAND_INS, send)
        cleaned = " ".join(_confident_text(payload).split())
        if not cleaned:
            raise NoSpeechError("No speech was detected in the recording.")
        return cleaned
