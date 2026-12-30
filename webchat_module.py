"""VIRA web app (/app): chat with VIRA and use every module from the browser.

How it works: the web app is a second channel next to Teams. A browser message becomes the same kind of activity
Teams would send and goes through VIRA's normal pipeline (app.py on_message / on_invoke), so every module works
unchanged. VIRA's replies are sent to this server instead of Teams (the activity's serviceUrl points at
/api/web/connector/<key>/), saved in dbo.WebChatMessages and streamed to the browser (server-sent events). Replies sent
later, from background work, arrive the same way.

Teams-only features get web equivalents:
- Files the user attaches are uploaded here and handed to modules like a Teams file (FILE_DOWNLOAD_INFO).
- "Save to OneDrive" consent cards (presentations, LD exports, Excel tables) become a Download button: VIRA's module
  writes the file to this server and the user downloads it (kept DOWNLOAD_DAYS days).
- Teams dialogs are not used: links open in a new browser tab.

Sign-in: web_auth.py (Microsoft work account).
"""
import asyncio
import hashlib
import html as html_lib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import time
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

from aiohttp import web
from microsoft_agents.activity import Activity
from microsoft_agents.hosting.core.authorization.claims_identity import ClaimsIdentity

import feedback
import ld_module
import web_auth

CHANNEL_ID = "webchat"
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES = BASE_DIR / "templates"
STATIC = BASE_DIR / "static"
FILES = Path(os.getenv("WEBCHAT_STORAGE") or BASE_DIR / "webchat_files")
PORT = int(os.getenv("PORT", "3978"))
INTERNAL = f"http://127.0.0.1:{PORT}"
CONNECTOR_KEY = hmac.new(web_auth.SIGNING_KEY, b"webchat-connector", hashlib.sha256).hexdigest()[:40]
SERVICE_URL = f"{INTERNAL}/api/web/connector/{CONNECTOR_KEY}/"
FILES_PREFIX, SAVE_PREFIX = f"{INTERNAL}/api/web/files/", f"{INTERNAL}/api/web/save/"
MAX_UPLOAD_BYTES = int(os.getenv("WEBCHAT_MAX_UPLOAD_MB", "50")) * 1024 * 1024
UPLOAD_SECONDS = 3600
DOWNLOAD_DAYS = int(os.getenv("WEBCHAT_DOWNLOAD_DAYS", "7"))
HISTORY_LIMIT = 200
BOT = {"id": os.getenv("MICROSOFT_APP_ID") or "vira", "name": "VIRA", "role": "bot"}
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")

_agent_app = None
_subscribers = defaultdict(set)   # conversation id -> queues of open browser tabs
_users = {}                       # object id -> {name, email, tid}: answers VIRA's "who is this member" lookups
_uploads = {}                     # token -> {path, name, oid, expires}: files the user attached
_saves = {}                       # token -> {oid, name, conversation_id, expires}: where a module may save a file
_direct = {}                      # token -> expires: Download pressed on VIRA web; the browser downloads it, so the module's
                                  # "file ready" card for it isn't shown (the original card offers it again instead)


# ---------------------------------------------------------------- database (dbo.WebChatMessages)

def _connect():
    from config import bot_storage
    return bot_storage._get_connection()


def _db(sql: str, params: tuple = (), fetch: bool = False):
    with _connect() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        return cursor.fetchall() if fetch else None


def _ensure_table() -> None:
    _db("""
IF OBJECT_ID('dbo.WebUserPreferences') IS NULL
    CREATE TABLE dbo.WebUserPreferences (
        UserObjectId NVARCHAR(100) NOT NULL PRIMARY KEY,
        Favorites NVARCHAR(MAX) NULL,                -- JSON list of feature keys, in the user's order
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_WebUserPreferences_Updated DEFAULT GETDATE())""")
    for column, kind in (("Language", "NVARCHAR(10)"), ("MenuLayout", "NVARCHAR(12)"), ("AccentColor", "NVARCHAR(9)"),
                         ("Theme", "NVARCHAR(8)")):
        _db(f"IF COL_LENGTH('dbo.WebUserPreferences', '{column}') IS NULL "
            f"ALTER TABLE dbo.WebUserPreferences ADD {column} {kind} NULL")
    _db("""
IF OBJECT_ID('dbo.WebChatMessages') IS NULL
BEGIN
    CREATE TABLE dbo.WebChatMessages (
        Id BIGINT IDENTITY(1,1) PRIMARY KEY,
        ConversationId NVARCHAR(200) NOT NULL,
        UserObjectId NVARCHAR(100) NOT NULL,
        ActivityId NVARCHAR(100) NOT NULL,
        FromUser BIT NOT NULL,
        ActivityJson NVARCHAR(MAX) NOT NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_WebChatMessages_Created DEFAULT GETDATE(),
        UpdatedDate DATETIME NULL);
    CREATE INDEX IX_WebChatMessages_User ON dbo.WebChatMessages (UserObjectId, ConversationId, Id);
    CREATE INDEX IX_WebChatMessages_Activity ON dbo.WebChatMessages (ConversationId, ActivityId);
END""")
    # edited messages (versions): Block marks a version set aside (NULL = shown in the chat); VersionGroup links the
    # versions of one message (the first version's activity id)
    for column, kind in (("Block", "NVARCHAR(40)"), ("VersionGroup", "NVARCHAR(100)")):
        _db(f"IF COL_LENGTH('dbo.WebChatMessages', '{column}') IS NULL "
            f"ALTER TABLE dbo.WebChatMessages ADD {column} {kind} NULL")
    _db("""
IF OBJECT_ID('dbo.WebChatTitles') IS NULL
    CREATE TABLE dbo.WebChatTitles (                 -- a name the user gave a chat (Rename in Recent chats)
        ConversationId NVARCHAR(200) NOT NULL PRIMARY KEY,
        UserObjectId NVARCHAR(100) NOT NULL,
        Title NVARCHAR(400) NOT NULL,                -- encrypted (chatlog_crypto.py)
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_WebChatTitles_Updated DEFAULT GETDATE())""")


def _sealed(activity: dict) -> str:
    """A message as stored: encrypted with AES-128 (chatlog_crypto.py)."""
    import chatlog_crypto
    return chatlog_crypto.encrypt(json.dumps(activity), "ActivityJson", "WebChatMessages")


def _opened(value: str):
    import chatlog_crypto
    return json.loads(chatlog_crypto.decrypt(value, "ActivityJson", "WebChatMessages"))


def _save(conversation_id: str, activity: dict, from_user: bool, group: str = None) -> None:
    _db("INSERT INTO dbo.WebChatMessages (ConversationId, UserObjectId, ActivityId, FromUser, ActivityJson, VersionGroup) "
        "VALUES (?, ?, ?, ?, ?, ?)", (conversation_id, _owner_of(conversation_id), activity["id"], from_user,
                                      _sealed(activity), group))


def _replace(conversation_id: str, activity: dict) -> bool:
    rows = _db("SELECT TOP 1 Id FROM dbo.WebChatMessages WHERE ConversationId = ? AND ActivityId = ? ORDER BY Id DESC",
               (conversation_id, activity["id"]), fetch=True)
    if not rows:
        return False
    _db("UPDATE dbo.WebChatMessages SET ActivityJson = ?, UpdatedDate = GETDATE() WHERE Id = ?",
        (_sealed(activity), rows[0][0]))
    return True


def _load_activity(conversation_id: str, activity_id: str):
    rows = _db("SELECT TOP 1 ActivityJson FROM dbo.WebChatMessages WHERE ConversationId = ? AND ActivityId = ? "
               "AND FromUser = 0 ORDER BY Id DESC", (conversation_id, activity_id), fetch=True)
    return _opened(rows[0][0]) if rows else None


