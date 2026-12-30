"""Files attached to emails VIRA sends (the send_email tool's "attachments").

Where the files come from (only the person's own files):
- files they sent in this chat with VIRA (chat_files: kept CHAT_FILES_HOURS),
- their "My documents" in VIRA Web: files they attached in the web chat and files VIRA made for them (documents_module).

The AI names the files ("Employee Timesheet and Attendance Overview (1).pdf", or "the timesheet PDF"); find() matches them
to one file each, or says what is missing / which names fit several files, so nothing is attached by guesswork.

Too big (prepare()): files are compressed first (compress_module); what still doesn't fit is put in the sender's
OneDrive and shared with the recipients only, with the links in the email (share_links()). send_email asks the person
before it sends links instead of attachments.

Sending (send()):
- files up to INLINE_TOTAL together go inside the one sendMail request. This needs only the Mail.Send permission VIRA's
  app already has.
- bigger ones: the email is saved as a draft, the files are added to it (over 3 MB in pieces with an upload session, as
  Microsoft requires), then the draft is sent; when anything fails the draft is deleted. This needs Mail.ReadWrite
  (application) for VIRA's app: without it Microsoft answers 403 and the person is told the files are too big for now.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
from pathlib import Path

MAX_TOTAL = int(os.getenv("MAIL_ATTACH_MAX_MB", "25")) * 1024 * 1024    # all files of one email together
MAX_FILES = 10
INLINE_TOTAL = int(2.8 * 1024 * 1024)            # sendMail takes at most 4 MB in all; files grow by a third as base64
INLINE_LIMIT = 3 * 1024 * 1024                    # Microsoft: bigger files go through an upload session
CHUNK = 320 * 1024 * 12                           # 3.75 MB, a multiple of 320 KB as the upload session asks
GRAPH = "https://graph.microsoft.com/v1.0"


def _norm(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def available(activity) -> list:
    """The person's files VIRA can attach, newest first: [{name, path, size, where}]."""
    import chat_files
    out, seen = [], set()
    try:
        for f in chat_files.files(activity):
            out.append({"name": f["Name"], "path": Path(f["path"]), "size": f["Size"], "where": "sent in this chat"})
    except Exception as ex:
        print(f"[Mail attachments] Chat files: {type(ex).__name__}: {ex}")
    oid = chat_files._owner(activity)
    if oid:
        try:
            import documents_module as dm
            for d in dm._list_documents(oid):
                if d.get("kind") == "flipbook":
                    continue
                folder, meta = dm._find(d["id"])
                if folder and meta.get("oid") == oid:
                    out.append({"name": meta["name"], "path": folder / meta["name"], "size": d.get("size") or 0,
                                "where": "in My documents"})
        except Exception as ex:
            print(f"[Mail attachments] My documents: {type(ex).__name__}: {ex}")
    unique = []
    for f in out:                                  # the same file in both places: listed once
        key = (f["name"].lower(), f["size"])
        if key not in seen and f["path"].is_file():
            seen.add(key)
            unique.append(f)
    return unique


def _match(files: list, wanted: str) -> list:
    """The files that fit one name the AI gave: the exact name, else the closest ones."""
    w = str(wanted or "").strip().lower()
    exact = [f for f in files if f["name"].lower() == w or Path(f["name"]).stem.lower() == w]
    if exact:
        return exact[:1]
    words = set(_norm(wanted).split()) - {"the", "a", "my", "file", "document", "attachment", "attached", "uploaded", "copy"}
    if not words:
        return []
    ext_words = {"pdf", "docx", "doc", "xlsx", "xls", "csv", "pptx", "ppt", "png", "jpg", "jpeg", "txt", "zip"}
    scored = []
    for f in files:
        have = set(_norm(f["name"]).split())
        hit = len(words & have)
        if hit and not ((words & ext_words) - have):  # "the timesheet pdf" never picks the Excel
            scored.append((hit, f))
    if not scored:
        return []
    best = max(h for h, _ in scored)
    return [f for h, f in scored if h == best]


def find(activity, names) -> tuple[list, list]:
    """(files to attach, problems). names: a list (or one string) of file names as the AI gave them."""
    if isinstance(names, str):
        names = [n for n in re.split(r"[;\n]", names) if n.strip()]
    names = [str(n).strip() for n in names or [] if str(n or "").strip()][:MAX_FILES + 1]
    if not names:
        return [], []
    if len(names) > MAX_FILES:
        return [], [f"at most {MAX_FILES} files can be attached to one email"]
    files = available(activity)
    if not files:
        return [], ["there are no files to attach: the user hasn't sent any in this chat (VIRA keeps them for a day) and has "
                    "none in My documents"]
    chosen, problems = [], []
    for n in names:
        found = _match(files, n)
        if not found:
            problems.append(f"no file matches '{n}'")
        elif len(found) > 1:
            problems.append(f"'{n}' fits several files: " + "; ".join(f["name"] for f in found[:5]))
        elif found[0] not in chosen:
            chosen.append(found[0])
    return chosen, problems


def names_list(activity) -> list:
    return [f"{f['name']} ({f['where']})" for f in available(activity)[:15]]


class NeedsPermission(RuntimeError):
    pass


def _size(f: dict) -> int:
    return len(f["data"]) if "data" in f else f["path"].stat().st_size


async def _bytes(f: dict) -> bytes:
    return f["data"] if "data" in f else await asyncio.to_thread(f["path"].read_bytes)


def can_draft(token: str) -> bool:
    """VIRA's app may make drafts (Mail.ReadWrite): then attachments up to MAX_TOTAL can go in the email itself."""
    try:
        import json
        part = token.split(".")[1]
        roles = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("roles", [])
        return "Mail.ReadWrite" in roles
    except Exception:
        return False


