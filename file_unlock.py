"""Password-protected files, wherever VIRA takes a file (flipbooks have their own copy of this in flipbook_module).

In a chat (Teams and VIRA Web)
1. hold(): a message carries a locked PDF, Word, Excel or PowerPoint file. VIRA keeps the message, shows the lock card
   (one password box per locked file) and stops there.
2. submit(): the card comes back. Each password is checked (MAX_TRIES tries a file). When every file is open, the
   original message is put back on the turn with the locked files swapped for unlocked copies, and the turn carries on
   as if the person had sent unlocked files: summaries, questions, validation, comparison, extraction, translation,
   compression... all work unchanged. A file whose tries run out is left out, and VIRA says so.
   The unlocked copies live in this process's memory only (KEEP_SECONDS), served to VIRA's own modules at
   /api/unlocked/<token> (this machine only). They are never written to disk, to My documents or to OneDrive; the
   locked original is the copy kept in the chat (chat_files).

Files VIRA sends back
   While a turn works on an unlocked copy, the password is held in memory (_relock) and every file VIRA makes from it
   is locked with the same password: PDF (AES-256) and Word, Excel and PowerPoint (Office encryption). Files that
   can't carry a password (pictures, CSV, ZIP...) aren't sent; VIRA says why. Teams "Save to OneDrive" cards are
   accepted in a later turn, so their password is remembered against the card for CONSENT_SECONDS; the upload code
   calls protect_upload().

Upload pages (File compressor, PR check, My documents preview)
   check_upload(): the page sends the file again with a "password" field; tries are counted per person and file.

The password is never written anywhere: not to the database, logs or disk.
"""
import asyncio
import contextvars
import hashlib
import io
import json
import secrets
import time
from pathlib import Path

LOCKABLE = (".pdf", ".docx", ".docm", ".dotx", ".doc", ".xlsx", ".xlsm", ".xls", ".pptx", ".pptm", ".ppsx", ".ppt")
RELOCKABLE = (".pdf", ".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".pptx", ".pptm", ".ppsx")
OOXML = (".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".pptx", ".pptm", ".ppsx")
MAX_TRIES = 3
ASK_SECONDS = 15 * 60                 # how long the lock card waits
KEEP_SECONDS = 60 * 60                # how long VIRA's modules can fetch an unlocked copy (like a Teams link)
CONSENT_SECONDS = 8 * 60 * 60         # a "Save to OneDrive" card made from a locked file
BLOCK_SECONDS = 15 * 60               # upload pages: after MAX_TRIES wrong passwords
MAX_CHECK_BYTES = 100 * 1024 * 1024
UNLOCK_ACTION, CANCEL_ACTION = "file_unlock", "file_unlock_cancel"
ROUTE = "/api/unlocked/"
FILE_DOWNLOAD_INFO = "application/vnd.microsoft.teams.file.download.info"
FILE_CONSENT_CARD = "application/vnd.microsoft.teams.card.file.consent"
FILE_INFO_CARD = "application/vnd.microsoft.teams.card.file.info"

_relock = contextvars.ContextVar("file_unlock_relock", default=None)
_asks = {}       # id -> the held message: {oid, conversation, text, channel_data, attachments, files, notes, expires, busy}
_copies = {}     # token -> {data, name, oid, expires}: unlocked copies for VIRA's modules
_consents = {}   # "Save to OneDrive" card context -> (password, expires)
_tries = {}      # upload pages: (oid, sha256) -> {count, until}


class WrongPassword(Exception):
    pass


class CantUnlock(Exception):
    """A message for the person: the file can't be opened here even with the right password."""


# ---------------------------------------------------------------- files

def ext_of(name) -> str:
    return Path(str(name or "")).suffix.lower()


def is_locked(name, data: bytes) -> bool:
    """True for a PDF that needs a password to open, or an encrypted Office file. Never raises."""
    ext = ext_of(name)
    if ext not in LOCKABLE or not data:
        return False
    try:
        if ext == ".pdf" or data[:5] == b"%PDF-":
            import pymupdf
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                return bool(doc.needs_pass)
        if ext in OOXML and data[:4] == b"PK\x03\x04":
            return False                      # an encrypted .docx/.xlsx/.pptx is an OLE file, not a ZIP
        import msoffcrypto
        return bool(msoffcrypto.OfficeFile(io.BytesIO(data)).is_encrypted())
    except Exception:
        return False


def unlock(name, data: bytes, password: str) -> bytes:
    """The file without its password. Raises WrongPassword, or CantUnlock with a message."""
    ext = ext_of(name)
    if not password:
        raise WrongPassword()
    if ext == ".pdf" or data[:5] == b"%PDF-":
        import pymupdf
        try:
            doc = pymupdf.open(stream=data, filetype="pdf")
        except Exception as ex:
            raise CantUnlock(f"{name} couldn't be opened. It may be damaged.") from ex
        with doc:
            if doc.needs_pass and not doc.authenticate(password):
                raise WrongPassword()
            return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_NONE, garbage=1)
    import msoffcrypto
    from msoffcrypto.exceptions import InvalidKeyError
    try:
        office = msoffcrypto.OfficeFile(io.BytesIO(data))
        office.load_key(password=password)
        out = io.BytesIO()
        office.decrypt(out)
    except InvalidKeyError as ex:
        raise WrongPassword() from ex
    except Exception as ex:
        if "password" in str(ex).lower() or "key" in str(ex).lower():
            raise WrongPassword() from ex
        raise CantUnlock(f"{name} uses a kind of protection VIRA can't open. Please save a copy without the password "
                         "(or as a newer .docx, .xlsx, .pptx or PDF file) and send that.") from ex
    return out.getvalue()


def lock(name, data: bytes, password: str):
    """The file with this password, or None when this kind of file can't carry one. Already locked: unchanged."""
    ext = ext_of(name)
    if ext not in RELOCKABLE or not password:
        return None
    if is_locked(name, data):
        return data
    if ext == ".pdf":
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw=password,
                               garbage=1, deflate=True)
    from msoffcrypto.format.ooxml import OOXMLFile
    out = io.BytesIO()
    OOXMLFile(io.BytesIO(data)).encrypt(password, out)
    return out.getvalue()