def _card_text(node) -> list:
    """The words on an Adaptive Card: text blocks, fact sets and button titles."""
    out = []
    if isinstance(node, dict):
        if node.get("type") in ("TextBlock", "TextRun") and node.get("text"):
            out.append(str(node["text"]))
        if node.get("type") == "FactSet":
            out += [f"{f.get('title', '')}: {f.get('value', '')}" for f in node.get("facts") or [] if isinstance(f, dict)]
        for key in ("body", "items", "columns", "inlines", "card"):
            out += _card_text(node.get(key))
    elif isinstance(node, list):
        for item in node:
            out += _card_text(item)
    return out


def _reply_quote(conversation_id: str, activity_id: str):
    """The message being replied to, read from this conversation (never trusted from the browser): {id, from, text}."""
    rows = _db("SELECT TOP 1 ActivityJson, FromUser FROM dbo.WebChatMessages WHERE ConversationId = ? AND ActivityId = ? "
               "AND Block IS NULL ORDER BY Id DESC", (conversation_id, activity_id), fetch=True)
    if not rows:
        return None
    activity, from_user = _opened(rows[0][0]), bool(rows[0][1])
    parts = [activity.get("text") or ""]
    for att in activity.get("attachments") or []:
        if att.get("contentType") == "application/vnd.microsoft.card.adaptive":
            parts += _card_text(att.get("content"))
        elif att.get("name"):
            parts.append(f"[file: {att['name']}]")
    if not activity.get("text") and from_user:
        parts.append((activity.get("channelData") or {}).get("webLabel") or "")
    text = "\n".join(p.strip() for p in parts if p and p.strip())[:1500]
    return {"id": activity_id, "from": "user" if from_user else "VIRA", "text": text} if text else None


def _edit_target(conversation_id: str, activity_id: str):
    """The user's own earlier message to edit, shown in the chat: (stored row id, activity, its version group), or None
    when it isn't there or isn't a plain typed message (a button click or files can't be edited)."""
    rows = _db("SELECT TOP 1 Id, ActivityJson, VersionGroup FROM dbo.WebChatMessages WHERE ConversationId = ? "
               "AND ActivityId = ? AND FromUser = 1 AND Block IS NULL ORDER BY Id DESC", (conversation_id, activity_id), fetch=True)
    if not rows:
        return None
    activity = _opened(rows[0][1])
    if not activity.get("text") or activity.get("value") or activity.get("attachments"):
        return None
    return rows[0][0], activity, rows[0][2] or activity_id


def _set_aside(conversation_id: str, row_id: int, activity_id: str, group: str) -> None:
    """Editing a message: that version and everything after it are set aside (kept, not shown), so the edited message
    starts a new version. The arrows on the message switch back (_switch_version)."""
    _db("UPDATE dbo.WebChatMessages SET VersionGroup = ? WHERE Id = ? AND VersionGroup IS NULL; "
        "UPDATE dbo.WebChatMessages SET Block = ? WHERE ConversationId = ? AND Block IS NULL AND Id >= ?",
        (group, row_id, uuid.uuid4().hex, conversation_id, row_id))


def _switch_version(conversation_id: str, activity_id: str) -> bool:
    """Shows another version of an edited message, with the replies and messages that followed it; the version shown
    until now is set aside. False when that version isn't there."""
    rows = _db("SELECT TOP 1 Block, VersionGroup FROM dbo.WebChatMessages WHERE ConversationId = ? AND ActivityId = ? "
               "AND FromUser = 1 AND VersionGroup IS NOT NULL ORDER BY Id DESC", (conversation_id, activity_id), fetch=True)
    if not rows:
        return False
    block, group = rows[0]
    if block is None:
        return True                                      # already shown
    shown = _db("SELECT TOP 1 Id FROM dbo.WebChatMessages WHERE ConversationId = ? AND VersionGroup = ? AND Block IS NULL",
                (conversation_id, group), fetch=True)
    if not shown:
        return False
    _db("UPDATE dbo.WebChatMessages SET Block = ? WHERE ConversationId = ? AND Block IS NULL AND Id >= ?; "
        "UPDATE dbo.WebChatMessages SET Block = NULL WHERE ConversationId = ? AND Block = ?",
        (uuid.uuid4().hex, conversation_id, shown[0][0], conversation_id, block))
    return True


def _versions(conversation_id: str) -> dict:
    """Edited messages shown in the chat: activity id -> {index, count, ids} (ids: every version, oldest first)."""
    rows = _db("SELECT VersionGroup, ActivityId, Block FROM dbo.WebChatMessages WHERE ConversationId = ? "
               "AND VersionGroup IS NOT NULL AND FromUser = 1 ORDER BY Id", (conversation_id,), fetch=True)
    groups = defaultdict(list)
    for group, activity_id, block in rows:
        groups[group].append((activity_id, block is None))
    out = {}
    for items in groups.values():
        ids = [i for i, _ in items]
        for index, (activity_id, shown) in enumerate(items):
            if shown and len(ids) > 1:
                out[activity_id] = {"index": index + 1, "count": len(ids), "ids": ids}
    return out


def _has_versions(conversation_id: str) -> bool:
    return bool(_db("SELECT TOP 1 1 FROM dbo.WebChatMessages WHERE ConversationId = ? AND VersionGroup IS NOT NULL",
                    (conversation_id,), fetch=True))


def branch_history(conversation_id: str, exclude_id: str = "", pairs: int = 30) -> list:
    """VIRA's memory of a chat with edited messages: the exchanges of the versions shown, rebuilt from the stored chat
    (user text, then what VIRA wrote back, cards included), so VIRA follows the version the user is looking at."""
    rows = _db("SELECT ActivityJson, FromUser FROM dbo.WebChatMessages WHERE ConversationId = ? AND Block IS NULL "
               "AND ActivityId <> ? ORDER BY Id", (conversation_id, exclude_id or ""), fetch=True)
    out = []
    for raw, from_user in rows:
        activity = _opened(raw)
        if from_user:
            if activity.get("text"):
                out.append([activity["text"][:4000], []])
            continue
        if not out:
            continue
        parts = [activity.get("text") or ""]
        for att in activity.get("attachments") or []:
            if att.get("contentType") == "application/vnd.microsoft.card.adaptive":
                parts.append(" ".join(_card_text(att.get("content")))[:1500])
            elif att.get("name"):
                parts.append(f"[file: {att['name']}]")
        out[-1][1].append("\n".join(p.strip() for p in parts if p and p.strip()))
    history = []
    for user_text, replies in out[-pairs:]:
        history += [{"role": "user", "content": user_text},
                    {"role": "assistant", "content": "\n\n".join(r for r in replies if r)[:4000]}]
    return history


def _history(conversation_id: str) -> list:
    rows = _db(f"SELECT TOP {HISTORY_LIMIT} ActivityJson, FromUser FROM dbo.WebChatMessages WHERE ConversationId = ? "
               "AND Block IS NULL ORDER BY Id DESC", (conversation_id,), fetch=True)
    versions = _versions(conversation_id) if rows else {}
    out = []
    for text, from_user in reversed(rows):
        activity = dict(_opened(text), _fromUser=bool(from_user))
        if activity.get("id") in versions:
            activity["_versions"] = versions[activity["id"]]   # an edited message: arrows switch between its versions
        out.append(activity)
    return out


