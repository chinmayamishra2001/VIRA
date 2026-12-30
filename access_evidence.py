"""
Proof for access requests: screenshots and documents (e.g. a manager's approval), the conversation on a request, and
"send it again" instead of starting a new request.

- The requester can attach images or PDFs when they ask, while the request is waiting, or later.
- An administrator can "Ask for approval" (status needs_info): the requester is told (Teams + email) what is needed.
- A request that was rejected, or that needs more information, can be sent again with the approval attached and a
  note. It keeps its number and history; each send is a new round (Round 1, 2, ...).
- Everything is in the database: dbo.AccessRequestFiles (the files themselves), dbo.AccessRequestEvents (the timeline
  of each request), AccessRequests.Round; and every step in AccessAudit.

Files: PNG, JPEG, GIF, WebP or PDF, checked by their content (not their name), at most 5 MB each and 6 per request.
Only the requester and administrators can open them.
"""

import asyncio
import json
from pathlib import Path
from urllib.parse import quote, unquote

from aiohttp import web

import access_module as A
import web_auth

MAX_BYTES = 5 * 1024 * 1024
MAX_FILES = 6
OPEN = ("pending", "needs_info", "manager")                   # requests still being decided
RESEND = ("rejected", "needs_info")                  # requests the requester can send again
_ready = False


def _ensure() -> None:
    global _ready
    if _ready:
        return
    import access_mail
    access_mail._ensure_columns()                                  # also creates the access tables
    A._db("""
IF COL_LENGTH('dbo.AccessRequests', 'Round') IS NULL ALTER TABLE dbo.AccessRequests ADD Round INT NOT NULL CONSTRAINT DF_AccessRequests_Round DEFAULT 1;
IF OBJECT_ID('dbo.AccessRequestFiles') IS NULL
BEGIN
    CREATE TABLE dbo.AccessRequestFiles (
        FileId INT IDENTITY(1,1) PRIMARY KEY,
        RequestId INT NOT NULL,
        Round INT NOT NULL,                           -- which send of the request it came with
        FileName NVARCHAR(200) NOT NULL,
        ContentType NVARCHAR(60) NOT NULL,
        SizeBytes INT NOT NULL,
        Data VARBINARY(MAX) NOT NULL,
        UploadedBy NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AccessRequestFiles_Created DEFAULT GETDATE());
    CREATE INDEX IX_AccessRequestFiles_Request ON dbo.AccessRequestFiles (RequestId);
END
IF OBJECT_ID('dbo.AccessRequestEvents') IS NULL
BEGIN
    CREATE TABLE dbo.AccessRequestEvents (            -- the timeline of a request
        EventId INT IDENTITY(1,1) PRIMARY KEY,
        RequestId INT NOT NULL,
        At DATETIME NOT NULL CONSTRAINT DF_AccessRequestEvents_At DEFAULT GETDATE(),
        Kind NVARCHAR(20) NOT NULL,                   -- submitted | files | info | rejected | approved | resubmitted | cancelled
        Actor NVARCHAR(200) NULL,                     -- email
        ActorName NVARCHAR(200) NULL,
        Note NVARCHAR(1000) NULL);
    CREATE INDEX IX_AccessRequestEvents_Request ON dbo.AccessRequestEvents (RequestId, EventId);
END""")
    _ready = True


def event(rid: int, kind: str, actor: str, actor_name: str = None, note: str = None) -> None:
    _ensure()
    A._db("INSERT INTO dbo.AccessRequestEvents (RequestId, Kind, Actor, ActorName, Note) VALUES (?, ?, ?, ?, ?)",
          (rid, kind, actor, actor_name, (note or None) and note[:1000]))


