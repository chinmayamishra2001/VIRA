"""VIRA remembers each person across chats: short facts and summaries of earlier conversations.

How it works
1. Every turn of a 1:1 chat (the AI's answers and the modules' replies) is written to UserMemoryLog, a short-lived
   transcript.
2. When the person comes back after a pause (SESSION_GAP_SECONDS), or the transcript grows long, Gemini turns it into a
   1-3 sentence summary and adds, updates or removes facts about the person ("Works in Finance", "Laptop asset LT-0423",
   "VPN drops at the Lagos office, ticket #48213", "Prefers short answers"). The transcript rows are then deleted: raw
   chat text is not kept, only the notes.
   People who don't come back are summarised too: every SWEEP_SECONDS, chats idle for SESSION_GAP_SECONDS are done.
3. Each new AI turn gets the person's facts (grouped by topic, open issues with the date they were noted), their latest
   summaries and older summaries that match what they're asking now (prompt_block), so VIRA can say "last time we raised
   ticket #48213 for your VPN, is it working now?".

Keeping it stable
- A fact that repeats a known one isn't added again; one that says more replaces it (_same).
- What people asked VIRA to remember ("remember that ...") is pinned: the AI may reword it but not remove it, and the
  MAX_FACTS trim keeps it.
- A failed summary keeps the transcript and is retried after RETRY_SECONDS (no AI call on every message meanwhile).
- "Forget everything" or "turn memory off" while a summary is running: its result is dropped, nothing comes back.
- Notes that can't be decrypted (the key changed) are left out, never shown.

Privacy
- Notes belong to one person and are only used in their own 1:1 chats (never group chats), never shown to others.
- Never stored: passwords, PINs, codes, tokens, keys, bank or card numbers, health, religion or politics (the prompt
  forbids them and FORBIDDEN_RE drops any that slip through).
- Notes not used for RETENTION_DAYS are deleted; unsummarised transcript rows after LOG_DAYS.
- The web chat index for "recall past chats" (web_memory.py) follows the same controls: off, forget, forget everything.
- People control it in the chat (handle): "what do you remember about me", "forget 2", "forget that I work in Finance",
  "forget everything", "remember that ...", "turn memory off" / "turn memory on".
"""
import asyncio
import json
import re
import time
from datetime import datetime

from microsoft_agents.activity import Activity, ActivityTypes, CardAction, SuggestedActions
from bounded_cache import BoundedDict

SESSION_GAP_SECONDS = 20 * 60          # a pause this long ends a chat session: it gets summarised
LOG_BATCH = 16                         # ...or this many exchanges, whichever comes first
RETENTION_DAYS = 180                   # notes not used for this long are deleted
LOG_DAYS = 30                          # transcript rows never summarised (the person never came back) are deleted
MAX_FACTS = 40
PROMPT_SUMMARIES = 5
RELEVANT_SUMMARIES = 3                 # older chats that match what the person is asking about now, on top of the latest
KEEP_SUMMARIES = 30
SUMMARY_WAIT_SECONDS = 8               # the first message after a pause waits this long for the last chat's summary
SWEEP_SECONDS = 5 * 60                 # how often chats of people who haven't come back get summarised
RETRY_SECONDS = 10 * 60                # after a failed summary, wait this long before trying that person again
BATCH_ROWS = 60                        # transcript rows per summary call

# Facts are grouped by topic (in this order) in the prompt and in "what do you remember about me".
TOPICS = {"profile": "About you", "work": "Your work", "devices": "Devices and systems", "issues": "Open issues",
          "preferences": "How you like answers", "other": "Other things"}

FORGET_ALL_BUTTON = "Forget everything"
CONFIRM_FORGET_BUTTON = "Yes, forget everything"
KEEP_BUTTON = "Keep my memory"
OFF_BUTTON = "Turn memory off"
ON_BUTTON = "Turn memory on"

SHOW_RE = re.compile(r"^\s*(please\s+)?((what|which)\s+(do|did|else do)\s+you\s+(remember|know|recall)\s+about\s+me"
                     r"|(show|list|view|see)\s+(me\s+)?(my|your)\s+memor(y|ies)|my\s+memor(y|ies)|what\s+have\s+you\s+remembered)\b\W*$", re.I)
FORGET_ALL_RE = re.compile(r"^\s*(please\s+)?(forget\s+(everything|all|all of it)(\s+(about|of)\s+me)?"
                           r"|(delete|clear|erase|wipe|reset)\s+(all\s+)?(of\s+)?(my\s+|your\s+)?memor(y|ies)(\s+(about|of)\s+me)?)\W*$", re.I)
FORGET_ONE_RE = re.compile(r"^\s*(please\s+)?forget\s+(about\s+|that\s+|the\s+fact\s+that\s+|number\s+|no\.?\s*|#\s*)?(?P<what>.{1,200}?)\W*$", re.I)
OFF_RE = re.compile(r"^\s*(please\s+)?((turn|switch)\s+off|disable|stop|pause)\s+(your\s+|the\s+|my\s+)?memory\W*$"
                    r"|^\s*(please\s+)?(turn|switch)\s+(your\s+|the\s+|my\s+)?memory\s+off\W*$"
                    r"|^\s*(please\s+)?stop\s+remembering(\s+(things|anything))?(\s+about\s+me)?\W*$", re.I)
