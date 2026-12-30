"""Access Request page (/access-requests) and its configuration (/admin/access-requests).

Platform access requests (InfoSec > Security Service Request > Access Management) such as LinkedIn, YouTube, Job Portal,
Media Team and HOD Access.

People (module "platform_access" in Roles and permissions):
- New request: a form (access needed, who it is for, start and expiration dates). It is checked with the same
  rules as chat (access_request_form.check), shown for review, and the ticket is raised with tickets.handle_create_ticket.
- History: every access request they raised or that was raised for them, from chat or this page, with the approval and
  ticket status (refreshed from Freshservice), filtered by status, access type, who, dates and a search.

Administrators ("admin" permission) configure the access types on /admin/access-requests: name (must be a choice of the
Freshservice "Security Access Request Type" field), the words that recognise it in chat, a description, enabled, HR
only, no dates for HR staff. The Head of Department type (HOD Access) is always there: any request whose beneficiary is a
Head of Department is raised as that type, without dates.

Tables: dbo.PlatformAccessTypes (the configuration, seeded with the five original types),
        dbo.PlatformAccessRequests (one row per access ticket raised through VIRA).
"""
import asyncio
import html
import json
import re
import time
from types import SimpleNamespace

from aiohttp import web

import access_module
import web_auth

MODULE = "platform_access"
DEFAULT_TYPES = [   # name, chat keywords, description, HR only, no dates for HR staff, Head of Department type
    ("LinkedIn", "linkedin", "Use LinkedIn on the company network.", False, True, False),
    ("YouTube", "youtube", "Use YouTube on the company network.", False, False, False),
    ("Job Portal", "job portal, hr_access, hr access", "The job portal, for HR staff only.", True, True, False),
    ("Media Team", "media team", "Access for the media team's tools and sites.", False, False, False),
    ("HOD Access", "hod access, cp_hod_access, cp hod access", "For a Head of Department: covers the platforms they ask for, no dates needed.",
     False, False, True),
]
FINAL_APPROVALS = ("Approved", "Rejected")
FINAL_STATUSES = ("Resolved", "Closed")
STATUS_NAMES = {2: "Open", 3: "Pending", 4: "Resolved", 5: "Closed"}
REFRESH_SECONDS = 300


def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


_ready = False


