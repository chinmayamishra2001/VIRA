"""Files people send in a 1:1 chat, kept for CHAT_FILES_HOURS so VIRA can keep using them ("use the uploaded Excel",
"analyse Adebayo's attendance") instead of asking for them again or searching SharePoint.

How it works
1. remember(): every file sent in a 1:1 chat (Teams or VIRA Web) is copied in the background to
   <WEBCHAT_STORAGE>/chat_files/<id>/ and listed in ChatFiles. A copy is needed: Teams download links and VIRA Web upload
   links stop working after about an hour.
2. prompt_block(): the AI is told which files are in the chat, and to use the ask_chat_file tool for anything they may
   answer (not SharePoint, the staff directory, or "no file was uploaded").
3. ask_chat_file (handle_tool): Excel and CSV files are read and searched in code: the rows for the person asked about
   (names in any order, e.g. "Adebayo Oluseyi Adedokun" finds "ADEDOKUN ADEBAYO O."), with their values counted exactly
   (P / A / L / blank ... per row, across the day columns of a timesheet). The AI only explains the counts it is given,
   so it never counts 31 day columns itself. Word, PowerPoint, PDF and text files: the AI gets their text.
4. carry_request(): VIRA asked for a file ("please upload it") and the file comes alone: VIRA goes on with the request
   that was waiting, instead of asking "What should VIRA do with it?".

Only the person who sent a file can use it, in the chat it was sent in. Files and their rows are deleted after
CHAT_FILES_HOURS (default 24).
"""
import asyncio
import hashlib
import os
import re
import shutil
import time
import uuid
from collections import Counter
from pathlib import Path
from bounded_cache import BoundedDict

HOURS = max(1, int(os.getenv("CHAT_FILES_HOURS", "24") or 24))
ROOT = Path(os.getenv("WEBCHAT_STORAGE") or Path(__file__).resolve().parent / "webchat_files") / "chat_files"
MAX_LISTED = 10                          # files the AI is told about (newest first)
ASK_SECONDS = 30 * 60                    # "please upload the file" is answered by an upload within this time
SHEET_EXT = (".xlsx", ".xlsm", ".csv")
READ_EXT = SHEET_EXT + (".docx", ".pptx", ".pdf", ".txt", ".md")
MAX_RESULT_CHARS = 45000
ASKED_FOR_FILE_RE = re.compile(r"\b(upload|attach|paperclip|drag\s+and\s+drop|send\s+(me\s+)?(the|that|your)\s+(file|excel|spreadsheet|"
                               r"document|sheet)|share\s+the\s+(file|excel|spreadsheet|document))\b", re.I)

_ready = False
_cleaned = 0.0
_pending = {}                            # conversation key -> set of copy tasks still running
_read_cache = BoundedDict(200)                         # file id -> (text, tables)
_asked = {}                              # conversation key -> (time, the request VIRA needed a file for)
_last = {}                               # conversation key -> (time, the person's last request answered by the AI)
LAST_SECONDS = 15 * 60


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


def _seal(text):
    import chatlog_crypto
    return chatlog_crypto.encrypt(text, "Name", "ChatFiles")


def _open(text):
    import chatlog_crypto
    return chatlog_crypto.decrypt(text, "Name", "ChatFiles")


