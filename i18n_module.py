"""Translations of the VIRA web app's own text (menus, buttons, pages, the training guide).

The browser (static/js/vira-ui.js) shows English text in the chosen language using static/i18n/<lang>.json. Text it has
no translation for yet is sent here; it is translated once with Gemini and added to that file, so each piece of text
is translated only once and every later visitor gets it instantly. Commit the files in static/i18n/ to keep them.

Only the app's own screen text is translated: chat messages, document names and other personal content are never sent
(the browser skips anything marked data-no-i18n).
"""
import asyncio
import json
import re
import ssl
from pathlib import Path

import aiohttp
from aiohttp import web

import webchat_module as wc

I18N_DIR = Path(__file__).resolve().parent / "static" / "i18n"
LANGUAGE_NAMES = {"fr": "French", "es": "Spanish", "pt": "Portuguese (Brazil)", "ar": "Arabic", "ha": "Hausa",
                  "yo": "Yoruba", "ig": "Igbo", "hi": "Hindi", "bn": "Bengali", "mr": "Marathi", "te": "Telugu",
                  "ta": "Tamil", "gu": "Gujarati", "kn": "Kannada", "ml": "Malayalam", "pa": "Punjabi (Gurmukhi script)", "ur": "Urdu"}
MAX_STRINGS, MAX_LENGTH, BATCH = 200, 600, 60
_locks = {}

PROMPT = """You translate the user interface of VIRA, a company IT-support assistant web app, from English into {language}.
You get a JSON list of English strings (menu items, buttons, headings, help text, example requests a user can send).
Return ONLY a JSON object that maps every English string, exactly as given, to its {language} translation.
Rules:
- Natural, short and clear, as in a professional app; keep the same tone (friendly, direct).
- Do not translate: VIRA, Microsoft, Microsoft 365, Teams, SharePoint, Outlook, OneDrive, Excel, Word, PowerPoint, PDF, CSV,
  Power BI, Visio, Safari, Chrome, Edge, Android, iPhone, iPad, Freshservice, IT, LD, PO, MTTR, SLA, CSAT, email addresses,
  phone numbers, file names, numbers, and keyboard keys (Alt, Enter, Shift, Esc).
- Keep symbols, punctuation, emoji, arrows and spacing at the start and end (·, …, →, ☆, quotes, colons) as they are.
- Keep leading/trailing spaces exactly.
"""


def _path(lang: str) -> Path:
    return I18N_DIR / f"{lang}.json"


def _load(lang: str) -> dict:
    try:
        return json.loads(_path(lang).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save(lang: str, data: dict) -> None:
    I18N_DIR.mkdir(parents=True, exist_ok=True)
    tmp = _path(lang).with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(sorted(data.items())), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_path(lang))


async def _gemini(system: str, user: str) -> str:
    """The translation, as JSON text, from VIRA's AI (Claude, claude_ai.py); "" when it can't answer (tried again next time).
    The name is from before VIRA moved to Claude."""
    import claude_ai
    if not claude_ai.available():
        return ""
    try:
        return await claude_ai.ask([{"text": user}], system=system, json_out=True)
    except Exception as ex:
        print(f"[i18n] Claude call failed: {type(ex).__name__}: {str(ex)[:200]}")
        return ""


def _language_name(lang: str):
    """English name for the AI prompt; English itself is a target only for chat messages (the UI is written in it)."""
    return LANGUAGE_NAMES.get(lang) or ("English" if lang == "en" else None)


async def _translate(lang: str, strings: list, prompt: str = None) -> dict:
    reply = await _gemini((prompt or PROMPT).format(language=_language_name(lang)), json.dumps(strings, ensure_ascii=False))
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (reply or "").strip())
    try:
        data = json.loads(text)
    except ValueError:
        print(f"[i18n] {lang}: the translation reply wasn't JSON; will retry next time")
        return {}
    if isinstance(data, list) and len(data) == len(strings):      # sometimes a plain list, in the same order
        data = dict(zip(strings, data))
    if not isinstance(data, dict):
        print(f"[i18n] {lang}: unexpected translation reply; will retry next time")
        return {}
    wanted = set(strings)
    return {k: v for k, v in data.items() if k in wanted and isinstance(v, str) and 0 < len(v) <= 4 * len(k) + 200}


# ---------------------------------------------------------------- VIRA's chat messages in the user's language (web app)

CHAT_PROMPT = """You translate messages from VIRA, a company IT-support assistant, into {language} for the user reading them.
You get a JSON list of texts (messages, card headings, labels, button titles, field values), in any language.
Return ONLY a JSON object that maps every input text, exactly as given, to its {language} translation.
Rules:
- If a text is already in {language}, return it unchanged.
- Keep unchanged: people's names, email addresses, phone numbers, ticket / asset / PO / invoice numbers and IDs, file names,
  URLs, numbers, amounts, currencies, dates and times, product and company names (VIRA, Microsoft 365, Teams, Outlook,
  SharePoint, OneDrive, Excel, Word, PowerPoint, Freshservice, Power BI, Visio), and placeholders like {{name}}.
- Keep Markdown exactly (**bold**, _italic_, [links](url), lists, line breaks), emoji and symbols.
- Natural, clear and polite, as a helpful colleague would write.
"""
_chat_cache = {}          # lang -> {english text: translation}; VIRA's fixed phrases repeat a lot
CARD_TEXT_KEYS = {"text", "title", "label", "placeholder", "errorMessage", "value"}


def _keep(node) -> bool:
    """Card elements whose id starts with "keep" hold names (documents, flipbooks...) and are never translated."""
    return isinstance(node.get("id"), str) and node["id"].startswith("keep")