def _ensure_tables() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.PlatformAccessTypes') IS NULL
    CREATE TABLE dbo.PlatformAccessTypes (
        TypeId INT IDENTITY(1,1) PRIMARY KEY,
        Name NVARCHAR(100) NOT NULL CONSTRAINT UQ_PlatformAccessTypes_Name UNIQUE,   -- the Freshservice choice, exactly
        Keywords NVARCHAR(400) NULL,                     -- comma separated words that recognise it in chat
        Description NVARCHAR(300) NULL,
        Enabled BIT NOT NULL CONSTRAINT DF_PlatformAccessTypes_Enabled DEFAULT 1,
        HrOnly BIT NOT NULL CONSTRAINT DF_PlatformAccessTypes_HrOnly DEFAULT 0,
        HrNoDates BIT NOT NULL CONSTRAINT DF_PlatformAccessTypes_HrNoDates DEFAULT 0,
        IsHod BIT NOT NULL CONSTRAINT DF_PlatformAccessTypes_IsHod DEFAULT 0,
        SortOrder INT NOT NULL CONSTRAINT DF_PlatformAccessTypes_Sort DEFAULT 100,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_PlatformAccessTypes_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.PlatformAccessRequests') IS NULL
    CREATE TABLE dbo.PlatformAccessRequests (
        RequestId INT IDENTITY(1,1) PRIMARY KEY,
        TicketId INT NULL,
        RaisedBy NVARCHAR(200) NOT NULL,
        ForEmail NVARCHAR(200) NOT NULL,
        AccessType NVARCHAR(100) NOT NULL,               -- as raised (HOD Access for a Head of Department)
        RequestedType NVARCHAR(100) NULL,                -- what was asked for, when it differs
        StartDate DATE NULL,
        ExpirationDate DATE NULL,
        Reason NVARCHAR(1000) NULL,
        Channel NVARCHAR(20) NULL,                       -- 'web page', 'webchat', 'msteams', ...
        TicketStatus NVARCHAR(30) NULL,
        Approval NVARCHAR(30) NULL,
        CheckedAt DATETIME NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_PlatformAccessRequests_Created DEFAULT GETDATE());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_PlatformAccessRequests_RaisedBy')
    CREATE INDEX IX_PlatformAccessRequests_RaisedBy ON dbo.PlatformAccessRequests (RaisedBy, RequestId DESC);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_PlatformAccessRequests_For')
    CREATE INDEX IX_PlatformAccessRequests_For ON dbo.PlatformAccessRequests (ForEmail, RequestId DESC);
""")
    if not _db("SELECT TOP 1 TypeId FROM dbo.PlatformAccessTypes", fetch=True):
        for order, (name, words, description, hr_only, hr_no_dates, is_hod) in enumerate(DEFAULT_TYPES):
            _db("""INSERT INTO dbo.PlatformAccessTypes (Name, Keywords, Description, HrOnly, HrNoDates, IsHod, SortOrder, UpdatedBy)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'VIRA')""", (name, words, description, hr_only, hr_no_dates, is_hod, (order + 1) * 10))
    _ready = True


# ---------------------------------------------------------------- the access types (used by tickets.py and the forms)

_cache = {"at": 0.0, "types": None}
CACHE_SECONDS = 30


def _defaults() -> list:
    return [{"id": None, "name": n, "keywords": w, "description": d, "enabled": True, "hr_only": h, "hr_no_dates": nd, "is_hod": hod,
             "sort": (i + 1) * 10} for i, (n, w, d, h, nd, hod) in enumerate(DEFAULT_TYPES)]


def types(enabled_only: bool = False) -> list:
    """The configured access types, cached for a few seconds. If the database can't be reached: the five defaults."""
    if _cache["types"] is None or time.time() - _cache["at"] > CACHE_SECONDS:
        try:
            _ensure_tables()
            rows = _db("""SELECT TypeId, Name, Keywords, Description, Enabled, HrOnly, HrNoDates, IsHod, SortOrder
                          FROM dbo.PlatformAccessTypes ORDER BY SortOrder, Name""", fetch=True)
            _cache["types"] = [{"id": r["TypeId"], "name": r["Name"], "keywords": r["Keywords"] or "", "description": r["Description"] or "",
                                "enabled": bool(r["Enabled"]), "hr_only": bool(r["HrOnly"]), "hr_no_dates": bool(r["HrNoDates"]),
                                "is_hod": bool(r["IsHod"]), "sort": r["SortOrder"]} for r in rows]
        except Exception as ex:
            print(f"[Access requests] Using the default access types: {type(ex).__name__}: {ex}")
            _cache["types"] = _defaults()
        _cache["at"] = time.time()
    return [t for t in _cache["types"] if t["enabled"] or not enabled_only]


def _invalidate() -> None:
    _cache["at"] = 0.0


def keyword_map() -> dict:
    """Lower-case word or name -> access type name, for the enabled types (recognising a type in chat)."""
    out = {}
    for t in types(enabled_only=True):
        out[t["name"].lower()] = t["name"]
        for w in (t["keywords"] or "").split(","):
            if w.strip():
                out[w.strip().lower()] = t["name"]
    return out


def hod_type() -> str:
    return next((t["name"] for t in types() if t["is_hod"]), "HOD Access")


def hr_only() -> set:
    return {t["name"] for t in types() if t["hr_only"]}


def hr_no_dates() -> set:
    return {t["name"] for t in types() if t["hr_no_dates"]}


def names(enabled_only: bool = True) -> list:
    return [t["name"] for t in types(enabled_only)]


# ---------------------------------------------------------------- the request log

