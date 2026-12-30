"""VIRA web chat memory: an index of each person's earlier web chats, so VIRA can look up something they refer to but
didn't repeat ("the ticket from last week", "that file you made me").

What goes in (dbo.WebChatMemory, one row per item, always under the person's own UserObjectId)
- Kind 'turn': one exchange of a web chat (what the person wrote and the start of VIRA's answer), taken from
  dbo.WebChatMessages. sync() adds the exchanges saved since the last time; the first time it also takes the person's
  older chats (lazy backfill, the last RETENTION_DAYS). It runs in the background after each web chat turn.
- Kind 'summary': the summaries of earlier chats user_memory.py already writes (Teams chats too). They are copied in,
  and go again when user_memory drops them (forgotten, trimmed, expired).
Text is encrypted (chatlog_crypto.py); the vector is float32 packed (embeddings.py), with the embedding model's name, so a
change of model re-embeds the rows.

Privacy (as user_memory.py)
- One person's rows only: every read and delete names the UserObjectId, which comes from the signed-in web user and the
  chat they own, never from what was typed. Web chats are 1:1; nothing comes from group chats.
- Memory off (user_memory.enabled is false): nothing is added and nothing is recalled. What was said while memory was off
  is never added later (WebChatMemoryState moves past it).
- Exchanges that mention passwords, codes, keys or account numbers (user_memory.FORBIDDEN_RE) are not stored.
- "Forget everything" deletes the person's rows; "forget <something>" deletes the rows that mention it; deleting a chat
  deletes its rows. Rows older than user_memory.RETENTION_DAYS are deleted.
- Chat text is decrypted only in this process and never logged.
"""
import asyncio
import math
import re
import struct
from datetime import datetime, timedelta

import user_memory

SYNC_ROWS = 400                        # web chat messages read per sync
TURN_CHARS = 1500                      # how much of each side of an exchange is kept
REPLY_WAIT_MINUTES = 10               # a message still unanswered after this is indexed without VIRA's answer
SYNC_WAIT_SECONDS = 6                  # recall waits this long for the latest exchanges to be indexed
REEMBED_ROWS = 200                     # rows of an older embedding model re-embedded per sync
TOP_RESULTS = 5
CANDIDATE_ROWS = 3000                  # the person's newest rows that recall ranks
SIMILARITY_WEIGHT, RECENCY_WEIGHT = 0.7, 0.3
RECENCY_HALF_LIFE_DAYS = 30

_ready = False
_cleaned_day = None
_locks = {}
_tasks = set()


# ---------------------------------------------------------------- storage

def _connect():
    from config import bot_storage
    return bot_storage._get_connection()


def _db(sql, params=(), fetch=False):
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            if fetch:
                cols = [c[0] for c in cursor.description]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
            conn.commit()
            return None


def _ensure_tables():
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.WebChatMemory') IS NULL
BEGIN
    CREATE TABLE dbo.WebChatMemory (
        Id BIGINT IDENTITY(1,1) PRIMARY KEY,
        UserObjectId NVARCHAR(64) NOT NULL,
        ConversationId NVARCHAR(128) NULL,
        Kind NVARCHAR(10) NOT NULL,                  -- turn | summary
        Text NVARCHAR(MAX) NOT NULL,                 -- encrypted (chatlog_crypto.py)
        Vector VARBINARY(MAX) NOT NULL,              -- float32, packed
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_WebChatMemory_Created DEFAULT GETDATE(),
        SourceId BIGINT NULL,                        -- the WebChatMessages / UserMemory row it came from
        Model NVARCHAR(80) NULL);                    -- the embedding model of Vector
    CREATE INDEX IX_WebChatMemory_User ON dbo.WebChatMemory (UserObjectId, Id);
END""")
    _db("""
