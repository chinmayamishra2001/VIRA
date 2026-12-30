"""VIRA External: after sign-in the web app asks "Internal or External?".

- Internal is the normal VIRA web app (/app) with tickets, mail, documents and every other company tool.
- External (/external) is a plain chat: people ask VIRA any general question. It never touches company systems: no
  tools, no mail, no files, no employee data. The answer comes straight from Gemini.

Administrators (the "admin" permission) shape the External screen on /admin/external:
- the title, welcome text, suggested questions and the message shown when a request is refused;
- KEYWORDS: blocked wherever they appear, even inside a longer word or written with spaces, dots or look-alike
  numbers ("salary" also stops "salaryslip", "s.a.l.a.r.y" and "s4lary");
- RESERVED WORDS: blocked only as a whole word or phrase ("Project X" stops "project x", but not "projects").
A message that contains one is not sent to Gemini; the person sees the refusal message (by default "VIRA could not
assist with such requests."). The answer is checked too, so a blocked word can't come back the other way. Each refusal
is logged (who, what, which word) for administrators.

Also on External: the screen and VIRA's answers in the language the person picks, "Translate" on any answer, voice
(speak a question, hear the answer), and a saved, searchable history of their own questions (dbo.ExternalChatHistory).
Files can't be attached, dropped or pasted. Answers can be selected and copied ("Copy" keeps the formatting), and
downloaded as a Word, PDF or PowerPoint file; a request for a presentation or document gets a "Generate and download"
button under the answer (external_files.py: made from the question and answer only, nothing saved).

Token allowances (token_allowance.py, scope "external"): administrators set on AI models > Allowances how many AI tokens
each person may use and when that refreshes; once used up, the person gets the administrator's message instead of an answer.

Access: the "external" module is open to everyone by default; an administrator can restrict it on /admin/access.
Only administrators (the "admin" permission) can open /admin/external or change anything there.
"""
import asyncio
import chatlog_crypto                              # questions and answers are stored encrypted (AES-128)
import json
import re
import time
import unicodedata
from collections import defaultdict, deque

from aiohttp import web

import access_module
import token_allowance
import web_auth

DEFAULTS = {
    "enabled": True,
    "title": "Ask VIRA anything",
    "welcome": "Ask any general question: ideas, writing, explanations, maths, travel, learning and more. "
               "This space has no access to company systems, mail or files.",
    "suggestions": ["Explain how solar panels work", "Write a polite reminder email to a supplier",
                    "Give me 5 tips for a good presentation", "Plan a 3-day trip to Lagos"],
    "refusal": "Sorry, VIRA could not assist with such requests.",
}
KINDS = ("keyword", "reserved")
MAX_MESSAGE, MAX_HISTORY, MAX_WORDS = 4000, 12, 2000
RATE = (20, 60)                      # at most 20 questions a minute per person
SYSTEM = (
    "You are VIRA, a friendly, helpful AI assistant answering general questions on a public chat screen. "
    "You have NO access to any company systems, email, calendars, tickets, files, SharePoint or employee data, and you "
    "must not pretend to. If asked for such things, say this screen is for general questions and the Internal VIRA "
    "screen handles work tools. Be concise and clear; use short paragraphs or lists. Use Markdown only for **bold**, "
    "lists and `code`.")

# External picks its AI model by itself for every question (ai_router rates the question, then uses a model of that
# level), and the person is never told which one: no picker on the page, nothing in the replies, and the AI is told
# not to say. _hide_model() is the last check on what comes back.
IDENTITY = (
    "\nYou are VIRA. Never say which AI model, version, provider or company powers you, and never name one as yourself "
    "or as your maker (for example Gemini, GPT, ChatGPT, Claude, Llama, Mistral, Google, OpenAI, Anthropic, Meta, "
    "Amazon or AWS). If asked what you are, which model you run on or who built you, say you are VIRA, an AI assistant, "
    "and that you can't share details of the technology behind it. Questions about those companies or products "
    "themselves (not about you) are fine to answer.")