def record(ticket: dict, raised_by: str, for_email: str, access_type: str, requested_type: str, start_date, expiration_date,
           reason: str, channel: str) -> None:
    """One row per access ticket raised through VIRA. Never raises: the ticket is already created."""
    try:
        _ensure_tables()
        _db("""INSERT INTO dbo.PlatformAccessRequests (TicketId, RaisedBy, ForEmail, AccessType, RequestedType, StartDate, ExpirationDate,
                   Reason, Channel, TicketStatus) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ticket.get("id"), (raised_by or "").lower()[:200], (for_email or "").lower()[:200], access_type[:100],
             (requested_type or "")[:100] or None, start_date or None, expiration_date or None, _plain(reason)[:1000],
             (channel or "")[:20], STATUS_NAMES.get(ticket.get("status"), str(ticket.get("status") or ""))[:30]))
    except Exception as ex:
        print(f"[Access requests] Could not record ticket {ticket.get('id')}: {type(ex).__name__}: {ex}")


def _plain(text) -> str:
    text = re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _approval_of(approvals: list) -> str:
    states = [str((a.get("approval_status") or {}).get("name") or "").strip().lower() for a in approvals or []]
    if not states:
        return "Not requested"
    if "rejected" in states:
        return "Rejected"
    if any(s in ("requested", "pending") for s in states):
        return "Waiting"
    if "cancelled" in states and "approved" not in states:
        return "Cancelled"
    return "Approved" if "approved" in states else "Waiting"


async def _refresh(rows: list) -> None:
    """Brings the ticket and approval status of unfinished requests up to date from Freshservice (a few at a time)."""
    from clients import freshservice_request
    now = time.time()
    due = [r for r in rows if r["TicketId"] and not (r["Approval"] in FINAL_APPROVALS and r["TicketStatus"] in FINAL_STATUSES)
           and (not r["CheckedAt"] or now - r["CheckedAt"].timestamp() > REFRESH_SECONDS)][:25]
    gate = asyncio.Semaphore(5)

    async def one(r):
        async with gate:
            t = await freshservice_request("GET", f"tickets/{r['TicketId']}")
            a = await freshservice_request("GET", f"tickets/{r['TicketId']}/approvals")
        ticket = t.get("ticket") if isinstance(t, dict) else None
        if not ticket:
            return
        r["TicketStatus"] = STATUS_NAMES.get(ticket.get("status"), str(ticket.get("status") or ""))
        if isinstance(a, dict) and "approvals" in a:
            r["Approval"] = _approval_of(a["approvals"])
        await asyncio.to_thread(_db, "UPDATE dbo.PlatformAccessRequests SET TicketStatus = ?, Approval = ?, CheckedAt = GETDATE() WHERE RequestId = ?",
                                (r["TicketStatus"], r["Approval"], r["RequestId"]))
    await asyncio.gather(*(one(r) for r in due), return_exceptions=True)


# ---------------------------------------------------------------- helpers

def _json_error(status, text, **extra):
    return web.json_response({"error": text, **extra}, status=status)


async def _user(request) -> dict:
    """The signed-in person, with their mailbox address, allowed to use the module; 401/403 as JSON otherwise."""
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    oid = user["oid"].lower()
    if not await access_module.can(oid, MODULE):
        raise web.HTTPForbidden(text=json.dumps({"error": "You don't have access to access requests."}), content_type="application/json")
    if request.method != "GET":
        import webchat_module
        if not webchat_module._same_origin(request):
            raise web.HTTPForbidden()
    email = (user.get("email") or "").lower()
    try:
        email = ((await access_module.profile(oid)).get("email") or email).lower()
    except Exception:
        pass
    return {**user, "oid": oid, "email": email}


def _page(name: str) -> web.Response:
    return web.Response(text=access_module._template(name), content_type="text/html", headers={"Cache-Control": "no-store"})


def _form(body: dict) -> dict:
    return {k: re.sub(r"\s+", " ", str(body.get(k) or "")).strip()[:100]
            for k in ("access_type", "requested_for", "office", "building", "start_date", "expiration_date")}


async def _audit(user: dict, action: str, detail: str) -> None:
    """In the Roles and permissions audit log (dbo.AccessAudit)."""
    try:
        await asyncio.to_thread(access_module._audit, user.get("email") or user.get("name") or user.get("oid"), action, detail)
    except Exception as ex:
        print(f"[Access requests] Could not audit {action}: {ex}")


def _when(d):
    return d.isoformat() if hasattr(d, "isoformat") else d


# ---------------------------------------------------------------- pages

async def page(request):
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await access_module.check((user.get("oid") or "").lower(), MODULE, "web page", "/access-requests", user.get("name")):
        return access_module.forbidden_response(MODULE)
    return _page("access_requests.html")


async def admin_page(request):
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    user = access_module._admin_user(request)
    if not await access_module.check(user["oid"], "admin", "web page", "/admin/access-requests", user.get("name")):
        return access_module.forbidden_response("admin")
    return _page("access_requests_admin.html")


# ---------------------------------------------------------------- people's API

async def api_config(request):
    user = await _user(request)
    import access_request_form as F
    from accounts import get_freshservice_locations
    from powerapps_access import _saved_location
    try:
        places = await asyncio.wait_for(get_freshservice_locations(), 15)
    except Exception as ex:
        print(f"[Access requests] Couldn't read the offices: {type(ex).__name__}: {ex}")
        places = {}
    saved = await asyncio.to_thread(_saved_location, user["email"], places)
    offices = [{"name": o, "country": c, "buildings": b} for c, os_ in places.items() for o, b in os_.items()]
    offices += [{"name": c, "country": c, "buildings": []} for c, os_ in places.items() if not os_]
    return web.json_response({"me": {"name": user.get("name"), "email": user["email"], "office": saved.get("office", "").partition("|")[2],
                                     "building": saved.get("building", "").partition("|")[2]}, "today": F._today().isoformat(),
                              "offices": offices,
                              "types": [{k: t[k] for k in ("name", "description", "hr_only", "hr_no_dates", "is_hod")}
                                        for t in await asyncio.to_thread(types, True)]})


async def api_people(request):
    """Staff suggestions for "Who is it for?" while typing: name, email, job title, department (protected people left out)."""
    await _user(request)
    q = (request.query.get("q") or "").strip()[:80]
    if len(q) < 2:
        return web.json_response({"people": []})
    from clients import find_people_by_name
    from executive_protection import is_protected
    people = await find_people_by_name(q, limit=8)
    if people is None:
        return _json_error(502, "Couldn't search the staff directory right now. You can type the email address instead.")
    return web.json_response({"people": [{"name": x.get("name") or "", "email": x.get("email") or "", "job_title": x.get("job_title") or "",
                                          "department": x.get("department") or ""}
                                         for x in people if x.get("email") and not is_protected(x.get("email"))][:8]})


async def api_check(request):
    user = await _user(request)
    import access_request_form as F
    form = _form(await request.json())
    error, details = await F.check(form, user["email"])
    if error:
        return _json_error(400, error)
    return web.json_response({"form": form, "details": details})


async def api_create(request):
    user = await _user(request)
    import access_request_form as F
    import tickets
    body = await request.json()
    form = _form(body)
    error, d = await F.check(form, user["email"])
    if error:
        return _json_error(400, error)
    activity = SimpleNamespace(from_property=SimpleNamespace(aad_object_id=user["oid"], name=user.get("name")), channel_id="web page",
                               service_url="", text="")
    turn = SimpleNamespace(context=SimpleNamespace(activity=activity), current_user_email=user["email"], cards_to_send=[],
                           create_ticket_count=0, tickets_created_this_turn=0, failed_beneficiary=None)
    lines = [f"<b>Access requested:</b> {html.escape(form['access_type'])}",
             f"<b>Start date:</b> {html.escape(form['start_date'] or 'Not needed')}",
             f"<b>Expiration date:</b> {html.escape(form['expiration_date'] or 'Not needed')}",
             "<i>Raised on the VIRA Access Request page.</i>"]
    result = await tickets.handle_create_ticket(turn, {
        "subject": f"{form['access_type']} access request" + ("" if d["email"] == user["email"] else f" for {d['name']}"),
        "description": "<br>".join(lines), "email": d["email"], "ticket_type": "Service Request",
        "tower": "InfoSec", "towercategory": "Security Service Request", "towersubcategory": "Access Management",
        "access_request_type": form["access_type"], "location": d["office"], "building": d["building"], "start_date": form["start_date"], "expiration_date": form["expiration_date"],
        "reason": "", "ignore_duplicate": bool(body.get("force"))})
    if isinstance(result, dict) and "ticket" in result:
        return web.json_response({"ok": True, "ticket_id": result["ticket"].get("id"), "raised_as": d["raised_as"]})
    if isinstance(result, dict) and result.get("status") == "DuplicateFound":
        return _json_error(409, f"There is already an open request for this: ticket #{result.get('existing_ticket_id')} "
                                f"({result.get('existing_ticket_subject')}).", ticket_id=result.get("existing_ticket_id"))
    message = (result or {}).get("error") if isinstance(result, dict) else str(result)
    if isinstance(result, dict) and result.get("status") == "Denied":
        return _json_error(403, "You don't have access to access requests.")
    return _json_error(502, re.sub(r"\s*Ask the user.*$", "", str(message or "The ticket could not be created. Please try again.")))


async def api_history(request):
    user = await _user(request)

    def read():
        _ensure_tables()
        return _db("""SELECT TOP 500 RequestId, TicketId, RaisedBy, ForEmail, AccessType, RequestedType, StartDate, ExpirationDate, Reason,
                             Channel, TicketStatus, Approval, CheckedAt, CreatedDate
                      FROM dbo.PlatformAccessRequests WHERE RaisedBy = ? OR ForEmail = ? ORDER BY RequestId DESC""",
                   (user["email"], user["email"]), True)
    rows = await asyncio.to_thread(read)
    try:
        await asyncio.wait_for(_refresh(rows), timeout=20)
    except Exception as ex:
        print(f"[Access requests] Status refresh: {type(ex).__name__}: {ex}")
    from config import DOMAIN
    return web.json_response({"me": user["email"], "portal": f"https://{DOMAIN}/support/tickets/", "items": [{
        "id": r["RequestId"], "ticket": r["TicketId"], "raised_by": r["RaisedBy"], "for": r["ForEmail"], "type": r["AccessType"],
        "requested": r["RequestedType"] or "", "start": _when(r["StartDate"]), "end": _when(r["ExpirationDate"]),
        "reason": r["Reason"] or "", "channel": r["Channel"] or "", "status": r["TicketStatus"] or "", "approval": r["Approval"] or "Waiting",
        "at": _when(r["CreatedDate"])} for r in rows]})


# ---------------------------------------------------------------- administrators' API

_fs_choices = {"at": 0.0, "values": None}


async def freshservice_choices() -> list:
    """The choices of the Freshservice "Security Access Request Type" field (cached for an hour); [] if unknown."""
    if _fs_choices["values"] is not None and time.time() - _fs_choices["at"] < 3600:
        return _fs_choices["values"]
    from clients import freshservice_request
    from config import FRESHSERVICE_WORKSPACE_ID
    res = await freshservice_request("GET", f"ticket_form_fields?workspace_id={FRESHSERVICE_WORKSPACE_ID}")
    values = []
    for f in (res.get("ticket_fields") or []) if isinstance(res, dict) else []:
        if f.get("name") == "access_request_type":
            values = [html.unescape(str(c.get("value"))) for c in f.get("choices") or [] if c.get("value")]
    if values:
        _fs_choices.update(at=time.time(), values=values)
    return values or (_fs_choices["values"] or [])


async def api_admin_state(request):
    await access_module._require_admin(request)
    _invalidate()
    all_types = await asyncio.to_thread(types)
    counts = await asyncio.to_thread(_db, "SELECT AccessType, COUNT(*) AS n FROM dbo.PlatformAccessRequests GROUP BY AccessType", (), True)
    return web.json_response({"types": all_types, "freshservice": await freshservice_choices(),
                              "counts": {r["AccessType"]: r["n"] for r in counts}})


def _clean_type(body: dict) -> dict:
    words = ", ".join(dict.fromkeys(w.strip().lower() for w in str(body.get("keywords") or "").split(",") if w.strip()))
    return {"name": " ".join(str(body.get("name") or "").split())[:100], "keywords": words[:400],
            "description": " ".join(str(body.get("description") or "").split())[:300], "enabled": bool(body.get("enabled", True)),
            "hr_only": bool(body.get("hr_only")), "hr_no_dates": bool(body.get("hr_no_dates"))}


async def _validate_type(t: dict, type_id=None):
    if not t["name"]:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Give the access type a name."}), content_type="application/json")
    choices = await freshservice_choices()
    if choices and t["name"] not in choices:
        raise web.HTTPBadRequest(text=json.dumps({"error": f"'{t['name']}' is not a choice of the Security Access Request Type field in "
                                                           "Freshservice, so tickets would fail. Add it there first, or pick one of: "
                                                           + ", ".join(choices)}), content_type="application/json")
    others = [x for x in await asyncio.to_thread(types) if x["id"] != type_id]
    if any(x["name"].lower() == t["name"].lower() for x in others):
        raise web.HTTPBadRequest(text=json.dumps({"error": f"'{t['name']}' is already in the list."}), content_type="application/json")


async def api_admin_add(request):
    user = await access_module._require_admin(request)
    t = _clean_type(await request.json())
    await _validate_type(t)

    def add():
        _ensure_tables()
        order = (_db("SELECT ISNULL(MAX(SortOrder), 0) AS m FROM dbo.PlatformAccessTypes", fetch=True)[0]["m"] or 0) + 10
        _db("""INSERT INTO dbo.PlatformAccessTypes (Name, Keywords, Description, Enabled, HrOnly, HrNoDates, SortOrder, UpdatedBy)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (t["name"], t["keywords"] or t["name"].lower(), t["description"], t["enabled"],
                                                   t["hr_only"], t["hr_no_dates"], order, user.get("email") or user.get("name")))
        _invalidate()
    await asyncio.to_thread(add)
    await _audit(user, "access_type.added", f"{t['name']} (keywords: {t['keywords'] or t['name'].lower()})")
    return await api_admin_state(request)