def details(request_ids: list) -> dict:
    """{request id: {"files": [...], "events": [...]}} for the admin page and My access."""
    _ensure()
    out = {rid: {"files": [], "events": []} for rid in request_ids}
    if not request_ids:
        return out
    marks = ",".join("?" * len(request_ids))
    for f in A._db(f"""SELECT FileId, RequestId, Round, FileName, ContentType, SizeBytes, UploadedBy, CreatedDate FROM dbo.AccessRequestFiles
                       WHERE RequestId IN ({marks}) ORDER BY FileId""", tuple(request_ids), fetch=True):
        out[f["RequestId"]]["files"].append({"id": f["FileId"], "round": f["Round"], "name": f["FileName"], "type": f["ContentType"],
                                             "size": f["SizeBytes"], "at": A._iso(f["CreatedDate"]),
                                             "url": f"/api/access/requests/{f['RequestId']}/files/{f['FileId']}"})
    for e in A._db(f"SELECT * FROM dbo.AccessRequestEvents WHERE RequestId IN ({marks}) ORDER BY EventId", tuple(request_ids), fetch=True):
        out[e["RequestId"]]["events"].append({"kind": e["Kind"], "at": A._iso(e["At"]), "by": e["ActorName"] or e["Actor"], "note": e["Note"]})
    return out


