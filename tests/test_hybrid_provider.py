"""Hybrid dual-brain routing: online, offline and mid-stream failure."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest

from scout.connectivity import ConnectivityMonitor
from scout.providers import (
    ModelProvider,
    ProviderChunk,
    ProviderError,
    ProviderReply,
    Turn,
    UserTurn,
)
from scout.providers.hybrid import HybridProvider
from scout.providers.ollama import OllamaProvider


class ScriptedProvider(ModelProvider):
    def __init__(
        self,
        name: str,
        text: str,
        *,
        chunks: list[str] | None = None,
        fail_before: bool = False,
        fail_after_first: bool = False,
        error: str | None = None,
    ) -> None:
        super().__init__(model=f"{name}-model")
        self.name = name
        self.text = text
        self.chunks = chunks or [text]
        self.fail_before = fail_before
        self.fail_after_first = fail_after_first
        self.error = error

    def complete(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> ProviderReply:
        if self.fail_before:
            raise ProviderError(self.error or f"{self.name} is unreachable")
        return ProviderReply(text=self.text)

    async def stream(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> AsyncIterator[ProviderChunk]:
        if self.fail_before:
            raise ProviderError(f"{self.name} is unreachable")
        for index, chunk in enumerate(self.chunks):
            if self.fail_after_first and index == 1:
                raise ProviderError("stream died")
            yield ProviderChunk(text=chunk)


def _monitor(online: bool) -> ConnectivityMonitor:
    return ConnectivityMonitor(probe=lambda *_args: online, interval=0)


def _ask(provider: HybridProvider) -> str:
    reply = provider.complete(system="s", turns=[UserTurn("hi")], tools=[])
    return reply.text or ""


def test_offline_turn_uses_the_local_brain() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud"),
        fallback=ScriptedProvider("ollama", "local"),
        monitor=_monitor(False),
    )
    assert _ask(provider) == "local"


def test_online_turn_uses_the_cloud_brain() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud"),
        fallback=ScriptedProvider("ollama", "local"),
        monitor=_monitor(True),
    )
    assert _ask(provider) == "cloud"


def test_cloud_failure_switches_to_local_and_marks_offline() -> None:
    monitor = ConnectivityMonitor(probe=lambda *_args: True, interval=60)
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud", fail_before=True),
        fallback=ScriptedProvider("ollama", "local"),
        monitor=monitor,
    )
    assert _ask(provider) == "local"
    assert monitor.is_online() is False


def test_non_network_cloud_error_does_not_pin_the_router_offline() -> None:
    monitor = ConnectivityMonitor(probe=lambda *_args: True, interval=60)
    provider = HybridProvider(
        primary=ScriptedProvider(
            "gemini",
            "cloud",
            fail_before=True,
            error="Provider request failed: invalid argument",
        ),
        fallback=ScriptedProvider("ollama", "local"),
        monitor=monitor,
    )
    assert _ask(provider) == "local"
    assert monitor.is_online() is True


class OneFailureProvider(ScriptedProvider):
    def __init__(self) -> None:
        super().__init__("gemini", "cloud")
        self.calls = 0

    def complete(self, *, system, turns, tools):
        self.calls += 1
        if self.calls == 1:
            raise ProviderError("Provider request failed: bad request")
        return ProviderReply(text="cloud")


def test_fallback_is_sticky_for_the_rest_of_the_run() -> None:
    now = [0.0]
    primary = OneFailureProvider()
    provider = HybridProvider(
        primary=primary,
        fallback=ScriptedProvider("ollama", "local"),
        monitor=ConnectivityMonitor(probe=lambda *_args: True, interval=60),
        fallback_hold_seconds=60,
        clock=lambda: now[0],
    )

    assert _ask(provider) == "local"
    assert _ask(provider) == "local"
    assert primary.calls == 1, "the rest of the run must not switch back mid-conversation"

    now[0] = 61.0
    assert _ask(provider) == "cloud"
    assert primary.calls == 2


def test_without_a_fallback_the_cloud_error_propagates() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud", fail_before=True),
        fallback=None,
        monitor=_monitor(True),
    )
    with pytest.raises(ProviderError, match="unreachable"):
        _ask(provider)


def test_stream_falls_back_before_any_output() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud", fail_before=True),
        fallback=ScriptedProvider("ollama", "local", chunks=["lo", "cal"]),
        monitor=_monitor(True),
    )

    async def collect() -> list[str]:
        return [
            chunk.text
            async for chunk in provider.stream(system="s", turns=[UserTurn("hi")], tools=[])
        ]

    assert asyncio.run(collect()) == ["lo", "cal"]


def test_stream_does_not_duplicate_output_after_a_partial_reply() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud", chunks=["par", "tial"], fail_after_first=True),
        fallback=ScriptedProvider("ollama", "local", chunks=["fallback"]),
        monitor=_monitor(True),
    )

    async def collect() -> list[str]:
        return [
            chunk.text
            async for chunk in provider.stream(system="s", turns=[UserTurn("hi")], tools=[])
        ]

    with pytest.raises(ProviderError, match="stream died"):
        asyncio.run(collect())


def test_ollama_auto_selects_the_first_installed_model(monkeypatch) -> None:
    provider = OllamaProvider(model="")
    monkeypatch.setattr(provider, "installed_models", lambda: ["qwen2.5:7b", "other:1b"])
    assert provider.resolved_model() == "qwen2.5:7b"


def test_ollama_without_any_model_raises_a_clear_error(monkeypatch) -> None:
    provider = OllamaProvider(model="")
    monkeypatch.setattr(provider, "installed_models", lambda: [])
    with pytest.raises(ProviderError, match="will not download"):
        provider.resolved_model()


def test_ollama_complete_sends_the_resolved_model(monkeypatch) -> None:
    from scout.providers import ollama as ollama_module

    provider = OllamaProvider(model="")
    monkeypatch.setattr(provider, "installed_models", lambda: ["qwen2.5:7b"])
    sent: dict[str, Any] = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return b'{"message": {"content": "local hello"}, "done": true}'

    def fake_open(request, timeout=0):
        sent.update(json.loads(request.data))
        return FakeResponse()

    monkeypatch.setattr(ollama_module.urllib.request, "urlopen", fake_open)
    reply = provider.complete(system="s", turns=[UserTurn("hi")], tools=[])
    assert reply.text == "local hello"
    assert sent["model"] == "qwen2.5:7b"


def test_capabilities_and_active_name() -> None:
    provider = HybridProvider(
        primary=ScriptedProvider("gemini", "cloud"),
        fallback=ScriptedProvider("ollama", "local"),
        monitor=_monitor(False),
    )
    assert provider.active_name == "ollama"
    assert provider.capabilities.tool_calling is True


@pytest.mark.parametrize("streaming", [False, True])
def test_a_failing_fallback_hands_back_to_a_recovered_primary(streaming) -> None:
    primary = ScriptedProvider("groq", "cloud", fail_before=True, error="HTTP 429")
    fallback = ScriptedProvider("gemini", "backup")
    provider = HybridProvider(primary=primary, fallback=fallback, monitor=_monitor(True))

    async def streamed() -> str:
        turns = [UserTurn("hi")]
        return "".join(
            [c.text or "" async for c in provider.stream(system="s", turns=turns, tools=[])]
        )

    ask = (lambda: asyncio.run(streamed())) if streaming else (lambda: _ask(provider))
    assert ask() == "backup"
    primary.fail_before, fallback.fail_before = False, True

    assert ask() == "cloud"  # used to fail for a whole minute