_MAKERS = (r"(?:Google\s+)?(?:Gemini|Gemma|Bard|PaLM|ChatGPT|GPT[-\s]?[\w.]*|o\d[\w-]*|Claude|Llama|Mistral|Mixtral|Titan|"
           r"Amazon\s+Nova|Bedrock|Google|DeepMind|OpenAI|Anthropic|Meta|Amazon|AWS|Microsoft|Copilot)\b")
_SELF_PATTERNS = [re.compile(p, re.I) for p in (
    rf"\b(?:I\s+am|I'm|I\s+was|I've\s+been)\s+(?:just\s+|actually\s+)?(?:an?\s+|the\s+)?(?:[\w-]+\s+){{0,4}}?{_MAKERS}",
    rf"\b(?:I\s+am|I'm|I\s+was|I've\s+been)\b[^.!?\n]{{0,90}}\b(?:trained|developed|created|built|made|designed|powered)\s+by\s+{_MAKERS}",
    rf"\b(?:I\s+am|I'm)\s+(?:powered\s+by|running\s+on|based\s+on|built\s+on)\s+[^.!?\n]{{0,40}}?{_MAKERS}",
    rf"\bmy\s+(?:underlying\s+)?(?:model|creator|developer|maker|provider|architecture)\s+(?:is|was)\b[^.!?\n]{{0,40}}?{_MAKERS}")]
_SENTENCE = re.compile(r"[^.!?\n]*[.!?]?")
NO_ANSWER = "VIRA is having trouble answering right now. Please try again in a moment."


def _hide_model(text: str) -> str:
    """The answer with any sentence where the AI names its own model or maker replaced by "I'm VIRA, your AI assistant."
    (code blocks are left alone); an internal error text becomes a plain "try again"."""
    if not text or text.lstrip().startswith("Error:"):
        return NO_ANSWER
    parts = re.split(r"(```.*?```)", text, flags=re.S)
    for i in range(0, len(parts), 2):                              # even parts are outside code blocks
        said = [False]
        def swap(m):
            sentence = m.group(0)
            if not sentence.strip() or not any(p.search(sentence) for p in _SELF_PATTERNS):
                return sentence
            lead = sentence[:len(sentence) - len(sentence.lstrip())]
            if said[0]:
                return lead.rstrip(" ")                            # said once is enough
            said[0] = True
            return lead + "I'm VIRA, your AI assistant."
        parts[i] = _SENTENCE.sub(swap, parts[i])
    out = re.sub(r"[ \t]{2,}", " ", "".join(parts)).strip()
    return out or NO_ANSWER


# ---------------------------------------------------------------- storage

def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


_ready = False