ON_RE = re.compile(r"^\s*(please\s+)?((turn|switch)\s+on|enable|start|resume)\s+(your\s+|the\s+|my\s+)?memory\W*$"
                   r"|^\s*(please\s+)?(turn|switch)\s+(your\s+|the\s+|my\s+)?memory\s+(back\s+)?on\W*$"
                   r"|^\s*(please\s+)?start\s+remembering(\s+(things|again))?\W*$", re.I)
REMEMBER_RE = re.compile(r"^\s*(please\s+)?(remember|note|keep in mind)\s+(that\s+)?(?P<what>.{3,300}?)\W*$", re.I)
FORBIDDEN_RE = re.compile(r"\b(password|passcode|passphrase|pin\b|otp\b|one[- ]time|2fa code|verification code|token|secret|api key|"
                          r"private key|card number|cvv|bvn|account number|iban)\b|\b\d{10,}\b", re.I)

EXTRACT_PROMPT = """You keep VIRA's long-term memory about ONE user, an employee who chats with VIRA (the company's
assistant), so that later chats feel personal and continuous. Today is {today}.

CURRENT FACTS ABOUT THE USER (id [topic]: fact; [pinned] = the user asked VIRA to remember it):
{facts}

THE CONVERSATION TO REMEMBER (oldest first, times in UTC):
{transcript}

Return JSON only:
{{"summary": "<1-3 sentences in the past tense: what the user needed, what VIRA did or decided (ticket numbers, files
made, approvals), and anything left open. Empty string if it was only greetings or small talk.>",
 "add": [{{"text": "<new fact>", "topic": "<topic>"}}],
 "update": [{{"id": <id>, "text": "<the corrected or merged fact>", "topic": "<topic>"}}],
 "remove": [<id>]}}

Topics: profile (name they go by, office or site, language), work (role, department, team, manager, projects),
devices (laptop, phone, asset tags, apps and systems they use), issues (problems still open, with ticket numbers and the
date they started), preferences (how they like answers: short, detailed, step by step, formal), other.

A fact is one short sentence (max 20 words) about the user, in the third person ("Works in Finance as an accountant."),
that will help in LATER chats. Only what the USER said or confirmed, or what VIRA did for them; never guesses.
NEVER store: passwords, PINs, one-time or verification codes, tokens, keys, bank, card or account numbers; health,
religion, politics or other sensitive personal details; anything about other people beyond their name and role when the
user works with them; one-off requests that won't matter later ("asked for a joke").

Keep the memory clean:
- Don't add what a current fact already says. If the chat adds detail to a fact, UPDATE that fact instead of adding one.
- Two current facts saying the same thing: update one to cover both and remove the other.
- Something changed (new role, new laptop, moved office): update the old fact; never keep both versions.
- An open issue was fixed: remove it, or update it to "<issue> was fixed on <date>." if that will matter later.
- Remove facts the user said are wrong. Pinned facts: you may reword or re-topic them, but remove one only when the user
  said it is wrong or no longer true.
- At most {max_facts} facts in total.
Most chats change nothing: then "add", "update" and "remove" are empty lists."""


# ---------------------------------------------------------------- storage

_ready = False
_cleaned_day = None
_locks = {}
_last_shown = {}                       # user -> fact ids in the order last shown ("forget 2")
_pending_forget = BoundedDict(2000)                   # user -> time "Forget everything" was asked (waiting for the confirm button)
_failed_at = {}                        # user -> time their last summary failed (RETRY_SECONDS backoff)
_swept_at = 0.0


def _connect():
    from config import bot_storage
    return bot_storage._get_connection()


def _db(sql, params=(), fetch=False):
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            if fetch:
                cols = [c[0] for c in cursor.description]
                return [_opened(dict(zip(cols, row))) for row in cursor.fetchall()]
            conn.commit()
            return None


# What people said, what VIRA answered and what VIRA remembers are stored encrypted (AES-128, chatlog_crypto.py).
_ENCRYPTED = {"Text": "UserMemory", "UserText": "UserMemoryLog", "ViraText": "UserMemoryLog"}


def _sealed(value, column):
    import chatlog_crypto
    return chatlog_crypto.encrypt(value, column, _ENCRYPTED[column])


def _opened(row):
    import chatlog_crypto
    return {k: (chatlog_crypto.decrypt(v, k, _ENCRYPTED[k]) if k in _ENCRYPTED else v) for k, v in row.items()}