IF OBJECT_ID('dbo.WebChatMemoryState') IS NULL
    CREATE TABLE dbo.WebChatMemoryState (           -- how far each person's web chats have been read
        UserObjectId NVARCHAR(64) NOT NULL PRIMARY KEY,
        LastMessageId BIGINT NOT NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_WebChatMemoryState_Updated DEFAULT GETDATE())""")
    _ready = True


def _seal(text):
    import chatlog_crypto
    return chatlog_crypto.encrypt(text, "Text", "WebChatMemory")


def _open(value):
    import chatlog_crypto
    text = chatlog_crypto.decrypt(value, "Text", "WebChatMemory")
    return None if not text or text == chatlog_crypto.UNREADABLE else text


def pack(vector) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack(data) -> list:
    data = bytes(data or b"")
    return list(struct.unpack(f"<{len(data) // 4}f", data[:len(data) // 4 * 4]))


def _oid(value) -> str:
    return (value or "").strip().lower()[:64]


# ---------------------------------------------------------------- who is asking

def web_user(activity):
    """The signed-in web user's object id, when this is their own 1:1 web chat; otherwise None (Teams, group chats, or a
    chat that isn't theirs)."""
    if getattr(activity, "channel_id", None) != "webchat" or not user_memory.is_personal(activity):
        return None
    import webchat_module
    oid = _oid(getattr(getattr(activity, "from_property", None), "aad_object_id", None))
    owner = webchat_module._owner_of(getattr(getattr(activity, "conversation", None), "id", None) or "")
    return oid if oid and owner == oid else None


# ---------------------------------------------------------------- what goes in

def _watermark(oid):
    rows = _db("SELECT LastMessageId FROM dbo.WebChatMemoryState WHERE UserObjectId = ?", (oid,), True)
    return int(rows[0]["LastMessageId"]) if rows else None


def _set_watermark(oid, message_id):
    _db("""MERGE dbo.WebChatMemoryState AS t USING (SELECT ? AS UserObjectId) AS s ON t.UserObjectId = s.UserObjectId
           WHEN MATCHED THEN UPDATE SET LastMessageId = ?, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (UserObjectId, LastMessageId) VALUES (?, ?);""",
        (oid, int(message_id), oid, int(message_id)))


def _last_message_id(oid):
    rows = _db("SELECT MAX(Id) AS n FROM dbo.WebChatMessages WHERE UserObjectId = ?", (oid,), True)
    return int(rows[0]["n"] or 0) if rows else 0


def skip_ahead(oid):
    """Nothing said up to now is added later (memory turned off or on, everything forgotten)."""
    oid = _oid(oid)
    if not oid:
        return
    _ensure_tables()
    _set_watermark(oid, _last_message_id(oid))


def _reply_text(activity: dict) -> str:
    import webchat_module
    parts = [activity.get("text") or ""]
    for att in activity.get("attachments") or []:
        if att.get("contentType") == "application/vnd.microsoft.card.adaptive":
            parts.append(" ".join(webchat_module._card_text(att.get("content")))[:600])
        elif att.get("name"):
            parts.append(f"[file: {att['name']}]")
    return " ".join(" ".join(p.split()) for p in parts if p and p.strip())


def exchanges(rows, now=None):
    """(exchanges, last message id they cover) from WebChatMessages rows in Id order: each exchange is what the person
    wrote and VIRA's replies to it. A message VIRA hasn't answered yet waits for the next sync (for REPLY_WAIT_MINUTES;
    after that it is kept without an answer)."""
    late = (now or datetime.now()) - timedelta(minutes=REPLY_WAIT_MINUTES)
    out, open_ = [], {}                                   # conversation -> its exchange still collecting replies
    for row in rows:
        conversation = row["ConversationId"]
        if row["FromUser"]:
            if open_.get(conversation):
                out.append(open_.pop(conversation))
            text = " ".join(str(row["activity"].get("text") or "").split())
            open_[conversation] = {"conversation": conversation, "id": row["Id"], "at": row["CreatedDate"],
                                   "user": text, "vira": []} if text else None   # (a button or a file alone: not kept)
        elif open_.get(conversation):
            reply = _reply_text(row["activity"])
            if reply:
                open_[conversation]["vira"].append(reply)
    waiting = []
    for e in open_.values():
        if e and (e["vira"] or e["at"] < late):
            out.append(e)
        elif e:
            waiting.append(e["id"])
    ids = [row["Id"] for row in rows]
    if waiting:                                           # read again from just before the first unanswered message
        before = [i for i in ids if i < min(waiting)]
        covered = max(before) if before else None
        out = [e for e in out if e["id"] < min(waiting)]
    else:
        covered = max(ids) if ids else None
    return sorted(out, key=lambda e: e["id"]), covered