def _ensure():
    global _ready
    if _ready:
        return
    _db("""IF OBJECT_ID('ChatFiles') IS NULL
           CREATE TABLE ChatFiles (
               Id NVARCHAR(40) NOT NULL PRIMARY KEY,
               ConversationKey NVARCHAR(450) NOT NULL,
               OwnerOid NVARCHAR(64) NOT NULL,
               Name NVARCHAR(MAX) NOT NULL,                 -- file name (encrypted)
               Size INT NOT NULL,
               Sha256 CHAR(64) NULL,
               UploadedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
    _db("""IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_ChatFiles_Conversation')
           CREATE INDEX IX_ChatFiles_Conversation ON ChatFiles (ConversationKey, UploadedAt)""")
    _ready = True


def _cleanup():
    """At most once an hour: files older than HOURS go (rows and copies)."""
    global _cleaned
    if time.time() - _cleaned < 3600:
        return
    _cleaned = time.time()
    _ensure()
    old = _db(f"SELECT Id FROM ChatFiles WHERE UploadedAt < DATEADD(hour, -{HOURS}, SYSUTCDATETIME())", (), True)
    for row in old:
        shutil.rmtree(ROOT / row["Id"], ignore_errors=True)
        _read_cache.pop(row["Id"], None)
    if old:
        _db(f"DELETE FROM ChatFiles WHERE UploadedAt < DATEADD(hour, -{HOURS}, SYSUTCDATETIME())")
    if ROOT.exists():                                    # copies left behind by a crash between the copy and its row
        known = {r["Id"] for r in _db("SELECT Id FROM ChatFiles", (), True)}
        for folder in ROOT.iterdir():
            if folder.is_dir() and folder.name not in known and time.time() - folder.stat().st_mtime > 3600:
                shutil.rmtree(folder, ignore_errors=True)


def _key(activity):
    conversation = getattr(getattr(activity, "conversation", None), "id", None)
    return f"{getattr(activity, 'channel_id', None) or ''}|{conversation}"[:450] if conversation else None


def _owner(activity):
    return (getattr(getattr(activity, "from_property", None), "aad_object_id", None) or "").lower() or None


def _personal(activity):
    from ld_module import _is_personal_chat
    return _is_personal_chat(activity)


# ---------------------------------------------------------------- remembering files

def remember(activity) -> None:
    """Called for every message: copies the files it carries (1:1 chats only), in the background."""
    import ppt_module as pm
    files = pm._attachments(activity)
    k, owner = _key(activity), _owner(activity)
    if not files or not k or not owner or not _personal(activity):
        return
    import file_unlock
    for f in files:
        if file_unlock.is_unlocked_copy(f):     # the locked original was kept when the password was asked for
            continue
        task = asyncio.create_task(_copy(k, owner, f))
        _pending.setdefault(k, set()).add(task)
        task.add_done_callback(lambda t, k=k: _pending.get(k, set()).discard(t))


async def _copy(k, owner, attachment):
    import ppt_module as pm
    name = str(getattr(attachment, "name", None) or "file")
    try:
        limit = pm.file_limit(name)
        name, data = await pm._download(attachment, limit)
        if len(data) > limit:
            return
        file_id = uuid.uuid4().hex
        safe = re.sub(r"[^\w .()&-]+", "_", Path(name).name).strip() or "file"
        folder = ROOT / file_id

        def write():
            _ensure()
            folder.mkdir(parents=True, exist_ok=True)
            (folder / safe).write_bytes(data)
            _db("INSERT INTO ChatFiles (Id, ConversationKey, OwnerOid, Name, Size, Sha256) VALUES (?, ?, ?, ?, ?, ?)",
                (file_id, k, owner, _seal(safe), len(data), hashlib.sha256(data).hexdigest()))
            _cleanup()
        await asyncio.to_thread(write)
    except Exception as ex:
        print(f"[Chat files] Couldn't keep {name}: {type(ex).__name__}: {ex}")


async def _settled(activity, timeout=60):
    """Waits for files of this chat that are still being copied."""
    tasks = list(_pending.get(_key(activity), ()))
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)


def files(activity):
    """This person's files in this chat, newest first: [{Id, Name, Size, UploadedAt, path}]."""
    k, owner = _key(activity), _owner(activity)
    if not k or not owner:
        return []
    _ensure()
    rows = _db(f"""SELECT TOP {MAX_LISTED} Id, Name, Size, UploadedAt FROM ChatFiles WHERE ConversationKey = ? AND OwnerOid = ?
                   AND UploadedAt >= DATEADD(hour, -{HOURS}, SYSUTCDATETIME()) ORDER BY UploadedAt DESC""", (k, owner), True)
    out = []
    for r in rows:
        r["Name"] = _open(r["Name"])
        folder = ROOT / r["Id"]
        found = next(iter(folder.iterdir()), None) if folder.is_dir() else None
        if found:
            r["path"] = found
            out.append(r)
    return out


def _kind(name):
    n = name.lower()
    return ("Excel" if n.endswith((".xlsx", ".xlsm")) else "CSV" if n.endswith(".csv") else "Word" if n.endswith(".docx")
            else "PowerPoint" if n.endswith(".pptx") else "PDF" if n.endswith(".pdf") else "text" if n.endswith((".txt", ".md"))
            else "file VIRA can attach to an email but not read")


async def prompt_block(activity):
    """The files in this chat, for the system prompt ('' when there are none)."""
    if not _personal(activity):
        return ""
    try:
        await _settled(activity, timeout=20)
        listed = await asyncio.to_thread(files, activity)
    except Exception as ex:
        print(f"[Chat files] Listing failed: {type(ex).__name__}: {ex}")
        return ""
    if not listed:
        return ""
    lines = [f"- {f['Name']} ({_kind(f['Name'])}, sent {f['UploadedAt']:%d %b %H:%M} UTC)" for f in listed]
    return ("\n\nFILES THE USER SENT IN THIS CHAT (newest first; you can read them with the ask_chat_file tool, and attach any of "
            "them to an email with send_email's attachments):\n" + "\n".join(lines) +
            "\nWhen the request could be answered from these files (a person or name in them, figures, totals, attendance, "
            "dates, rows, 'the uploaded file', 'the previous Excel', 'that spreadsheet', 'the document'), call ask_chat_file "
            "FIRST. Do not say no file was uploaded, do not ask for it again, and do not use SharePoint tools or the employee "
            "directory for it. Use SharePoint only when the user asks about SharePoint files.")


# ---------------------------------------------------------------- "please upload it", then the file alone

def note_reply(activity, user_text, reply):
    """After an AI answer: remember the request when VIRA asked for a file."""
    k = _key(activity)
    if k and user_text:
        _last[k] = (time.time(), str(user_text)[:1000])
    if k and user_text and ASKED_FOR_FILE_RE.search(str(reply or "")):
        _asked[k] = (time.time(), str(user_text)[:1000])
    elif k:
        _asked.pop(k, None)


def last_request(activity):
    """The person's last request in this chat (LAST_SECONDS), offered first when a file then comes alone."""
    got = _last.get(_key(activity))
    return got[1] if got and time.time() - got[0] < LAST_SECONDS else None


def carry_request(activity) -> bool:
    """Files sent without a message right after VIRA asked for them: the waiting request becomes this message's text."""
    import ppt_module as pm
    k = _key(activity)
    if not k or k not in _asked or (getattr(activity, "text", None) or "").strip() or not pm._attachments(activity):
        return False
    at, request = _asked.pop(k)
    if time.time() - at > ASK_SECONDS:
        return False
    activity.text = request
    return True


# ---------------------------------------------------------------- "email this file to Ibraheem"

EMAIL_RE = re.compile(r"\b(e-?mail|mail|outlook)\b", re.I)
EMAIL_SELF_RE = re.compile(r"\b(e-?mail|mail|send)\s+(it\s+|this\s+|that\s+)?(to\s+)?me\b", re.I)


def wants_email(activity) -> bool:
    """A message with files that asks to email them to someone: the main AI sends it with the files attached (send_email),
    so the modules that read files must leave it alone. "Summarise this and email me" stays with them."""
    import ppt_module as pm
    text = (getattr(activity, "text", None) or "").strip()
    return bool(text and pm._attachments(activity) and EMAIL_RE.search(text) and not EMAIL_SELF_RE.search(text))


# ---------------------------------------------------------------- reading a file for the AI

def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _pick(listed, wanted):
    """The file the AI named (closest name), else the newest readable one."""
    readable = [f for f in listed if f["Name"].lower().endswith(READ_EXT)]
    if not readable:
        return None
    words = set(_norm(wanted).split()) - {"the", "file", "xlsx", "xls", "csv", "pdf", "docx", "excel"}
    if words:
        scored = sorted(readable, key=lambda f: -len(words & set(_norm(f["Name"]).split())))
        if words & set(_norm(scored[0]["Name"]).split()):
            return scored[0]
    if re.search(r"\b(excel|spreadsheet|sheet|xlsx|csv|timesheet)\b", str(wanted or ""), re.I):
        sheets = [f for f in readable if f["Name"].lower().endswith(SHEET_EXT)]
        if sheets:
            return sheets[0]
    return readable[0]


DAY_RE = re.compile(r"^(\d{1,2}(st|nd|rd|th)?|\d{1,2}[-/ .][a-z0-9]{2,9}([-/ .]\d{2,4})?|(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?(\s+\d{1,2})?|"
                    r"\d{4}-\d{2}-\d{2}|day\s*\d{1,2})$", re.I)


def _day_columns(header):
    return [i for i, h in enumerate(header) if DAY_RE.match(str(h or "").strip())]


def _counts(values):
    out = Counter("(blank)" if not str(v).strip() else str(v).strip() for v in values)
    return dict(out.most_common(15))


def _row_record(t, index, row):
    days = _day_columns(t.header)
    cells = {str(h or f"Column {i + 1}"): v for i, (h, v) in enumerate(zip(t.header, row)) if str(v).strip()}
    record = {"sheet": t.id, "row": index + 2, "values": dict(list(cells.items())[:160])}
    if len(days) >= 5:                                    # a timesheet: one column per day
        record["day_columns"] = len(days)
        record["counts_over_day_columns"] = _counts(row[i] if i < len(row) else "" for i in days)
    return record


LEGEND_RE = re.compile(r"\blegend\b|\bkey\s*:|\b[A-Z]{1,3}\s*[=:\-]\s*[A-Za-z]{3,}", re.I)


def _sheet_notes(tables):
    """Legend or note lines in the sheet ("P = Present, A = Absent"), from rows without day values."""
    notes = []
    for t in tables:
        days = set(_day_columns(t.header))
        for row in t.rows:
            if days and any(str(row[i]).strip() for i in days if i < len(row)):
                continue
            filled = [str(v).strip() for v in row if str(v).strip()]
            text = " ".join(filled)
            if 0 < len(filled) <= 2 and LEGEND_RE.search(text) and text not in notes:   # a note line, not a data row
                notes.append(text[:300])
        for h in t.header:                                # a legend written in a header cell
            if LEGEND_RE.search(str(h)) and len(str(h)) > 8 and str(h) not in notes:
                notes.append(str(h)[:300])
    return notes[:8]


def analyse_sheet(tables, person=None):
    """Rows for a person (names in any order) with exact counts; without a person, each table's shape and counts."""
    result = {"tables": [{"sheet": t.id, "rows": len(t.rows), "columns": [str(h) for h in t.header[:60]]} for t in tables]}
    notes = _sheet_notes(tables)
    if notes:
        result["sheet_notes_and_legend"] = notes
    tokens = [w for w in _norm(person).split() if len(w) >= 2] if person else []
    if tokens:
        scored = []
        for t in tables:
            for i, row in enumerate(t.rows):
                text = f" {_norm(' '.join(map(str, row)))} "
                score = sum(f" {w} " in text for w in tokens)
                if score:
                    scored.append((score, t, i, row))
        best = max((s for s, *_ in scored), default=0)
        needed = min(2, len(tokens))
        hits = [(t, i, row) for s, t, i, row in scored if s == best and best >= needed]
        result["person_asked"] = person
        result["matched_name_parts"] = f"{best} of {len(tokens)}"
        result["matching_rows"] = [_row_record(t, i, row) for t, i, row in hits[:25]]
        if len(hits) > 25:
            result["note"] = f"{len(hits)} rows match; the first 25 are shown"
        if len(hits) > 1:                                 # one person over several rows (a log) or several people
            columns = {}
            for t, i, row in hits:
                for h, v in zip(t.header, row):
                    columns.setdefault(str(h), []).append(v)
            result["counts_per_column_over_matching_rows"] = {h: _counts(v) for h, v in columns.items() if len(set(map(str, v))) <= 15}
        if not hits:
            result["matching_rows"] = []
            close = sorted(scored, key=lambda x: -x[0])[:5]
            result["closest_rows"] = [_row_record(t, i, row)["values"] for _, t, i, row in close]
        return result
    for entry, t in zip(result["tables"], tables):        # the whole file
        days = _day_columns(t.header)
        if len(days) >= 5:
            label = [i for i, h in enumerate(t.header) if re.search(r"name", str(h), re.I)] or \
                    [i for i, h in enumerate(t.header) if re.search(r"staff|employee|id\b", str(h), re.I)][:1] or [0]
            entry["per_row_counts_over_day_columns"] = [
                {"name": " / ".join(str(r[i]) for i in label if i < len(r)), **_counts(r[i] if i < len(r) else "" for i in days)}
                for r in t.rows[:400] if any(str(r[i]).strip() for i in days if i < len(r))]   # (not legend or note rows)
        else:
            entry["first_rows"] = [dict(zip(map(str, t.header), r)) for r in t.rows[:60]]
            entry["counts_per_column"] = {str(h): _counts(r[i] if i < len(r) else "" for r in t.rows)
                                          for i, h in enumerate(t.header) if 1 < len({str(r[i]) for r in t.rows if i < len(r)}) <= 15}
    return result


async def _read(f):
    if f["Id"] not in _read_cache:
        import ppt_module as pm
        from config import GEMINI_API_KEY
        data = await asyncio.to_thread(f["path"].read_bytes)
        _read_cache[f["Id"]] = await pm.read_source(f["Name"], data, GEMINI_API_KEY)
    return _read_cache[f["Id"]]


def _fit(value, limit=MAX_RESULT_CHARS):
    import json
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + " ...(cut: ask a narrower question for the rest)"


async def handle_tool(turn, tool_call):
    """ask_chat_file: {file?, person?, question}."""
    activity = turn.context.activity
    if not _personal(activity):
        return {"error": "Files can only be used in a 1:1 chat with VIRA. Tell the user to send the file there."}
    await _settled(activity)
    listed = await asyncio.to_thread(files, activity)
    if not listed:
        return {"error": "The user hasn't sent a file in this chat (or not recently enough to keep). Ask them to attach it with "
                         "the paperclip; their request then continues automatically. Don't say a file was uploaded earlier."}
    f = _pick(listed, " ".join(str(tool_call.get(k) or "") for k in ("file", "question")))
    if f is None:
        return {"error": "The files in this chat can't be read (pictures or unsupported types). Ask for an Excel, CSV, Word, "
                         "PowerPoint, PDF or text file."}
    try:
        text, tables = await _read(f)
    except Exception as ex:
        print(f"[Chat files] Reading {f['Name']} failed: {type(ex).__name__}: {ex}")
        import file_unlock                    # the chat keeps a password-protected file locked
        if await asyncio.to_thread(file_unlock.is_locked, f["Name"], await asyncio.to_thread(f["path"].read_bytes)):
            return {"error": f"{f['Name']} is password-protected. Ask the user to attach it again with their question: "
                             "VIRA will then ask for the password and answer."}
        return {"error": f"I couldn't read {f['Name']}. Ask the user to check it opens and send it again."}
    person = str(tool_call.get("person") or "").strip() or None
    others = [x["Name"] for x in listed if x["Id"] != f["Id"]]
    if f["Name"].lower().endswith(SHEET_EXT) and tables:
        data = await asyncio.to_thread(analyse_sheet, tables, person)
        return {"file": f["Name"], "other_files_in_chat": others, "result": _fit(data),
                "how_to_answer": "The rows and counts were taken from the file by code and are exact: use them as they are and "
                                 "never recount the cells yourself. Explain what the values mean when the sheet shows it (e.g. a "
                                 "legend such as P = present, A = absent); if it doesn't, say which value means what is not stated "
                                 "and give the counts per value. If several different people match, show each one briefly (name, "
                                 "department or ID if shown, their counts) and ask which one they meant. If no row matches, say so "
                                 "and mention the closest names. Name the file and sheet you used."}
    return {"file": f["Name"], "other_files_in_chat": others, "text": text[:MAX_RESULT_CHARS],
            "cut": len(text) > MAX_RESULT_CHARS,
            "how_to_answer": "Answer only from this text; copy names, figures and dates exactly; say so if it isn't in the file."}


def forget(activity):
    """Removes the files of this chat (e.g. memory cleared)."""
    k = _key(activity)
    rows = _db("SELECT Id FROM ChatFiles WHERE ConversationKey = ?", (k,), True)
    for r in rows:
        shutil.rmtree(ROOT / r["Id"], ignore_errors=True)
        _read_cache.pop(r["Id"], None)
    _db("DELETE FROM ChatFiles WHERE ConversationKey = ?", (k,))


# ---------------------------------------------------------------- timesheets loaded by data_questions.py

TIMESHEET_PROMPT = """You answer a question about a timesheet or attendance sheet (one row per person, one column per day).
The rows and counts below were taken from the file by code and are exact: use them as they are, never recount cells and
never invent figures. Explain the values with the sheet's legend when it shows one (sheet_notes_and_legend, e.g. P = present,
A = absent, L = leave); if it doesn't, give the counts per value and say the meaning isn't stated. Blank day cells are usually
weekends or days off: say so only if the sheet's legend says it, otherwise call them "blank".
If several different people match the name asked about, give each one briefly (name, staff ID or department when shown,
their counts) and ask which one was meant. If nobody matches, say so and mention the closest names.
Start with the direct answer in one line, then short supporting bullets. Use markdown, no wide tables.

{earlier}QUESTION: {question}

DATA FROM {file}:
{data}"""
_STOP = {"the", "and", "for", "with", "how", "many", "much", "what", "who", "whom", "days", "day", "was", "were", "did", "does",
         "this", "that", "sheet", "file", "excel", "attendance", "analyse", "analyze", "check", "show", "tell", "give", "about",
         "absent", "present", "leave", "most", "least", "his", "her", "their", "month", "november", "please", "staff", "from",
         "uploaded", "previously", "previous", "use", "timesheet", "absences", "absence", "late", "off", "sick", "count", "total"}


def _tables_from_data(found):
    """dashboard_data.Data (column-wise) -> ppt_module.Table rows, for the timesheet reading."""
    import ppt_module as pm
    out = []
    for d in found:
        header = [c.name for c in d.columns]
        values = [c.values for c in d.columns]
        rows = [["" if v is None else (f"{v:g}" if isinstance(v, float) else str(v)) for v in row] for row in zip(*values)]
        out.append(pm.Table(d.name, header, rows))
    return out


def is_timesheet(found) -> bool:
    return any(len(_day_columns([c.name for c in d.columns])) >= 5 for d in found or [])


def _person_in(question, tables):
    """The words of the question that name people in the sheet (any order), or None."""
    wanted = {w for w in _norm(question).split() if len(w) >= 3 and w not in _STOP}
    if not wanted:
        return None
    best = set()
    for t in tables:
        days = set(_day_columns(t.header))
        for row in t.rows:
            words = set(_norm(" ".join(str(v) for i, v in enumerate(row) if i not in days)).split())
            hit = wanted & words
            if len(hit) > len(best):
                best = hit
    return " ".join(sorted(best, key=lambda w: _norm(question).split().index(w))) if best else None


async def answer_timesheet(question, found, earlier=(), file_name="the file"):
    """data_questions.py: the answer to a question about a timesheet, or None when it couldn't be prepared."""
    tables = [t for t in _tables_from_data(found) if len(_day_columns(t.header)) >= 5]
    if not tables:
        return None
    person = _person_in(question, tables)
    data = await asyncio.to_thread(analyse_sheet, tables, person)
    before = "".join(f"EARLIER QUESTION: {q}\n" for q in list(earlier)[-3:])
    try:
        from llm import call_gemini_chat
        reply = await call_gemini_chat([{"role": "user", "content": TIMESHEET_PROMPT.format(
            earlier=before + ("\n" if before else ""), question=question, file=file_name, data=_fit(data))}], purpose="chat_files")
    except Exception as ex:
        print(f"[Chat files] Timesheet answer failed: {type(ex).__name__}: {ex}")
        return None
    reply = (reply or "").strip()
    return reply if reply and not reply.lower().startswith("error") else None