def _conversations(object_id: str) -> list:
    rows = _db("""
SELECT TOP 30 c.ConversationId, c.LastDate,
       (SELECT TOP 1 m.ActivityJson FROM dbo.WebChatMessages m
         WHERE m.ConversationId = c.ConversationId AND m.FromUser = 1 AND m.Block IS NULL ORDER BY m.Id) AS FirstUser,
       t.Title
FROM (SELECT ConversationId, MAX(CreatedDate) AS LastDate FROM dbo.WebChatMessages
      WHERE UserObjectId = ? GROUP BY ConversationId) c
LEFT JOIN dbo.WebChatTitles t ON t.ConversationId = c.ConversationId AND t.UserObjectId = ?
ORDER BY c.LastDate DESC""", (object_id, object_id), fetch=True)
    import chatlog_crypto
    result = []
    for conversation_id, last, first, named in rows:
        title = ""
        named = chatlog_crypto.decrypt(named, "Title", "WebChatTitles") if named else ""
        if named and named != chatlog_crypto.UNREADABLE:
            result.append({"id": conversation_id, "title": named[:80], "renamed": True,
                           "last": last.isoformat() if last else None})
            continue
        if first:
            first = _opened(first)
            title = first.get("text") or (first.get("channelData") or {}).get("webLabel") or "Files"
        result.append({"id": conversation_id, "title": (title or "")[:80], "last": last.isoformat() if last else None})
    return result


def _rename(object_id: str, conversation_id: str, title: str) -> None:
    """The user's own name for a chat; an empty name goes back to the first message."""
    if not title:
        _db("DELETE FROM dbo.WebChatTitles WHERE ConversationId = ?", (conversation_id,))
        return
    import chatlog_crypto
    sealed = chatlog_crypto.encrypt(title, "Title", "WebChatTitles")
    _db("""MERGE dbo.WebChatTitles AS t USING (SELECT ? AS ConversationId) AS s ON t.ConversationId = s.ConversationId
WHEN MATCHED THEN UPDATE SET Title = ?, UserObjectId = ?, UpdatedDate = GETDATE()
WHEN NOT MATCHED THEN INSERT (ConversationId, UserObjectId, Title) VALUES (?, ?, ?);""",
        (conversation_id, sealed, object_id, conversation_id, object_id, sealed))


def _delete_chat(conversation_id: str) -> None:
    """Deletes a chat for good: its messages and name, VIRA's state for it, its long-chat summary, the files kept for
    it and transcripts memory has not learned from yet. Ratings, audit records and documents VIRA made are kept."""
    _db("DELETE FROM dbo.WebChatMessages WHERE ConversationId = ?", (conversation_id,))
    _db("DELETE FROM dbo.WebChatTitles WHERE ConversationId = ?", (conversation_id,))
    state = f"{CHANNEL_ID}/conversations/{conversation_id}"
    for sql, params in (("DELETE FROM dbo.BotState WHERE Id = ? OR Id LIKE ?", (state, state + "/%")),
                        ("DELETE FROM dbo.ChatSessions WHERE ConversationKey = ?", (f"{CHANNEL_ID}|{conversation_id}",)),
                        ("DELETE FROM dbo.UserMemoryLog WHERE ConversationId = ?", (conversation_id,)),
                        ("DELETE FROM dbo.WebChatMemory WHERE ConversationId = ?", (conversation_id,))):
        try:
            _db(sql, params)
        except Exception as ex:                       # a table that isn't there (feature never used): nothing to delete
            print(f"[Web chat] Deleting a chat: {sql.split()[2]} skipped: {type(ex).__name__}: {ex}")
    try:
        import types, chat_files
        chat_files.forget(types.SimpleNamespace(channel_id=CHANNEL_ID, conversation=types.SimpleNamespace(id=conversation_id)))
    except Exception as ex:
        print(f"[Web chat] Deleting a chat: files skipped: {type(ex).__name__}: {ex}")


# ---------------------------------------------------------------- helpers

def _owner_of(conversation_id: str) -> str:
    match = re.match(r"^web-([0-9a-fA-F-]{36})-[0-9a-f]{8}$", conversation_id or "")
    return match.group(1).lower() if match else ""


def _owns(user: dict, conversation_id: str) -> bool:
    return bool(user and user.get("oid")) and _owner_of(conversation_id) == user["oid"].lower()


def _new_conversation_id(user: dict) -> str:
    return f"web-{user['oid'].lower()}-{secrets.token_hex(4)}"


def _loopback(request: web.Request) -> bool:
    if request.headers.get("X-Forwarded-For"):
        return False
    try:
        return ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        return False


def _same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    return not origin or urlparse(origin).netloc == request.host


def _user(request: web.Request) -> dict:
    """The signed-in user for an API call; raises 401 otherwise. Also remembers them for member lookups."""
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text="Please sign in again.")
    user["oid"] = user["oid"].lower()
    _users[user["oid"]] = {"name": user.get("name"), "email": user.get("email"), "tid": user.get("tid")}
    return user


def _push(conversation_id: str, event: dict) -> None:
    for queue in list(_subscribers.get(conversation_id, ())):
        queue.put_nowait(event)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


LOCALES = {"en": "en-US", "fr": "fr-FR", "es": "es-ES", "pt": "pt-BR", "ar": "ar-SA", "ha": "ha-NG", "yo": "yo-NG", "ig": "ig-NG",
           "hi": "hi-IN", "bn": "bn-IN", "mr": "mr-IN", "te": "te-IN", "ta": "ta-IN", "gu": "gu-IN", "kn": "kn-IN", "ml": "ml-IN",
           "pa": "pa-IN", "ur": "ur-PK"}
_conv_lang = {}           # conversation id -> the language the user chose in the web app


def _remember_language(conversation_id: str, lang) -> str:
    if lang in LOCALES:
        _conv_lang[conversation_id] = lang
    return _conv_lang.get(conversation_id, "en")


def _base_activity(user: dict, conversation_id: str, local_timestamp: str = None, **fields) -> dict:
    tenant = user.get("tid") or web_auth.TENANT_ID
    activity = {
        "type": "message", "id": uuid.uuid4().hex, "channelId": CHANNEL_ID, "serviceUrl": SERVICE_URL,
        "from": {"id": user["oid"], "name": user.get("name"), "aadObjectId": user["oid"], "role": "user"},
        "recipient": BOT, "conversation": {"id": conversation_id, "conversationType": "personal", "isGroup": False,
                                            "tenantId": tenant},
        "channelData": {"tenant": {"id": tenant}, "webLanguage": _conv_lang.get(conversation_id, "en")},
        "timestamp": _now_iso(), "locale": LOCALES.get(_conv_lang.get(conversation_id, "en"), "en-US"), **fields}
    if local_timestamp:
        activity["localTimestamp"] = local_timestamp
    return activity


_busy = defaultdict(int)  # conversation id -> turns VIRA is still working on (the page keeps "VIRA is working" up)


async def _run_turn(activity: dict):
    """Runs one activity through VIRA's normal pipeline; replies come back through the connector routes."""
    claims = ClaimsIdentity({}, False, authentication_type="Anonymous")
    conversation_id = activity["conversation"]["id"]
    release = hold(conversation_id)
    try:
        return await _agent_app.adapter.process_activity(claims, Activity.model_validate(activity), _agent_app.on_turn)
    except Exception as ex:
        print(f"[Web chat] Turn failed: {type(ex).__name__}: {ex}")
        await _deliver(conversation_id, {"type": "message", "text": "⚠️ Something went wrong while I was working on "
                                         "that. Please try again."})
        return None
    finally:
        release()