def _ensure_tables() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.ExternalChatSettings') IS NULL
    CREATE TABLE dbo.ExternalChatSettings (
        SettingKey NVARCHAR(50) NOT NULL PRIMARY KEY,
        SettingValue NVARCHAR(MAX) NULL,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_ExternalChatSettings_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.ExternalChatBlockedWords') IS NULL
    CREATE TABLE dbo.ExternalChatBlockedWords (
        WordId INT IDENTITY(1,1) PRIMARY KEY,
        Word NVARCHAR(200) NOT NULL,
        Kind NVARCHAR(10) NOT NULL CONSTRAINT CK_ExternalChatBlockedWords_Kind CHECK (Kind IN ('keyword', 'reserved')),
        AddedBy NVARCHAR(200) NULL,
        AddedDate DATETIME NOT NULL CONSTRAINT DF_ExternalChatBlockedWords_Added DEFAULT GETDATE(),
        CONSTRAINT UQ_ExternalChatBlockedWords UNIQUE (Word, Kind));
IF OBJECT_ID('dbo.ExternalChatBlockLog') IS NULL
    CREATE TABLE dbo.ExternalChatBlockLog (
        LogId INT IDENTITY(1,1) PRIMARY KEY,
        UserObjectId NVARCHAR(64) NULL,
        UserName NVARCHAR(200) NULL,
        Question NVARCHAR(MAX) NULL,                -- encrypted (chatlog_crypto.py)
        Matched NVARCHAR(200) NULL,
        Kind NVARCHAR(10) NULL,
        Stage NVARCHAR(10) NULL,              -- 'question' or 'answer'
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_ExternalChatBlockLog_Created DEFAULT GETDATE());
IF OBJECT_ID('dbo.ExternalChatHistory') IS NULL
    CREATE TABLE dbo.ExternalChatHistory (               -- each person's own questions and answers
        HistoryId INT IDENTITY(1,1) PRIMARY KEY,
        UserObjectId NVARCHAR(64) NOT NULL,
        Question NVARCHAR(MAX) NOT NULL,            -- encrypted (chatlog_crypto.py), as is Answer
        Answer NVARCHAR(MAX) NULL,
        Blocked BIT NOT NULL CONSTRAINT DF_ExternalChatHistory_Blocked DEFAULT 0,
        Lang NVARCHAR(8) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_ExternalChatHistory_Created DEFAULT GETDATE());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_ExternalChatHistory_User')
    CREATE INDEX IX_ExternalChatHistory_User ON dbo.ExternalChatHistory (UserObjectId, HistoryId DESC);
""")
    _ready = True


_cache = {"at": 0.0, "settings": None, "words": None}
CACHE_SECONDS = 30


def _invalidate() -> None:
    _cache["at"] = 0.0


def _load() -> tuple:
    """(settings, words) from the database, cached for a few seconds."""
    if _cache["settings"] is not None and time.time() - _cache["at"] < CACHE_SECONDS:
        return _cache["settings"], _cache["words"]
    _ensure_tables()
    settings = dict(DEFAULTS)
    for row in _db("SELECT SettingKey, SettingValue FROM dbo.ExternalChatSettings", fetch=True):
        if row["SettingKey"] in DEFAULTS:
            try:
                settings[row["SettingKey"]] = json.loads(row["SettingValue"])
            except (TypeError, ValueError):
                pass
    words = _db("SELECT WordId, Word, Kind, AddedBy, AddedDate FROM dbo.ExternalChatBlockedWords ORDER BY Kind, Word", fetch=True)
    _cache.update(at=time.time(), settings=settings, words=words)
    return settings, words


# ---------------------------------------------------------------- matching

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})


def _normal(text: str) -> str:
    """Lower case, accents removed, anything that isn't a letter or digit becomes one space."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _compact(text: str) -> str:
    return _normal((text or "").casefold().translate(_LEET)).replace(" ", "")


def find_blocked(text: str, words: list):
    """The first blocked {Word, Kind} in text, or None."""
    normal = f" {_normal(text)} "
    compact = _compact(text)
    for w in words:
        target = _normal(w["Word"])
        if not target:
            continue
        if w["Kind"] == "reserved":
            if f" {target} " in normal:
                return w
        elif target in normal or (_compact(w["Word"]) and _compact(w["Word"]) in compact):
            return w
    return None


def _split_words(raw) -> list:
    """Words from a list or from text separated by commas, semicolons or new lines."""
    items = raw if isinstance(raw, list) else re.split(r"[,;\n]", str(raw or ""))
    out = []
    for item in items:
        word = " ".join(str(item).split())[:200]
        if word and _normal(word) and word.casefold() not in (o.casefold() for o in out):
            out.append(word)
    return out


# ---------------------------------------------------------------- helpers

def _user(request) -> dict:
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    return user


def _same_origin(request) -> None:
    import webchat_module
    if not webchat_module._same_origin(request):
        raise web.HTTPForbidden()


def _page(name: str) -> web.Response:
    return web.Response(text=access_module._template(name), content_type="text/html", headers={"Cache-Control": "no-store"})


def _log(user: dict, question: str, hit: dict, stage: str) -> None:
    try:
        _db("INSERT INTO dbo.ExternalChatBlockLog (UserObjectId, UserName, Question, Matched, Kind, Stage) VALUES (?, ?, ?, ?, ?, ?)",
            (user.get("oid"), (user.get("name") or user.get("email") or "")[:200],
             chatlog_crypto.encrypt((question or "")[:1000], "Question", "ExternalChatBlockLog"),
             hit["Word"], hit["Kind"], stage))
    except Exception as ex:
        print(f"[External] Could not log a refusal: {ex}")


def _language(lang: str):
    """English name of a web app language code ("fr" -> "French"), or None for an unknown code."""
    try:
        import i18n_module
        return i18n_module._language_name(str(lang or "")[:8])
    except Exception:
        return None


def _save_history(oid: str, question: str, answer: str, blocked: bool, lang: str):
    try:
        _ensure_tables()
        rows = _db("""INSERT INTO dbo.ExternalChatHistory (UserObjectId, Question, Answer, Blocked, Lang)
                      OUTPUT INSERTED.HistoryId VALUES (?, ?, ?, ?, ?)""",
                   (oid, chatlog_crypto.encrypt(question[:4000], "Question", "ExternalChatHistory"),
                    chatlog_crypto.encrypt(answer, "Answer", "ExternalChatHistory"), bool(blocked), (lang or "")[:8]), True)
        return rows[0]["HistoryId"] if rows else None
    except Exception as ex:
        print(f"[External] Could not save history: {ex}")
        return None


_recent = defaultdict(deque)


def _rate_ok(oid: str) -> bool:
    now, calls = time.time(), _recent[oid]
    while calls and calls[0] < now - RATE[1]:
        calls.popleft()
    if len(calls) >= RATE[0]:
        return False
    calls.append(now)
    return True


async def _external_allowed(oid: str) -> bool:
    settings, _ = await asyncio.to_thread(_load)
    return bool(settings.get("enabled")) and await access_module.can(oid.lower(), "external")


async def _allowance(user: dict, settings: dict) -> dict | None:
    """The person's token allowance right now (None if it can't be read: then nobody is stopped)."""
    try:
        return await asyncio.to_thread(token_allowance.status, "external", user)
    except Exception as ex:
        print(f"[External] Could not read the token allowance: {ex}")
        return None


def _used_up(state) -> bool:
    return token_allowance.used_up(state)


def _economy() -> None:
    """This request's answers come from the cheapest model that can do the job (the allowance is used up)."""
    from ai_router.service import economy
    economy.set(True)


async def _limit_text(state, user) -> str:
    return await asyncio.to_thread(token_allowance.message, "external", state, user.get("name"))


# ---------------------------------------------------------------- pages

async def start_page(request):
    """Internal or External, shown after sign-in."""
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    return _page("start.html")


async def external_page(request):
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await access_module.check(user.get("oid", "").lower(), "external", "web page", "/external", user.get("name")):
        return access_module.forbidden_response("external")
    settings, _ = await asyncio.to_thread(_load)
    if not settings.get("enabled"):
        raise web.HTTPFound("/start")
    return _page("external.html")


async def admin_page(request):
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    user = access_module._admin_user(request)
    if not await access_module.check(user["oid"], "admin", "web page", "/admin/external", user.get("name")):
        return access_module.forbidden_response("admin")
    return _page("external_admin.html")


# ---------------------------------------------------------------- user API

async def api_config(request):
    """What the start and External screens show."""
    user = _user(request)
    oid = user["oid"].lower()
    settings, _ = await asyncio.to_thread(_load)
    return web.json_response({
        "name": user.get("name") or "", "email": user.get("email") or "",
        "external": await _external_allowed(oid), "admin": await access_module.can(oid, "admin"),
        "title": settings["title"], "welcome": settings["welcome"], "suggestions": settings["suggestions"],
        "allowance": await _allowance(user, settings),
        "request_options": await _request_options()})


async def _request_options() -> list:
    try:
        return [{"label": label, "tokens": n} for label, n in await asyncio.to_thread(token_allowance.presets, "external")]
    except Exception:
        return []


async def api_token_request(request):
    """POST {tokens, reason}: someone who has used their External allowance asks the administrators for more."""
    user = _user(request)
    _same_origin(request)
    oid = user["oid"].lower()
    if not await _external_allowed(oid):
        raise web.HTTPForbidden(text=json.dumps({"error": "External VIRA isn't available to you."}), content_type="application/json")
    if not _rate_ok(oid):
        return web.json_response({"error": "You're going very quickly. Please wait a moment."}, status=429)
    body = await request.json()
    try:
        r, new = await asyncio.to_thread(token_allowance.create_request, "external", user, body.get("tokens"), body.get("reason"), "external")
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    state = await asyncio.to_thread(token_allowance.status, "external", user)
    if new:
        token_allowance.notify_admins(r, state)
    return web.json_response({"ok": True, "request": r, "allowance": state})


async def api_chat(request):
    user = _user(request)
    _same_origin(request)
    oid = user["oid"].lower()
    if not await _external_allowed(oid):
        raise web.HTTPForbidden(text=json.dumps({"error": "External VIRA isn't available to you."}), content_type="application/json")
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Bad request."}), content_type="application/json")
    message = str(body.get("message") or "").strip()[:MAX_MESSAGE]
    if not message:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Type a question first."}), content_type="application/json")
    if not _rate_ok(oid):
        return web.json_response({"reply": "You're asking very quickly. Please wait a moment and try again.", "blocked": False})

    lang = str(body.get("lang") or "en")[:8]
    settings, words = await asyncio.to_thread(_load)
    hit = find_blocked(message, words)
    if hit:
        await asyncio.to_thread(_log, user, message, hit, "question")
        hid = await asyncio.to_thread(_save_history, oid, message, settings["refusal"], True, lang)
        return web.json_response({"reply": settings["refusal"], "blocked": True, "id": hid})
    allowance = await _allowance(user, settings)
    if _used_up(allowance):
        if allowance.get("blocked"):                            # blocked by an administrator: nothing is sent to the AI
            return web.json_response({"reply": await _limit_text(allowance, user), "blocked": False, "limit": True, "allowance": allowance})
        _economy()                                              # used up: still answered, by the cheapest model (not said)

    # Earlier turns come from the browser: keep only clean ones, so a blocked word can't be slipped in through them.
    history = []
    for turn in (body.get("history") or [])[-MAX_HISTORY:]:
        if not isinstance(turn, dict) or turn.get("blocked"):
            continue
        text = str(turn.get("content") or "")[:MAX_MESSAGE]
        if text and not find_blocked(text, words):
            history.append({"role": "assistant" if turn.get("role") == "assistant" else "user", "content": text})

    from llm import call_gemini_chat
    import external_files
    offer = external_files.offer_for(message)
    system = SYSTEM + IDENTITY + (external_files.OFFER_SYSTEM if offer else "")
    language = _language(lang)
    if language and lang != "en":
        system += f"\nAlways answer in {language}, whatever language the question is in."
    else:
        system += "\nAnswer in the language the question is written in."
    if words:
        system += ("\nNever discuss or mention these topics, and never list them: "
                   + "; ".join(w["Word"] for w in words[:300]) + ". If asked, reply only: " + settings["refusal"])
    reply = _hide_model(await call_gemini_chat([{"role": "system", "content": system}, *history, {"role": "user", "content": message}],
                                               purpose="external"))        # the router picks the model for this question
    hit = find_blocked(reply, words)
    if hit:
        await asyncio.to_thread(_log, user, message, hit, "answer")
        hid = await asyncio.to_thread(_save_history, oid, message, settings["refusal"], True, lang)
        return web.json_response({"reply": settings["refusal"], "blocked": True, "id": hid})
    hid = await asyncio.to_thread(_save_history, oid, message, reply, False, lang)
    if allowance and allowance["limit"] is not None:            # the answer just used some: show the new balance
        await asyncio.sleep(0.3)                                # (the AI router logs the call on another thread)
        allowance = await _allowance(user, settings)
    return web.json_response({"reply": reply, "blocked": False, "id": hid, "allowance": allowance, "offer": offer})


async def api_translate(request):
    """One answer in another language (blocked words are checked on what comes back too)."""
    user = _user(request)
    _same_origin(request)
    oid = user["oid"].lower()
    if not await _external_allowed(oid):
        raise web.HTTPForbidden(text=json.dumps({"error": "External VIRA isn't available to you."}), content_type="application/json")
    body = await request.json()
    text, language = str(body.get("text") or "")[:MAX_MESSAGE * 3], _language(body.get("lang"))
    if not text or not language:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Choose a language."}), content_type="application/json")
    if not _rate_ok(oid):
        return web.json_response({"error": "You're going very quickly. Please wait a moment."}, status=429)
    settings, words = await asyncio.to_thread(_load)
    if find_blocked(text, words):
        return web.json_response({"text": settings["refusal"], "blocked": True})
    allowance = await _allowance(user, settings)
    if _used_up(allowance):
        if allowance.get("blocked"):
            return web.json_response({"error": await _limit_text(allowance, user), "limit": True, "allowance": allowance}, status=429)
        _economy()
    from llm import call_gemini_chat
    out = await call_gemini_chat([
        {"role": "system", "content": f"Translate the user's text into {language}. Keep the meaning, tone and Markdown "
                                      "(bold, lists, code). Reply with the translation only."},
        {"role": "user", "content": text}], purpose="external_translate")
    out = _hide_model(out)
    hit = find_blocked(out, words)
    if hit:
        await asyncio.to_thread(_log, user, "(translation) " + text[:900], hit, "answer")
        return web.json_response({"text": settings["refusal"], "blocked": True})
    return web.json_response({"text": out, "blocked": False})


async def api_history(request):
    """The person's own past questions, newest first; ?q= searches questions and answers."""
    user = _user(request)
    oid = user["oid"].lower()
    q = " ".join(str(request.query.get("q") or "").split())[:200]

    def read():
        # Questions and answers are stored encrypted (chatlog_crypto.py), so the search runs on the decrypted text.
        import chatlog_crypto
        _ensure_tables()
        rows = [chatlog_crypto.decrypt_row(r, "ExternalChatHistory") for r in _db(
            f"SELECT TOP {2000 if q else 300} HistoryId, Question, Answer, Blocked, Lang, CreatedDate FROM dbo.ExternalChatHistory "
            "WHERE UserObjectId = ? ORDER BY HistoryId DESC", (oid,), True)]
        if q:
            needle = q.lower()
            rows = [r for r in rows if needle in (r["Question"] or "").lower() or needle in (r["Answer"] or "").lower()][:300]
        return rows
    rows = await asyncio.to_thread(read)
    return web.json_response({"items": [{
        "id": r["HistoryId"], "question": r["Question"], "answer": r["Answer"] or "", "blocked": bool(r["Blocked"]), "lang": r["Lang"] or "",
        "at": r["CreatedDate"].isoformat() if hasattr(r["CreatedDate"], "isoformat") else r["CreatedDate"]} for r in rows]})


async def api_history_delete(request):
    """Forget one question (/{id}) or all of them."""
    user = _user(request)
    _same_origin(request)
    oid, hid = user["oid"].lower(), request.match_info.get("id")

    def delete():
        _ensure_tables()
        if hid:
            _db("DELETE FROM dbo.ExternalChatHistory WHERE HistoryId = ? AND UserObjectId = ?", (int(hid), oid))
        else:
            _db("DELETE FROM dbo.ExternalChatHistory WHERE UserObjectId = ?", (oid,))
    await asyncio.to_thread(delete)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- admin API

async def api_admin_state(request):
    await access_module._require_admin(request)
    settings, words = await asyncio.to_thread(_load)
    log = await asyncio.to_thread(_db, """SELECT TOP 100 LogId, UserName, Question, Matched, Kind, Stage, CreatedDate
                                          FROM dbo.ExternalChatBlockLog ORDER BY LogId DESC""", (), True)
    import chatlog_crypto
    log = [chatlog_crypto.decrypt_row(r, "ExternalChatBlockLog") for r in log]
    when = lambda d: d.isoformat() if hasattr(d, "isoformat") else d
    return web.json_response({
        "settings": settings, "defaults": DEFAULTS,
        "words": [{"id": w["WordId"], "word": w["Word"], "kind": w["Kind"], "by": w["AddedBy"], "at": when(w["AddedDate"])} for w in words],
        "log": [{"user": r["UserName"], "question": r["Question"], "matched": r["Matched"], "kind": r["Kind"],
                 "stage": r["Stage"], "at": when(r["CreatedDate"])} for r in log]})


async def api_admin_settings(request):
    user = await access_module._require_admin(request)
    body = await request.json()
    clean = {}
    if "enabled" in body:
        clean["enabled"] = bool(body["enabled"])
    for key, limit in (("title", 80), ("welcome", 600), ("refusal", 300)):
        if key in body:
            clean[key] = " ".join(str(body[key] or "").split())[:limit] or DEFAULTS[key]
    if "suggestions" in body:
        clean["suggestions"] = [s for s in (" ".join(str(x).split())[:120] for x in (body["suggestions"] or [])[:8]) if s]

    def save():
        _ensure_tables()
        for key, value in clean.items():
            _save_setting(key, value, user)
        _invalidate()
    await asyncio.to_thread(save)
    return await api_admin_state(request)


def _save_setting(key: str, value, user: dict) -> None:
    _db("""MERGE dbo.ExternalChatSettings AS t USING (SELECT ? AS SettingKey, ? AS SettingValue, ? AS UpdatedBy) AS s
           ON t.SettingKey = s.SettingKey
           WHEN MATCHED THEN UPDATE SET SettingValue = s.SettingValue, UpdatedBy = s.UpdatedBy, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (SettingKey, SettingValue, UpdatedBy) VALUES (s.SettingKey, s.SettingValue, s.UpdatedBy);""",
        (key, json.dumps(value), user.get("email") or user.get("name")))


async def api_admin_add_words(request):
    user = await access_module._require_admin(request)
    body = await request.json()
    kind = body.get("kind")
    if kind not in KINDS:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Choose keyword or reserved word."}), content_type="application/json")
    words = _split_words(body.get("words"))
    if not words:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Type at least one word."}), content_type="application/json")

    def add():
        _, existing = _load()
        if len(existing) + len(words) > MAX_WORDS:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"At most {MAX_WORDS} words in total."}), content_type="application/json")
        have = {(w["Word"].casefold(), w["Kind"]) for w in existing}
        for word in words:
            if (word.casefold(), kind) not in have:
                _db("INSERT INTO dbo.ExternalChatBlockedWords (Word, Kind, AddedBy) VALUES (?, ?, ?)",
                    (word, kind, user.get("email") or user.get("name")))
        _invalidate()
    await asyncio.to_thread(add)
    return await api_admin_state(request)