def _ensure_tables():
    global _ready
    if _ready:
        return
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='UserMemory' AND xtype='U')
            CREATE TABLE UserMemory (
                Id INT IDENTITY(1,1) PRIMARY KEY,
                UserKey NVARCHAR(256) NOT NULL,
                Kind NVARCHAR(20) NOT NULL,              -- fact | summary
                Text NVARCHAR(MAX) NOT NULL,             -- encrypted (chatlog_crypto.py)
                CreatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                LastUsedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_UserMemory_User')
            CREATE INDEX IX_UserMemory_User ON UserMemory (UserKey, Kind)""")
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='UserMemoryLog' AND xtype='U')
            CREATE TABLE UserMemoryLog (
                Id INT IDENTITY(1,1) PRIMARY KEY,
                UserKey NVARCHAR(256) NOT NULL,
                ConversationId NVARCHAR(400) NULL,
                UserText NVARCHAR(MAX) NULL,
                ViraText NVARCHAR(MAX) NULL,
                At DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name='IX_UserMemoryLog_User')
            CREATE INDEX IX_UserMemoryLog_User ON UserMemoryLog (UserKey, Id)""")
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='UserMemorySettings' AND xtype='U')
            CREATE TABLE UserMemorySettings (
                UserKey NVARCHAR(256) NOT NULL PRIMARY KEY,
                Enabled BIT NOT NULL DEFAULT 1,
                UpdatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
            # added later: the fact's topic, "the person asked me to remember it", when it was last changed
            for column, kind in (("Topic", "NVARCHAR(20) NULL"), ("Pinned", "BIT NOT NULL DEFAULT 0"), ("UpdatedAt", "DATETIME2 NULL")):
                cursor.execute(f"IF COL_LENGTH('UserMemory', '{column}') IS NULL ALTER TABLE UserMemory ADD {column} {kind}")
        conn.commit()
    _ready = True


def _key(email):
    return (email or "").strip().lower()


async def verified_email(context, get_user_email):
    """The sender's email only when Microsoft 365 or the web sign-in confirmed it (never an address typed in the chat,
    which would open someone else's memory). The local Agents Playground counts as confirmed, as for mailbox tools."""
    email = await get_user_email(context, [])
    if not email:
        return None
    from employees import is_verified_email
    from bot import PLAYGROUND_MODE
    return email if is_verified_email(context, email) or PLAYGROUND_MODE else None


def enabled(user):
    _ensure_tables()
    rows = _db("SELECT Enabled FROM UserMemorySettings WHERE UserKey = ?", (user,), True)
    return bool(rows[0]["Enabled"]) if rows else True


def _set_enabled(user, on):
    _ensure_tables()
    _db("""MERGE UserMemorySettings AS t USING (SELECT ? AS UserKey) AS s ON t.UserKey = s.UserKey
           WHEN MATCHED THEN UPDATE SET Enabled = ?, UpdatedAt = SYSUTCDATETIME()
           WHEN NOT MATCHED THEN INSERT (UserKey, Enabled) VALUES (?, ?);""", (user, 1 if on else 0, user, 1 if on else 0))


_TOPIC_ORDER = "CASE ISNULL(Topic, 'other') " + " ".join(f"WHEN '{t}' THEN {i}" for i, t in enumerate(TOPICS)) + " ELSE 99 END"


def facts(user):
    """The person's facts, grouped by topic (TOPICS order), oldest first within a topic."""
    rows = _db(f"""SELECT Id, Text, ISNULL(Topic, 'other') AS Topic, Pinned, CreatedAt, ISNULL(UpdatedAt, CreatedAt) AS ChangedAt
                   FROM UserMemory WHERE UserKey = ? AND Kind = 'fact' ORDER BY {_TOPIC_ORDER}, CreatedAt, Id""", (user,), True)
    order = list(TOPICS)
    for r in rows:
        r["Topic"], r["Pinned"] = _topic(r["Topic"]), bool(r["Pinned"])
    return sorted(_readable(rows), key=lambda r: order.index(r["Topic"]))   # (stable: the numbers people see stay in order)


def summaries(user, top=PROMPT_SUMMARIES):
    return _readable(_db(f"SELECT TOP {int(top)} Id, Text, CreatedAt FROM UserMemory WHERE UserKey = ? AND Kind = 'summary' "
                         "ORDER BY CreatedAt DESC, Id DESC", (user,), True))


def _readable(rows):
    """Rows whose text can be read (a note sealed with an earlier encryption key is left out, not shown as gibberish)."""
    import chatlog_crypto
    return [r for r in rows if r.get("Text") and r["Text"] != chatlog_crypto.UNREADABLE]


def _topic(value):
    value = str(value or "").strip().lower()
    return value if value in TOPICS else "other"


def _clean(text, limit=300):
    return " ".join(str(text or "").split()).lstrip("-•* ").strip()[:limit]


def _same(a, b):
    """How two facts relate: 'same', 'more' (a says more than b), 'less' (b says more) or None (different)."""
    wa, wb = _terms(a), _terms(b)
    if not wa or not wb:
        return "same" if _clean(a).lower() == _clean(b).lower() else None
    if len(wa & wb) / len(wa | wb) >= 0.8:
        return "same"
    if wb <= wa and len(wb) >= 2:
        return "more"
    if wa <= wb and len(wa) >= 2:
        return "less"
    return None


_FILLER = {"the", "and", "with", "for", "this", "that", "are", "was", "has", "have", "his", "her", "their", "they", "user",
           "said", "in", "an", "as", "at", "of", "to", "on", "is", "a", "by", "from"}


def _terms(text):
    """The words that carry a fact's meaning (short ones like HR, IT, UK count; filler words don't)."""
    terms = {w for w in re.findall(r"[a-z0-9#-]{2,}", (text or "").lower()) if w not in _FILLER}
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in terms}