# ---------------------------------------------------------------- unlocked copies (memory only)

def _purge():
    now = time.time()
    for store in (_asks, _copies, _tries):
        for key in [k for k, v in store.items() if (v.get("expires") or v.get("until") or 0) < now]:
            store.pop(key, None)
    for key in [k for k, v in _consents.items() if v[1] < now]:
        _consents.pop(key, None)


def _internal() -> str:
    import webchat_module
    return webchat_module.INTERNAL


def keep_copy(name: str, data: bytes, oid: str) -> str:
    token = secrets.token_urlsafe(24)
    _copies[token] = {"data": data, "name": name, "oid": oid, "expires": time.time() + KEEP_SECONDS}
    return token


def is_unlocked_copy(attachment) -> bool:
    content = _get(attachment, "content") or {}
    return isinstance(content, dict) and str(content.get("downloadUrl") or "").startswith(_internal() + ROUTE)


async def serve_copy(request):
    from aiohttp import web
    import webchat_module
    copy = _copies.get(request.match_info["token"])
    if not webchat_module._loopback(request) or not copy or copy["expires"] < time.time():
        raise web.HTTPNotFound()
    return web.Response(body=copy["data"], content_type="application/octet-stream",
                        headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- chat: holding a message with locked files

def _get(obj, key):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _oid(activity) -> str:
    return (getattr(getattr(activity, "from_property", None), "aad_object_id", None) or "").lower()


def _conversation(activity) -> str:
    return getattr(getattr(activity, "conversation", None), "id", None) or ""


async def _fetch(attachment, peek: bool = False) -> bytes:
    """The attached file (or, with peek, its first bytes). Raises on anything unexpected."""
    import aiohttp
    from ld_module import trusted_file_url
    content = _get(attachment, "content") or {}
    url = content.get("downloadUrl") if isinstance(content, dict) else None
    if not trusted_file_url(url):
        raise ValueError("Unexpected file location")
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status}")
            if peek:
                return await resp.content.read(8)
            data = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                data += chunk
                if len(data) > MAX_CHECK_BYTES:
                    raise ValueError("too large to check")
            return bytes(data)