def turn_text(exchange) -> str:
    text = f"User: {exchange['user'][:TURN_CHARS]}"
    return text + (f"\nVIRA: {' '.join(exchange['vira'])[:TURN_CHARS]}" if exchange["vira"] else "")


def storable(text) -> bool:
    return bool(text) and not user_memory.FORBIDDEN_RE.search(text)


def _read_messages(oid, after_id):
    import webchat_module
    rows = _db(f"SELECT TOP {SYNC_ROWS} Id, ConversationId, FromUser, ActivityJson, CreatedDate FROM dbo.WebChatMessages "
               "WHERE UserObjectId = ? AND Id > ? AND Block IS NULL "
               f"AND CreatedDate >= DATEADD(day, -{user_memory.RETENTION_DAYS}, GETDATE()) ORDER BY Id", (oid, after_id), True)
    for row in rows:
        try:
            row["activity"] = webchat_module._opened(row.pop("ActivityJson"))
        except Exception:
            row["activity"] = {}                          # can't be read (another key): left out
    return rows


async def _index_turns(oid, using):
    after = await asyncio.to_thread(_watermark, oid)
    rows = await asyncio.to_thread(_read_messages, oid, after or 0)
    found, covered = exchanges(rows)
    keep = [(e, turn_text(e)) for e in found]
    keep = [(e, t) for e, t in keep if storable(t)]
    if keep:
        import embeddings
        vectors = await embeddings.embed([t for _, t in keep], using)

        def write():
            for (e, text), v in zip(keep, vectors):
                _db("INSERT INTO dbo.WebChatMemory (UserObjectId, ConversationId, Kind, Text, Vector, CreatedDate, SourceId, Model) "
                    "VALUES (?, ?, 'turn', ?, ?, ?, ?, ?)",
                    (oid, (e["conversation"] or "")[:128], _seal(text), pack(v), e["at"], e["id"], using.name))
        await asyncio.to_thread(write)
    if covered is not None and covered > (after or 0):
        await asyncio.to_thread(_set_watermark, oid, covered)
    return len(keep), len(rows) == SYNC_ROWS


async def _index_summaries(oid, user, using):
    def load():
        current = {int(s["Id"]): s for s in user_memory.summaries(user, user_memory.KEEP_SUMMARIES)}
        indexed = {int(r["SourceId"]) for r in _db("SELECT SourceId FROM dbo.WebChatMemory WHERE UserObjectId = ? "
                                                   "AND Kind = 'summary'", (oid,), True) if r["SourceId"] is not None}
        gone = indexed - set(current)
        if gone:
            _db(f"DELETE FROM dbo.WebChatMemory WHERE UserObjectId = ? AND Kind = 'summary' AND SourceId IN "
                f"({','.join('?' * len(gone))})", (oid, *gone))
        return [s for sid, s in current.items() if sid not in indexed and storable(s["Text"])]
    new = await asyncio.to_thread(load)
    if not new:
        return 0
    import embeddings
    vectors = await embeddings.embed([s["Text"] for s in new], using)

    def write():
        for s, v in zip(new, vectors):
            _db("INSERT INTO dbo.WebChatMemory (UserObjectId, ConversationId, Kind, Text, Vector, CreatedDate, SourceId, Model) "
                "VALUES (?, NULL, 'summary', ?, ?, ?, ?, ?)", (oid, _seal(s["Text"]), pack(v), s["CreatedAt"], s["Id"], using.name))
    await asyncio.to_thread(write)
    return len(new)


async def _reembed(oid, using):
    """Rows embedded with another model (the model changed) get this one's vectors."""
    rows = await asyncio.to_thread(_db, f"SELECT TOP {REEMBED_ROWS} Id, Text FROM dbo.WebChatMemory WHERE UserObjectId = ? "
                                        "AND ISNULL(Model, '') <> ?", (oid, using.name), True)
    readable = [(r["Id"], _open(r["Text"])) for r in rows]
    unreadable = [rid for rid, text in readable if not text]
    readable = [(rid, text) for rid, text in readable if text]
    if readable:
        import embeddings
        vectors = await embeddings.embed([t for _, t in readable], using)
        await asyncio.to_thread(lambda: [_db("UPDATE dbo.WebChatMemory SET Vector = ?, Model = ? WHERE Id = ? AND UserObjectId = ?",
                                             (pack(v), using.name, rid, oid)) for (rid, _), v in zip(readable, vectors)])
    for rid in unreadable:                                # sealed with an earlier key: of no use
        await asyncio.to_thread(_db, "DELETE FROM dbo.WebChatMemory WHERE Id = ? AND UserObjectId = ?", (rid, oid))


