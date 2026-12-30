"""My Approval page (/approvals) for the web app.

Two tabs:
- Outlook: approval mails waiting on the signed-in person (the same search as "My Approval" in chat: Inbox and the
  VIRA_Approvals folder, read and unread, mails they already answered left out). A table with Sender, Subject, Sent on
  and View; the View window shows the whole mail with Approve / Reject and a comment (required to reject). The decision
  is sent as a reply to the requester.
  "Ask for more info" (Outlook only) replies with the approver's question instead: the mail leaves the list, and the
  requester's reply comes back to it marked "Reply to your question" (see record_clarification).
- Freshservice: ticket approvals waiting on them, with the same table and window.
Filters above the table (1 day, 2 days, 5 days, 1 week, custom dates) reload it; the search box filters it as you type.

Outlook approvals are grouped by the system that sent them (Darwinbox, Epicor, SAP, Ivalua, Microsoft, or Other),
worked out from the sender and the subject.

Preloading: the web app asks for both lists as soon as it opens, and the results are kept per person for CACHE_SECONDS,
so the page opens with its tables already filled. A search already running is shared, never started twice. The refresh
button (fresh=1) searches again; a decision taken here takes the item out of the kept lists at once.

History: every decision taken on this page or on the chat cards is logged in dbo.ApprovalDecisionLog and shown on the
History tab (only the person's own decisions).
"""
import asyncio
import json
import re
import time
from types import SimpleNamespace

from aiohttp import web

import access_module
import web_auth
from bounded_cache import BoundedDict

MAX_COMMENT = 2000


# ---------------------------------------------------------------- decision log

_ready = False


def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


def _ensure_table() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.ApprovalDecisionLog') IS NULL
    CREATE TABLE dbo.ApprovalDecisionLog (
        LogId INT IDENTITY(1,1) PRIMARY KEY,
        UserEmail NVARCHAR(200) NOT NULL,
        Source NVARCHAR(20) NOT NULL,                  -- 'outlook' or 'freshservice'
        ItemId NVARCHAR(400) NULL,                     -- mail id, or ticket id/approval id
        Subject NVARCHAR(400) NULL,
        Requester NVARCHAR(200) NULL,
        Decision NVARCHAR(10) NOT NULL,                -- 'approve' or 'reject'
        Comment NVARCHAR(2000) NULL,
        Succeeded BIT NOT NULL,
        Detail NVARCHAR(400) NULL,                     -- what went wrong, when it failed
        Channel NVARCHAR(20) NULL,                     -- 'web page' or 'chat'
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_ApprovalDecisionLog_Created DEFAULT GETDATE());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_ApprovalDecisionLog_User')
    CREATE INDEX IX_ApprovalDecisionLog_User ON dbo.ApprovalDecisionLog (UserEmail, LogId DESC);
""")
    _ready = True


def log_decision(user_email, source, item_id, subject, requester, decision, comment, succeeded, detail="", channel="chat") -> None:
    """One line in the decision history. Never raises: a logging problem must not stop an approval."""
    try:
        _ensure_table()
        _db("""INSERT INTO dbo.ApprovalDecisionLog (UserEmail, Source, ItemId, Subject, Requester, Decision, Comment, Succeeded, Detail, Channel)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ((user_email or "").lower()[:200], source, (item_id or "")[:400], (subject or "")[:400], (requester or "")[:200],
             decision, (comment or "")[:MAX_COMMENT], bool(succeeded), (detail or "")[:400], channel))
    except Exception as ex:
        print(f"[Approvals page] Could not log a decision: {type(ex).__name__}: {ex}")


# ---------------------------------------------------------------- requests for more information (Outlook)
# "Ask for more info" replies to the requester with the approver's question. The mail trail then leaves the list (the
# approver answered it), and comes back when the requester replies after the question, marked as a reply to it, even
# when the reply doesn't read like an approval request. Approve or Reject closes it.

CLARIFY_DAYS = 90
_clar_ready = False


