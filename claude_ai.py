"""Claude for VIRA's own AI work: reading documents and scans, plans, translations, summaries and the other single requests
that don't go through the chat's AI router, and the chat's safety net when the router can't answer.

- Model: VIRA_CLAUDE_MODEL (default claude-opus-5-5), effort VIRA_CLAUDE_EFFORT (default medium; low | medium | high | xhigh | max).
  (VIRA_ in front: tools such as Claude Code set CLAUDE_* variables of their own.)
- Credentials: the Anthropic key saved in Configuration > AI models, else ANTHROPIC_API_KEY (or `ant auth login` on a
  developer's computer). VIRA's TLS settings apply (net_tls: the company network certificate).
- A request a safety classifier declines is re-run on the model Anthropic recommends for it, in the same call (server-side
  fallback); a decline that still stands comes back as "" and is logged.
- Parts are VIRA's existing message parts: {"text": ...} and {"inline_data": {"mime_type", "data"}} (also inlineData /
  mimeType) for PDFs and pictures, which Claude reads as document and image blocks.
Claude doesn't make pictures, so nothing here does (ppt_module.AI_PICTURES).
"""
import os

MODEL = os.getenv("VIRA_CLAUDE_MODEL", "claude-opus-5-5")
EFFORT = os.getenv("VIRA_CLAUDE_EFFORT", "medium")
MAX_TOKENS = 32000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
JSON_ONLY = ("Reply with only the JSON the request asks for (an object, or a list if it asks for one), with no other text "
             "and no code fences.")
CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_FEDERATION_RULE_ID")

_client, _client_key = None, None


def _saved_key():
    """The key administrators saved for Claude in Configuration > AI models, if any."""
    try:
        import ai_router
        router = ai_router.get_router()
        provider = router.providers.get("anthropic") if router else None
        return getattr(provider, "secret", None)
    except Exception:
        return None


def available() -> bool:
    """Whether VIRA has Claude credentials."""
    from pathlib import Path
    return bool(_saved_key() or any(os.environ.get(v) for v in CREDENTIAL_VARS) or (Path.home() / ".config" / "anthropic").is_dir())


def client():
    """One shared client, made again when the saved key changes."""
    global _client, _client_key
    key = _saved_key()
    if _client is None or key != _client_key:
        import anthropic
        from net_tls import tls_context
        _client = anthropic.AsyncAnthropic(http_client=anthropic.DefaultAsyncHttpxClient(verify=tls_context()),
                                           max_retries=2, timeout=600, **({"api_key": key} if key else {}))
        _client_key = key
    return _client


def blocks(parts) -> list:
    """VIRA's message parts as Claude content blocks."""
    out = []
    for part in parts:
        if isinstance(part, str):
            part = {"text": part}
        if part.get("text") is not None:
            if part["text"]:
                out.append({"type": "text", "text": part["text"]})
            continue
        inline = part.get("inline_data") or part.get("inlineData")
        if not inline:
            raise ValueError(f"unknown message part: {sorted(part)}")
        kind = inline.get("mime_type") or inline.get("mimeType") or ""
        source = {"type": "base64", "media_type": kind, "data": inline["data"]}
        if kind == "application/pdf":
            out.append({"type": "document", "source": source})
        elif kind.startswith("image/"):
            out.append({"type": "image", "source": source})
        else:
            raise ValueError(f"Claude can't read {kind} files")
    return out


async def _complete(system, messages, model=None, max_tokens=MAX_TOKENS):
    import anthropic
    model = model or MODEL
    params = {"model": model, "max_tokens": max_tokens, "messages": messages, "output_config": {"effort": EFFORT}}
    if system:
        params["system"] = system
    c = client()
    try:
        # Haiku has no server-side fallback; the other current models re-run a declined request on a fitting model
        if model.startswith("claude-haiku"):
            manager = c.messages.stream(**params)
        else:
            manager = c.beta.messages.stream(**params, betas=[FALLBACK_BETA], fallbacks="default")
        async with manager as stream:
            message = await stream.get_final_message()
    except anthropic.APIStatusError as ex:
        raise ValueError(f"Claude failed: HTTP {ex.status_code}: {str(ex.message)[:300]}") from ex
    except anthropic.APIConnectionError as ex:
        raise ValueError("Claude failed: couldn't reach the Claude API") from ex
    if message.stop_reason == "refusal":
        category = getattr(getattr(message, "stop_details", None), "category", None)
        print(f"[Claude] {model} declined the request ({category or 'no category'})")
        return ""
    if message.stop_reason == "max_tokens":
        print(f"[Claude] {model} stopped at {max_tokens} output tokens; the reply is cut short")
    return "".join(b.text for b in message.content if b.type == "text")


async def ask(parts, *, json_out=False, system=None, model=None, max_tokens=MAX_TOKENS) -> str:
    """Claude's reply to one request made of VIRA's message parts (text, PDFs, pictures)."""
    if json_out:
        system = f"{system}\n\n{JSON_ONLY}" if system else JSON_ONLY
    return await _complete(system, [{"role": "user", "content": blocks(parts)}], model, max_tokens)


async def chat(messages, *, json_out=False, model=None, max_tokens=16000) -> str:
    """Claude's reply to a conversation in VIRA's chat form: [{"role": "system" | "user" | "assistant", "content": str}]."""
    from ai_router.providers.base import without_cache_points
    system = without_cache_points("\n\n".join(m["content"] for m in messages if m.get("role") == "system" and m.get("content")) or None)
    if json_out:
        system = f"{system}\n\n{JSON_ONLY}" if system else JSON_ONLY
    turns = [{"role": "assistant" if m["role"] in ("assistant", "model") else "user", "content": m["content"]}
             for m in messages if m.get("role") != "system" and m.get("content")]
    if not turns or turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": "(continue)"})
    if turns[-1]["role"] == "assistant":                   # current Claude models refuse a conversation ending on their own turn
        turns.append({"role": "user", "content": "(continue)"})
    return await _complete(system, turns, model, max_tokens)
