"""Provider factory.

Application code depends on `ModelProvider` only; adding a backend means
adding a module here and a branch in `create_provider`.
"""

from __future__ import annotations

from scout.config import ConfigurationError, MissingCredentialError, Settings
from scout.providers.base import (
    AssistantTurn,
    ModelProvider,
    ProviderCapabilities,
    ProviderChunk,
    ProviderError,
    ProviderReply,
    ToolCall,
    ToolTurn,
    Turn,
    UserTurn,
)

SUPPORTED_PROVIDERS = ("gemini", "groq", "ollama")


def _build(settings: Settings, name: str) -> ModelProvider:
    """Build one backend by name. The local brain needs no API key."""
    if name == "gemini":
        from scout.providers.gemini import GeminiProvider

        return GeminiProvider(
            model=settings.model,
            api_key=settings.require_api_key(),
            request_timeout=settings.request_timeout,
            max_retries=settings.max_retries,
            thinking_budget=settings.thinking_budget,
            thinking_level=settings.thinking_level,
        )
    if name == "groq":
        from scout.providers.groq import GroqProvider

        key = settings.groq_key
        if not key:
            raise MissingCredentialError(
                "No Groq API key configured. Set SCOUT_GROQ_API_KEY for SCOUT_PROVIDER=groq."
            )
        return GroqProvider(
            model=settings.groq_model,
            api_key=key,
            stt_model=settings.groq_stt_model,
            stt_language=settings.stt_language,
            base_url=settings.groq_base_url,
            request_timeout=settings.request_timeout,
            max_retries=settings.max_retries,
        )
    if name == "ollama":
        from scout.providers.ollama import OllamaProvider

        return OllamaProvider(
            model=settings.ollama_model,
            base_url=settings.ollama_url,
            request_timeout=settings.request_timeout,
        )
    raise ConfigurationError(
        f"Unsupported provider '{name}'. Supported: {', '.join(SUPPORTED_PROVIDERS)}"
    )


def create_provider(settings: Settings) -> ModelProvider:
    """Instantiate the configured provider, wrapping it in the hybrid brain.

    `SCOUT_PROVIDER` names the primary brain. Setting `SCOUT_FALLBACK_PROVIDER`
    adds the local Ollama brain, which takes over when connectivity is lost.
    """
    provider = settings.provider.strip().lower()
    if provider not in SUPPORTED_PROVIDERS:
        raise ConfigurationError(
            f"Unsupported provider '{provider}'. Supported: {', '.join(SUPPORTED_PROVIDERS)}"
        )

    primary = _build(settings, provider)
    fallback_name = settings.fallback_provider.strip().lower()
    if not fallback_name or fallback_name == provider:
        return primary

    from scout.providers.hybrid import HybridProvider, build_connectivity

    return HybridProvider(
        primary=primary,
        fallback=_build(settings, fallback_name),
        monitor=build_connectivity(settings),
    )


__all__ = [
    "SUPPORTED_PROVIDERS",
    "AssistantTurn",
    "ConfigurationError",
    "MissingCredentialError",
    "ModelProvider",
    "ProviderCapabilities",
    "ProviderChunk",
    "ProviderError",
    "ProviderReply",
    "ToolCall",
    "ToolTurn",
    "Turn",
    "UserTurn",
    "create_provider",
]