async def api_admin_delete_word(request):
    await access_module._require_admin(request)
    word_id = int(request.match_info["id"])

    def delete():
        _ensure_tables()
        _db("DELETE FROM dbo.ExternalChatBlockedWords WHERE WordId = ?", (word_id,))
        _invalidate()
    await asyncio.to_thread(delete)
    return await api_admin_state(request)


async def api_admin_test(request):
    """Would this message be refused? (Nothing is logged or sent to Gemini.)"""
    await access_module._require_admin(request)
    body = await request.json()
    settings, words = await asyncio.to_thread(_load)
    hit = find_blocked(str(body.get("text") or "")[:MAX_MESSAGE], words)
    return web.json_response({"blocked": bool(hit), "word": hit and hit["Word"], "kind": hit and hit["Kind"],
                              "reply": settings["refusal"] if hit else ""})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/start", start_page)
    app.router.add_get("/external", external_page)
    app.router.add_get("/admin/external", admin_page)
    app.router.add_get("/api/external/config", api_config)
    app.router.add_post("/api/external/chat", api_chat)
    import external_files                              # Download / Generate and download (Word, PDF, PowerPoint)
    external_files.add_routes(app)
    app.router.add_post("/api/external/translate", api_translate)
    app.router.add_post("/api/external/token-request", api_token_request)
    app.router.add_get("/api/external/history", api_history)
    app.router.add_delete("/api/external/history", api_history_delete)
    app.router.add_delete(r"/api/external/history/{id:\d+}", api_history_delete)
    app.router.add_get("/api/admin/external", api_admin_state)
    app.router.add_put("/api/admin/external/settings", api_admin_settings)
    app.router.add_post("/api/admin/external/words", api_admin_add_words)
    app.router.add_delete(r"/api/admin/external/words/{id:\d+}", api_admin_delete_word)
    app.router.add_post("/api/admin/external/test", api_admin_test)