def _card_strings(node, out: list, parent_type: str = ""):
    """Texts in an Adaptive Card that people read (not ids, urls, data payloads or input values)."""
    if isinstance(node, dict) and _keep(node):
        return
    if isinstance(node, dict):
        kind = node.get("type", parent_type)
        for key, value in node.items():
            if key in ("data", "id", "url", "selectAction", "msteams", "$schema", "version", "style", "color"):
                continue
            if key in CARD_TEXT_KEYS and isinstance(value, str) and value.strip():
                if key == "value" and not (kind == "FactSet" or parent_type == "FactSet" or kind == "Fact"):
                    continue                                  # input values / choice values are data, not text
                out.append(value)
            elif isinstance(value, (dict, list)):
                _card_strings(value, out, kind)
    elif isinstance(node, list):
        for item in node:
            _card_strings(item, out, parent_type)


def _card_apply(node, done: dict, parent_type: str = ""):
    if isinstance(node, dict) and _keep(node):
        return
    if isinstance(node, dict):
        kind = node.get("type", parent_type)
        for key, value in node.items():
            if key in ("data", "id", "url", "selectAction", "msteams", "$schema", "version", "style", "color"):
                continue
            if key in CARD_TEXT_KEYS and isinstance(value, str) and value in done:
                if key == "value" and not (kind == "FactSet" or parent_type == "FactSet" or kind == "Fact"):
                    continue
                node[key] = done[value]
            elif isinstance(value, (dict, list)):
                _card_apply(value, done, kind)
    elif isinstance(node, list):
        for item in node:
            _card_apply(item, done, parent_type)


async def translate_activity(lang: str, activity: dict, any_source: bool = False) -> dict:
    """A copy of VIRA's message with its text and card texts in `lang`. Text VIRA already wrote in that language
    (channelData.viraLocalized) is kept. any_source: the message may be in any language (the "Translate" button),
    so translate everything. On any problem the original message is returned."""
    if not _language_name(lang):
        return activity
    activity = json.loads(json.dumps(activity))
    if any_source:
        activity.setdefault("channelData", {})
        if isinstance(activity["channelData"], dict):
            activity["channelData"].pop("viraLocalized", None)
    strings = []
    if activity.get("text") and not (activity.get("channelData") or {}).get("viraLocalized"):
        strings.append(activity["text"])
    for att in activity.get("attachments") or []:
        if att.get("contentType") == "application/vnd.microsoft.card.adaptive":
            _card_strings(att.get("content"), strings)
    cache = _chat_cache.setdefault(lang, {})
    words = r"[^\W\d_]{2}" if any_source else r"[A-Za-z]{2}"        # any alphabet (Hindi, Arabic...) or only English
    todo = [t for t in dict.fromkeys(strings) if t not in cache and re.search(words, t)]
    for i in range(0, len(todo), 60):
        cache.update(await _translate(lang, todo[i:i + 60], CHAT_PROMPT))
    if len(cache) > 5000:
        cache.clear()
    done = {t: cache[t] for t in strings if t in cache}
    if activity.get("text") in done and not (activity.get("channelData") or {}).get("viraLocalized"):
        activity["text"] = done[activity["text"]]
    for att in activity.get("attachments") or []:
        if att.get("contentType") == "application/vnd.microsoft.card.adaptive":
            _card_apply(att.get("content"), done)
    return activity


async def i18n_api(request: web.Request) -> web.Response:
    """POST {lang, strings}: translations for these strings, translating (once) any that are new."""
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    wc._user(request)                                  # signed-in users only
    body = await request.json()
    lang = str(body.get("lang") or "")
    if lang not in LANGUAGE_NAMES:
        return web.json_response({})
    strings = [s for s in dict.fromkeys(body.get("strings") or [])
               if isinstance(s, str) and s.strip() and len(s) <= MAX_LENGTH][:MAX_STRINGS]
    lock = _locks.setdefault(lang, asyncio.Lock())
    async with lock:
        known = await asyncio.to_thread(_load, lang)
        missing = [s for s in strings if s not in known]
        added = {}
        for i in range(0, len(missing), BATCH):
            added.update(await _translate(lang, missing[i:i + BATCH]))
        if added:
            known.update(added)
            await asyncio.to_thread(_save, lang, known)
            print(f"[i18n] {lang}: translated {len(added)} of {len(missing)} new string(s), {len(known)} in total")
    return web.json_response({s: known[s] for s in strings if s in known})


async def translate_message(request: web.Request) -> web.Response:
    """POST {c, id, lang}: one of the user's own chat messages (from their saved history) with its text and cards in
    `lang`, whatever language it was written in. The "Translate" button on messages in the web app."""
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = wc._user(request)
    body = await request.json()
    conversation_id, activity_id, lang = str(body.get("c") or ""), str(body.get("id") or ""), str(body.get("lang") or "")
    if not wc._owns(user, conversation_id):
        raise web.HTTPForbidden()
    if not _language_name(lang):
        raise web.HTTPBadRequest(text="Unknown language")
    history = await asyncio.to_thread(wc._history, conversation_id)
    activity = next((a for a in history if a.get("id") == activity_id), None)
    if not activity:
        raise web.HTTPNotFound()
    translated = await translate_activity(lang, activity, any_source=True)
    return web.json_response({"activity": translated, "changed": translated != activity})


async def dictionary(request: web.Request) -> web.Response:
    lang = request.match_info["lang"]
    if lang not in LANGUAGE_NAMES:
        raise web.HTTPNotFound()
    return web.json_response(await asyncio.to_thread(_load, lang), headers={"Cache-Control": "no-cache"})


def add_routes(app: web.Application) -> None:
    app.router.add_post("/api/web/i18n", i18n_api)
    app.router.add_post("/api/web/translate-message", translate_message)
    app.router.add_get(r"/i18n/{lang:[a-z]{2}}.json", dictionary)