def hold(conversation_id: str):
    """Keeps "VIRA is working" up while background work for this chat runs (background.run), so the page doesn't say "All done!"
    when the click that started it ends. Returns the release, which may be called more than once."""
    _busy[conversation_id] += 1
    _push(conversation_id, {"kind": "busy"})
    released = False

    def release():
        nonlocal released
        if released:
            return
        released = True
        _busy[conversation_id] -= 1
        if _busy[conversation_id] <= 0:
            _busy.pop(conversation_id, None)
            _push(conversation_id, {"kind": "done"})
    return release


import background as _background_module                   # background.run holds the page's "VIRA is working" with it
_background_module.web_hold = hold


def _background(coroutine) -> None:
    task = asyncio.get_running_loop().create_task(coroutine)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


_tasks = set()


async def _deliver(conversation_id: str, activity: dict, update: bool = False) -> str:
    """A message from VIRA: save it and show it in every open tab of that chat."""
    activity = dict(activity)
    activity["id"] = activity.get("id") or uuid.uuid4().hex
    activity.setdefault("timestamp", _now_iso())
    activity["from"] = BOT
    attachments = activity.get("attachments") or []
    if not update and attachments and not str(activity.get("text") or "").strip() and all(
            a.get("contentType") == ld_module.FILE_INFO_CARD and str(a.get("contentUrl") or "").rsplit("/", 1)[-1] in _direct for a in attachments):
        for a in attachments:                                # already downloading in the browser: no second message
            _direct.pop(str(a.get("contentUrl") or "").rsplit("/", 1)[-1], None)
        return activity["id"]
    if update and await asyncio.to_thread(_replace, conversation_id, activity):
        _push(conversation_id, {"kind": "update", "activity": activity})
    else:
        await asyncio.to_thread(_save, conversation_id, activity, False)
        _push(conversation_id, {"kind": "activity", "activity": activity})
    return activity["id"]


# ---------------------------------------------------------------- the channel side: VIRA sends replies here

async def _localise(conversation_id: str, activity: dict) -> dict:
    """VIRA's message in the language the user chose (fixed English texts and card texts are translated)."""
    lang = _conv_lang.get(conversation_id, "en")
    if lang == "en":
        return activity
    try:
        import i18n_module
        return await i18n_module.translate_activity(lang, activity)
    except Exception as ex:
        print(f"[Web chat] Translating a reply into {lang} failed: {type(ex).__name__}: {ex}")
        return activity


async def connector(request: web.Request) -> web.Response:
    if not hmac.compare_digest(request.match_info["key"], CONNECTOR_KEY) or not _loopback(request):
        raise web.HTTPNotFound()
    tail = request.match_info["tail"].strip("/").split("/")
    # v3/conversations/{id}/activities[/{activityId}]  |  v3/conversations/{id}/members[/{memberId}]
    if len(tail) < 3 or tail[:2] != ["v3", "conversations"]:
        return web.json_response({})
    conversation_id, rest = unquote(tail[2]), tail[3:]
    if rest[:1] == ["members"]:
        member_id = unquote(rest[1]).lower() if len(rest) > 1 else _owner_of(conversation_id)
        info = _users.get(member_id) or {}
        member = {"id": member_id, "aadObjectId": member_id, "name": info.get("name"), "email": info.get("email"),
                  "userPrincipalName": info.get("email"), "tenantId": info.get("tid"), "userRole": "user"}
        return web.json_response(member if len(rest) > 1 else [member])
    if rest[:1] != ["activities"]:
        return web.json_response({})
    if request.method == "DELETE":
        if len(rest) > 1:
            _push(conversation_id, {"kind": "delete", "id": unquote(rest[1])})
        return web.json_response({})
    body = await request.json()
    kind = body.get("type")
    if kind == "typing":
        step = str(body.get("text") or "").strip()[:120]
        _push(conversation_id, {"kind": "typing", **({"text": (await _localise(conversation_id, {"type": "message", "text": step})).get("text") or step}
                                                      if step else {})})
        return web.json_response({"id": uuid.uuid4().hex})
    if kind != "message":
        return web.json_response({"id": uuid.uuid4().hex})
    if request.method == "PUT" and len(rest) > 1:
        body["id"] = unquote(rest[1])
        return web.json_response({"id": await _deliver(conversation_id, await _localise(conversation_id, body), update=True)})
    body.pop("id", None)
    return web.json_response({"id": await _deliver(conversation_id, await _localise(conversation_id, body))})


async def internal_file(request: web.Request) -> web.StreamResponse:
    """A file the user attached, fetched by VIRA's module (only from this machine)."""
    upload = _uploads.get(request.match_info["token"])
    if not _loopback(request) or not upload or upload["expires"] < time.time():
        raise web.HTTPNotFound()
    return web.FileResponse(upload["path"])


async def internal_save(request: web.Request) -> web.Response:
    """A module saving a file (the web version of "save to OneDrive"); only from this machine."""
    token = request.match_info["token"]
    target = _saves.pop(token, None)
    if not _loopback(request) or not target or target["expires"] < time.time():
        raise web.HTTPNotFound()
    folder = FILES / "downloads" / token
    folder.mkdir(parents=True, exist_ok=True)
    name = re.sub(r'[\\/:*?"<>|]+', "_", target["name"]) or "file"
    with open(folder / name, "wb") as out:
        while chunk := await request.content.read(256 * 1024):
            out.write(chunk)
    (folder / "meta.json").write_text(json.dumps({"oid": target["oid"], "name": name, "created": time.time(),
                                                  "size": (folder / name).stat().st_size, "source": "created"}),
                                      encoding="utf-8")
    import onedrive_store
    onedrive_store.schedule(folder)                     # a copy in the person's OneDrive > VIRA > Created by VIRA
    return web.json_response({"id": token, "name": name}, status=201)


# ---------------------------------------------------------------- browser API

NOTICE = ("Pilot preview: VIRA Web is being trialled and isn't in production yet. Answers can be incomplete or wrong, so please "
          "check anything important before you rely on it. Your feedback helps us get it ready.")


def notice_html() -> str:
    """The notice moving across the top of VIRA web: VIRA_WEB_NOTICE's words, NOTICE when it isn't set, none when it is "off"."""
    text = os.getenv("VIRA_WEB_NOTICE", "").strip() or NOTICE
    if text.lower() in ("off", "none", "false", "0"):
        return ""
    words = html_lib.escape(text[:400])
    return (f'<div class="notice" id="pilotNotice" role="note" aria-label="{words}" title="{words}" tabindex="0">'
            f'<span class="tag">Pilot</span>'
            f'<div class="track"><div class="run" aria-hidden="true"><span>{words}</span><span>{words}</span></div></div></div>')


async def app_page(request: web.Request) -> web.Response:
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    html = (TEMPLATES / "webchat.html").read_text(encoding="utf-8") \
        .replace("__ICONS__", (STATIC / "vendor" / "lucide-icons.svg").read_text(encoding="utf-8")) \
        .replace("__NOTICE__", notice_html())
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


FAVORITE_KEY = re.compile(r"^[a-z]{2,24}$")


def _load_favorites(object_id: str) -> list:
    rows = _db("SELECT Favorites FROM dbo.WebUserPreferences WHERE UserObjectId = ?", (object_id,), fetch=True)
    try:
        return json.loads(rows[0][0]) if rows and rows[0][0] else []
    except ValueError:
        return []


def _save_favorites(object_id: str, keys: list) -> None:
    _db("""MERGE dbo.WebUserPreferences AS t USING (SELECT ? AS UserObjectId, ? AS Favorites) AS s
           ON t.UserObjectId = s.UserObjectId
           WHEN MATCHED THEN UPDATE SET Favorites = s.Favorites, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (UserObjectId, Favorites) VALUES (s.UserObjectId, s.Favorites);""",
        (object_id, json.dumps(keys)))


