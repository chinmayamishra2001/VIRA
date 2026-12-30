"""What every provider adapter offers the router: a readiness check and a completion call.

Adapted from BQUBE-AI/llm-router-mcp for VIRA: a call carries a whole conversation (turns), not a single prompt,
and every adapter uses VIRA's TLS settings (net_tls) so it works behind the company's inspecting proxy.
"""

from __future__ import annotations

import importlib.util
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..config import ModelSpec, ProviderSettings

STATUS_TTL = 300  # seconds a readiness check is trusted before it is run again

# A conversation: (role, text) pairs with role "user" or "assistant", starting with "user", roles alternating.
Turns = Sequence[tuple[str, str]]

JSON_ONLY = "Reply with only a JSON object, with no other text."


@dataclass(frozen=True)
class Completion:
    text: str
    model: str  # the model that wrote the answer, as the provider reports it
    finish: str  # "complete", "max_tokens", "refused" or "other"
    input_tokens: int
    output_tokens: int
    detail: str | None = None  # refusal category, provider stop reason or fallback note
    fell_back: bool = False  # Anthropic server-side fallback answered instead of the routed model
    cache_read_tokens: int = 0  # input read from the prompt cache (Claude API), not counted in input_tokens
    cache_write_tokens: int = 0  # input written to the prompt cache on this call


# A cache point in a system prompt: everything before it stays the same from one turn to the next, so a provider that
# supports prompt caching may cache up to there. Invisible, and removed (without_cache_points) for every other provider,
# so the text a model reads is the same either way.
CACHE_POINT = "\u2060\u2063VIRA-CACHE-POINT\u2063\u2060"


def without_cache_points(text: str | None) -> str | None:
    return text.replace(CACHE_POINT, "") if text else text


def cache_parts(text: str) -> list[str]:
    """The system text cut at its cache points (empty parts dropped)."""
    return [part for part in text.split(CACHE_POINT) if part]


class ProviderError(RuntimeError):
    """A call failed: outage, rate limit, credentials, access or a rejected request.

    The router tries the next model when it sees this. A refusal is not an error: it comes back as a
    Completion with finish == "refused" and is never retried elsewhere.
    """


class Provider(ABC):
    name = ""  # matches the provider key in router.toml
    label = ""  # human-readable name for messages
    sdk_module = ""  # import that must succeed for the provider to be usable ("" = no SDK needed)
    package = ""  # pip package that installs the SDK
    caches_prompts = False  # True: complete() turns CACHE_POINTs in the system text into prompt-cache breakpoints

    def __init__(self, settings: ProviderSettings | None = None):
        self.options: Mapping[str, Any] = dict(settings.options) if settings else {}
        self.secret: str | None = None          # a key saved in Configuration > AI models (else the provider's .env key)
        self._status: tuple[float, tuple[bool, str]] | None = None

    def configure(self, secret: str | None = None, options: Mapping[str, Any] | None = None) -> None:
        """Use what an administrator saved in Configuration > AI models (key, options). Clients are rebuilt."""
        self.secret = secret or None
        self.options = {**self.options, **(options or {})}
        self._status = None
        if hasattr(self, "_client"):
            self._client = None

    def status(self) -> tuple[bool, str]:
        """(ready, reason): whether the SDK is installed and credentials are configured. Cached briefly."""
        now = time.monotonic()
        if self._status is None or now - self._status[0] > STATUS_TTL:
            if self.sdk_module and not sdk_installed(self.sdk_module):
                result = (False, f"the {self.label} SDK is not installed (pip install {self.package})")
            else:
                result = self.credentials_status()
            self._status = (now, result)
        return self._status[1]

    @abstractmethod
    def credentials_status(self) -> tuple[bool, str]: ...

    @abstractmethod
    async def complete(
        self,
        spec: ModelSpec,
        turns: Turns,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        json_schema: Mapping[str, Any] | None = None,
    ) -> Completion: ...


def sdk_installed(module: str) -> bool:
    """Whether a module can be imported, without importing it (handles dotted names such as google.genai)."""
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


def with_json_instruction(system: str | None, json_mode: bool, json_schema: Mapping[str, Any] | None = None) -> str | None:
    """The system text, plus a JSON-only instruction for providers without a schema-free JSON mode."""
    if not json_mode and not json_schema:
        return system
    import json
    rule = JSON_ONLY + (" It must match this JSON schema:\n" + json.dumps(json_schema) if json_schema else "")
    return f"{system}\n\n{rule}" if system else rule


def describe_http_error(label: str, model: str, status: int | None, message: str) -> str:
    """A plain-words explanation of an HTTP error from a provider API."""
    if status == 401:
        return f"{label} rejected the credentials"
    if status == 403:
        return f"this account has no access to {model} on {label}: {message}"
    if status == 404:
        return f"{model} was not found on {label} (check the model ID in router.toml): {message}"
    if status == 429:
        return f"{label} is rate limiting requests to {model}"
    if status is not None and status >= 500:
        return f"{label} is unavailable or overloaded ({status})"
    return f"{label} rejected the request to {model} ({status}): {message}"
