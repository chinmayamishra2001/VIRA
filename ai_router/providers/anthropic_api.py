"""Claude through the Claude API (official anthropic SDK), with VIRA's TLS settings."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from ..config import ModelSpec
from .base import CACHE_POINT, Completion, Provider, ProviderError, Turns, cache_parts, describe_http_error, with_json_instruction

# With this beta and fallbacks="default", a request a safety classifier declines is re-run server-side on the
# model Anthropic recommends for that refusal category, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID")


def build_params(spec: ModelSpec, turns: Turns, system: str | None, max_tokens: int | None,
                 json_mode: bool, json_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    # Thinking is left unset: current Claude models think adaptively by default, and effort sets the depth.
    # No temperature: current Claude models reject sampling parameters.
    params: dict[str, Any] = {
        "model": spec.model,
        "max_tokens": max_tokens or spec.max_tokens,
        "messages": [{"role": role, "content": text} for role, text in turns],
    }
    output_config: dict[str, Any] = {}
    if spec.effort:
        output_config["effort"] = spec.effort
    if json_schema:
        output_config["format"] = {"type": "json_schema", "schema": dict(json_schema)}
    if output_config:
        params["output_config"] = output_config
    system = with_json_instruction(system, json_mode and not json_schema)
    if system and CACHE_POINT in system:
        params["system"] = system_blocks(system)
    elif system:
        params["system"] = system
    params.update(spec.extra)
    return params


MAX_CACHE_POINTS = 3          # the API allows 4 cache breakpoints per request


def system_blocks(system: str) -> list[dict[str, Any]]:
    """The system text as blocks cut at its cache points, each block before a point marked for prompt caching: the
    API then reads the unchanged start of the prompt from its cache (cheaper and faster) and only the end is new.
    Joined, the blocks are exactly the text without the points."""
    parts = cache_parts(system)
    blocks: list[dict[str, Any]] = [{"type": "text", "text": part} for part in parts]
    cached = 0
    for block in blocks[:-1]:
        if cached == MAX_CACHE_POINTS:
            break
        block["cache_control"] = {"type": "ephemeral"}
        cached += 1
    if len(blocks) == 1:          # a point at the very end: the whole system text is the stable part
        blocks[0]["cache_control"] = {"type": "ephemeral"}
    return blocks


def parse_message(message: Any, spec: ModelSpec) -> Completion:
    refused = message.stop_reason == "refusal"
    details = getattr(message, "stop_details", None)
    iterations = getattr(message.usage, "iterations", None) or []
    fell_back = message.model != spec.model or any(getattr(item, "type", None) == "fallback_message" for item in iterations)
    finish = {"end_turn": "complete", "max_tokens": "max_tokens", "refusal": "refused"}.get(message.stop_reason, "other")
    return Completion(
        # A refusal can arrive mid-stream after partial text; that partial is not a complete answer.
        text="" if refused else "".join(block.text for block in message.content if block.type == "text"),
        model=message.model,
        finish=finish,
        input_tokens=message.usage.input_tokens or 0,
        output_tokens=message.usage.output_tokens or 0,
        detail=(getattr(details, "category", None) if refused else None) or (message.stop_reason if finish == "other" else None),
        fell_back=fell_back,
        cache_read_tokens=getattr(message.usage, "cache_read_input_tokens", 0) or 0,
        cache_write_tokens=getattr(message.usage, "cache_creation_input_tokens", 0) or 0,
    )


class AnthropicProvider(Provider):
    name = "anthropic"
    label = "the Claude API"
    caches_prompts = True
    sdk_module = "anthropic"
    package = "anthropic"

    def __init__(self, settings=None):
        super().__init__(settings)
        self._client = None

    def credentials_status(self) -> tuple[bool, str]:
        if self.secret or any(os.environ.get(var) for var in CREDENTIAL_VARS) or (Path.home() / ".config" / "anthropic").is_dir():
            return True, ""
        return False, "no Anthropic credentials (set ANTHROPIC_API_KEY, or run `ant auth login` on this computer)"

    def _get_client(self):
        if self._client is None:
            import anthropic
            from net_tls import tls_context
            kwargs = {"api_key": self.secret} if self.secret else {}   # a key from Configuration, else the environment
            self._client = anthropic.AsyncAnthropic(http_client=anthropic.DefaultAsyncHttpxClient(verify=tls_context()),
                                                    max_retries=1, timeout=600, **kwargs)
        return self._client

    async def complete(self, spec, turns, *, system=None, max_tokens=None, json_mode=False, json_schema=None) -> Completion:
        import anthropic

        client = self._get_client()
        params = build_params(spec, turns, system, max_tokens, json_mode, json_schema)
        try:
            if spec.server_fallback:
                manager = client.beta.messages.stream(**params, betas=[FALLBACK_BETA], fallbacks="default")
            else:
                manager = client.messages.stream(**params)
            async with manager as stream:
                message = await stream.get_final_message()
        except anthropic.APIStatusError as exc:
            raise ProviderError(describe_http_error(self.label, spec.model, exc.status_code, exc.message)) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(f"could not reach {self.label}") from exc
        return parse_message(message, spec)