async def favorites(request: web.Request) -> web.Response:
    """The user's favorite features (sidebar Favorites); saved per user so they follow them to every device."""
    user = _user(request)
    if request.method == "GET":
        return web.json_response(await asyncio.to_thread(_load_favorites, user["oid"]))
    if not _same_origin(request):
        raise web.HTTPForbidden()
    body = await request.json()
    keys = [k for k in dict.fromkeys(body.get("keys") or []) if isinstance(k, str) and FAVORITE_KEY.match(k)][:30]
    await asyncio.to_thread(_save_favorites, user["oid"], keys)
    return web.json_response(keys)


# The look of the web app, chosen in Settings: language, menu layout (vertical = the default), colour, theme
LANGUAGES = {"en": "English", "fr": "Français", "es": "Español", "pt": "Português", "ar": "العربية", "ha": "Hausa",
             "yo": "Yorùbá", "ig": "Igbo", "hi": "हिन्दी", "bn": "বাংলা", "mr": "मराठी", "te": "తెలుగు", "ta": "தமிழ்",
             "gu": "ગુજરાતી", "kn": "ಕನ್ನಡ", "ml": "മലയാളം", "pa": "ਪੰਜਾਬੀ", "ur": "اردو"}
PREF_RULES = {"language": lambda v: v in LANGUAGES, "layout": lambda v: v in ("vertical", "horizontal"),
              "accent": lambda v: bool(re.fullmatch(r"#[0-9a-fA-F]{6}", v or "")), "theme": lambda v: v in ("system", "light", "dark")}
PREF_COLUMNS = {"language": "Language", "layout": "MenuLayout", "accent": "AccentColor", "theme": "Theme"}


def _load_preferences(object_id: str) -> dict:
    rows = _db("SELECT Language, MenuLayout, AccentColor, Theme FROM dbo.WebUserPreferences WHERE UserObjectId = ?",
               (object_id,), fetch=True)
    return {key: value for key, value in zip(PREF_COLUMNS, rows[0]) if value} if rows else {}


def _save_preferences(object_id: str, prefs: dict) -> None:
    sets = ", ".join(f"{PREF_COLUMNS[k]} = s.{PREF_COLUMNS[k]}" for k in prefs)
    cols = ", ".join(f"? AS {PREF_COLUMNS[k]}" for k in prefs)
    names = ", ".join(PREF_COLUMNS[k] for k in prefs)
    values = ", ".join(f"s.{PREF_COLUMNS[k]}" for k in prefs)
    _db(f"""MERGE dbo.WebUserPreferences AS t USING (SELECT ? AS UserObjectId, {cols}) AS s ON t.UserObjectId = s.UserObjectId
            WHEN MATCHED THEN UPDATE SET {sets}, UpdatedDate = GETDATE()
            WHEN NOT MATCHED THEN INSERT (UserObjectId, {names}) VALUES (s.UserObjectId, {values});""",
        (object_id, *prefs.values()))


async def preferences(request: web.Request) -> web.Response:
    user = _user(request)
    if request.method == "GET":
        return web.json_response({"languages": LANGUAGES, **await asyncio.to_thread(_load_preferences, user["oid"])})
    if not _same_origin(request):
        raise web.HTTPForbidden()
    body = await request.json()
    prefs = {k: str(body[k]) for k in PREF_RULES if k in body and PREF_RULES[k](str(body[k]))}
    if prefs:
        await asyncio.to_thread(_save_preferences, user["oid"], prefs)
    return web.json_response(prefs)


async def guide_page(request: web.Request) -> web.Response:
    """The VIRA training guide (opened from the web app's menu)."""
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    import sharepoint_files
    html = (TEMPLATES / "guide.html").read_text(encoding="utf-8") \
        .replace("__ICONS__", (STATIC / "vendor" / "lucide-icons.svg").read_text(encoding="utf-8")) \
        .replace("__COMPANY_SEARCH__", "true" if sharepoint_files.company_search() else "false")
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def me(request: web.Request) -> web.Response:
    user = _user(request)
    import access_module
    access = await access_module.summary(user["oid"])            # modules this person can't use; administrator or not
    import sharepoint_files
    import task_module                                            # VIRA Tasks on or off (the menu item)
    if not sharepoint_files.company_search():                    # VIRA web: SharePoint only through the connected libraries
        access["locked"] = sorted(set(access["locked"]) | {"companysearch"})
    import reimbursement_module                                   # Reimbursements off: no menu item or tile
    if not reimbursement_module.enabled():
        access["locked"] = sorted(set(access["locked"]) | {"reimburse"})
    import app_feedback                                           # "Rate VIRA Web": when they last rated, new responses for reviewers
    try:
        feedback = {"new": await app_feedback.new_count(user["oid"]), "rated": await app_feedback.last_rated(user["oid"])}
    except Exception as ex:
        print(f"[Feedback] {ex}")
        feedback = {"new": None, "rated": None}
    return web.json_response({"name": user.get("name"), "email": user.get("email"), "dev": bool(user.get("dev")), "access": access, "feedback": feedback,
                              "maxUploadMb": MAX_UPLOAD_BYTES // (1024 * 1024), "tasks": task_module.enabled(),
                              "reimbursement": reimbursement_module.enabled()})


async def list_conversations(request: web.Request) -> web.Response:
    user = _user(request)
    return web.json_response(await asyncio.to_thread(_conversations, user["oid"]))


async def change_conversation(request: web.Request) -> web.Response:
    """PATCH: rename a chat ({c, title}); DELETE ?c=: delete it. Only the person's own chats."""
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    if request.method == "DELETE":
        conversation_id = request.query.get("c", "")
    else:
        body = await request.json()
        conversation_id = str(body.get("c") or "")
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    if request.method == "DELETE":
        if _busy.get(conversation_id):
            return web.json_response({"error": "VIRA is still answering in this chat. Try again in a moment."}, status=409)
        await asyncio.to_thread(_delete_chat, conversation_id)
        _push(conversation_id, {"kind": "deleted"})               # other tabs showing this chat move to a new one
        return web.json_response({"ok": True})
    title = re.sub(r"\s+", " ", str(body.get("title") or "")).strip()[:80]
    await asyncio.to_thread(_rename, user["oid"].lower(), conversation_id, title)
    return web.json_response({"ok": True, "title": title})


async def new_conversation(request: web.Request) -> web.Response:
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    body = await request.json() if request.can_read_body else {}
    conversation_id = _new_conversation_id(user)
    _remember_language(conversation_id, body.get("language"))
    carried = False
    carry = str(body.get("carry") or "")[:200]
    if carry and _owns(user, carry):                     # "Continue in a new chat": starts with the old chat's hand-over
        try:
            import chat_session
            carried = await asyncio.to_thread(chat_session.carry_over, carry, conversation_id)
        except Exception as ex:
            print(f"[Web chat] Couldn't carry the chat over: {type(ex).__name__}: {ex}")
    greeting = _base_activity(user, conversation_id, body.get("localTimestamp"), type="conversationUpdate",
                              membersAdded=[{"id": user["oid"], "name": user.get("name"), "aadObjectId": user["oid"],
                                             "email": user.get("email")}])
    _background(_run_turn(greeting))   # VIRA's daily greeting, as in Teams
    return web.json_response({"id": conversation_id, "carried": carried})


async def history(request: web.Request) -> web.Response:
    user = _user(request)
    conversation_id = request.query.get("c", "")
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    return web.json_response(await asyncio.to_thread(_history, conversation_id))