async def api_admin_update(request):
    user = await access_module._require_admin(request)
    type_id = int(request.match_info["id"])
    current = next((x for x in await asyncio.to_thread(types) if x["id"] == type_id), None)
    if not current:
        raise web.HTTPNotFound(text=json.dumps({"error": "That access type no longer exists."}), content_type="application/json")
    t = _clean_type({**current, **await request.json()})
    await _validate_type(t, type_id)
    if current["is_hod"]:
        t.update(enabled=True, hr_only=False, hr_no_dates=False)     # the Head of Department type is always on

    def save():
        _db("""UPDATE dbo.PlatformAccessTypes SET Name = ?, Keywords = ?, Description = ?, Enabled = ?, HrOnly = ?, HrNoDates = ?,
                   UpdatedBy = ?, UpdatedDate = GETDATE() WHERE TypeId = ?""",
            (t["name"], t["keywords"], t["description"], t["enabled"], t["hr_only"], t["hr_no_dates"],
             user.get("email") or user.get("name"), type_id))
        _invalidate()
    await asyncio.to_thread(save)
    changes = [f"{k}: {current[k]} -> {t[k]}" for k in t if current.get(k) != t[k]]
    await _audit(user, "access_type.changed", f"{current['name']}: " + ("; ".join(changes) or "no change"))
    return await api_admin_state(request)