def _add(user, kind, text, topic=None, pinned=False, known=None):
    """Store a note. Facts that repeat a known fact aren't added again; one that says more replaces it. True: changed."""
    text = _clean(text, 1000 if kind == "summary" else 300)
    if not text or FORBIDDEN_RE.search(text):
        return False
    if kind == "fact":
        for f in (known if known is not None else facts(user)):
            relation = _same(text, f["Text"])
            if relation in ("same", "less"):
                if pinned and not f.get("Pinned"):
                    _db("UPDATE UserMemory SET Pinned = 1, UpdatedAt = SYSUTCDATETIME() WHERE Id = ? AND UserKey = ?", (f["Id"], user))
                return False
            if relation == "more" and f.get("Id"):
                _db("UPDATE UserMemory SET Text = ?, Topic = ?, Pinned = ?, UpdatedAt = SYSUTCDATETIME(), LastUsedAt = SYSUTCDATETIME() "
                    "WHERE Id = ? AND UserKey = ?", (_sealed(text, "Text"), _topic(topic or f.get("Topic")),
                                                     1 if pinned or f.get("Pinned") else 0, f["Id"], user))
                f["Text"] = text
                return True
    _db("INSERT INTO UserMemory (UserKey, Kind, Text, Topic, Pinned, UpdatedAt) VALUES (?, ?, ?, ?, ?, SYSUTCDATETIME())",
        (user, kind, _sealed(text, "Text"), _topic(topic) if kind == "fact" else None, 1 if pinned else 0))
    if known is not None:
        known.append({"Id": None, "Text": text, "Topic": _topic(topic), "Pinned": pinned})
    return True


def _cleanup():
    """Once a day: notes unused for RETENTION_DAYS, transcript rows older than LOG_DAYS."""
    global _cleaned_day
    today = datetime.utcnow().date()
    if _cleaned_day == today:
        return
    _cleaned_day = today
    _db(f"DELETE FROM UserMemory WHERE LastUsedAt < DATEADD(day, -{RETENTION_DAYS}, SYSUTCDATETIME())")
    _db(f"DELETE FROM UserMemoryLog WHERE At < DATEADD(day, -{LOG_DAYS}, SYSUTCDATETIME())")


# ---------------------------------------------------------------- remembering a turn

def is_personal(activity):
    conv = getattr(activity, "conversation", None)
    if conv is None:
        return True
    return not getattr(conv, "is_group", False) and (getattr(conv, "conversation_type", None) or "personal") == "personal"


async def note(activity, email, user_text, vira_text):
    """One exchange of a 1:1 chat, for the next summary. Starts a summary when the transcript is long."""
    user = _key(email)
    if not user or not is_personal(activity) or not (user_text or "").strip():
        return
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    try:
        def write():
            _ensure_tables()
            if not enabled(user):
                return 0
            _db("INSERT INTO UserMemoryLog (UserKey, ConversationId, UserText, ViraText) VALUES (?, ?, ?, ?)",
                (user, (conversation_id or "")[:400], _sealed(str(user_text)[:4000], "UserText"),
                 _sealed(str(vira_text or "")[:6000], "ViraText")))
            return _db("SELECT COUNT(*) AS n FROM UserMemoryLog WHERE UserKey = ?", (user,), True)[0]["n"]
        count = await asyncio.to_thread(write)
    except Exception as ex:
        print(f"[Memory] Noting the turn failed: {type(ex).__name__}: {ex}")
        return
    if count >= LOG_BATCH:
        _background(summarise(user))
    _kick_sweep()


def capture(context):
    """The texts VIRA sends in this turn (for modules that answer without the AI)."""
    sent = []

    async def hook(ctx, activities, next_send):
        for a in activities or []:
            if getattr(a, "type", None) == ActivityTypes.message and getattr(a, "text", None):
                sent.append(str(a.text))
        return await next_send()
    context.on_send_activities(hook)
    return sent


# ---------------------------------------------------------------- summarising

_tasks = set()