async def events(request: web.Request) -> web.StreamResponse:
    user = _user(request)
    conversation_id = request.query.get("c", "")
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
    await response.prepare(request)
    queue = asyncio.Queue()
    _subscribers[conversation_id].add(queue)
    try:
        await response.write(b": connected\n\n")
        if _busy.get(conversation_id):                  # page opened (or reconnected) while VIRA is still working
            await response.write(f"data: {json.dumps({'kind': 'busy'})}\n\n".encode())
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=20)
                await response.write(f"data: {json.dumps(event)}\n\n".encode())
            except asyncio.TimeoutError:
                await response.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError, RuntimeError):
        pass
    finally:
        _subscribers[conversation_id].discard(queue)
    return response


async def upload(request: web.Request) -> web.Response:
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    reader = await request.multipart()
    part = await reader.next()
    while part is not None and part.name != "file":
        part = await reader.next()
    if part is None or not part.filename:
        return web.json_response({"error": "No file was uploaded."}, status=400)
    name = Path(unquote(part.filename)).name[:200] or "file"
    token = secrets.token_urlsafe(24)
    folder = FILES / "uploads" / token
    folder.mkdir(parents=True, exist_ok=True)
    size = 0
    with open(folder / name, "wb") as out:
        while chunk := await part.read_chunk(256 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                out.close()
                shutil.rmtree(folder, ignore_errors=True)
                return web.json_response({"error": f"{name} is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."},
                                         status=413)
            out.write(chunk)
    _uploads[token] = {"path": folder / name, "name": name, "oid": user["oid"], "size": size,
                       "expires": time.time() + UPLOAD_SECONDS}
    (folder / "meta.json").write_text(json.dumps({"oid": user["oid"], "name": name, "size": size, "created": time.time(),
                                                  "source": "attached"}), encoding="utf-8")
    import onedrive_store
    onedrive_store.schedule(folder)                     # a copy in the person's OneDrive > VIRA > Uploaded
    return web.json_response({"token": token, "name": name, "size": size})


def _submit_rating(conversation_id, card_id, email, value):
    import chatlog_crypto
    rating = str(value.get("feedback_rating") or "")
    comments = str(value.get("feedback_comments") or "").strip()
    if not card_id or rating not in feedback.RATINGS:
        raise ValueError("Refresh the chat and choose a valid rating.")

    # Lock the original prompt until both the feedback and its replacement card commit.
    with _connect() as conn:
        conn.autocommit = False
        cursor = conn.cursor()
        row = cursor.execute("""
            SELECT Id, ActivityJson FROM dbo.WebChatMessages WITH (UPDLOCK)
            WHERE ConversationId = ? AND ActivityId = ? AND FromUser = 0
        """, conversation_id, card_id).fetchone()
        if not row:
            raise ValueError("This rating request is no longer available.")
        activity = _opened(row[1])
        attachment = (activity.get("attachments") or [{}])[0]
        card = attachment.get("content") or {}
        actions = card.get("actions") or []
        awaiting_comment = bool(actions and actions[0].get("data", {}).get("action") == feedback.SUBMIT_ACTION)
        if not awaiting_comment:
            columns = next((item["columns"] for item in card.get("body", []) if item.get("columns")), [])
            choices = [action.get("data") or {} for column in columns for item in column.get("items", [])
                       for action in item.get("actions", [])]
            if not any(choice.get("action") == feedback.SUBMIT_ACTION for choice in choices):
                raise ValueError("You already rated this response.")
        if value.get("final") is not True:
            raise ValueError("Refresh the chat and use Submit Feedback to confirm your rating.")
        if feedback.needs_comment(rating) and not comments:
            raise ValueError("Please tell us what went wrong.")

        history = cursor.execute("""
            SELECT TOP 20 FromUser, ActivityJson FROM dbo.WebChatMessages
            WHERE ConversationId = ? AND Id < ? AND Block IS NULL ORDER BY Id DESC
        """, conversation_id, row[0]).fetchall()
        turns = []
        for mine, raw in reversed(history):
            try:
                text = _opened(raw).get("text")
            except json.JSONDecodeError:              # can't be read with this key: the rating still counts
                continue
            if text:
                turns.append(f"{'User' if mine else 'VIRA'}: {text}")
        transcript = "\n\n".join(turns)
        cursor.execute("""
            INSERT INTO dbo.UserFeedback (Email, Rating, Comments, ConversationId, ConversationHistory, IsEdited, Timestamp)
            VALUES (?, ?, ?, ?, ?, 0, GETDATE())
        """, email, rating, chatlog_crypto.encrypt(comments, "Comments", "UserFeedback"), conversation_id,
             chatlog_crypto.encrypt(transcript, "ConversationHistory", "UserFeedback"))
        attachment["content"] = feedback._card(feedback.thanks_body(rating, comments))
        cursor.execute("UPDATE dbo.WebChatMessages SET ActivityJson = ?, UpdatedDate = GETDATE() WHERE Id = ?",
                       _sealed(activity), row[0])
    return activity


async def send_message(request: web.Request) -> web.Response:
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    body = await request.json()
    conversation_id = str(body.get("c") or "")
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    text = str(body.get("text") or "").strip()[:8000]
    value = body.get("value") if isinstance(body.get("value"), dict) else None
    if value and value.get("action") == feedback.SUBMIT_ACTION:
        try:
            updated = await asyncio.to_thread(_submit_rating, conversation_id, str(body.get("cardId") or ""),
                                              user["email"], value)
        except json.JSONDecodeError as error:         # the saved card can't be read
            print(f"[WebChat] Rating not saved, the card can't be read: {error}")
            return web.json_response({"error": "I couldn't save your rating. Please refresh the chat and try again."}, status=500)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=409)
        updated = await _localise(conversation_id, updated)
        _push(conversation_id, {"kind": "update", "activity": updated})
        return web.json_response(updated)
    attachments = []
    for token in body.get("files") or []:
        item = _uploads.get(str(token))
        if not item or item["oid"] != user["oid"] or item["expires"] < time.time():
            return web.json_response({"error": "One of the files has expired. Please attach it again."}, status=400)
        ext = Path(item["name"]).suffix.lstrip(".").lower()
        attachments.append({"contentType": ld_module.FILE_DOWNLOAD_INFO, "name": item["name"],
                            "content": {"downloadUrl": FILES_PREFIX + token, "uniqueId": token, "fileType": ext,
                                        "fileSize": item["size"]}})
    if not (text or value or attachments):
        return web.json_response({"error": "Empty message."}, status=400)
    edit_of = str(body.get("editOf") or "")[:200]
    edited = None
    if edit_of:                                          # "Edit" on an earlier message: it and what followed are replaced
        if value or attachments or not text:
            return web.json_response({"error": "Only the text of a message can be edited."}, status=400)
        if _busy.get(conversation_id):
            return web.json_response({"error": "VIRA is still working in this chat. Edit the message when it has finished."},
                                     status=409)
        target = await asyncio.to_thread(_edit_target, conversation_id, edit_of)
        if not target:
            return web.json_response({"error": "That message can't be edited."}, status=400)
        await asyncio.to_thread(_set_aside, conversation_id, target[0], edit_of, target[2])   # kept: the arrows bring it back
        _push(conversation_id, {"kind": "truncate", "id": edit_of})   # other tabs of this chat put them aside too
        edited = {"of": edit_of, "group": target[2], "quote": (target[1].get("channelData") or {}).get("webReplyTo")}
    _remember_language(conversation_id, body.get("language"))
    activity = _base_activity(user, conversation_id, body.get("localTimestamp"))
    if body.get("voice") is True:
        activity["channelData"]["webVoice"] = True       # said aloud in a voice conversation: VIRA answers briefly, to be heard
    if body.get("provider") in ("anthropic", "openai", "gemini", "bedrock"):
        activity["channelData"]["webProvider"] = body["provider"]   # (older pages: the provider the person picked)
    if body.get("capability") in ("simple", "moderate", "complex", "expert"):
        activity["channelData"]["webCapability"] = body["capability"]   # (older pages: the capability the person chose)
    if isinstance(body.get("model"), str) and re.fullmatch(r"[0-9a-f]{14}", body["model"]):
        activity["channelData"]["webModel"] = body["model"]   # the model the person chose, as its private ID (Auto when absent)
    if text:
        activity["text"] = text
    if value:
        activity["value"] = value
        activity["channelData"]["webLabel"] = str(body.get("label") or "Submitted")[:120]
    if attachments:
        activity["attachments"] = attachments
    card_id = str(body.get("cardId") or "")[:200]
    if value and card_id:                                # a button on a card: like Teams, say which card (VIRA can redraw it)
        activity["replyToId"] = card_id
    reply_to = str(body.get("replyTo") or "")[:200]
    if reply_to and not value:                           # "Reply" on an earlier message: VIRA is told which one
        quote = await asyncio.to_thread(_reply_quote, conversation_id, reply_to)
        if quote:
            part = re.sub(r"\s+", " ", str(body.get("replyPart") or "")).strip()[:1000]
            if part:                                     # only the words the user selected in it (shown as the quote)
                quote["part"] = part
            activity["channelData"]["webReplyTo"] = quote
    if edited or await asyncio.to_thread(_has_versions, conversation_id):
        activity["channelData"]["webBranch"] = True      # VIRA's memory follows the versions shown (app.py)
    if edited:
        activity["channelData"]["webEdit"] = {"of": edited["of"]}
        if edited["quote"] and "webReplyTo" not in activity["channelData"]:
            activity["channelData"]["webReplyTo"] = edited["quote"]   # the edited message was a reply: it still is
    if user.get("email"):   # VIRA looks the user's email up by their id; the web sign-in already knows it
        import employees
        employees._user_email_cache[user["oid"]] = user["email"]
    await asyncio.to_thread(_save, conversation_id, activity, True, edited and edited["group"])
    echo = dict(activity, _fromUser=True)
    if edited:
        info = (await asyncio.to_thread(_versions, conversation_id)).get(activity["id"])
        if info:
            echo["_versions"] = info
    _push(conversation_id, {"kind": "echo", "activity": echo})
    _background(_run_turn(activity))
    return web.json_response({"id": activity["id"], "_versions": echo.get("_versions")})