def _ensure_clarifications() -> None:
    global _clar_ready
    if _clar_ready:
        return
    _db("""
IF OBJECT_ID('dbo.ApprovalClarification') IS NULL
    CREATE TABLE dbo.ApprovalClarification (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        UserEmail NVARCHAR(200) NOT NULL,
        ConversationId NVARCHAR(400) NOT NULL,
        MessageId NVARCHAR(400) NULL,
        Subject NVARCHAR(400) NULL,
        Requester NVARCHAR(200) NULL,
        Question NVARCHAR(2000) NOT NULL,
        AskedAt DATETIME2 NOT NULL CONSTRAINT DF_ApprovalClarification_Asked DEFAULT SYSUTCDATETIME(),
        ClosedAt DATETIME2 NULL);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_ApprovalClarification_User')
    CREATE INDEX IX_ApprovalClarification_User ON dbo.ApprovalClarification (UserEmail, ClosedAt);
""")
    _clar_ready = True


def record_clarification(user_email, conversation_id, message_id, subject, requester, question) -> None:
    """Never raises: the question has already gone to the requester."""
    try:
        _ensure_clarifications()
        _db("UPDATE dbo.ApprovalClarification SET ClosedAt = SYSUTCDATETIME() WHERE UserEmail = ? AND ConversationId = ? AND ClosedAt IS NULL",
            ((user_email or "").lower()[:200], conversation_id[:400]))
        _db("""INSERT INTO dbo.ApprovalClarification (UserEmail, ConversationId, MessageId, Subject, Requester, Question)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ((user_email or "").lower()[:200], conversation_id[:400], (message_id or "")[:400], (subject or "")[:400],
             (requester or "")[:200], (question or "")[:MAX_COMMENT]))
    except Exception as ex:
        print(f"[Approvals page] Could not record a request for more information: {type(ex).__name__}: {ex}")


def close_clarification(user_email, conversation_id) -> None:
    try:
        _ensure_clarifications()
        _db("UPDATE dbo.ApprovalClarification SET ClosedAt = SYSUTCDATETIME() WHERE UserEmail = ? AND ConversationId = ? AND ClosedAt IS NULL",
            ((user_email or "").lower()[:200], (conversation_id or "")[:400]))
    except Exception as ex:
        print(f"[Approvals page] Could not close a request for more information: {type(ex).__name__}: {ex}")


def open_clarifications(user_email) -> dict:
    """{conversation id: {"question", "asked_at" (UTC, as Graph writes dates)}} still waiting, from the last CLARIFY_DAYS."""
    try:
        _ensure_clarifications()
        rows = _db(f"""SELECT ConversationId, Question, AskedAt FROM dbo.ApprovalClarification
                       WHERE UserEmail = ? AND ClosedAt IS NULL AND AskedAt > DATEADD(day, -{CLARIFY_DAYS}, SYSUTCDATETIME())
                       ORDER BY AskedAt""", ((user_email or "").lower()[:200],), fetch=True) or []
        return {r["ConversationId"]: {"question": r["Question"], "asked_at": r["AskedAt"].strftime("%Y-%m-%dT%H:%M:%SZ")} for r in rows}
    except Exception as ex:
        print(f"[Approvals page] Could not read requests for more information: {type(ex).__name__}: {ex}")
        return {}


# ---------------------------------------------------------------- approvals already decided from VIRA
# After the approver approves or rejects, the requester often answers ("thank you", "noted", a question). Such a reply,
# in the same mail trail or as "RE: <same subject>", is only listed again when it asks for a NEW decision.

def subject_key(subject: str) -> str:
    """The subject without RE: / FW: prefixes, lower case, single spaces."""
    s = (subject or "").strip()
    while True:
        cut = re.sub(r"^\s*(re|fw|fwd|aw|sv|wg|tr|rv|antw)\s*(\[\d+\])?\s*:\s*", "", s, flags=re.I)
        if cut == s:
            break
        s = cut
    return re.sub(r"\s+", " ", s).strip().lower()[:400]


_decided_ready = False


def _ensure_decided() -> None:
    global _decided_ready
    if _decided_ready:
        return
    _db("""
IF OBJECT_ID('dbo.ApprovalDecided') IS NULL
    CREATE TABLE dbo.ApprovalDecided (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        UserEmail NVARCHAR(200) NOT NULL,
        ConversationId NVARCHAR(400) NULL,
        SubjectKey NVARCHAR(400) NULL,
        Decision VARCHAR(10) NOT NULL,
        DecidedAt DATETIME2 NOT NULL CONSTRAINT DF_ApprovalDecided_At DEFAULT SYSUTCDATETIME());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_ApprovalDecided_User')
    CREATE INDEX IX_ApprovalDecided_User ON dbo.ApprovalDecided (UserEmail, DecidedAt);
""")
    _decided_ready = True


def record_decided(user_email, conversation_id, subject, decision) -> None:
    """Never raises: the decision has already gone to the requester."""
    try:
        _ensure_decided()
        _db("INSERT INTO dbo.ApprovalDecided (UserEmail, ConversationId, SubjectKey, Decision) VALUES (?, ?, ?, ?)",
            ((user_email or "").lower()[:200], (conversation_id or "")[:400] or None, subject_key(subject) or None, decision[:10]))
    except Exception as ex:
        print(f"[Approvals page] Could not record a decision: {type(ex).__name__}: {ex}")


def decided_threads(user_email) -> tuple[dict, dict]:
    """({conversation id: decided at}, {subject key: decided at}) for the last CLARIFY_DAYS (UTC, as Graph writes dates)."""
    try:
        _ensure_decided()
        rows = _db(f"""SELECT ConversationId, SubjectKey, MAX(DecidedAt) AS At FROM dbo.ApprovalDecided
                       WHERE UserEmail = ? AND DecidedAt > DATEADD(day, -{CLARIFY_DAYS}, SYSUTCDATETIME())
                       GROUP BY ConversationId, SubjectKey""", ((user_email or "").lower()[:200],), fetch=True) or []
    except Exception as ex:
        print(f"[Approvals page] Could not read decisions: {type(ex).__name__}: {ex}")
        return {}, {}
    convs, subjects = {}, {}
    for r in rows:
        at = r["At"].strftime("%Y-%m-%dT%H:%M:%SZ")
        if r["ConversationId"]:
            convs[r["ConversationId"]] = max(at, convs.get(r["ConversationId"], ""))
        if r["SubjectKey"]:
            subjects[r["SubjectKey"]] = max(at, subjects.get(r["SubjectKey"], ""))
    return convs, subjects


# ---------------------------------------------------------------- systems that send approval mails
# (key, name, pattern on the sender's address, pattern on the sender name, subject and summary); checked in this order
SYSTEMS = [
    ("darwinbox", "Darwinbox", r"darwinbox", r"darwin\s?box"),
    ("epicor", "Epicor", r"epicor", r"epicor"),
    ("sap", "SAP", r"(^|[.@_-])sap([.@_-]|$)|ariba|successfactors|concur|fiori",
     r"\bsap\b|\bariba\b|successfactors|\bfiori\b|s/?4\s?hana|\bconcur\b"),
    ("ivalua", "Ivalua", r"ivalua", r"ivalua"),
    ("microsoft", "Microsoft", r"microsoft|onmicrosoft|sharepointonline|powerapps|flow-noreply",
     r"microsoft|power\s?automate|power\s?apps|sharepoint|\bazure\b|dynamics\s?365|office\s?365|\bentra\b|approvals app"),
]


# Systems whose approval mails are VIEW-ONLY in VIRA (web page and chat): they are listed, but approved or rejected in the
# system itself, never by a reply from VIRA. APPROVAL_VIEW_ONLY in .env changes the list, e.g. "darwinbox,epicor,sap".
import os as _os
VIEW_ONLY = tuple(k for k in (_os.environ.get("APPROVAL_VIEW_ONLY") or "darwinbox,epicor").lower().replace(" ", "").split(",")
                  if k in {key for key, *_ in SYSTEMS})
NAMES = {k: n for k, n, *_ in SYSTEMS}


def view_only_text(system: str) -> str:
    name = NAMES.get(system, "the system it came from")
    return f"{name} approvals are view-only in VIRA. Open the request in {name} to approve or reject it."


def is_view_only(sender: str, sender_email: str, subject: str) -> str:
    """The system's key when a mail from it can't be decided in VIRA, else ""."""
    key = system_of(sender, sender_email, subject)
    return key if key in VIEW_ONLY else ""


def system_of(sender: str, sender_email: str, subject: str, what: str = "") -> str:
    """Which system an approval mail comes from: a SYSTEMS key, or "other"."""
    email, text = (sender_email or "").lower(), " ".join([sender or "", subject or "", what or ""]).lower()
    for key, _, by_address, _ in SYSTEMS:              # the sender's address is the surest sign
        if email and re.search(by_address, email):
            return key
    for key, _, _, by_text in SYSTEMS:
        if re.search(by_text, text):
            return key
    return "other"


# ---------------------------------------------------------------- kept results (preloading)
CACHE_SECONDS = 300
_cache = BoundedDict(500)          # (email, source, window) -> (time, payload)
_running: dict = {}        # (email, source, window) -> the search in progress


def _key(email: str, source: str, window: dict) -> tuple:
    return (email, source, tuple(sorted((k, str(v)) for k, v in window.items())))


async def _kept(request, email: str, source: str, window: dict, work):
    """The result of work() (a (status, payload) pair), shared and kept for CACHE_SECONDS. Errors are not kept."""
    key, now = _key(email, source, window), time.monotonic()
    hit = _cache.get(key)
    if hit and request.query.get("fresh") != "1" and now - hit[0] < CACHE_SECONDS:
        return 200, hit[1]
    task = _running.get(key)
    if task is None:
        task = _running[key] = asyncio.ensure_future(work())
        task.add_done_callback(lambda t, k=key: _running.pop(k, None) if _running.get(k) is t else None)
    status, payload = await asyncio.shield(task)      # a closed page doesn't stop the search: the next visit uses it
    if status == 200:
        for k in [k for k, (t, _) in _cache.items() if now - t >= CACHE_SECONDS]:
            _cache.pop(k, None)
        _cache[key] = (time.monotonic(), payload)
    return status, payload


def _forget(email: str, source: str, item_id: str) -> None:
    """A decided item leaves every kept list of this person."""
    for (e, src, _), (_, payload) in list(_cache.items()):
        if e == email and src == source:
            payload["items"] = [i for i in payload.get("items", []) if i.get("id") != item_id]


def _reply(status, payload):
    return web.json_response(payload) if status == 200 else _json_error(status, payload)


# ---------------------------------------------------------------- helpers

def _json_error(status, text):
    return web.json_response({"error": text}, status=status)


async def _user(request) -> dict:
    """The signed-in person with their mailbox address; 401/403 as JSON otherwise."""
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    oid = user["oid"].lower()
    if not await access_module.can(oid, "approvals"):
        raise web.HTTPForbidden(text=json.dumps({"error": "You don't have access to approvals."}), content_type="application/json")
    if request.method != "GET":
        import webchat_module
        if not webchat_module._same_origin(request):
            raise web.HTTPForbidden()
    email = (user.get("email") or "").lower()
    try:                                   # the mailbox address (mail), which can differ from the sign-in name
        info = await access_module.profile(oid)
        email = (info.get("email") or email).lower()
    except Exception:
        pass
    return {**user, "oid": oid, "email": email}


def _turn(email: str):
    """What the chat handlers need from a turn, for calls made by this page."""
    return SimpleNamespace(current_user_email=email, cards_to_send=[])


def _window(request) -> dict:
    q = request.query
    if q.get("start") or q.get("end"):
        return {"start_date": q.get("start", ""), "end_date": q.get("end", "")}
    return {"days": q.get("days") or 7}


# ---------------------------------------------------------------- page

async def page(request):
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await access_module.check((user.get("oid") or "").lower(), "approvals", "web page", "/approvals", user.get("name")):
        return access_module.forbidden_response("approvals")
    return web.Response(text=access_module._template("approvals.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- Outlook

async def api_outlook(request):
    user = await _user(request)
    window = _window(request)

    async def work():
        import mail_calendar
        result = await mail_calendar.handle_list_mail_approvals(_turn(user["email"]), window)
        if result.get("error"):
            return 502, result["error"]
        return 200, _outlook_payload(result, user["email"])
    return _reply(*await _kept(request, user["email"], "outlook", window, work))


def _outlook_payload(result: dict, mailbox: str) -> dict:
    items = [{"id": a["message_id"], "sender": a["from"].split(" (")[0].strip() or a["from"],
              "sender_email": a["from"].rsplit("(", 1)[-1].rstrip(")") if "(" in a["from"] else "",
              "subject": a["subject"], "sent": a["received"], "what": a.get("what_needs_approval") or "",
              "due": a.get("due") or "", "unread": a.get("unread", False), "link": a.get("link") or "",
              "clarify": a.get("clarification")}                # a reply to the approver's question: {"question", "asked_at"}
             for a in result.get("approvals", [])]
    for it in items:
        it["system"] = system_of(it["sender"], it["sender_email"], it["subject"], it["what"])
        it["view_only"] = view_only_text(it["system"]) if it["system"] in VIEW_ONLY else ""
    return {"period": result.get("period"), "items": items, "filed": result.get("filed", ""), "mailbox": mailbox,
            "systems": [{"key": k, "name": n} for k, n, _, _ in SYSTEMS] + [{"key": "other", "name": "Other"}]}


async def api_outlook_mail(request):
    """One mail in full, from the signed-in person's own mailbox."""
    user = await _user(request)
    if not request.query.get("id"):
        return _json_error(400, "Missing email id.")
    from clients import get_graph_token
    import aiohttp
    from net_tls import tls_context
    token = await get_graph_token()
    if not token:
        return _json_error(502, "Couldn't reach your mailbox. Please try again.")
    from urllib.parse import quote
    url = (f"https://graph.microsoft.com/v1.0/users/{quote(user['email'])}/messages/{quote(request.query.get('id', ''), safe='')}"
           "?$select=id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,hasAttachments,webLink")
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context())) as s:
        async with s.get(url, headers={"Authorization": f"Bearer {token}", "Prefer": 'outlook.body-content-type="html"'}, timeout=20) as r:
            if r.status == 404:
                return _json_error(404, "This email is no longer in your mailbox.")
            if r.status != 200:
                return _json_error(502, f"Couldn't open the email ({r.status}).")
            m = await r.json()
        html = (m.get("body") or {}).get("content") or ""
        files = []
        if m.get("hasAttachments") or "cid:" in html:
            files, html = await _mail_attachments(s, token, url.split("?")[0], html)
    addr = lambda x: {"name": (x.get("emailAddress") or {}).get("name", ""), "email": (x.get("emailAddress") or {}).get("address", "")}
    return web.json_response({
        "id": m.get("id"), "subject": m.get("subject") or "(No Subject)", "from": addr(m.get("from") or {}),
        "to": [addr(x) for x in m.get("toRecipients") or []], "cc": [addr(x) for x in m.get("ccRecipients") or []],
        "sent": m.get("receivedDateTime"), "attachments": bool(m.get("hasAttachments")), "files": files,
        "link": m.get("webLink") or "", "html": html, "type": (m.get("body") or {}).get("contentType") or "html"})