async def prepare(files: list, room: int) -> dict:
    """How the files go with the email: {attach: [...], link: [...], notes: [...]}. Within room they're attached as they
    are; otherwise each is compressed (compress_module, smart and readable); what still doesn't fit goes as a OneDrive
    link, biggest first."""
    notes = []
    if sum(_size(f) for f in files) > room:
        import compress_module
        out = []
        for f in files:
            r = await compress_module.compress_path(f["path"], f["name"])
            if r["smaller"]:
                out.append({"name": r["name"], "data": r["data"], "where": f.get("where")})
                notes.append(compress_module.summary_line(r))
            else:
                out.append(f)
        files = out
    attach, link = sorted(files, key=_size), []
    while attach and sum(_size(f) for f in attach) > room:
        link.insert(0, attach.pop())             # the biggest goes as a link
    return {"attach": attach, "link": link, "notes": notes}


async def share_links(token: str, mailbox: str, files: list, recipients: list) -> list:
    """Each file into the sender's OneDrive > VIRA > Shared by email, shared (read only, sign-in needed) with exactly the
    email's recipients, no separate invitation email. [(name, webUrl)]. Raises RuntimeError."""
    import tempfile
    import aiohttp
    from urllib.parse import quote
    from net_tls import tls_context
    import onedrive_store
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        for f in files:
            p = Path(tmp) / re.sub(r'[\\/:*?"<>|]+', "_", f["name"])
            p.write_bytes(await _bytes(f))
            try:
                item = await onedrive_store._upload(token, mailbox, f"{onedrive_store.FOLDER}/Shared by email/{p.name}", p)
            except Exception as ex:
                raise RuntimeError(f"OneDrive didn't take {f['name']}: {ex}") from ex
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                             timeout=aiohttp.ClientTimeout(total=60)) as s:
                async with s.post(f"{GRAPH}/users/{quote(mailbox)}/drive/items/{item['id']}/invite",
                                  headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                                  json={"recipients": [{"email": r} for r in recipients], "requireSignIn": True,
                                        "sendInvitation": False, "roles": ["read"]}) as r:
                    if r.status >= 400:
                        raise RuntimeError(f"OneDrive couldn't share {f['name']}: {r.status} {(await r.text())[:200]}")
            out.append((f["name"], item.get("webUrl") or ""))
    return out


async def send(token: str, mailbox: str, message: dict, files: list) -> None:
    """Sends the email with its files attached: in one request when they fit, through a draft otherwise (needs
    Mail.ReadWrite; NeedsPermission without it)."""
    if sum(_size(f) for f in files) <= INLINE_TOTAL:
        return await _send_inline(token, mailbox, message, files)
    try:
        return await send_with_files(token, mailbox, message, files)
    except RuntimeError as ex:
        if " 403" in str(ex) or "ErrorAccessDenied" in str(ex):
            raise NeedsPermission(str(ex)) from ex
        raise


async def _send_inline(token: str, mailbox: str, message: dict, files: list) -> None:
    import aiohttp
    from urllib.parse import quote
    from net_tls import tls_context
    attachments = []
    for f in files:
        attachments.append({"@odata.type": "#microsoft.graph.fileAttachment", "name": f["name"],
                            "contentBytes": base64.b64encode(await _bytes(f)).decode()})
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                     timeout=aiohttp.ClientTimeout(total=120)) as s:
        async with s.post(f"{GRAPH}/users/{quote(mailbox)}/sendMail",
                          json={"message": {**message, "attachments": attachments}, "saveToSentItems": True},
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}) as r:
            if r.status >= 400:
                raise RuntimeError(f"Microsoft 365 answered {r.status}: {(await r.text())[:300]}")


async def send_with_files(token: str, mailbox: str, message: dict, files: list) -> None:
    """Draft -> attach -> send, in the sender's mailbox. Raises RuntimeError with Microsoft's answer when a step fails."""
    import aiohttp
    from urllib.parse import quote
    from net_tls import tls_context
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    base = f"{GRAPH}/users/{quote(mailbox)}/messages"
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                     timeout=aiohttp.ClientTimeout(total=300)) as s:
        async def call(method, url, **kw):
            async with s.request(method, url, **kw) as r:
                if r.status >= 400:
                    raise RuntimeError(f"Microsoft 365 answered {r.status}: {(await r.text())[:300]}")
                return await r.json(content_type=None) if r.status not in (202, 204) else {}

        draft = await call("POST", base, json=message, headers=h)
        mid = quote(draft["id"], safe="")
        try:
            for f in files:
                data = await _bytes(f)
                if len(data) <= INLINE_LIMIT:
                    await call("POST", f"{base}/{mid}/attachments", headers=h, json={
                        "@odata.type": "#microsoft.graph.fileAttachment", "name": f["name"],
                        "contentBytes": base64.b64encode(data).decode()})
                    continue
                session = await call("POST", f"{base}/{mid}/attachments/createUploadSession", headers=h, json={
                    "AttachmentItem": {"attachmentType": "file", "name": f["name"], "size": len(data)}})
                for start in range(0, len(data), CHUNK):  # the upload link carries its own permission: no sign-in header
                    part = data[start:start + CHUNK]
                    await call("PUT", session["uploadUrl"], data=part, headers={
                        "Content-Type": "application/octet-stream", "Content-Length": str(len(part)),
                        "Content-Range": f"bytes {start}-{start + len(part) - 1}/{len(data)}"})
            await call("POST", f"{base}/{mid}/send", headers=h)
        except Exception:
            try:
                await call("DELETE", f"{base}/{mid}", headers=h)
            except Exception as ex:
                print(f"[Mail attachments] Couldn't delete the unsent draft: {ex}")
            raise