async def switch_version(request: web.Request) -> web.Response:
    """The arrows on an edited message: show another version of it (with what followed it)."""
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    body = await request.json()
    conversation_id = str(body.get("c") or "")
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    if _busy.get(conversation_id):
        return web.json_response({"error": "VIRA is still working in this chat. Try again when it has finished."}, status=409)
    if not await asyncio.to_thread(_switch_version, conversation_id, str(body.get("to") or "")[:200]):
        return web.json_response({"error": "That version isn't available any more."}, status=404)
    _push(conversation_id, {"kind": "reload", "id": str(body.get("to"))})
    return web.json_response({"ok": True})


async def file_consent(request: web.Request) -> web.Response:
    """Download button on a "save to OneDrive" card: runs the module's save step, saving to this server instead."""
    if not _same_origin(request):
        raise web.HTTPForbidden()
    user = _user(request)
    body = await request.json()
    conversation_id, activity_id = str(body.get("c") or ""), str(body.get("activityId") or "")
    accept, index = body.get("action") != "decline", int(body.get("index") or 0)
    if not _owns(user, conversation_id):
        raise web.HTTPForbidden()
    card_activity = await asyncio.to_thread(_load_activity, conversation_id, activity_id)
    attachments = (card_activity or {}).get("attachments") or []
    if not (0 <= index < len(attachments)) or attachments[index].get("contentType") != ld_module.FILE_CONSENT_CARD:
        return web.json_response({"error": "That file is no longer available."}, status=404)
    attachment = attachments[index]
    if attachment.get("webState"):
        return web.json_response({"error": "This file was already handled."}, status=409)
    content = attachment.get("content") or {}
    name = attachment.get("name") or "file"
    token = secrets.token_urlsafe(24)
    _saves[token] = {"oid": user["oid"], "name": name, "conversation_id": conversation_id,
                     "expires": time.time() + 600}
    _remember_language(conversation_id, body.get("language"))
    invoke = _base_activity(user, conversation_id, body.get("localTimestamp"), type="invoke", name="fileConsent/invoke",
                            value={"type": "fileUpload", "action": "accept" if accept else "decline",
                                   "context": content.get("acceptContext" if accept else "declineContext") or {},
                                   "uploadInfo": {"name": name, "uploadUrl": SAVE_PREFIX + token,
                                                  "contentUrl": f"/api/web/download/{token}", "uniqueId": token,
                                                  "fileType": Path(name).suffix.lstrip(".")}})
    attachment["webState"] = "accepted" if accept else "declined"
    await asyncio.to_thread(_replace, conversation_id, card_activity)
    _push(conversation_id, {"kind": "update", "activity": card_activity})
    if accept:
        _direct[token] = time.time() + 600
    await _run_turn(invoke)
    saved = FILES / "downloads" / token / "meta.json"
    for _ in range(150 if accept else 0):                    # modules save in the background: wait for the file (normally < 1 s)
        if saved.exists():
            break
        await asyncio.sleep(0.2)
    ready = saved.exists()
    if ready:                                                # the card itself offers the file again later
        attachment["webDownload"] = f"/api/web/download/{token}"
        await asyncio.to_thread(_replace, conversation_id, card_activity)
        _push(conversation_id, {"kind": "update", "activity": card_activity})
    else:
        _direct.pop(token, None)
    return web.json_response({"ok": True, "download": f"/api/web/download/{token}" if ready else None})