async def _locked_bytes(attachment):
    """The file's bytes when it is locked, else None. Office files are only fetched in full when they look locked."""
    name = _get(attachment, "name") or ""
    ext = ext_of(name)
    if ext not in LOCKABLE:
        return None
    try:
        if ext in OOXML and (await _fetch(attachment, peek=True))[:4] == b"PK\x03\x04":
            return None
        data = await _fetch(attachment)
    except Exception as ex:
        print(f"[File unlock] Couldn't check {name}: {type(ex).__name__}: {ex}")
        return None
    return data if await asyncio.to_thread(is_locked, name, data) else None


def _skip(activity) -> bool:
    """Messages that keep the locked file as it is: flipbooks (their own password step), and emailing the file."""
    text = (getattr(activity, "text", None) or "").strip()
    try:
        import flipbook_module
        if flipbook_module.mentions_flipbook(text) or \
                (not text and flipbook_module._awaiting_file.get(_conversation(activity), 0) > time.time()):
            return True
    except Exception:
        pass
    try:
        import chat_files
        if chat_files.wants_email(activity):
            return True
    except Exception:
        pass
    return False


async def hold(context) -> bool:
    """A message with locked files: keep it, ask for the passwords. True when this turn was handled here."""
    from ld_module import _is_personal_chat
    activity = context.activity
    attachments = list(activity.attachments or [])
    files = [(i, a) for i, a in enumerate(attachments) if _get(a, "content_type") == FILE_DOWNLOAD_INFO
             and ext_of(_get(a, "name")) in LOCKABLE and not is_unlocked_copy(a)]
    if not files or not _is_personal_chat(activity) or not _oid(activity) or _skip(activity):
        return False
    found = await asyncio.gather(*(_locked_bytes(a) for _, a in files))
    locked = [{"index": i, "name": _get(a, "name") or "file", "data": data, "tries": 0, "wrong": False}
              for (i, a), data in zip(files, found) if data]
    if not locked:
        return False
    _purge()
    try:
        import chat_files
        chat_files.remember(activity)        # the chat keeps the locked original ("email it to ...", later questions)
    except Exception as ex:
        print(f"[File unlock] Couldn't keep the chat's copy: {type(ex).__name__}: {ex}")
    ask_id = secrets.token_urlsafe(18)
    _asks[ask_id] = {"oid": _oid(activity), "conversation": _conversation(activity),
                     "text": getattr(activity, "text", None), "channel_data": getattr(activity, "channel_data", None),
                     "attachments": attachments, "files": locked, "locked": {f["index"] for f in locked}, "open": {}, "notes": [], "busy": False,
                     "expires": time.time() + ASK_SECONDS}
    await context.send_activity(_card_message(ask_id, locked))
    return True


async def submit(context) -> bool:
    """The lock card came back. True when the turn ends here; False when the original message is back on the turn
    (with unlocked copies) and should carry on through VIRA as usual."""
    activity = context.activity
    value = activity.value if isinstance(getattr(activity, "value", None), dict) else {}
    if value.get("action") not in (UNLOCK_ACTION, CANCEL_ACTION):
        return False
    _purge()
    ask = _asks.get(str(value.get("ask") or ""))
    if not ask or ask["oid"] != _oid(activity) or ask["conversation"] != _conversation(activity):
        await context.send_activity("This password request has expired. Please send the file again.")
        return True
    if value.get("action") == CANCEL_ACTION:
        _asks.pop(value["ask"], None)
        await context.send_activity("Okay, I've left " + _names(ask["files"]) + " locked and stopped there.")
        return True
    if ask["busy"]:
        await context.send_activity("I'm still checking the passwords you sent. Please wait a moment.")
        return True
    ask["busy"] = True
    try:
        waiting = []
        for f in ask["files"]:
            password = str(value.get(f"pw_{f['index']}") or "")
            if not password:
                f["wrong"] = False
                waiting.append(f)
                continue
            f["tries"] += 1
            try:
                data = await asyncio.to_thread(unlock, f["name"], f["data"], password)
            except WrongPassword:
                if f["tries"] >= MAX_TRIES:
                    ask["notes"].append(f"{f['name']}: the password was wrong {MAX_TRIES} times, so I left it out.")
                else:
                    f["wrong"] = True
                    waiting.append(f)
                continue
            except CantUnlock as ex:
                ask["notes"].append(str(ex))
                continue
            ask["open"][f["index"]] = (f["name"], data, password)
        ask["files"] = waiting
        if waiting:
            await context.send_activity(_card_message(value["ask"], waiting))
            return True
        _asks.pop(value["ask"], None)
        if not ask["open"]:
            await context.send_activity(" ".join(ask["notes"]) or "I couldn't open the files.")
            return True
        _restore(activity, ask)
        if ask["notes"]:
            await context.send_activity(" ".join(ask["notes"]))
        return False
    finally:
        ask["busy"] = False