# Attachments: the file list goes with the mail; each file is fetched from the person's own mailbox when they open it.
# Only kinds a browser shows safely open in the tab (PDF, pictures, plain text); everything else downloads.
VIEWABLE = {"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "text/plain", "text/csv"}
MAX_INLINE_IMAGES = 4 * 1024 * 1024          # pictures inside the mail body, embedded so the sandboxed view can show them
MAX_ATTACHMENT = 40 * 1024 * 1024


def _att_kind(a: dict) -> str:
    t = (a.get("@odata.type") or "").lower()
    return "item" if "itemattachment" in t else "link" if "referenceattachment" in t else "file"


async def _mail_attachments(s, token, msg_url, html):
    """(files listed for the person, the body with its cid: pictures embedded). Never fails the mail itself."""
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with s.get(f"{msg_url}/attachments?$select=id,name,contentType,size,isInline", headers=headers, timeout=20) as r:
            listed = (await r.json()).get("value", []) if r.status == 200 else []
    except Exception as e:
        print(f"[Approvals] attachment list failed: {e}")
        return [], html
    if "cid:" in html and any(a.get("isInline") for a in listed):
        budget = MAX_INLINE_IMAGES
        for a in listed:
            if not a.get("isInline") or not (a.get("contentType") or "").startswith("image/") or (a.get("size") or 0) > budget:
                continue
            try:
                async with s.get(f"{msg_url}/attachments/{a['id']}", headers=headers, timeout=20) as r:
                    full = await r.json() if r.status == 200 else {}
            except Exception:
                continue
            cid, data = (full.get("contentId") or "").strip("<>"), full.get("contentBytes")
            if not cid or not data:
                continue
            budget -= a.get("size") or 0
            uri = f"data:{a['contentType']};base64,{data}"
            html = re.sub(rf"cid:{re.escape(cid)}(?=[\"'\s>])", lambda _: uri, html, flags=re.I)
            a["shown"] = True
    files = [{"id": a["id"], "name": a.get("name") or "Attachment", "type": a.get("contentType") or "",
              "size": a.get("size") or 0, "kind": _att_kind(a),
              "view": _att_kind(a) == "file" and (a.get("contentType") or "").split(";")[0].lower() in VIEWABLE}
             for a in listed if not (a.get("isInline") and a.get("shown"))]
    return files, html


async def api_outlook_attachment(request):
    """One attachment of a mail in the signed-in person's own mailbox: ?id=<mail id>&att=<attachment id>[&download=1]."""
    user = await _user(request)
    mid, aid = request.query.get("id", ""), request.query.get("att", "")
    if not mid or not aid:
        return _json_error(400, "Missing attachment.")
    from clients import get_graph_token
    import aiohttp
    from net_tls import tls_context
    from urllib.parse import quote
    token = await get_graph_token()
    if not token:
        return _json_error(502, "Couldn't reach your mailbox. Please try again.")
    url = (f"https://graph.microsoft.com/v1.0/users/{quote(user['email'])}/messages/{quote(mid, safe='')}"
           f"/attachments/{quote(aid, safe='')}")
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context())) as s:
        async with s.get(f"{url}?$select=id,name,contentType,size", headers=headers, timeout=20) as r:
            if r.status == 404:
                return _json_error(404, "This attachment is no longer in your mailbox.")
            if r.status != 200:
                return _json_error(502, f"Couldn't open the attachment ({r.status}).")
            meta = await r.json()
        kind = _att_kind(meta)
        if kind == "link":
            return _json_error(415, "This attachment is a link to a shared file. Open the email in Outlook to follow it.")
        if (meta.get("size") or 0) > MAX_ATTACHMENT:
            return _json_error(413, "This attachment is too large to open here. Open the email in Outlook instead.")
        async with s.get(f"{url}/$value", headers=headers, timeout=60) as r:
            if r.status != 200:
                return _json_error(502, f"Couldn't open the attachment ({r.status}).")
            data = await r.read()
    name = meta.get("name") or "attachment"
    ctype = (meta.get("contentType") or "").split(";")[0].strip().lower()
    if kind == "item":                                   # an attached email or meeting comes back as MIME
        ctype = "message/rfc822"
        if not name.lower().endswith(".eml"):
            name += ".eml"
    inline = kind == "file" and ctype in VIEWABLE and not request.query.get("download")
    safe_name = re.sub(r'[\r\n"\\]', "_", name)
    headers = {
        "Content-Type": (f"{ctype}; charset=utf-8" if ctype.startswith("text/") else ctype) if inline else "application/octet-stream",
        "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename=\"{safe_name}\"; filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"}
    if ctype != "application/pdf":                       # (a CSP stops Chrome's PDF viewer; PDFs run no page script anyway)
        headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
    return web.Response(body=data, headers=headers)