def _background(coro):
    """Run it without waiting (and keep a reference, so the task isn't dropped half-way)."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _kick_sweep():
    """Every SWEEP_SECONDS: summarise the chats of people who haven't come back, so nothing waits for their return (or
    expires unsummarised after LOG_DAYS)."""
    global _swept_at
    if time.time() - _swept_at < SWEEP_SECONDS:
        return
    _swept_at = time.time()
    _background(_sweep())


async def _sweep():
    try:
        rows = await asyncio.to_thread(_db, """SELECT TOP 5 UserKey FROM UserMemoryLog GROUP BY UserKey
                                               HAVING DATEDIFF(second, MAX(At), SYSUTCDATETIME()) >= ? ORDER BY MIN(At)""",
                                       (SESSION_GAP_SECONDS,), True)
        for r in rows:
            await summarise(r["UserKey"])
    except Exception as ex:
        print(f"[Memory] Sweep failed: {type(ex).__name__}: {ex}")


def _parse_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        match = re.search(r"\{.*\}", text, re.S)
        try:
            return json.loads(match.group(0)) if match else None
        except Exception:
            return None


def _id(value):
    try:
        return int(str(value).strip().lstrip("#"))
    except (TypeError, ValueError):
        return None


def _fact_item(item):
    """(text, topic) from {"text":..., "topic":...} or a plain string."""
    if isinstance(item, dict):
        return _clean(item.get("text") or item.get("fact")), item.get("topic")
    return (_clean(item), None) if isinstance(item, str) else ("", None)


async def summarise(user, wait=False):
    """Turn the person's transcript into a summary and fact changes, then delete the transcript rows.
    wait: if a summary for them is already running, wait for it instead of returning at once."""
    lock = _locks.setdefault(user, asyncio.Lock())
    if lock.locked():
        if wait:
            async with lock:
                pass
        return
    if time.time() - _failed_at.get(user, 0) < RETRY_SECONDS:
        return                                            # it failed a moment ago: don't make every message wait for it
    async with lock:
        for _ in range(3):                                # a long transcript goes in batches of BATCH_ROWS
            done = await _summarise_batch(user)
            if done is None:
                _failed_at[user] = time.time()
                return
            _failed_at.pop(user, None)
            if done < BATCH_ROWS:
                return


async def _summarise_batch(user):
    """One batch: the number of transcript rows summarised (0: nothing to do), None when it failed."""
    try:
        rows = await asyncio.to_thread(_db, f"SELECT TOP {BATCH_ROWS} Id, UserText, ViraText, At FROM UserMemoryLog "
                                            "WHERE UserKey = ? ORDER BY Id", (user,), True)
        if not rows:
            return 0
        if not await asyncio.to_thread(enabled, user):
            await asyncio.to_thread(_db, "DELETE FROM UserMemoryLog WHERE UserKey = ?", (user,))
            return 0
        known = await asyncio.to_thread(facts, user)
        transcript = "\n".join(f"[{r['At']:%d %b %Y %H:%M}] User: {str(r['UserText'] or '')[:700]}\nVIRA: {str(r['ViraText'] or '')[:900]}"
                               for r in rows)
        listed = "\n".join(f"{f['Id']} [{f['Topic']}]{' [pinned]' if f['Pinned'] else ''}: {f['Text']}" for f in known)
        from llm import call_gemini_chat
        reply = await call_gemini_chat([{"role": "user", "content": EXTRACT_PROMPT.format(
            today=f"{datetime.utcnow():%d %b %Y}", facts=listed or "(none yet)", transcript=transcript, max_facts=MAX_FACTS)}],
            thinking="low", json_out=True, purpose="user_memory")
        data = _parse_json(reply)
        if not isinstance(data, dict):
            print(f"[Memory] No usable summary for {user[:3]}***")
            return None                                   # the transcript stays; tried again after RETRY_SECONDS

        def apply():
            # forgotten or switched off while the AI was working: don't bring anything back
            if not enabled(user) or not _db("SELECT COUNT(*) AS n FROM UserMemoryLog WHERE UserKey = ? AND Id = ?",
                                            (user, rows[-1]["Id"]), True)[0]["n"]:
                return {"skipped": True}
            by_id = {f["Id"]: f for f in known}
            changes = {"add": 0, "update": 0, "remove": 0}
            removed = set()
            for fid in data.get("remove") or []:
                fid = _id(fid)
                if fid in by_id and not by_id[fid]["Pinned"]:
                    _db("DELETE FROM UserMemory WHERE Id = ? AND UserKey = ?", (fid, user))
                    removed.add(fid)
                    changes["remove"] += 1
            for item in data.get("update") or []:
                fid = _id(item.get("id")) if isinstance(item, dict) else None
                text, topic = _fact_item(item)
                if fid in by_id and fid not in removed and text and not FORBIDDEN_RE.search(text):
                    _db("UPDATE UserMemory SET Text = ?, Topic = ?, UpdatedAt = SYSUTCDATETIME(), LastUsedAt = SYSUTCDATETIME() "
                        "WHERE Id = ? AND UserKey = ?", (_sealed(text, "Text"), _topic(topic or by_id[fid]["Topic"]), fid, user))
                    by_id[fid]["Text"] = text
                    changes["update"] += 1
            current = [f for f in by_id.values() if f["Id"] not in removed]
            for item in (data.get("add") or [])[:8]:
                text, topic = _fact_item(item)
                changes["add"] += bool(_add(user, "fact", text, topic, known=current))
            if _clean(data.get("summary")):
                _add(user, "summary", f"{rows[0]['At']:%d %b %Y}: {_clean(data['summary'], 900)}")
            # keep it small: pinned and recently changed facts first, the latest summaries
            _db(f"""DELETE FROM UserMemory WHERE UserKey = ? AND Kind = 'fact' AND Id NOT IN
                    (SELECT TOP {MAX_FACTS} Id FROM UserMemory WHERE UserKey = ? AND Kind = 'fact'
                     ORDER BY Pinned DESC, ISNULL(UpdatedAt, CreatedAt) DESC, Id DESC)""", (user, user))
            _db(f"""DELETE FROM UserMemory WHERE UserKey = ? AND Kind = 'summary' AND Id NOT IN
                    (SELECT TOP {KEEP_SUMMARIES} Id FROM UserMemory WHERE UserKey = ? AND Kind = 'summary' ORDER BY CreatedAt DESC, Id DESC)""",
                (user, user))
            _db("DELETE FROM UserMemoryLog WHERE UserKey = ? AND Id <= ?", (user, rows[-1]["Id"]))
            return changes
        changes = await asyncio.to_thread(apply)
        if changes.get("skipped"):
            print(f"[Memory] Summary for {user[:3]}*** dropped: memory was cleared or turned off meanwhile")
            return 0
        print(f"[Memory] Summarised {len(rows)} exchange(s) for {user[:3]}***: +{changes['add']} fact(s), "
              f"{changes['update']} updated, {changes['remove']} removed")
        return len(rows)
    except Exception as ex:
        print(f"[Memory] Summarising failed: {type(ex).__name__}: {ex}")
        return None


async def _previous_session_done(user):
    """Summarise the last chat first if the person comes back after a pause (waits a few seconds at most)."""
    def last():
        rows = _db("SELECT TOP 1 DATEDIFF(second, At, SYSUTCDATETIME()) AS age FROM UserMemoryLog WHERE UserKey = ? ORDER BY Id DESC", (user,), True)
        return rows[0]["age"] if rows else None
    age = await asyncio.to_thread(last)
    if age is not None and age >= SESSION_GAP_SECONDS:
        try:
            await asyncio.wait_for(asyncio.shield(_background(summarise(user, wait=True))), timeout=SUMMARY_WAIT_SECONDS)
        except asyncio.TimeoutError:
            pass                                          # it finishes in the background; the next turn has it


# ---------------------------------------------------------------- using it

def _relevant(question, older, top=RELEVANT_SUMMARIES):
    """Older chat summaries that share at least two distinctive words with what the person is asking now."""
    wanted = _words(question) - {"please", "can", "could", "would", "what", "how", "why", "when", "need", "help", "want", "vira"}
    if len(wanted) < 2:
        return []
    scored = sorted(((len(wanted & _words(s["Text"])), s["CreatedAt"], s["Id"], s) for s in older), key=lambda x: x[:3], reverse=True)
    return [s for score, _, _, s in scored if score >= 2][:top]


def _fact_lines(known, numbered=False):
    """Facts grouped under their topic; open issues show when they were noted."""
    lines, n = [], 0
    for topic, title in TOPICS.items():
        group = [f for f in known if f["Topic"] == topic]
        if not group:
            continue
        lines.append(f"**{title}**" if numbered else f"{title}:")
        for f in group:
            n += 1
            when = f" (noted {f['ChangedAt']:%d %b %Y})" if topic == "issues" and f.get("ChangedAt") else ""
            lines.append(f"{n}. {f['Text']}{when}" if numbered else f"- {f['Text']}{when}")
    return lines


async def prompt_block(activity, email):
    """What VIRA remembers about this person, for the system prompt ('' in group chats, when off or empty)."""
    user = _key(email)
    if not user or not is_personal(activity):
        return ""
    question = str(getattr(activity, "text", None) or "")[:500]
    try:
        await asyncio.to_thread(_ensure_tables)
        await asyncio.to_thread(_cleanup)
        if not await asyncio.to_thread(enabled, user):
            return ""
        await _previous_session_done(user)
        _kick_sweep()

        def load():
            f, s = facts(user), summaries(user, KEEP_SUMMARIES)
            recent, older = s[:PROMPT_SUMMARIES], s[PROMPT_SUMMARIES:]
            extra = _relevant(question, older)
            ids = [x["Id"] for x in f] + [x["Id"] for x in recent + extra]
            if ids:                                       # "still in use" (RETENTION_DAYS); at most once a day per note
                _db(f"UPDATE UserMemory SET LastUsedAt = SYSUTCDATETIME() WHERE UserKey = ? AND Id IN ({','.join('?' * len(ids))}) "
                    "AND LastUsedAt < DATEADD(hour, -20, SYSUTCDATETIME())", (user, *ids))
            return f, recent, extra
        known, recent, extra = await asyncio.to_thread(load)
    except Exception as ex:
        print(f"[Memory] Loading failed: {type(ex).__name__}: {ex}")
        return ""
    if not known and not recent and not extra:
        return ""
    text = ("\n\nWHAT YOU REMEMBER ABOUT THIS USER (from earlier chats with you; only this user sees it). Use it naturally: to "
            "personalise answers (their role, devices, how they like answers), to understand references to earlier chats ('the "
            "issue from last time', 'that ticket'), and to follow up on open issues when it fits (e.g. ask whether an issue noted "
            "earlier is fixed now). Don't recite it, don't greet them with a list of what you know, and don't say 'according "
            "to my memory' unless they ask what you remember. Dates show when something was noted: it may have changed since. "
            "If something here conflicts with what the user says now, trust what they say now. If they ask what you remember, "
            "or want something forgotten, tell them to say 'what do you remember about me' or 'forget ...'.")
    if known:
        text += "\nFacts:\n" + "\n".join(_fact_lines(known))
    if recent:
        text += "\nRecent conversations (newest first):\n" + "\n".join(f"- {x['Text']}" for x in recent)
    if extra:
        text += "\nEarlier conversations that may relate to this message:\n" + "\n".join(f"- {x['Text']}" for x in extra)
    return text


# ---------------------------------------------------------------- the person's controls

def _buttons(activity, options):
    sender = getattr(activity, "from_property", None)
    return SuggestedActions(to=[sender.id] if sender and sender.id else [],
                            actions=[CardAction(type="imBack", title=o, value=o) for o in options])


async def _say(context, text, options=None):
    message = Activity(type=ActivityTypes.message, text=text)
    if options:
        message.suggested_actions = _buttons(context.activity, options)
    await context.send_activity(message)


def _words(text):
    return {w for w in re.findall(r"[a-z0-9#-]{3,}", (text or "").lower())
            if w not in {"the", "that", "and", "about", "with", "for", "you", "your", "this", "fact", "facts", "are", "was", "have", "has"}}


async def handle(context, get_user_email) -> bool:
    """Memory commands in a 1:1 chat. False: not a memory command."""
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not text or isinstance(getattr(activity, "value", None), dict) or len(text) > 320:
        return False
    show, off, on = SHOW_RE.match(text), OFF_RE.match(text), ON_RE.match(text)
    forget_all = FORGET_ALL_RE.match(text) or text.lower() == FORGET_ALL_BUTTON.lower()
    confirm = text.lower() == CONFIRM_FORGET_BUTTON.lower()
    keep = text.lower() == KEEP_BUTTON.lower()
    forget_one = None if forget_all else FORGET_ONE_RE.match(text)
    remember = REMEMBER_RE.match(text)
    if forget_one and re.match(r"(my\s+)?(password|pin|it|this|that)\W*$", forget_one.group("what"), re.I):
        forget_one = None                                 # "forget my password" is a support request, not a memory command
    if remember and re.match(r"^\s*(please\s+)?remember\s+(me|to|when|how|what)\b", text, re.I):
        remember = None
    if not (show or off or on or forget_all or confirm or keep or forget_one or remember):
        return False
    if not is_personal(activity):
        await context.send_activity("I only remember things in a 1:1 chat with VIRA, so please ask me there.")
        return True
    user = _key(await verified_email(context, get_user_email))
    if not user:
        await context.send_activity("I couldn't confirm who you are, so I can't open your memory. Please sign in to VIRA and try again.")
        return True
    try:
        return await _command(context, user, text, show, off, on, forget_all, confirm, keep, forget_one, remember)
    except Exception as ex:
        print(f"[Memory] Command failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't reach my memory just now. Please try again in a moment.")
        return True


async def _web_index(context, action, *args):
    """The same change in the person's web chat index (web_memory.py), which recall_past_chats searches."""
    oid = getattr(getattr(context.activity, "from_property", None), "aad_object_id", None)
    if not oid:
        return
    try:
        import web_memory
        await asyncio.to_thread(getattr(web_memory, action), oid, *args)
    except Exception as ex:
        print(f"[Memory] Web chat index: {action} failed: {type(ex).__name__}: {ex}")


