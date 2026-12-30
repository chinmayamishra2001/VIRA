"""One chat's own memory and length limit: VIRA keeps the whole chat in mind, and long chats move on to a new one.

How it works
1. The AI gets the last KEEP_EXCHANGES exchanges of the chat word for word (app.py, ConversationState.history), within
   HISTORY_CHARS characters (fit: very long older replies are shortened to their start and end, never dropped).
2. Messages older than that aren't lost: they wait in Pending and are folded, a few at a time and in the background, into
   a running summary of the chat (summarise). The AI gets "EARLIER IN THIS CHAT" (prompt_block): the summary plus any
   messages not summarised yet.
3. At WARN_AT exchanges VIRA says once that the chat is getting long. At LIMIT exchanges new questions to the AI stop
   (check_limit) and VIRA offers "Continue in a new chat". Button clicks, set-up questions of modules (presentations,
   approvals...) and memory commands still work, so nothing in progress is cut off.
4. Moving on: VIRA writes a hand-over summary of the chat (the person's goal, what was done, ticket numbers, files, what
   is still open). VIRA Web opens a new chat that starts with it (carry_over); Teams has one endless chat per person, so
   there the chat starts fresh in place (reset). Typing "new chat" or "start over" does the same at any time.

Settings (.env): CHAT_SESSION=off turns all of this off (the chat keeps its last exchanges, as before);
CHAT_KEEP_EXCHANGES (30), CHAT_WARN_AT (50), CHAT_LIMIT (60; 0 = no limit), CHAT_HISTORY_CHARS (60000).
Chats from before this existed start counting from their next message.
"""
import asyncio
import json
import os
import re
import time
from datetime import datetime


def _int(name, default):
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        return default


ON = os.getenv("CHAT_SESSION", "on").strip().lower() not in ("off", "0", "false", "no")
KEEP_EXCHANGES = max(5, _int("CHAT_KEEP_EXCHANGES", 30))
KEEP_MESSAGES = KEEP_EXCHANGES * 2
WARN_AT = _int("CHAT_WARN_AT", 50)
LIMIT = _int("CHAT_LIMIT", 60)
HISTORY_CHARS = max(8000, _int("CHAT_HISTORY_CHARS", 60000))
SUMMARY_BATCH = 8                       # older messages waiting before they are folded into the summary
MAX_PENDING = 80                        # never more waiting than this (the oldest are folded in plain, shortened)
RETRY_SECONDS = 10 * 60
KEEP_DAYS = 90                          # sessions not touched for this long are deleted

NEW_CHAT_BUTTON = "Continue in a new chat"
START_BUTTON = "Start a new chat"
NEW_CHAT_RE = re.compile(r"^\s*(please\s+)?(let'?s\s+)?(start\s+(a\s+)?(new|fresh)\s+(chat|conversation)|new\s+(chat|conversation)|"
                         r"start\s+over|start\s+afresh|continue\s+in\s+a\s+new\s+(chat|conversation))\W*$", re.I)

SUMMARY_PROMPT = """You keep the running summary of ONE chat between a user and VIRA (the company's assistant), so VIRA
remembers the start of a long chat. Today is {today}.

SUMMARY SO FAR:
{summary}

OLDER MESSAGES TO ADD (oldest first):
{messages}

Write the updated summary: at most 250 words, plain text, short lines starting with "- ". Keep what VIRA needs later in
this chat: what the user is trying to do, decisions and answers given, names, ticket numbers, asset tags, file and
document names, dates, figures, and what is still open or was promised. Drop greetings, small talk and anything that no
longer matters. Never include passwords, PINs, codes, tokens, keys or account numbers. Reply with the summary only."""