def _cleanup():
    global _cleaned_day
    today = datetime.now().date()
    if _cleaned_day == today:
        return
    _cleaned_day = today
    _db(f"DELETE FROM dbo.WebChatMemory WHERE CreatedDate < DATEADD(day, -{user_memory.RETENTION_DAYS}, GETDATE())")


async def sync(oid, email):
    """Add the person's new web chat exchanges and chat summaries to the index (nothing when memory is off)."""
    oid, user = _oid(oid), user_memory._key(email)
    if not oid or not user:
        return
    lock = _locks.setdefault(oid, asyncio.Lock())
    async with lock:
        try:
            await asyncio.to_thread(_ensure_tables)
            await asyncio.to_thread(_cleanup)
            if not await asyncio.to_thread(user_memory.enabled, user):
                await asyncio.to_thread(skip_ahead, oid)
                return
            import embeddings
            using = embeddings.provider()
            added = 0
            for _ in range(5):                            # a long backfill goes SYNC_ROWS messages at a time
                n, more = await _index_turns(oid, using)
                added += n
                if not more:
                    break
            added += await _index_summaries(oid, user, using)
            await _reembed(oid, using)
            if added:
                print(f"[Web memory] Indexed {added} item(s) for {oid[:8]}…")
        except Exception as ex:
            print(f"[Web memory] Sync failed: {type(ex).__name__}: {ex}")


def after_turn(activity, email):
    """After a web chat turn: index it in the background (the reply isn't held up)."""
    oid = web_user(activity)
    if not oid or not email:
        return
    task = asyncio.create_task(sync(oid, email))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ---------------------------------------------------------------- the person's controls (user_memory.py) and deletions

def forget_all(oid):
    oid = _oid(oid)
    if not oid:
        return
    _ensure_tables()
    _db("DELETE FROM dbo.WebChatMemory WHERE UserObjectId = ?", (oid,))
    skip_ahead(oid)


def forget_matching(oid, words):
    """Rows that mention what the person asked to forget (the rule user_memory uses for chat summaries)."""
    oid = _oid(oid)
    if not oid or not words:
        return 0
    _ensure_tables()
    gone = []
    for row in _db("SELECT Id, Text FROM dbo.WebChatMemory WHERE UserObjectId = ?", (oid,), True):
        text = _open(row["Text"])
        if text and len(words & user_memory._words(text)) >= min(2, len(words)):
            gone.append(row["Id"])
    for start in range(0, len(gone), 500):
        part = gone[start:start + 500]
        _db(f"DELETE FROM dbo.WebChatMemory WHERE UserObjectId = ? AND Id IN ({','.join('?' * len(part))})", (oid, *part))
    return len(gone)


def forget_chat(conversation_id):
    _ensure_tables()
    _db("DELETE FROM dbo.WebChatMemory WHERE ConversationId = ?", (conversation_id,))


# ---------------------------------------------------------------- recall_past_chats (the AI's tool)

def rank(query_vector, rows, now=None, top=TOP_RESULTS, threshold=0.0):
    """The best rows for the query: SIMILARITY_WEIGHT x cosine + RECENCY_WEIGHT x recency (1 today, half after
    RECENCY_HALF_LIFE_DAYS). Rows less similar than threshold are left out, however recent."""
    import embeddings
    now = now or datetime.now()
    scored = []
    for r in rows:
        similarity = embeddings.cosine(query_vector, r["vector"])
        if similarity < threshold:
            continue
        age_days = max(0.0, (now - r["CreatedDate"]).total_seconds() / 86400)
        recency = 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)
        scored.append((SIMILARITY_WEIGHT * similarity + RECENCY_WEIGHT * recency, r["Id"], r))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [dict(r, score=round(s, 4)) for s, _, r in scored[:top]]


