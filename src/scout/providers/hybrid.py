"""Hybrid dual-brain provider: cloud first, local Ollama when offline.

`HybridProvider` keeps the agent running through connectivity changes without
changing a single caller. It probes the network cheaply, caches the result, and
falls back to the local model when the cloud is unreachable or a cloud request
fails before producing output. A failure after partial output is re-raised
rather than replaying the fallback, so a reply is never duplicated.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from scout.config import Settings
from scout.connectivity import ConnectivityMonitor
from scout.providers.base import (
    ModelProvider,
    ProviderCapabilities,
    ProviderChunk,
    ProviderError,
    ProviderReply,
    Turn,
)

logger = logging.getLogger("scout.provider.hybrid")

# Only a connectivity-looking failure should pin the router offline. A provider
# bug, a quota error or a malformed request must not poison the next turn.
_CONNECTIVITY_MARKERS = (
    "connection",
    "connect",
    "timeout",
    "timed out",
    "unreachable",
    "network",
    "dns",
    "resolve",
    "offline",
    "temporarily unavailable",
)


def _is_connectivity_failure(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(marker in message for marker in _CONNECTIVITY_MARKERS)


def build_connectivity(settings: Settings) -> ConnectivityMonitor:
    return ConnectivityMonitor(
        host=settings.connectivity_host,
        port=settings.connectivity_port,
        interval=settings.connectivity_check_seconds,
    )


class HybridProvider(ModelProvider):
    """Selects the cloud or local brain for each turn."""

    name = "hybrid"

    def __init__(
        self,
        *,
        primary: ModelProvider,
        fallback: ModelProvider | None,
        monitor: ConnectivityMonitor | None = None,
        fallback_hold_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(
            model=primary.model,
            request_timeout=primary.request_timeout,
        )
        self.primary = primary
        self.fallback = fallback
        self.monitor = monitor or ConnectivityMonitor()
        self.fallback_hold_seconds = max(0.0, fallback_hold_seconds)
        self._clock = clock
        self._fallback_until = 0.0

    @property
    def capabilities(self) -> ProviderCapabilities:
        primary = self.primary.capabilities
        fallback = self.fallback.capabilities if self.fallback else None
        return ProviderCapabilities(
            streaming=primary.streaming or bool(fallback and fallback.streaming),
            tool_calling=primary.tool_calling and (fallback.tool_calling if fallback else True),
            vision=primary.vision,
            audio_input=primary.audio_input,
            local=primary.local and (fallback.local if fallback else True),
        )

    @property
    def active_name(self) -> str:
        """Which brain a turn would use right now (for status and logs)."""
        if self.monitor.is_online() or self.fallback is None:
            return self.primary.name
        return self.fallback.name

    def _choose(self) -> ModelProvider:
        if self.fallback is None:
            return self.primary
        # Stay on one brain for the rest of a run after a fallback. Mixing
        # providers mid-conversation can replay turns the other vendor cannot
        # validate (for example Gemini thought signatures).
        if not self.monitor.is_online() or self._clock() < self._fallback_until:
            return self.fallback
        return self.primary

    def _brains(self) -> list[ModelProvider]:
        """The brains to try for one reply, best first."""
        first = self._choose()
        if self.fallback is None:
            return [first]
        if first is self.primary:
            return [self.primary, self.fallback]
        # Held on the fallback although online: the primary may have recovered by now.
        return [first, self.primary] if self.monitor.is_online() else [first]

    def _note_failure(self, source: ModelProvider, exc: ProviderError) -> None:
        if source is not self.primary:
            self._fallback_until = 0.0
        elif self.fallback is not None:
            if _is_connectivity_failure(exc):
                self.monitor.mark_offline()
            self._fallback_until = self._clock() + self.fallback_hold_seconds
        logger.warning("%s failed: %s", source.name, exc)

    def complete(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> ProviderReply:
        brains = self._brains()
        for source in brains:
            try:
                return source.complete(system=system, turns=turns, tools=tools)
            except ProviderError as exc:
                self._note_failure(source, exc)
                if source is brains[-1]:
                    raise
        raise ProviderError("No model is configured.")  # pragma: no cover

    async def stream(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> AsyncIterator[ProviderChunk]:
        brains = self._brains()
        for source in brains:
            emitted = False
            try:
                async for chunk in source.stream(system=system, turns=turns, tools=tools):
                    emitted = True
                    yield chunk
                return
            except ProviderError as exc:
                self._note_failure(source, exc)
                # Partial output already reached the UI; do not duplicate it.
                if emitted or source is brains[-1]:
                    raise

    def transcribe_audio(self, data: bytes, *, mime_type: str = "audio/wav") -> str:
        from scout.providers.groq import NoSpeechError

        try:
            return self.primary.transcribe_audio(data, mime_type=mime_type)
        except NoSpeechError:
            raise  # the engine worked; there was nothing to hear
        except ProviderError as exc:
            if self.fallback is None:
                raise
            logger.warning("transcription failed over to %s: %s", self.fallback.name, exc)
            try:
                return self.fallback.transcribe_audio(data, mime_type=mime_type)
            except ProviderError:
                raise exc from None  # the first failure is the useful one

    def verify(self) -> str:
        return self.primary.verify()

    def close(self) -> None:
        self.primary.close()
        if self.fallback is not None:
            self.fallback.close()