HANDOVER_PROMPT = """A chat between a user and VIRA (the company's assistant) is moving to a new chat. Write the
hand-over note VIRA reads at the start of the new chat, so the user doesn't have to repeat anything. Today is {today}.

{earlier}
THE LATEST MESSAGES (oldest first):
{messages}

At most 200 words, plain text, in these parts (leave out a part that would be empty):
Goal: <what the user is working on>
Done: <what was answered or done, with ticket numbers, file names, figures>
Open: <questions still open, next steps, what VIRA promised>
Never include passwords, PINs, codes, tokens, keys or account numbers. Reply with the note only."""

_ready = False
_cleaned_day = None
_locks = {}
_failed_at = {}
_tasks = set()


# ---------------------------------------------------------------- storage

def _db(sql, params=(), fetch=False):
    from config import bot_storage
    with bot_storage._get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            if fetch:
                cols = [c[0] for c in cursor.description]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
            conn.commit()


_SEALED = ("Summary", "Pending", "Carried", "Handover")


def _seal(value, column):
    import chatlog_crypto
    return chatlog_crypto.encrypt(value, column, "ChatSessions") if value else None


def _open(value, column):
    import chatlog_crypto
    text = chatlog_crypto.decrypt(value, column, "ChatSessions") if value else None
    return None if text == chatlog_crypto.UNREADABLE else text