def _kind(data: bytes):
    """The real type of a file, from its first bytes; None if it isn't an allowed image or PDF."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


async def _read_files(request) -> tuple:
    """(fields, files) from a multipart form. files: [(name, type, bytes)]. Raises 400/413 with a message."""
    fields, files = {}, []
    reader = await request.multipart()
    while (part := await reader.next()) is not None:
        if part.name == "file" and part.filename:
            name = Path(unquote(part.filename)).name[:200] or "file"
            data = bytearray()
            while chunk := await part.read_chunk(256 * 1024):
                data += chunk
                if len(data) > MAX_BYTES:
                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_BYTES, actual_size=len(data),
                                                        text=json.dumps({"error": f"{name} is larger than 5 MB."}), content_type="application/json")
            kind = _kind(bytes(data[:16]))
            if not kind:
                raise web.HTTPBadRequest(text=json.dumps({"error": f"{name} isn't a picture or PDF. Attach a screenshot (PNG, JPG) or a PDF."}),
                                         content_type="application/json")
            import file_unlock                # the administrators must be able to open it
            if kind == "application/pdf" and await asyncio.to_thread(file_unlock.is_locked, name, bytes(data)):
                raise web.HTTPBadRequest(text=json.dumps({"error": f"{name} is password-protected, so the administrators "
                                                          "couldn't open it. Attach a copy without the password, or a screenshot."}),
                                         content_type="application/json")
            files.append((name, kind, bytes(data)))
            if len(files) > MAX_FILES:
                raise web.HTTPBadRequest(text=json.dumps({"error": f"Attach at most {MAX_FILES} files."}), content_type="application/json")
        elif part.name:
            fields[part.name] = (await part.text())[:2000]
    return fields, files


def _save_files(rid: int, round_no: int, files: list, who: str) -> None:
    for name, kind, data in files:
        A._db("""INSERT INTO dbo.AccessRequestFiles (RequestId, Round, FileName, ContentType, SizeBytes, Data, UploadedBy)
                 VALUES (?, ?, ?, ?, ?, ?, ?)""", (rid, round_no, name, kind, len(data), data, who))


def _own(rid: int, oid: str):
    rows = A._db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ? AND UserObjectId = ?", (rid, oid), fetch=True)
    return rows[0] if rows else None


def _origin(request) -> None:
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()


# ---------------------------------------------------------------- the requester

async def api_add_files(request):
    """Attach files to your own request while it is waiting (or needs more information)."""
    _origin(request)
    user = A._admin_user(request)
    rid = int(request.match_info["id"])
    fields, files = await _read_files(request)
    if not files:
        return web.json_response({"error": "Choose a file to attach."}, status=400)

    def run():
        _ensure()
        r = _own(rid, user["oid"])
        if not r:
            return "missing"
        if r["Status"] not in OPEN:
            return "closed"
        have = A._db("SELECT COUNT(*) AS n FROM dbo.AccessRequestFiles WHERE RequestId = ?", (rid,), fetch=True)[0]["n"]
        if have + len(files) > MAX_FILES:
            return "full"
        _save_files(rid, r["Round"], files, user.get("email"))
        event(rid, "files", user.get("email"), user.get("name"), ", ".join(f[0] for f in files))
        A._audit(user.get("email"), "request.files", f"{A.label(r['ModuleKey'])}: {len(files)} file(s) attached to request #{rid}")
        return r
    r = await asyncio.to_thread(run)
    if r == "missing":
        raise web.HTTPNotFound()
    if r == "closed":
        return web.json_response({"error": "This request has already been decided. Send it again to add files."}, status=409)
    if r == "full":
        return web.json_response({"error": f"A request can have at most {MAX_FILES} files."}, status=400)
    return web.json_response({"ok": True})


async def api_resubmit(request):
    """Send a rejected request (or one that needs more information) again, with the approval attached and a note."""
    _origin(request)
    user = A._admin_user(request)
    rid = int(request.match_info["id"])
    fields, files = await _read_files(request)
    note = (fields.get("note") or "").strip()[:1000]
    if not files and len(note) < 5:
        return web.json_response({"error": "Attach the approval, or tell your administrator what changed."}, status=400)
    try:
        until = A._until(fields.get("until")) if fields.get("until") else None
    except web.HTTPBadRequest as ex:
        return web.json_response(json.loads(ex.text), status=400)
    mine = await asyncio.to_thread(lambda: (_ensure(), _own(rid, user["oid"]))[1])
    if not mine:
        raise web.HTTPNotFound()                                  # only the person who asked can send it again
    if await A.can(user["oid"], mine["ModuleKey"]):
        return web.json_response({"error": "You already have access to this."}, status=409)
    import access_manager
    manager = await access_manager.find_manager(user["oid"]) if mine["ModuleKey"] in await asyncio.to_thread(A.needs_approval) else None

    def run():
        _ensure()
        r = _own(rid, user["oid"])
        if not r:
            return None
        if r["Status"] not in RESEND:
            return "state"
        have = A._db("SELECT COUNT(*) AS n FROM dbo.AccessRequestFiles WHERE RequestId = ?", (rid,), fetch=True)[0]["n"]
        if have + len(files) > MAX_FILES:
            return "full"
        if A._db("SELECT 1 AS x FROM dbo.AccessRequests WHERE UserObjectId = ? AND ModuleKey = ? AND Status IN ('pending','needs_info','manager') AND RequestId <> ?",
                 (user["oid"], r["ModuleKey"], rid), fetch=True):
            return "dup"
        round_no = r["Round"] + 1
        _save_files(rid, round_no, files, user.get("email"))
        access_manager._ensure()
        A._db("""UPDATE dbo.AccessRequests SET Status = ?, Round = ?, RequestedUntil = COALESCE(?, RequestedUntil),
                 DecidedBy = NULL, DecidedDate = NULL, GrantedUntil = NULL, EmailedAt = NULL, EmailStatus = NULL,
                 ManagerOid = ?, ManagerEmail = ?, ManagerName = ? WHERE RequestId = ?""",
              ("manager" if manager else "pending", round_no, until,
               *((manager["oid"], manager["email"], manager["name"]) if manager else (None, None, None)), rid))
        event(rid, "resubmitted", user.get("email"), user.get("name"),
              (note + (" · " if note and files else "") + (f"Attached: {', '.join(f[0] for f in files)}" if files else "")) or None)
        A._audit(user.get("email"), "request.resubmitted", f"{A.label(r['ModuleKey'])} (request #{rid}, round {round_no})"
                 + (f": {note}" if note else "") + (f" [{len(files)} file(s)]" if files else ""))
        r.update(Round=round_no)
        return r, A._admin_emails()
    done = await asyncio.to_thread(run)
    if done is None:
        raise web.HTTPNotFound()
    if done == "state":
        return web.json_response({"error": "This request is already waiting for a decision."}, status=409)
    if done == "full":
        return web.json_response({"error": f"A request can have at most {MAX_FILES} files."}, status=400)
    if done == "dup":
        return web.json_response({"error": "You already have another request for this waiting."}, status=409)
    r, admins = done
    A._forget()
    if manager:                                                   # back to their manager (email, you copied, and Teams)
        emailed = await access_manager.hand_over(rid, manager)
        return web.json_response({"ok": True, "round": r["Round"], "manager": manager["name"], "email": emailed})
    who = r["UserName"] or user.get("name") or "Someone"
    for email in admins:
        A._notify(email, f"🔁 {who} sent their request for {A.label(r['ModuleKey'])} again"
                         + (f" with {len(files)} attachment{'s' if len(files) != 1 else ''} (e.g. their manager's approval)" if files else "")
                         + (f". Note: {note}" if note else ".") + f"\n\nReview it: {web_auth.public_url()}/admin/access#requests")
    return web.json_response({"ok": True, "round": r["Round"], "manager": None})


# ---------------------------------------------------------------- administrators

async def api_ask_info(request):
    """Ask the requester for something (usually their manager's approval) before deciding."""
    user = await A._require_admin(request)
    rid = int(request.match_info["id"])
    body = await request.json()
    note = str(body.get("note") or "").strip()[:400]
    if len(note) < 5:
        return web.json_response({"error": "Say what they need to send, e.g. a screenshot of their manager's approval."}, status=400)

    def run():
        _ensure()
        rows = A._db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ? AND Status = 'pending'", (rid,), fetch=True)
        if not rows:
            return None
        A._db("UPDATE dbo.AccessRequests SET Status = 'needs_info', DecidedBy = ?, DecidedDate = GETDATE(), DecisionNote = ? WHERE RequestId = ?",
              (user.get("email"), note, rid))
        event(rid, "info", user.get("email"), user.get("name"), note)
        A._audit(user.get("email"), "request.info", f"{A.label(rows[0]['ModuleKey'])} for {rows[0]['UserName']}: {note}")
        return rows[0]
    r = await asyncio.to_thread(run)
    if not r:
        return web.json_response({"error": "This request isn't waiting for a decision any more."}, status=409)
    if r["UserEmail"]:
        A._notify(r["UserEmail"], f"📎 Your request for {A.label(r['ModuleKey'])} in VIRA needs one more thing: {note}\n\n"
                                  f"Add it and send the request again: {web_auth.public_url()}/access?resubmit={rid}")
    emailed = None
    if body.get("email", True):
        import access_mail
        emailed = await access_mail.send_decision(r, "info", None, note, user.get("name"), user.get("email"))
    return web.json_response({"ok": True, "email": emailed})


async def api_file(request):
    """One attachment, for the requester, their manager (when the request went to them) or an administrator."""
    user = A._admin_user(request)
    rid, fid = int(request.match_info["id"]), int(request.match_info["fid"])

    def load():
        _ensure()
        import access_manager
        access_manager._ensure()
        rows = A._db("""SELECT f.FileName, f.ContentType, f.Data, r.UserObjectId, r.ManagerOid FROM dbo.AccessRequestFiles f
                        JOIN dbo.AccessRequests r ON r.RequestId = f.RequestId WHERE f.FileId = ? AND f.RequestId = ?""", (fid, rid), fetch=True)
        return rows[0] if rows else None
    f = await asyncio.to_thread(load)
    if not f:
        raise web.HTTPNotFound()
    me = user["oid"].lower()
    if f["UserObjectId"].lower() != me and (f["ManagerOid"] or "").lower() != me and not await A.can(user["oid"], "admin"):
        raise web.HTTPForbidden()
    disposition = "inline" if request.query.get("download") != "1" else "attachment"
    headers = {"Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(f['FileName'])}",
               "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}   # never kept: another person may sign in on this browser
    if f["ContentType"].startswith("image/"):                  # the browser's PDF viewer doesn't work in a sandbox; images need nothing
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
    return web.Response(body=bytes(f["Data"]), content_type=f["ContentType"], headers=headers)


def add_routes(app: web.Application) -> None:
    app.router.add_post(r"/api/web/access/requests/{id:\d+}/files", api_add_files)
    app.router.add_post(r"/api/web/access/requests/{id:\d+}/resubmit", api_resubmit)
    app.router.add_post(r"/api/admin/requests/{id:\d+}/info", api_ask_info)
    app.router.add_get(r"/api/access/requests/{id:\d+}/files/{fid:\d+}", api_file)