async def download(request: web.Request) -> web.StreamResponse:
    user = _user(request)
    token = request.match_info["token"]
    folder = FILES / "downloads" / token
    meta_path = folder / "meta.json"
    if not TOKEN_RE.match(token) or not meta_path.exists():
        raise web.HTTPNotFound(text="This file is no longer available.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta["oid"] != user["oid"]:
        raise web.HTTPForbidden()
    safe_name = re.sub(r"[^\w .()-]+", "_", meta["name"])
    return web.FileResponse(folder / meta["name"], headers={"Content-Disposition": f'attachment; filename="{safe_name}"'})


# ---------------------------------------------------------------- housekeeping

ONEDRIVE_KEEP_DAYS = 30


def _stored_at(folder: Path) -> float:
    """When VIRA stored the file. Not the folder's mtime: every OneDrive retry rewrites meta.json (onedrive_store._write)."""
    try:
        return float(json.loads((folder / "meta.json").read_text(encoding="utf-8"))["created"])
    except (OSError, ValueError, KeyError, TypeError):
        return folder.stat().st_mtime


def _waiting_for_onedrive(folder: Path, now: float) -> bool:
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if meta.get("onedrive") or (meta.get("source") or "created") not in ("attached", "created"):
        return False
    if (meta.get("onedrive_error") or {}).get("code") == "no_drive":
        return False
    return _stored_at(folder) + ONEDRIVE_KEEP_DAYS * 86400 > now


def _cleanup() -> None:
    now = time.time()
    for token in [t for t, u in _uploads.items() if u["expires"] < now]:
        _uploads.pop(token, None)          # the file stays in "My documents" until the clean-up below
    for token in [t for t, s in _saves.items() if s["expires"] < now]:
        _saves.pop(token, None)
    for token in [t for t, until in _direct.items() if until < now]:
        _direct.pop(token, None)
    for kind, max_age in (("uploads", DOWNLOAD_DAYS * 86400), ("downloads", DOWNLOAD_DAYS * 86400)):
        root = FILES / kind
        if root.exists():
            for folder in root.iterdir():
                if folder.is_dir() and _stored_at(folder) + max_age < now and folder.name not in _uploads:
                    if _waiting_for_onedrive(folder, now):
                        continue              # not in the person's OneDrive yet: kept (up to ONEDRIVE_KEEP_DAYS) for the retry
                    shutil.rmtree(folder, ignore_errors=True)


async def _housekeeping(app) -> None:
    try:
        await asyncio.to_thread(_ensure_table)
    except Exception as ex:
        print(f"[Web chat] Could not create dbo.WebChatMessages: {type(ex).__name__}: {ex}")
    while True:
        try:
            await asyncio.to_thread(_cleanup)
        except Exception as ex:
            print(f"[Web chat] Clean-up failed: {type(ex).__name__}: {ex}")
        await asyncio.sleep(900)


async def _scripts_revalidate(request: web.Request, response: web.StreamResponse) -> None:
    """VIRA's own scripts (/static/js/) are checked with the server before each use (an unchanged file costs a 304), so a
    browser never runs an old copy next to a newer page (e.g. "ViraUI.page is not a function" after an update)."""
    if request.path.startswith("/static/js/") and "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"


def add_routes(app: web.Application, agent_app) -> None:
    global _agent_app
    _agent_app = agent_app
    ld_module.TRUSTED_FILE_URL_PREFIXES.extend([FILES_PREFIX, SAVE_PREFIX])
    app.router.add_get("/", lambda request: web.HTTPFound("/start"))      # Internal or External
    app.router.add_get("/app", app_page)
    app.router.add_get("/guide", guide_page)
    app.router.add_route("GET", "/api/web/favorites", favorites)
    app.router.add_route("PUT", "/api/web/favorites", favorites)
    app.router.add_route("GET", "/api/web/preferences", preferences)
    app.router.add_route("PUT", "/api/web/preferences", preferences)
    import i18n_module                                         # translations of the web app's text
    i18n_module.add_routes(app)
    import documents_module                                    # "My documents" and the document previewer
    documents_module.add_routes(app)
    import onedrive_store
    onedrive_store.add_routes(app)
    import plugins_module
    plugins_module.add_routes(app)
    import sharepoint_module                                   # SharePoint sites, libraries and lists, as the user
    sharepoint_module.add_routes(app)
    import powerbi_publish
    powerbi_publish.add_routes(app)                           # /auth/powerbi: connecting Power BI for "Publish to Power BI"
    import idp_reviews
    idp_reviews.add_routes(app)                               # /idp-reviews: review and sign off IDP extractions
    import idp_auth
    idp_auth.prefetch()                                       # read the IDP key from AWS now, in the background
    import dashboard_live
    dashboard_live.add_routes(app)                            # /dashboard/<key>: a dashboard, live and editable
    import live_dashboards
    live_dashboards.add_routes(app)                          # /dashboards: live dashboards (Enterprise Knowledge Search)
    import connectors                                          # Connectors page: what each person lets VIRA read
    connectors.add_routes(app)
    import access_module                                       # roles and permissions, the 403 screen
    access_module.add_routes(app)
    import app_feedback                                        # rate VIRA, feedback and recommendations
    app_feedback.add_routes(app)
    import ai_router_admin                                     # Configuration > AI models: the AI router
    ai_router_admin.add_routes(app)
    import feature_registry                                    # menu + guide entries for new modules, made automatically
    feature_registry.add_routes(app)
    import external_module                                     # "Internal or External" after sign-in, the External chat
    external_module.add_routes(app)
    import approvals_page                                      # "My Approval" page: Outlook / Freshservice tables, history
    approvals_page.add_routes(app)
    import automations_page                                    # /automations: VIRA Automations (and its runner)
    automations_page.add_routes(app)
    import task_module                                         # /tasks: VIRA Tasks (and its runner); nothing unless VIRA_TASKS=on
    task_module.add_routes(app)
    import reimbursement_module                                # /reimbursements: expense claims (receipt reader, approvals); off with VIRA_REIMBURSEMENT=off
    reimbursement_module.add_routes(app)
    import compress_module
    compress_module.add_routes(app)
    import sign_module                                         # /sign: VIRA Sign (send documents for signature) and the signers' links
    sign_module.add_routes(app)
    import memo_module                                         # /memo: Memos (drafted by VIRA, sent for signature in VIRA Sign)
    memo_module.add_routes(app)
    import file_unlock
    file_unlock.add_routes(app)
    import platform_access                                     # "Access Request" page, its history and the admin's access types
    platform_access.add_routes(app)
    import pr_check_app                                        # "PR projection checks" page, its rule book, schedules and their emails
    pr_check_app.add_routes(app)
    import validation_module                                   # validation reports as PDF, Excel, Word or PowerPoint
    validation_module.add_routes(app)
    # installable app (PWA): service worker at the root so it covers the whole site, the manifest, the offline page
    pwa = STATIC / "pwa"
    app.router.add_get("/sw.js", lambda request: web.FileResponse(pwa / "sw.js", headers={
        "Content-Type": "application/javascript", "Cache-Control": "no-cache"}))
    app.router.add_get("/manifest.webmanifest", lambda request: web.FileResponse(pwa / "manifest.webmanifest", headers={
        "Content-Type": "application/manifest+json", "Cache-Control": "no-cache"}))
    app.router.add_get("/offline", lambda request: web.FileResponse(pwa / "offline.html", headers={
        "Content-Type": "text/html"}))
    app.router.add_static("/static", STATIC, append_version=True)
    app.on_response_prepare.append(_scripts_revalidate)
    app.router.add_get("/api/web/me", me)
    app.router.add_get("/api/web/conversations", list_conversations)
    app.router.add_post("/api/web/conversations", new_conversation)
    app.router.add_patch("/api/web/conversations", change_conversation)
    app.router.add_delete("/api/web/conversations", change_conversation)
    app.router.add_get("/api/web/history", history)
    app.router.add_get("/api/web/events", events)
    app.router.add_post("/api/web/upload", upload)
    app.router.add_post("/api/web/messages", send_message)
    app.router.add_post("/api/web/versions", switch_version)
    app.router.add_post("/api/web/consent", file_consent)
    app.router.add_get(r"/api/web/download/{token}", download)
    app.router.add_get(r"/api/web/files/{token}", internal_file)
    app.router.add_put(r"/api/web/save/{token}", internal_save)
    app.router.add_route("*", "/api/web/connector/{key}/{tail:.*}", connector)

    async def start(app_):
        app_["webchat_housekeeping"] = asyncio.create_task(_housekeeping(app_))
        try:                                         # room for encrypted text in tables that already exist (chatlog_crypto.py)
            import chatlog_crypto
            from config import bot_storage
            await asyncio.to_thread(chatlog_crypto.prepare, bot_storage._get_connection)
        except Exception as ex:
            print(f"[Encryption] Couldn't prepare the tables for encrypted text: {type(ex).__name__}: {ex}")

    async def stop(app_):
        app_["webchat_housekeeping"].cancel()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    print(f"[Web chat] VIRA web app at {web_auth.public_url()}/app")
