import html
import json
import re

# Questions that deserve more reasoning ("thinking"): analysis, comparisons, plans, troubleshooting, calculations,
# long or multi-part messages. Everything else uses the model's normal (dynamic) thinking.
COMPLEX_RE = re.compile(r"\b(analy[sz]e|analysis|compare|comparison|difference between|pros and cons|trade-?offs?|recommend"
                        r"|strateg(y|ies)|plan (for|to|out)|roadmap|step[- ]by[- ]step|troubleshoot|root cause|diagnos"
                        r"|why (is|does|do|did|are|can'?t|won'?t|isn'?t|doesn'?t)|explain|calculate|estimate|forecast|evaluate"
                        r"|assess|justify|optimi[sz]e|best way|what should i|how should (i|we)|draft (a|an)|write (a|an) (report|proposal|policy|plan|email))\b", re.I)


def thinking_for(text: str):
    """"high" for complex questions, None (the model's default) for the rest."""
    text = text or ""
    words = len(text.split())
    if words >= 45 or text.count("?") >= 2 or (words >= 6 and COMPLEX_RE.search(text)):
        return "high"
    return None


BUSY = "VIRA is currently experiencing temporary connection issues with the AI services. Please try your request again in a few moments."
DECLINED = "Sorry, VIRA can't help with that request."


async def call_gemini_chat(messages: list, thinking: str = None, json_out: bool = False, *,
                           min_level: str = None, max_tokens: int = None, purpose: str = None) -> str:
    """The model's reply text. (The name is from before VIRA moved to Claude; it is kept so every caller, including other
    people's branches, works unchanged.)

    VIRA's AI router (ai_router) picks the Claude model best suited to the request (router.toml: Claude only) and moves to
    the next one when a call fails. If routing is off (LLM_ROUTER=off) or no routed model can answer, VIRA asks Claude
    directly (claude_ai.py, VIRA_CLAUDE_MODEL).
    thinking: "high" keeps the request at moderate or above, "low" at moderate or below (None: the router decides);
    json_out: ask for JSON only; min_level: never rate it lower (simple | moderate | complex | expert);
    purpose: the feature asking, for the usage log (default: the calling module).
    """
    import sys
    if purpose is None:
        try:
            purpose = sys._getframe(1).f_globals.get("__name__", "general").replace("__main__", "app")
        except Exception:
            purpose = "general"
    try:
        import ai_router
        if ai_router.enabled():
            floor = min_level or ("moderate" if thinking == "high" else None)
            text, details = await ai_router.complete(messages, purpose=purpose, json_mode=json_out, min_level=floor,
                                                     max_level="moderate" if thinking == "low" else None,
                                                     max_tokens=max_tokens or 16000)
            if details["finish"] == "refused":
                return DECLINED
            if text.strip():
                return text.strip()
            print(f"[AI router] {details['model']} returned no text ({details['finish']}); asking Claude directly.")
    except LookupError as exc:                                       # routing unavailable: the direct call below
        print(f"[AI router] Asking Claude directly: {exc}")
    except Exception as exc:
        print(f"[AI router] Unexpected error, asking Claude directly: {exc.__class__.__name__}: {exc}")
    return await _claude_direct(messages, json_out, max_tokens or 16000)


async def _claude_direct(messages: list, json_out: bool = False, max_tokens: int = 16000) -> str:
    """The safety net when routing can't answer: Claude (claude_ai.py). Busy or unreachable: VIRA's busy message."""
    import claude_ai
    if not claude_ai.available():
        print("[Claude] No Anthropic credentials: set ANTHROPIC_API_KEY in .env (or save a key in Configuration > AI models)")
        return BUSY
    try:
        text = await claude_ai.chat(messages, json_out=json_out, max_tokens=max_tokens)
    except Exception as ex:
        print(f"[Claude] {type(ex).__name__}: {ex}")
        return BUSY
    return text.strip() or DECLINED                                  # empty: declined (claude_ai logs why)


def unescape_tool_json(text: str) -> str:
    if text and '\\"tool\\"' in text:
        text = text.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t")
    return text


def extract_tool_call(text: str):
    text = unescape_tool_json(text or "")
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(obj, dict) and obj.get("tool"):
            return text[start:end], obj
        start = text.find("{", end)
    return _xml_tool_call(text)


# Some models (e.g. Claude) sometimes write their native tool-call markup as text instead of the JSON VIRA asks for:
#   <invoke name="show_powerapp_access_form"><parameter name="app">Cashflow</parameter></invoke>
# (optionally inside <function_calls> or an antml-prefixed variant). Read it as the same flat {"tool": ...} call.
_XML_INVOKE = re.compile(r'<(?:[\w-]+:)?invoke\s+name\s*=\s*["\']([\w.-]+)["\']\s*/?>(.*?)(?:</(?:[\w-]+:)?invoke>|$)', re.S)
_XML_PARAM = re.compile(r'<(?:[\w-]+:)?parameter\s+name\s*=\s*["\']([\w.-]+)["\']\s*>(.*?)</(?:[\w-]+:)?parameter>', re.S)
_XML_WRAP = re.compile(r'</?(?:[\w-]+:)?function_calls\s*>')


def _xml_tool_call(text: str):
    m = _XML_INVOKE.search(text)
    if not m:
        return None, None
    call = {"tool": m.group(1)}
    for name, raw in _XML_PARAM.findall(m.group(2) or ""):
        val = html.unescape(raw.strip())
        try:
            val = json.loads(val) if val[:1] in "[{" or val in ("true", "false", "null") or re.fullmatch(r"-?\d+(\.\d+)?", val) else val
        except ValueError:
            pass
        if name != "tool":
            call[name] = val
    return json.dumps(call), call


def strip_xml_tool_markup(text: str) -> str:
    """Remove stray tool-call markup so it never shows up in a reply."""
    text = _XML_INVOKE.sub("", text or "")
    return _XML_WRAP.sub("", text).strip()
