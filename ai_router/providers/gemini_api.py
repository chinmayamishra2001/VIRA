"""Google Gemini models through the Gemini REST API: the same call VIRA already makes (aiohttp + net_tls), no SDK."""

from __future__ import annotations

import os
from typing import Any, Mapping

import aiohttp

from ..config import ModelSpec
from .base import Completion, Provider, ProviderError, Turns, describe_http_error

REFUSAL_REASONS = {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}
API = "https://generativelanguage.googleapis.com/{version}/models/{model}:generateContent"


def _key() -> str:
    try:
        from config import GEMINI_API_KEY                      # VIRA's settings (reads .env)
    except Exception:
        GEMINI_API_KEY = ""
    return GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""


def build_payload(spec: ModelSpec, turns: Turns, system: str | None, max_tokens: int | None,
                  json_mode: bool, json_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    config: dict[str, Any] = {"maxOutputTokens": max_tokens or spec.max_tokens, "temperature": 0.0}   # VIRA's setting
    if spec.effort:
        config["thinkingConfig"] = {"thinkingLevel": spec.effort}
    if json_schema:
        config["responseMimeType"] = "application/json"
        config["responseJsonSchema"] = dict(json_schema)
    elif json_mode:
        config["responseMimeType"] = "application/json"
    config.update(spec.extra)
    payload: dict[str, Any] = {
        "contents": [{"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]} for role, text in turns],
        "generationConfig": config,
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


def parse_response(data: Mapping[str, Any], spec: ModelSpec) -> Completion:
    usage = data.get("usageMetadata") or {}
    input_tokens = usage.get("promptTokenCount", 0) or 0
    output_tokens = (usage.get("candidatesTokenCount", 0) or 0) + (usage.get("thoughtsTokenCount", 0) or 0)   # thinking is billed as output
    model = data.get("modelVersion") or spec.model
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "no candidates returned"
        return Completion("", model, "refused", input_tokens, output_tokens, detail=f"prompt blocked: {reason}")
    candidate = candidates[0]
    reason = candidate.get("finishReason")
    if reason in REFUSAL_REASONS:
        return Completion("", model, "refused", input_tokens, output_tokens, detail=reason)
    parts = (candidate.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if p.get("text") and not p.get("thought"))   # not the reasoning parts
    finish = {"STOP": "complete", "MAX_TOKENS": "max_tokens"}.get(reason or "", "other")
    return Completion(text, model, finish, input_tokens, output_tokens, detail=reason if finish == "other" else None)


class GeminiProvider(Provider):
    name = "gemini"
    label = "the Gemini API"
    sdk_module = ""                                               # plain HTTPS: nothing to install

    def credentials_status(self) -> tuple[bool, str]:
        return (True, "") if (self.secret or _key()) else (False, "GEMINI_API_KEY is not set")

    async def complete(self, spec, turns, *, system=None, max_tokens=None, json_mode=False, json_schema=None) -> Completion:
        from net_tls import tls_context
        url = API.format(version=self.options.get("api_version") or "v1beta", model=spec.model)
        payload = build_payload(spec, turns, system, max_tokens, json_mode, json_schema)
        for _ in range(2):                                         # a second try only without an unsupported thinking level
            try:
                async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                                 timeout=aiohttp.ClientTimeout(total=300)) as http:
                    async with http.post(url, json=payload, headers={"x-goog-api-key": self.secret or _key()}) as resp:
                        if resp.status == 200:
                            return parse_response(await resp.json(content_type=None), spec)
                        body = await resp.text()
            except aiohttp.ClientError as exc:
                raise ProviderError(f"could not reach {self.label}: {exc.__class__.__name__}") from exc
            except TimeoutError as exc:
                raise ProviderError(f"{self.label} took too long to answer") from exc
            if resp.status == 400 and "thinking" in body.lower() and "thinkingConfig" in payload["generationConfig"]:
                payload["generationConfig"].pop("thinkingConfig")
                continue
            try:
                import json
                message = (json.loads(body).get("error") or {}).get("message") or body[:200]
            except Exception:
                message = body[:200]
            raise ProviderError(describe_http_error(self.label, spec.model, resp.status, message))
        raise ProviderError(f"{self.label} rejected the request to {spec.model}")