def _restore(activity, ask):
    """Puts the held message back on this turn, the locked files swapped for unlocked copies."""
    from microsoft_agents.activity import Attachment
    attachments, password = [], None
    for i, a in enumerate(ask["attachments"]):
        if i in ask["open"]:
            name, data, pw = ask["open"][i]
            password = password or pw
            token = keep_copy(name, data, ask["oid"])
            attachments.append(Attachment(content_type=FILE_DOWNLOAD_INFO, name=name, content={
                "downloadUrl": _internal() + ROUTE + token, "uniqueId": token, "fileType": ext_of(name).lstrip("."),
                "fileSize": len(data)}))
        elif i in ask["locked"]:
            continue                          # left out: wrong password too often, or can't be opened here
        else:
            attachments.append(a)
    activity.text = ask["text"]
    activity.value = None
    activity.attachments = attachments
    if ask.get("channel_data") is not None:
        activity.channel_data = ask["channel_data"]
    _relock.set(password)


def _names(files) -> str:
    names = [f["name"] for f in files]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _card_message(ask_id, files):
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment
    many = len(files) > 1
    body = [{"type": "Container", "style": "accent", "bleed": True, "items": [{"type": "ColumnSet", "columns": [
        {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
         "items": [{"type": "TextBlock", "text": "🔒", "size": "ExtraLarge"}]},
        {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center", "items": [
            {"type": "TextBlock", "wrap": True, "weight": "Bolder", "size": "Large",
             "text": "These files are password-protected" if many else "This file is password-protected"},
            {"type": "TextBlock", "wrap": True, "isSubtle": True, "spacing": "None",
             "text": "Enter the passwords to continue" if many else "Enter the password to continue"}]}]}]}]
    for f in files:
        body.append({"type": "TextBlock", "text": f["name"], "weight": "Bolder", "wrap": True, "spacing": "Medium",
                     "id": f"keep_name_{f['index']}"})
        if f.get("wrong"):
            left = MAX_TRIES - f["tries"]
            body.append({"type": "TextBlock", "wrap": True, "color": "Attention", "weight": "Bolder", "spacing": "Small",
                         "text": f"That password is incorrect. {left} tr{'y' if left == 1 else 'ies'} left."})
        body.append({"type": "Input.Text", "id": f"pw_{f['index']}", "style": "Password", "placeholder": "Password",
                     "spacing": "Small"})
    body.append({"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small", "spacing": "Medium",
                 "text": "🛡️ Only used to open the file this time. It isn't saved. Files VIRA makes from it get the "
                         "same password."})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body, "actions": [
                {"type": "Action.Submit", "title": "🔓 Unlock and continue", "style": "positive",
                 "data": {"action": UNLOCK_ACTION, "ask": ask_id}},
                {"type": "Action.Submit", "title": "Cancel", "associatedInputs": "none",
                 "data": {"action": CANCEL_ACTION, "ask": ask_id}}]}
    return Activity(type=ActivityTypes.message, attachments=[Attachment(
        content_type="application/vnd.microsoft.card.adaptive", content=card)])


# ---------------------------------------------------------------- files VIRA sends back

def relock_password():
    return _relock.get()


def protect_now(name, data: bytes):
    """For files made in this turn: (data, ok). Locked with the turn's password when it works on an unlocked file;
    ok is False when the file can't carry a password and must not be sent."""
    password = _relock.get()
    if not password:
        return data, True
    locked = lock(name, data, password)
    return (locked, True) if locked is not None else (data, False)


