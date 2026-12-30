"""OpenAI models through the Responses API (official openai SDK), with VIRA's TLS settings."""

from __future__ import annotations

import os
from typing import Any, Mapping

from ..config import ModelSpec
from .base import Completion, Provider, ProviderError, Turns, describe_http_error, with_json_instruction


def build_request(spec: ModelSpec, turns: Turns, system: str | None, max_tokens: int | None,
                  json_mode: bool, json_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model": spec.model,
        "input": [{"role": role, "content": text} for role, text in turns],
        "max_output_tokens": max_tokens or spec.max_tokens,
    }
    if json_schema:
        request["text"] = {"format": {"type": "json_schema", "name": "result", "schema": dict(json_schema), "strict": True}}
    elif json_mode:
        request["text"] = {"format": {"type": "json_object"}}       # needs the word JSON in the instructions
    system = with_json_instruction(system, json_mode and not json_schema)
    if system:
        request["instructions"] = system
    if spec.effort:
        request["reasoning"] = {"effort": spec.effort}
    request.update(spec.extra)
    return request


def parse_response(response: Any, spec: ModelSpec) -> Completion:
    incomplete = getattr(response, "incomplete_details", None)
    reason = getattr(incomplete, "reason", None) if incomplete else None
    refusal = next((part.refusal for item in (response.output or []) if getattr(item, "type", None) == "message"
                    for part in (getattr(item, "content", None) or []) if getattr(part, "type", None) == "refusal"), None)
    if refusal is not None or reason == "content_filter":
        finish, detail = "refused", refusal or reason
    elif response.status == "completed":
        finish, detail = "complete", None
    elif reason == "max_output_tokens":
        finish, detail = "max_tokens", None
    else:
        finish, detail = "other", reason or response.status
    usage = response.usage
    return Completion(
        text="" if finish == "refused" else (response.output_text or ""),
        model=response.model or spec.model,
        finish=finish,
        input_tokens=getattr(usage, "input_tokens", 0) or 0,
        output_tokens=getattr(usage, "output_tokens", 0) or 0,  # includes reasoning tokens
        detail=detail,
    )


class OpenAIProvider(Provider):
    name = "openai"
    label = "the OpenAI API"
    sdk_module = "openai"
    package = "openai"

    def __init__(self, settings=None):
        super().__init__(settings)
        self._client = None

    def credentials_status(self) -> tuple[bool, str]:
        if self.secret or os.environ.get("OPENAI_API_KEY"):
            return True, ""
        return False, "OPENAI_API_KEY is not set"

    def _get_client(self):
        if self._client is None:
            import openai
            from net_tls import tls_context
            kwargs = {"http_client": openai.DefaultAsyncHttpxClient(verify=tls_context()), "max_retries": 1, "timeout": 600}
            if self.options.get("base_url"):
                kwargs["base_url"] = self.options["base_url"]
            if self.secret:
                kwargs["api_key"] = self.secret
            self._client = openai.AsyncOpenAI(**kwargs)
        return self._client

    async def complete(self, spec, turns, *, system=None, max_tokens=None, json_mode=False, json_schema=None) -> Completion:
        import openai

        try:
            response = await self._get_client().responses.create(**build_request(spec, turns, system, max_tokens, json_mode, json_schema))
        except openai.APIStatusError as exc:
            raise ProviderError(describe_http_error(self.label, spec.model, exc.status_code, exc.message)) from exc
        except openai.APIConnectionError as exc:
            raise ProviderError(f"could not reach {self.label}") from exc
        return parse_response(response, spec)