async def _command(context, user, text, show, off, on, forget_all, confirm, keep, forget_one, remember):
    await asyncio.to_thread(_ensure_tables)
    if off:
        await asyncio.to_thread(_set_enabled, user, False)
        await asyncio.to_thread(_db, "DELETE FROM UserMemoryLog WHERE UserKey = ?", (user,))
        await _web_index(context, "skip_ahead")          # what's said while it's off is never indexed
        await _say(context, "Okay, memory is **off**: I won't remember new things from our chats, and I won't use what I "
                            "remembered before. Your saved notes are kept until you delete them or they expire.",
                   [ON_BUTTON, FORGET_ALL_BUTTON])
        return True
    if on:
        await _web_index(context, "skip_ahead")
        await asyncio.to_thread(_set_enabled, user, True)
        await _say(context, "Memory is **on**. I'll remember useful things from our chats, like your department, devices and "
                            "open issues, so you don't have to repeat them. Say *what do you remember about me* any time.")
        return True
    if forget_all:
        _pending_forget[user] = time.time()
        await _say(context, "Do you want me to forget **everything** I remember about you, including summaries of our earlier "
                            "chats? This can't be undone.", [CONFIRM_FORGET_BUTTON, KEEP_BUTTON])
        return True
    if confirm:
        if time.time() - _pending_forget.pop(user, 0) > 600:
            await _say(context, "To delete your memory, say *forget everything* first.", [FORGET_ALL_BUTTON])
            return True
        await asyncio.to_thread(_db, "DELETE FROM UserMemory WHERE UserKey = ?", (user,))
        await asyncio.to_thread(_db, "DELETE FROM UserMemoryLog WHERE UserKey = ?", (user,))
        await _web_index(context, "forget_all")
        _last_shown.pop(user, None)
        await context.send_activity("Done: I've forgotten everything I remembered about you. Our chat starts fresh from here.")
        return True
    if keep:
        _pending_forget.pop(user, None)
        await context.send_activity("Okay, I've kept your memory as it is.")
        return True
    if remember:
        what = remember.group("what").strip()
        if FORBIDDEN_RE.search(what):
            await context.send_activity("I don't keep passwords, codes, keys or account numbers, so I haven't saved that. "
                                        "Please keep those in a safe place.")
            return True
        if not await asyncio.to_thread(enabled, user):
            await _say(context, "Memory is off, so I didn't save that. Turn it on first if you'd like me to remember things.", [ON_BUTTON])
            return True
        await asyncio.to_thread(_add, user, "fact", f'User said: "{what}"', "other", True)
        await context.send_activity(f"Got it, I'll remember that: *{what}*. I'll keep it until you ask me to forget it.")
        return True
    known = await asyncio.to_thread(facts, user)
    if show:
        recent = await asyncio.to_thread(summaries, user, 5)
        on_now = await asyncio.to_thread(enabled, user)
        _last_shown[user] = [f["Id"] for f in known]
        if not known and not recent:
            await _say(context, "I don't remember anything about you yet. As we chat, I'll note useful things, like your "
                                "department, devices and open issues, so you don't have to repeat them."
                                + ("" if on_now else "\n\nMemory is **off** at the moment."), [ON_BUTTON] if not on_now else None)
            return True
        lines = ["Here's what I remember about you:" if known else "I don't have any facts about you yet."]
        lines += _fact_lines(known, numbered=True)
        if recent:
            lines += ["", "**Our recent chats**"] + [f"- {s['Text']}" for s in recent]
        lines += ["", "To remove something, say e.g. *forget 2* or *forget that I work in Finance*. To add something, say "
                      "*remember that ...*. I only use this in your own chats with me, I never keep passwords or codes, and "
                      f"notes I haven't used for {RETENTION_DAYS // 30} months are deleted."]
        if not on_now:
            lines += ["", "Memory is **off**: I'm not using or adding to these notes."]
        await _say(context, "\n".join(lines), [FORGET_ALL_BUTTON, OFF_BUTTON if on_now else ON_BUTTON])
        return True
    # forget one thing: by its number in the last list, or by its words
    what = forget_one.group("what").strip()
    shown = _last_shown.get(user) or [f["Id"] for f in known]
    numbers = [int(n) for n in re.findall(r"\b\d{1,2}\b", what)] if re.fullmatch(r"[\d\s,and&]+", what, re.I) else []
    if numbers:
        targets = [shown[n - 1] for n in numbers if 0 < n <= len(shown)]
    else:
        wanted = _words(what)
        scored = sorted(((len(wanted & _words(f["Text"])), f["Id"]) for f in known), reverse=True)
        best = scored[0][0] if scored else 0
        targets = [fid for score, fid in scored if score == best and best > 0]
        if len(targets) > 3:
            await context.send_activity("Several things I remember match that. Say *what do you remember about me* and then "
                                        "*forget* with the number.")
            return True
    if not targets:
        await context.send_activity("I couldn't find that in what I remember about you. Say *what do you remember about me* to "
                                    "see the list.")
        return True
    gone = [f["Text"] for f in known if f["Id"] in targets]
    await asyncio.to_thread(_db, f"DELETE FROM UserMemory WHERE UserKey = ? AND Id IN ({','.join('?' * len(targets))})", (user, *targets))
    # chat summaries that mention it go too (better to forget a little more than to keep what they asked to forget)
    distinctive = set().union(*(_words(g) for g in gone)) - {"user", "name", "works", "uses", "said", "prefers", "team", "office"}
    for summary in await asyncio.to_thread(summaries, user, KEEP_SUMMARIES):
        if len(distinctive & _words(summary["Text"])) >= min(2, len(distinctive)):
            await asyncio.to_thread(_db, "DELETE FROM UserMemory WHERE Id = ? AND UserKey = ?", (summary["Id"], user))
    await _web_index(context, "forget_matching", distinctive)   # and the past web chat exchanges that mention it
    _last_shown.pop(user, None)
    await context.send_activity("Done, I've forgotten: " + "; ".join(f"*{g}*" for g in gone))
    return True