async def api_admin_move(request):
    await access_module._require_admin(request)
    order = [int(x) for x in (await request.json()).get("order") or []]

    def save():
        for i, type_id in enumerate(order):
            _db("UPDATE dbo.PlatformAccessTypes SET SortOrder = ? WHERE TypeId = ?", ((i + 1) * 10, type_id))
        _invalidate()
    await asyncio.to_thread(save)
    return await api_admin_state(request)


async def api_admin_delete(request):
    user = await access_module._require_admin(request)
    type_id = int(request.match_info["id"])
    current = next((x for x in await asyncio.to_thread(types) if x["id"] == type_id), None)
    if current and current["is_hod"]:
        raise web.HTTPBadRequest(text=json.dumps({"error": "The Head of Department type can't be removed."}), content_type="application/json")

    def delete():
        _db("DELETE FROM dbo.PlatformAccessTypes WHERE TypeId = ?", (type_id,))
        _invalidate()
    await asyncio.to_thread(delete)
    if current:
        await _audit(user, "access_type.removed", current["name"])
    return await api_admin_state(request)


def add_routes(app: web.Application) -> None:
    app.router.add_get("/access-requests", page)
    app.router.add_get("/api/web/access-requests/config", api_config)
    app.router.add_post("/api/web/access-requests/check", api_check)
    app.router.add_get("/api/web/access-requests/people", api_people)
    app.router.add_post("/api/web/access-requests", api_create)
    app.router.add_get("/api/web/access-requests/history", api_history)
    app.router.add_get("/admin/access-requests", admin_page)
    app.router.add_get("/api/admin/access-requests", api_admin_state)
    app.router.add_post("/api/admin/access-requests/types", api_admin_add)
    app.router.add_put(r"/api/admin/access-requests/types/{id:\d+}", api_admin_update)
    app.router.add_delete(r"/api/admin/access-requests/types/{id:\d+}", api_admin_delete)
    app.router.add_put("/api/admin/access-requests/order", api_admin_move)