async def api_outlook_decide(request):
    user = await _user(request)
    body = await request.json()
    decision, comment = body.get("decision"), str(body.get("comment") or "").strip()[:MAX_COMMENT]
    if decision not in ("approve", "reject", "clarify"):
        return _json_error(400, "Choose Approve, Reject or Reply.")
    if decision == "reject" and not comment:
        return _json_error(400, "Please add a comment to reject.")
    if decision == "clarify" and not comment:
        return _json_error(400, "Please write what you need to know.")
    import mail_calendar
    message_id = str(body.get("id") or "")
    if not message_id:
        return _json_error(400, "Missing email id.")
    locked = await mail_calendar.mail_view_only(user["email"], message_id)   # Darwinbox / Epicor: decided in the system
    if locked:
        return _json_error(403, locked)
    error = await mail_calendar.send_mail_decision(user["email"], message_id, decision, comment, str(body.get("subject") or "")[:400],
                                                   str(body.get("requester") or "")[:200], user.get("name") or "")
    if not error:
        _forget(user["email"], "outlook", message_id)
    await asyncio.to_thread(log_decision, user["email"], "outlook", message_id, str(body.get("subject") or "")[:400],
                            str(body.get("requester") or "")[:200], decision, comment, not error, error, "web page")
    if error:
        return _json_error(502, error)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- Freshservice

