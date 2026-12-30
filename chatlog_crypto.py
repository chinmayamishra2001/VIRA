"""Encryption of every user message and VIRA conversation stored in the database (AES-128).

What is encrypted (TABLES below): the text people send VIRA and VIRA's replies, wherever it is stored:
  - ChatLogs: UserMessage, ViraResponse                 (the chat log of every question and answer)
  - WebChatMessages: ActivityJson                       (web app conversations: every message and reply)
  - BotState: State                                     (Teams conversation state, with the recent conversation)
  - ExternalChatHistory: Question, Answer               (VIRA External)
  - ExternalChatBlockLog: Question                      (VIRA External questions that were refused)
  - UserFeedback: Comments, ConversationHistory         (the rated conversation and what was said about it)
  - KnowledgeSearchAudit: Query                         (the question, as searched in the knowledge base)
  - DocFiles, PptDecks: Request                         (what the person asked VIRA to write or present)
  - UserMemoryLog: UserText, ViraText                   (memory across chats: the exchanges waiting to be summarised)
  - UserMemory: Text                                    (memory across chats: what VIRA remembers about the person)
Who, when, status and ids stay in plain text, so lookups, filters and reports keep working.

Each value is encrypted with AES-128-GCM before it is written and decrypted when VIRA reads it. Stored form:
"enc128:" + base64(12-byte nonce + ciphertext + 16-byte tag). The table and column are bound into the encryption,
so a value can't be moved to another place unnoticed. Text written before encryption was turned on is read as it is.

The key: CHATLOG_ENCRYPTION_KEY in .env (on the VIRA server only, never on the database server), 16 random bytes in
base64 (`python chatlog_crypto.py newkey` makes one). Keep a copy safe: without it the conversations can't be read.
Without a key, text is written in plain text and a warning is printed once.

Commands: python chatlog_crypto.py newkey | seal
  seal: encrypts what was written before encryption was turned on (run once per database).
"""

import base64
import os
import sys

PREFIX = "enc128:"
UNREADABLE = "[encrypted: can't be read with this key]"

# table -> (key column, encrypted columns)
TABLES = {
    "ChatLogs": ("Id", ("UserMessage", "ViraResponse")),
    "WebChatMessages": ("Id", ("ActivityJson",)),
    "WebChatTitles": ("ConversationId", ("Title",)),
    "BotState": ("Id", ("State",)),
    "ExternalChatHistory": ("HistoryId", ("Question", "Answer")),
    "ExternalChatBlockLog": ("LogId", ("Question",)),
    "UserFeedback": ("Id", ("Comments", "ConversationHistory")),
    "KnowledgeSearchAudit": ("AuditId", ("Query",)),
    "DocFiles": ("DocId", ("Request",)),
    "PptDecks": ("DeckId", ("Request",)),
    "UserMemoryLog": ("Id", ("UserText", "ViraText")),
    "UserMemory": ("Id", ("Text",)),
    "ChatSessions": ("ConversationKey", ("Summary", "Pending", "Carried", "Handover")),
    "ChatFiles": ("Id", ("Name",)),
}
COLUMNS = TABLES["ChatLogs"][1]          # used by the daily chat report

_key = None
_warned = False


def _load_key():
    global _key, _warned
    if _key is None:
        raw = (os.getenv("CHATLOG_ENCRYPTION_KEY") or "").strip()
        if not raw:
            if not _warned:
                print("[Encryption] CHATLOG_ENCRYPTION_KEY is not set: conversations are written in plain text.")
                _warned = True
            return None
        key = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        if len(key) != 16:
            raise ValueError("CHATLOG_ENCRYPTION_KEY must be 16 bytes (AES-128), in base64. Run: python chatlog_crypto.py newkey")
        _key = key
    return _key


def _aad(table: str, column: str) -> bytes:
    return f"{table}.{column}".encode()


def encrypt(text, column: str, table: str = "ChatLogs"):
    """Text -> "enc128:<base64>". None, "" and text that is already encrypted are kept as they are."""
    if text is None or text == "" or str(text).startswith(PREFIX):
        return text
    key = _load_key()
    if not key:
        return text
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, str(text).encode("utf-8"), _aad(table, column))
    return PREFIX + base64.b64encode(nonce + sealed).decode("ascii")


def decrypt(value, column: str, table: str = "ChatLogs"):
    """The text of an encrypted value; anything not encrypted (older rows) is returned as it is."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        return value
    key = _load_key()
    if not key:
        return UNREADABLE
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        blob = base64.b64decode(value[len(PREFIX):])
        return AESGCM(key).decrypt(blob[:12], blob[12:], _aad(table, column)).decode("utf-8")
    except Exception:
        return UNREADABLE


def decrypt_row(row: dict, table: str) -> dict:
    """A row read as a dict, with its encrypted columns decrypted."""
    columns = TABLES[table][1]
    return {k: (decrypt(v, k, table) if k in columns else v) for k, v in row.items()}


_prepared = set()


def prepare(connect) -> None:
    """Room for encrypted text (it is longer than the text): widens the encrypted columns of existing tables to NVARCHAR(MAX)."""
    conn = connect()
    try:
        cursor = conn.cursor()
        for table, (_, columns) in TABLES.items():
            if table in _prepared or cursor.execute("SELECT OBJECT_ID(?)", (table,)).fetchone()[0] is None:
                continue
            for column in columns:
                found = cursor.execute("SELECT max_length, is_nullable FROM sys.columns WHERE object_id = OBJECT_ID(?) AND name = ?",
                                       (table, column)).fetchone()
                if found and found[0] != -1:
                    cursor.execute(f"ALTER TABLE {table} ALTER COLUMN [{column}] NVARCHAR(MAX) {'NULL' if found[1] else 'NOT NULL'}")
            _prepared.add(table)
        conn.commit()
    finally:
        conn.close()


def seal(connect) -> dict:
    """Encrypts what is still in plain text, in every table. Returns {table: rows changed}."""
    if not _load_key():
        raise RuntimeError("Set CHATLOG_ENCRYPTION_KEY first (python chatlog_crypto.py newkey)")
    prepare(connect)
    done = {}
    conn = connect()
    try:
        cursor = conn.cursor()
        for table, (key, columns) in TABLES.items():
            if cursor.execute("SELECT OBJECT_ID(?)", (table,)).fetchone()[0] is None:
                continue
            rows = cursor.execute(f"SELECT [{key}], {', '.join('[' + c + ']' for c in columns)} FROM {table}").fetchall()
            changed = 0
            for row in rows:
                updates = {}
                for c, v in zip(columns, row[1:]):
                    e = encrypt(v, c, table)
                    if e != v:
                        updates[c] = e
                if updates:
                    cursor.execute(f"UPDATE {table} SET {', '.join('[' + c + '] = ?' for c in updates)} WHERE [{key}] = ?",
                                   tuple(updates.values()) + (row[0],))
                    changed += 1
            done[table] = changed
        conn.commit()
        return done
    finally:
        conn.close()


if __name__ == "__main__":
    command = (sys.argv[1:] or [""])[0]
    if command == "newkey":
        print("CHATLOG_ENCRYPTION_KEY=" + base64.urlsafe_b64encode(os.urandom(16)).decode("ascii"))
    elif command == "seal":
        from config import bot_storage                 # loads .env and connects the way VIRA does
        for table, n in seal(bot_storage._get_connection).items():
            print(f"{table}: {n} rows encrypted")
    else:
        print(__doc__)