def _candidates(oid, model, skip_conversation=None):
    rows = _db(f"SELECT TOP {CANDIDATE_ROWS} Id, Kind, ConversationId, Vector, CreatedDate FROM dbo.WebChatMemory "
               "WHERE UserObjectId = ? AND Model = ? ORDER BY Id DESC", (oid, model), True)
    out = []
    for r in rows:
        if r["Kind"] == "turn" and skip_conversation and r["ConversationId"] == skip_conversation:
            continue                                      # this chat is in front of VIRA already
        r["vector"] = unpack(r.pop("Vector"))
        out.append(r)
    return out


def _texts(oid, ids):
    if not ids:
        return {}
    rows = _db(f"SELECT Id, Text FROM dbo.WebChatMemory WHERE UserObjectId = ? AND Id IN ({','.join('?' * len(ids))})",
               (oid, *ids), True)
    return {r["Id"]: _open(r["Text"]) for r in rows}


def _chat_names(oid, conversation_ids):
    """The name the person gave each chat, otherwise its first message (as in Recent chats)."""
    import chatlog_crypto
    import webchat_module
    names = {}
    for conversation in conversation_ids:
        named = _db("SELECT Title FROM dbo.WebChatTitles WHERE ConversationId = ? AND UserObjectId = ?", (conversation, oid), True)
        title = chatlog_crypto.decrypt(named[0]["Title"], "Title", "WebChatTitles") if named else ""
        if not title or title == chatlog_crypto.UNREADABLE:
            first = _db("SELECT TOP 1 ActivityJson FROM dbo.WebChatMessages WHERE ConversationId = ? AND UserObjectId = ? "
                        "AND FromUser = 1 AND Block IS NULL ORDER BY Id", (conversation, oid), True)
            try:
                title = (webchat_module._opened(first[0]["ActivityJson"]).get("text") or "") if first else ""
            except Exception:
                title = ""
        names[conversation] = " ".join(title.split())[:80] or "an earlier chat"
    return names


async def recall(oid, query, skip_conversation=None, now=None):
    """[{"when", "chat", "text"}] from the person's own index, best first ([] when nothing is close enough)."""
    import embeddings
    using = embeddings.provider()
    rows = await asyncio.to_thread(_candidates, _oid(oid), using.name, skip_conversation)
    if not rows:
        return []
    query_vector = (await embeddings.embed([query], using))[0]
    best = rank(query_vector, rows, now, TOP_RESULTS, using.min_similarity)
    texts = await asyncio.to_thread(_texts, _oid(oid), [r["Id"] for r in best])
    names = await asyncio.to_thread(_chat_names, _oid(oid), {r["ConversationId"] for r in best if r["Kind"] == "turn"})
    out = []
    for r in best:
        text = texts.get(r["Id"])
        if not text:
            continue
        chat = names.get(r["ConversationId"], "an earlier chat") if r["Kind"] == "turn" else "summary of an earlier chat"
        out.append({"when": f"{r['CreatedDate']:%d %b %Y}", "chat": chat, "text": text})
    return out


async def handle_recall_past_chats(turn, tool_call):
    """The AI's recall_past_chats tool: search THIS user's earlier web chats (never anyone else's)."""
    activity = turn.context.activity
    oid = web_user(activity)
    email = getattr(turn, "current_user_email", None) if getattr(turn, "mailbox_ok", False) else None
    if not oid or not email:
        return {"status": "Unavailable",
                "message": "Earlier chats can only be searched in the user's own VIRA web chat, signed in. Answer without them."}
    user = user_memory._key(email)
    if not await asyncio.to_thread(user_memory.enabled, user):
        return {"memory": "off"}
    query = " ".join(str(tool_call.get("query") or "").split())[:500]
    if not query:
        return {"error": "Give the query: what the user is referring to."}
    try:
        await asyncio.wait_for(asyncio.shield(sync(oid, email)), timeout=SYNC_WAIT_SECONDS)   # the latest exchanges too
    except asyncio.TimeoutError:
        pass
    found = await recall(oid, query, getattr(getattr(activity, "conversation", None), "id", None))
    print(f"[Web memory] Recall for {oid[:8]}…: {len(found)} result(s)")
    return found