async def api_freshservice(request):
    user = await _user(request)
    window = _window(request)

    async def work():
        import approvals
        result = await approvals.handle_list_pending_approvals(_turn(user["email"]), window)
        if str(result.get("error") or "").startswith("Could not find a Freshservice"):
            return 200, {"items": [], "note": "You don't have a Freshservice account, so no ticket approvals can be waiting for you."}
        if result.get("error"):
            return 502, result["error"]
        return 200, _freshservice_payload(result)
    return _reply(*await _kept(request, user["email"], "freshservice", window, work))


def _freshservice_payload(result: dict) -> dict:
    items = [{"id": f"{a.get('ticket_id')}/{a.get('id')}", "ticket_id": a.get("ticket_id"), "approval_id": a.get("id"),
              "sender": a.get("requester_name") or "", "sender_email": a.get("requester_email") or "",
              "subject": a.get("ticket_subject") or "", "sent": a.get("created_at") or "",
              "job": a.get("requester_job_title") or "", "location": a.get("requester_location") or "",
              "remarks": a.get("remarks") or "", "html": a.get("ticket_description") or ""}
             for a in result.get("approvals", [])]
    return {"period": result.get("period"), "items": items}


async def api_freshservice_decide(request):
    user = await _user(request)
    body = await request.json()
    decision, comment = body.get("decision"), str(body.get("comment") or "").strip()[:MAX_COMMENT]
    if decision not in ("approve", "reject"):
        return _json_error(400, "Choose Approve or Reject.")
    if decision == "reject" and not comment:
        return _json_error(400, "Please add a comment to reject.")
    import approvals
    result = await approvals.handle_update_ticket_approval(_turn(user["email"]), {
        "ticket_id": request.match_info["ticket"], "approval_id": request.match_info["approval"], "action": decision,
        "remarks": comment, "subject": str(body.get("subject") or "")[:400], "requester": str(body.get("requester") or "")[:200],
        "channel": "web page"})
    if result.get("error"):
        return _json_error(403 if "Access Denied" in result["error"] else 502, result["error"])
    _forget(user["email"], "freshservice", f"{request.match_info['ticket']}/{request.match_info['approval']}")
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- history