def _ensure():
    global _ready, _cleaned_day
    if not _ready:
        _db("""IF OBJECT_ID('ChatSessions') IS NULL
               CREATE TABLE ChatSessions (
                   ConversationKey NVARCHAR(450) NOT NULL PRIMARY KEY,   -- channel|conversation id
                   Turns INT NOT NULL DEFAULT 0,                          -- exchanges since the chat (re)started
                   Warned BIT NOT NULL DEFAULT 0,
                   Summary NVARCHAR(MAX) NULL,                            -- running summary of the older messages (encrypted)
                   Pending NVARCHAR(MAX) NULL,                            -- older messages not summarised yet, JSON (encrypted)
                   Carried NVARCHAR(MAX) NULL,                            -- hand-over from the chat before (encrypted)
                   Handover NVARCHAR(MAX) NULL,                           -- hand-over written for the next chat (encrypted)
                   StartedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                   UpdatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
        _ready = True
    today = datetime.utcnow().date()
    if _cleaned_day != today:
        _cleaned_day = today
        _db(f"DELETE FROM ChatSessions WHERE UpdatedAt < DATEADD(day, -{KEEP_DAYS}, SYSUTCDATETIME())")


def key(activity):
    conversation = getattr(getattr(activity, "conversation", None), "id", None)
    return f"{getattr(activity, 'channel_id', None) or ''}|{conversation}"[:450] if conversation else None


def _load(k):
    _ensure()
    rows = _db("SELECT Turns, Warned, Summary, Pending, Carried, Handover FROM ChatSessions WHERE ConversationKey = ?", (k,), True)
    if not rows:
        return {"Turns": 0, "Warned": False, "Summary": None, "Pending": [], "Carried": None, "Handover": None, "new": True}
    row = rows[0]
    for column in _SEALED:
        row[column] = _open(row[column], column)
    try:
        row["Pending"] = json.loads(row["Pending"]) if row["Pending"] else []
    except ValueError:
        row["Pending"] = []
    row["Warned"] = bool(row["Warned"])
    return row


def _save(k, **values):
    """Insert or update the session's columns given (Pending as a list)."""
    _ensure()
    cols, params = [], []
    for column, value in values.items():
        if column == "Pending":
            value = json.dumps(value or [], ensure_ascii=False) if value else None
        if column in _SEALED:
            value = _seal(value, column)
        cols.append(column)
        params.append(value)
    sets = ", ".join(f"{c} = ?" for c in cols)
    _db(f"""UPDATE ChatSessions SET {sets}, UpdatedAt = SYSUTCDATETIME() WHERE ConversationKey = ?
            IF @@ROWCOUNT = 0 INSERT INTO ChatSessions (ConversationKey{''.join(', ' + c for c in cols)})
                              VALUES (?{', ?' * len(cols)})""", (*params, k, k, *params))


def _background(coro):
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _short(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[: limit * 3 // 4] + " [...] " + text[-limit // 4:]


def _transcript(messages, limit=900):
    return "\n".join(f"{'User' if m.get('role') == 'user' else 'VIRA'}: {_short(m.get('content'), limit)}"
                     for m in messages if isinstance(m, dict))


# ---------------------------------------------------------------- each exchange

async def record(activity, history):
    """After an exchange was added to the chat history: counts it, and moves what no longer fits (KEEP_MESSAGES) to the
    running summary. Returns the history to keep. Never fails: worst case it trims as VIRA always did."""
    keep = history[-KEEP_MESSAGES:]
    k = key(activity)
    if not ON or not k:
        return keep
    dropped = history[:-KEEP_MESSAGES] if len(history) > KEEP_MESSAGES else []
    try:
        def write():
            row = _load(k)
            pending = (row["Pending"] + [{"role": m.get("role"), "content": _short(m.get("content"), 4000)}
                                         for m in dropped if isinstance(m, dict)])[-MAX_PENDING:]
            _save(k, Turns=row["Turns"] + 1, Pending=pending)
            return len(pending)
        waiting = await asyncio.to_thread(write)
        if waiting >= SUMMARY_BATCH:
            _background(summarise(k))
    except Exception as ex:
        print(f"[Chat session] Couldn't record the exchange: {type(ex).__name__}: {ex}")
    return keep


async def follow_branch(state, activity):
    """VIRA Web, a chat with edited messages: VIRA's memory becomes the versions the user is looking at (rebuilt from the
    stored chat by webchat_module.branch_history), so an edit or a switch between versions changes what VIRA remembers
    and the other versions are kept, not forgotten."""
    try:
        import webchat_module
        # one exchange fewer than kept: with this turn's exchange the history is full, so nothing is folded into the
        # summary again (what is older than that was summarised before)
        history = await asyncio.to_thread(webchat_module.branch_history, activity.conversation.id, activity.id,
                                          KEEP_EXCHANGES - 1)
        state.set_value("ConversationState.history", history)
    except Exception as ex:
        print(f"[Chat session] Couldn't follow the version shown: {type(ex).__name__}: {ex}")


def fit(history):
    """The history to send to the AI, within HISTORY_CHARS: older long messages are shortened (start and end kept), the
    latest three exchanges only when that isn't enough, the latest one never. Nothing is dropped."""
    total = sum(len(str(m.get("content") or "")) for m in history if isinstance(m, dict))
    if total <= HISTORY_CHARS:
        return list(history)
    out = [dict(m) if isinstance(m, dict) else m for m in history]
    for keep, limit in ((6, 4000), (6, 1500), (6, 600), (2, 3000), (2, 1500)):   # the latest exchange always stays whole
        for m in out[:-keep]:
            if not isinstance(m, dict):
                continue
            text = str(m.get("content") or "")
            if len(text) > limit:
                total -= len(text) - limit
                m["content"] = _short(text, limit)
            if total <= HISTORY_CHARS:
                return out
    return out


async def summarise(k):
    """Folds the waiting older messages into the chat's running summary (background; one at a time per chat)."""
    lock = _locks.setdefault(k, asyncio.Lock())
    if lock.locked() or time.time() - _failed_at.get(k, 0) < RETRY_SECONDS:
        return
    async with lock:
        try:
            row = await asyncio.to_thread(_load, k)
            batch = row["Pending"]
            if not batch:
                return
            from llm import call_gemini_chat
            text = await call_gemini_chat([{"role": "user", "content": SUMMARY_PROMPT.format(
                today=f"{datetime.utcnow():%d %b %Y}", summary=row["Summary"] or "(nothing yet)", messages=_transcript(batch))}],
                thinking="low", purpose="chat_session")
            text = (text or "").strip()
            if not text or text.lower().startswith("error") or len(text) < 20:
                raise ValueError(f"no usable summary: {text[:80]!r}")

            def write():
                now = _load(k)                            # messages that arrived meanwhile stay waiting
                if now.get("new") or now["Turns"] < row["Turns"]:
                    return                                # the chat was restarted meanwhile: this summary is stale
                _save(k, Summary=text[:6000], Pending=now["Pending"][len(batch):])
            await asyncio.to_thread(write)
            _failed_at.pop(k, None)
        except Exception as ex:
            _failed_at[k] = time.time()
            print(f"[Chat session] Summarising failed: {type(ex).__name__}: {ex}")


async def prompt_block(activity):
    """'EARLIER IN THIS CHAT' for the system prompt: the hand-over from the chat before, the running summary and the older
    messages not summarised yet ('' when there is nothing)."""
    k = key(activity)
    if not ON or not k:
        return ""
    try:
        row = await asyncio.to_thread(_load, k)
    except Exception as ex:
        print(f"[Chat session] Loading failed: {type(ex).__name__}: {ex}")
        return ""
    text = ""
    if row["Carried"]:
        text += ("\n\nCONTINUED FROM THE USER'S PREVIOUS CHAT (a hand-over note: use it so they don't have to repeat "
                 "themselves; if they ask, say you have a summary of the previous chat):\n" + row["Carried"])
    if row["Summary"] or row["Pending"]:
        text += ("\n\nEARLIER IN THIS CHAT (older than the messages below; use it when the user refers back to it):")
        if row["Summary"]:
            text += "\n" + row["Summary"]
        if row["Pending"]:
            text += "\nNot summarised yet:\n" + _transcript(row["Pending"][-20:], 600)
    return text


# ---------------------------------------------------------------- length limit and moving on

def _suggested(activity, title):
    from microsoft_agents.activity import Activity, ActivityTypes, CardAction, SuggestedActions
    sender = getattr(activity, "from_property", None)
    message = Activity(type=ActivityTypes.message)
    message.suggested_actions = SuggestedActions(to=[sender.id] if sender and sender.id else [],
                                                 actions=[CardAction(type="imBack", title=title, value=title)])
    return message


def _on_web(activity):
    return getattr(activity, "channel_id", None) == "webchat"


async def _write_handover(activity, history):
    """The hand-over note for the next chat, stored on this chat (and returned)."""
    k = key(activity)
    row = await asyncio.to_thread(_load, k)
    earlier = ""
    if row["Carried"]:
        earlier += "FROM THE CHAT BEFORE THIS ONE:\n" + row["Carried"] + "\n\n"
    if row["Summary"]:
        earlier += "EARLIER IN THIS CHAT (summary):\n" + row["Summary"] + "\n\n"
    if row["Pending"]:
        earlier += "OLDER MESSAGES:\n" + _transcript(row["Pending"], 500) + "\n\n"
    latest = [m for m in (history or []) if isinstance(m, dict)][-24:]
    note = ""
    try:
        from llm import call_gemini_chat
        note = (await call_gemini_chat([{"role": "user", "content": HANDOVER_PROMPT.format(
            today=f"{datetime.utcnow():%d %b %Y}", earlier=earlier, messages=_transcript(latest, 700) or "(none)")}],
            thinking="low", purpose="chat_session") or "").strip()
        if note.lower().startswith("error") or len(note) < 20:
            note = ""
    except Exception as ex:
        print(f"[Chat session] Hand-over failed: {type(ex).__name__}: {ex}")
    if not note:                                          # the AI couldn't: the summary and the last messages, as they are
        note = ((row["Summary"] or "") + "\nLast messages:\n" + _transcript(latest[-6:], 400)).strip()
    note = note[:4000]
    await asyncio.to_thread(_save, k, Handover=note)
    return note


async def check_limit(context, history):
    """Before a question goes to the AI: True when this chat is at its limit (VIRA has asked to continue in a new chat)."""
    k = key(context.activity)
    if not ON or not LIMIT or not k:
        return False
    try:
        row = await asyncio.to_thread(_load, k)
    except Exception as ex:
        print(f"[Chat session] Couldn't check the limit: {type(ex).__name__}: {ex}")
        return False
    if row["Turns"] < LIMIT:
        return False
    web = _on_web(context.activity)
    message = _suggested(context.activity, NEW_CHAT_BUTTON if web else START_BUTTON)
    message.text = (f"This chat has reached its limit of {LIMIT} messages. To keep my answers quick and accurate, let's carry on "
                    "in a new chat. I'll take a summary of this one with me, so you won't need to repeat anything."
                    + f"\n\nSelect **{NEW_CHAT_BUTTON if web else START_BUTTON}** (or type *new chat*), then ask your question again.")
    await context.send_activity(message)
    return True


async def after_turn(context):
    """Once per chat, at WARN_AT exchanges: the chat is getting long."""
    k = key(context.activity)
    if not ON or not LIMIT or not WARN_AT or WARN_AT >= LIMIT or not k:
        return
    try:
        row = await asyncio.to_thread(_load, k)
        if row["Turns"] < WARN_AT or row["Warned"]:
            return
        await asyncio.to_thread(_save, k, Warned=1)
        web = _on_web(context.activity)
        message = _suggested(context.activity, NEW_CHAT_BUTTON if web else START_BUTTON)
        message.text = (f"This chat is getting long ({row['Turns']} of {LIMIT} messages). When you're ready, start a new chat: "
                        "I'll bring a summary of this one with me.")
        await context.send_activity(message)
    except Exception as ex:
        print(f"[Chat session] Couldn't send the warning: {type(ex).__name__}: {ex}")


async def handle(context, state) -> bool:
    """'new chat', 'start over', or the button: VIRA writes the hand-over; VIRA Web then opens a new chat that starts with
    it, in Teams the chat starts fresh in place. False: not that command."""
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not ON or not text or isinstance(getattr(activity, "value", None), dict) or not NEW_CHAT_RE.match(text):
        return False
    k = key(activity)
    if not k:
        return False
    history = state.get_value("ConversationState.history") or []
    try:
        row = await asyncio.to_thread(_load, k)
        if not history and not row["Summary"] and not row["Pending"]:
            await context.send_activity("We're already at the start of a new chat. What can I help you with?")
            return True
        from microsoft_agents.activity import Activity, ActivityTypes
        await context.send_activity(Activity(type=ActivityTypes.typing))
        note = await _write_handover(activity, history)
        if _on_web(activity):                             # the page opens the new chat, which starts with the hand-over
            await context.send_activity(Activity(type=ActivityTypes.message, channel_data={"viraNewChat": True},
                                                 text="Opening a new chat. I've taken a summary of this one with me, so you "
                                                      "won't need to repeat anything."))
            return True
        await asyncio.to_thread(_save, k, Turns=0, Warned=0, Summary=None, Pending=[], Carried=note, Handover=None)
        state.set_value("ConversationState.history", [])
        await context.send_activity("**New chat started.** I've kept a short summary of our earlier conversation, so you don't "
                                    "need to repeat anything. What would you like to do next?")
    except Exception as ex:
        print(f"[Chat session] Couldn't start a new chat: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't start a new chat just now. Please try again in a moment.")
    return True


def carry_over(old_conversation, new_conversation, channel="webchat"):
    """VIRA Web: the new chat starts with the hand-over of the old one (the caller checked both belong to the person)."""
    if not ON:
        return False
    old = _load(f"{channel}|{old_conversation}"[:450])
    note = old["Handover"] or old["Summary"]
    if not note:
        return False
    _save(f"{channel}|{new_conversation}"[:450], Turns=0, Carried=note)
    return True
