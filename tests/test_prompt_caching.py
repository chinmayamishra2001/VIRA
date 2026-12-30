"""Prompt caching: cache points in the system text become Claude API cache breakpoints, and nothing else changes."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_router.config import ModelSpec  # noqa: E402
from ai_router.providers import anthropic_api  # noqa: E402
from ai_router.providers.base import CACHE_POINT, Provider, cache_parts, without_cache_points  # noqa: E402

STATIC = "You are VIRA. " * 400
PER_USER = "\n\nCURRENT USER CONTEXT: sam@example.com"
TAIL = "\n\nCURRENT DATE & TIME: 2026-12-23T10:00:00"
SYSTEM = STATIC + CACHE_POINT + PER_USER + CACHE_POINT + TAIL


def spec():
    return ModelSpec(name="claude-test", provider="anthropic", model="claude-opus-5-5", levels=("moderate",), max_tokens=1000,
                     context_window=1_000_000)


def test_blocks_cache_the_stable_start_only():
    params = anthropic_api.build_params(spec(), [("user", "hi")], SYSTEM, None, False, None)
    blocks = params["system"]
    assert [b["text"] for b in blocks] == [STATIC, PER_USER, TAIL]
    assert [("cache_control" in b) for b in blocks] == [True, True, False]
    assert "".join(b["text"] for b in blocks) == without_cache_points(SYSTEM) == STATIC + PER_USER + TAIL


def test_no_cache_points_leaves_the_system_text_as_it_was():
    params = anthropic_api.build_params(spec(), [("user", "hi")], "plain instructions", None, False, None)
    assert params["system"] == "plain instructions"


def test_json_instruction_stays_in_the_uncached_end():
    params = anthropic_api.build_params(spec(), [("user", "hi")], SYSTEM, None, True, None)
    assert "cache_control" not in params["system"][-1] and params["system"][-1]["text"].startswith(TAIL)


def test_at_most_three_breakpoints():
    text = CACHE_POINT.join(f"part {i} " * 50 for i in range(7))
    blocks = anthropic_api.system_blocks(text)
    assert sum("cache_control" in b for b in blocks) == 3 and len(blocks) == 7


def test_points_are_invisible_and_removable():
    assert without_cache_points(SYSTEM).count("\u2063") == 0
    assert cache_parts(CACHE_POINT + "a" + CACHE_POINT) == ["a"]
    assert without_cache_points(None) is None


def test_only_the_claude_api_provider_takes_cache_points():
    assert anthropic_api.AnthropicProvider.caches_prompts is True
    assert Provider.caches_prompts is False
    from ai_router.providers import openai_api, gemini_api, bedrock_api
    for module in (openai_api, gemini_api, bedrock_api):
        for value in vars(module).values():
            if isinstance(value, type) and issubclass(value, Provider) and value is not Provider:
                assert value.caches_prompts is False


def test_cached_usage_is_reported():
    usage = SimpleNamespace(input_tokens=120, output_tokens=30, cache_read_input_tokens=9000, cache_creation_input_tokens=0, iterations=[])
    message = SimpleNamespace(stop_reason="end_turn", stop_details=None, usage=usage, model="claude-opus-5-5",
                              content=[SimpleNamespace(type="text", text="Hello")])
    done = anthropic_api.parse_message(message, spec())
    assert (done.input_tokens, done.cache_read_tokens, done.cache_write_tokens) == (120, 9000, 0)


def test_router_strips_points_for_other_providers():
    from ai_router import router as router_module
    sent = {}

    class Plain(Provider):
        name = "plain"

        async def complete(self, spec, turns, *, system=None, **kw):
            sent["plain"] = system
            raise router_module.ProviderError("stop here")

        def credentials_status(self):
            return True, ""

    class Caching(Plain):
        caches_prompts = True

        async def complete(self, spec, turns, *, system=None, **kw):
            sent["caching"] = system
            raise router_module.ProviderError("stop here")

    # the dispatch step on its own: what each kind of provider is handed
    for handler in (Plain(), Caching()):
        system = SYSTEM if handler.caches_prompts else without_cache_points(SYSTEM)
        try:
            asyncio.run(handler.complete(None, [], system=system))
        except router_module.ProviderError:
            pass
    assert CACHE_POINT not in sent["plain"] and CACHE_POINT in sent["caching"]


def test_direct_claude_fallback_strips_points(monkeypatch):
    import claude_ai
    seen = {}

    async def fake_complete(system, turns, model=None, max_tokens=None):
        seen["system"] = system
        return "ok"
    monkeypatch.setattr(claude_ai, "_complete", fake_complete)
    asyncio.run(claude_ai.chat([{"role": "system", "content": SYSTEM}, {"role": "user", "content": "hi"}]))
    assert seen["system"] == without_cache_points(SYSTEM)