async def api_history(request):
    user = await _user(request)

    def read():
        _ensure_table()
        return _db("""SELECT TOP 500 LogId, Source, Subject, Requester, Decision, Comment, Succeeded, Detail, Channel, CreatedDate
                      FROM dbo.ApprovalDecisionLog WHERE UserEmail = ? ORDER BY LogId DESC""", (user["email"],), True)
    rows = await asyncio.to_thread(read)
    return web.json_response({"items": [{
        "id": r["LogId"], "source": r["Source"], "subject": r["Subject"], "requester": r["Requester"], "decision": r["Decision"],
        "comment": r["Comment"] or "", "ok": bool(r["Succeeded"]), "detail": r["Detail"] or "", "channel": r["Channel"] or "",
        "at": r["CreatedDate"].isoformat() if hasattr(r["CreatedDate"], "isoformat") else r["CreatedDate"]} for r in rows]})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/approvals", page)
    app.router.add_get("/api/web/approvals/outlook", api_outlook)
    app.router.add_get("/api/web/approvals/outlook/mail", api_outlook_mail)          # ?id=<mail id> (ids can hold "/")
    app.router.add_get("/api/web/approvals/outlook/attachment", api_outlook_attachment)  # ?id=<mail id>&att=<attachment id>
    app.router.add_post("/api/web/approvals/outlook/decision", api_outlook_decide)
    app.router.add_get("/api/web/approvals/freshservice", api_freshservice)
    app.router.add_post(r"/api/web/approvals/freshservice/{ticket:\d+}/{approval:\d+}/decision", api_freshservice_decide)
    app.router.add_get("/api/web/approvals/history", api_history)
