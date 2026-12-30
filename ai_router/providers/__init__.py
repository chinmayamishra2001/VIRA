"""Provider adapters: each one turns a ModelSpec and a conversation into a call to that provider's API."""

from __future__ import annotations

from ..config import Settings
from .anthropic_api import AnthropicProvider
from .base import Completion, Provider, ProviderError
from .bedrock_api import BedrockProvider
from .gemini_api import GeminiProvider
from .openai_api import OpenAIProvider

ADAPTERS: dict[str, type[Provider]] = {
    "anthropic": AnthropicProvider,
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "bedrock": BedrockProvider,
}


def build_providers(settings: Settings) -> dict[str, Provider]:
    """One adapter per provider in router.toml. SDKs are imported only when a provider is first called."""
    return {name: ADAPTERS[name](provider_settings) for name, provider_settings in settings.providers.items()}


__all__ = ["ADAPTERS", "Completion", "Provider", "ProviderError", "build_providers"]