async def protect_upload(name, data: bytes, context=None):
    """For "Save to OneDrive" uploads: (data, ok). Uses the turn's password, or the one remembered for the card."""
    password = _relock.get()
    if not password and context is not None:
        value = getattr(context.activity, "value", None)
        key = _consent_key((value or {}).get("context") if isinstance(value, dict) else None)
        found = _consents.get(key) if key else None
        password = found[0] if found and found[1] > time.time() else None
    if not password:
        return data, True
    locked = await asyncio.to_thread(lock, name, data, password)
    return (locked, True) if locked is not None else (data, False)


NOT_SENT = ("I didn't send {name}: it was made from a password-protected file, and {kind} files can't have a "
            "password. Ask for a PDF, Word, Excel or PowerPoint version instead.")


def not_sent(name) -> str:
    return NOT_SENT.format(name=name, kind=(ext_of(name).lstrip(".").upper() or "these"))


def _consent_key(ctx):
    return json.dumps(ctx, sort_keys=True, default=str) if isinstance(ctx, dict) and ctx else None


async def outgoing(activities) -> None:
    """Every message VIRA sends: while working on an unlocked file, "Save to OneDrive" cards remember the password
    (the file is locked when accepted), and cards for files that can't carry a password are taken out."""
    password = _relock.get()
    if not password:
        return
    _purge()
    for activity in activities or []:
        attachments = getattr(activity, "attachments", None)
        if not attachments:
            continue
        kept, notes = [], []
        for a in attachments:
            kind, name = _get(a, "content_type"), _get(a, "name") or "file"
            if kind == FILE_CONSENT_CARD:
                if ext_of(name) not in RELOCKABLE:
                    notes.append(not_sent(name))
                    continue
                key = _consent_key((_get(a, "content") or {}).get("acceptContext"))
                if key:
                    _consents[key] = (password, time.time() + CONSENT_SECONDS)
            kept.append(a)
        if len(kept) != len(attachments):
            activity.attachments = kept
            activity.text = ((getattr(activity, "text", None) or "") + "\n\n" + " ".join(notes)).strip()


def watch(context) -> None:
    """Checks what this turn sends (see outgoing)."""
    async def hook(ctx, activities, next_send):
        try:
            await outgoing(activities)
        except Exception as ex:
            print(f"[File unlock] Couldn't check an outgoing message: {type(ex).__name__}: {ex}")
        return await next_send()
    context.on_send_activities(hook)


# ---------------------------------------------------------------- upload pages

class NeedsPassword(Exception):
    """For upload pages: answer with as_json()."""

    def __init__(self, name, wrong=False, tries_left=None, blocked=False):
        super().__init__(name)
        self.name, self.wrong, self.tries_left, self.blocked = name, wrong, tries_left, blocked

    def as_json(self) -> dict:
        if self.blocked:
            return {"error": f"The password for {self.name} was wrong {MAX_TRIES} times. Please wait 15 minutes and try "
                             "again.", "password_required": False}
        out = {"password_required": True, "name": self.name, "wrong": self.wrong}
        if self.wrong:
            out["tries_left"] = self.tries_left
            out["message"] = (f"That password is incorrect. {self.tries_left} tr"
                              f"{'y' if self.tries_left == 1 else 'ies'} left.")
        return out


def check_upload(oid: str, name: str, data: bytes, password: str = None) -> tuple:
    """For a file uploaded on a page: (bytes to work with, password or None). Raises NeedsPassword or CantUnlock."""
    if not is_locked(name, data):
        return data, None
    _purge()
    key = (oid or "", hashlib.sha256(data).hexdigest())
    state = _tries.setdefault(key, {"count": 0, "until": time.time() + BLOCK_SECONDS})
    if state["count"] >= MAX_TRIES:
        raise NeedsPassword(name, blocked=True)
    if not password:
        raise NeedsPassword(name)
    try:
        opened = unlock(name, data, password)
    except WrongPassword:
        state["count"] += 1
        state["until"] = time.time() + BLOCK_SECONDS
        if state["count"] >= MAX_TRIES:
            raise NeedsPassword(name, blocked=True)
        raise NeedsPassword(name, wrong=True, tries_left=MAX_TRIES - state["count"])
    _tries.pop(key, None)
    return opened, password


def add_routes(app) -> None:
    import ld_module
    ld_module.TRUSTED_FILE_URL_PREFIXES.append(_internal() + ROUTE)
    app.router.add_get(ROUTE + "{token}", serve_copy)
