"""Ollama adapter: the local, offline-capable secondary brain.

Ollama is spoken to over its local HTTP API with the standard library, so an
offline brain adds no Python dependency. Tool calling uses Ollama's
``/api/chat`` ``tools`` field; models that do not support tools will answer in
plain text and the agent simply makes no tool calls.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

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

DEFAULT_URL = "http://localhost:11434"


def _to_ollama_messages(system: str, turns: Sequence[Turn]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for turn in turns:
        if isinstance(turn, UserTurn):
            messages.append({"role": "user", "content": turn.text})
        elif isinstance(turn, AssistantTurn):
            message: dict[str, Any] = {"role": "assistant", "content": turn.text or ""}
            if turn.tool_calls:
                message["tool_calls"] = [
                    {
                        "function": {
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                    }
                    for call in turn.tool_calls
                ]
            messages.append(message)
        elif isinstance(turn, ToolTurn):
            messages.append(
                {
                    "role": "tool",
                    "tool_name": turn.name,
                    "content": json.dumps(turn.payload, ensure_ascii=False, default=str),
                }
            )
    return messages


def _to_ollama_tools(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": spec["name"],
                "description": spec.get("description", ""),
                "parameters": spec.get(
                    "parameters", {"type": "object", "properties": {}}
                ),
            },
        }
        for spec in tools
    ]


def _parse_tool_calls(message: dict[str, Any]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for index, raw in enumerate(message.get("tool_calls") or []):
        function = raw.get("function") or {}
        name = str(function.get("name") or "").strip()
        if not name:
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        calls.append(ToolCall(name=name, arguments=arguments, call_id=f"ollama-{index}"))
    return calls


class OllamaProvider(ModelProvider):
    """Local Ollama chat provider with optional tool calling."""

    name = "ollama"

    def __init__(
        self,
        *,
        model: str = "",
        base_url: str = DEFAULT_URL,
        request_timeout: float = 120.0,
    ) -> None:
        super().__init__(model=model, request_timeout=request_timeout)
        self.base_url = base_url.rstrip("/")
        self._resolved_model: str | None = None

    def installed_models(self) -> list[str]:
        """Names already pulled locally; does not download anything."""
        request = urllib.request.Request(f"{self.base_url}/api/tags", method="GET")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise ProviderError(
                f"Ollama is not reachable at {self.base_url}. Start it with `ollama serve`. "
                f"({exc})"
            ) from exc
        return [
            str(item.get("name") or item.get("model") or "").strip()
            for item in data.get("models", [])
            if item.get("name") or item.get("model")
        ]

    def resolved_model(self) -> str:
        """Configured model, or the first one installed locally."""
        if self.model.strip():
            return self.model.strip()
        if self._resolved_model:
            return self._resolved_model
        models = self.installed_models()
        if not models:
            raise ProviderError(
                "No Ollama model is installed. Pull one first; Scout will not download "
                "one for you."
            )
        self._resolved_model = models[0]
        return self._resolved_model

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=False,
            tool_calling=True,
            vision=False,
            audio_input=False,
            local=True,
        )

    def complete(
        self,
        *,
        system: str,
        turns: Sequence[Turn],
        tools: Sequence[dict[str, Any]],
    ) -> ProviderReply:
        payload: dict[str, Any] = {
            "model": self.resolved_model(),
            "messages": _to_ollama_messages(system, turns),
            "stream": False,
            "options": {"temperature": 0.2},
        }
        if tools:
            payload["tools"] = _to_ollama_tools(tools)

        request = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.request_timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            raise ProviderError(
                f"Ollama returned HTTP {exc.code}. Is the model pulled? ({detail})"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(
                f"Ollama is not reachable at {self.base_url}. Start it with `ollama serve`. "
                f"({exc})"
            ) from exc

        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ProviderError("Ollama returned a response that was not JSON.") from exc

        if data.get("error"):
            raise ProviderError(f"Ollama error: {data['error']}")

        message = data.get("message") or {}
        text = str(message.get("content") or "").strip() or None
        calls = _parse_tool_calls(message)
        if not text and not calls:
            raise ProviderError("Ollama returned an empty response.")
        return ProviderReply(
            text=text,
            tool_calls=calls,
            raw=None,
            finish_reason="stop" if data.get("done", True) else None,
        )

    def verify(self) -> str:
        reply = self.complete(
            system="You are a connectivity probe. Reply with exactly: OK",
            turns=[UserTurn("Reply with exactly: OK")],
            tools=[],
        )
        return (reply.text or "").strip()
