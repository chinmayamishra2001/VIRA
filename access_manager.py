"""
Manager approval for access requests.

A module can be set (Roles and permissions -> Modules) to need the manager's approval. When someone requests it:
  - VIRA looks up their manager in Microsoft 365 (Graph /users/{id}/manager),
  - the request waits with Status 'manager' and the manager is stored on it,
  - the manager gets an email (the requester is copied) with Approve and Reject buttons, and a Teams message,
  - the buttons open My access -> To approve in VIRA (Microsoft sign-in), where the manager confirms.
    Only the signed-in manager of that request can decide; nothing is decided by just opening a link
    (mail scanners open links too).
  - Approve gives access straight away for the time that was asked for; Reject ends the request
    (the person can send it again). Both are recorded on the request, in its timeline and in AccessAudit,
    and the person gets the decision email and a Teams message.
If no manager is found in Microsoft 365, the request goes to the VIRA administrators instead, as before.
Administrators can still approve or reject a request that is waiting for a manager.
"""

import asyncio
import datetime as dt
import html
import time

import aiohttp
from aiohttp import web

import web_auth
from net_tls import tls_context

GRAPH = "https://graph.microsoft.com/v1.0"
_ready = False
_managers = {}                     # oid -> (expires, manager dict or None)


def _ensure() -> None:
    global _ready
    if _ready:
        return
    import access_module as A
    A._ensure_tables()
    A._db("""IF COL_LENGTH('dbo.AccessRequests', 'ManagerOid') IS NULL ALTER TABLE dbo.AccessRequests ADD ManagerOid NVARCHAR(64) NULL;
             IF COL_LENGTH('dbo.AccessRequests', 'ManagerEmail') IS NULL ALTER TABLE dbo.AccessRequests ADD ManagerEmail NVARCHAR(320) NULL;
             IF COL_LENGTH('dbo.AccessRequests', 'ManagerName') IS NULL ALTER TABLE dbo.AccessRequests ADD ManagerName NVARCHAR(300) NULL;""")
    _ready = True


async def find_manager(oid: str):
    """The person's manager in Microsoft 365: {oid, name, email}, or None when there is none (or it can't be read)."""
    oid = (oid or "").lower()
    hit = _managers.get(oid)
    if hit and hit[0] > time.time():
        return hit[1]
    from clients import get_graph_token
    manager = None
    try:
        token = await get_graph_token()
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.get(f"{GRAPH}/users/{oid}/manager?$select=id,displayName,mail,userPrincipalName",
                                headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status == 200:
                    m = await resp.json(content_type=None)
                    email = (m.get("mail") or m.get("userPrincipalName") or "").lower()
                    if m.get("id") and m["id"].lower() != oid and "@" in email:
                        manager = {"oid": m["id"].lower(), "name": m.get("displayName") or email, "email": email}
                elif resp.status != 404:                          # 404 = no manager set
                    print(f"[Access] manager lookup for {oid}: HTTP {resp.status}")
    except Exception as ex:
        print(f"[Access] manager lookup for {oid}: {ex}")
        return None                                               # not cached: try again next time
    _managers[oid] = (time.time() + 3600, manager)
    return manager


# ---------------------------------------------------------------- the email to the manager

def _e(value) -> str:
    return html.escape(str(value or ""), quote=True)


def render(req: dict, manager: dict, reminder: bool = False) -> tuple:
    """(subject, html): ask the manager to approve or reject. req is an AccessRequests row."""
    import access_module as A
    module = A.MODULES.get(req["ModuleKey"], {})
    label, about = module.get("label", req["ModuleKey"]), module.get("description", "")
    who = req.get("UserName") or req.get("UserEmail") or "Someone in your team"
    first = (manager.get("name") or "there").split()[0]
    base = web_auth.public_url()
    rid = req["RequestId"]
    rnd = req.get("Round") or 1
    asked_for = f"Until {req['RequestedUntil'].strftime('%a %d %b %Y')}" if req.get("RequestedUntil") else "Permanent"
    subject = f"Approval needed: {who} asked for {label} in VIRA" + (" (sent again)" if rnd > 1 else "")
    rows = [("Request", f"#{rid}" + (f" &middot; sent {rnd} times" if rnd > 1 else "")),
            ("From", f"<b>{_e(who)}</b>" + (f" &middot; <a href=\"mailto:{_e(req.get('UserEmail'))}\" style=\"color:#5b5bd6\">{_e(req.get('UserEmail'))}</a>" if req.get("UserEmail") else "")
             + (f"<br><span style=\"color:#64748b\">{_e(req.get('Department'))}</span>" if req.get("Department") else "")),
            ("Module", f"<b>{_e(label)}</b>" + (f"<br><span style=\"color:#64748b\">{_e(about)}</span>" if about else "")),
            ("Their reason", _e(req.get("Reason"))), ("For how long", asked_for),
            ("Asked on", (req.get("CreatedDate") or dt.datetime.now()).strftime("%d %b %Y, %H:%M"))]
    table = "".join(f"""<tr><td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#64748b;font-size:13px;width:130px;vertical-align:top">{k}</td>
        <td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#14122a;font-size:14px;vertical-align:top">{v}</td></tr>""" for k, v in rows if v)
    approve, reject = f"{base}/access?approve={rid}&d=approve", f"{base}/access?approve={rid}&d=reject"
    btn = lambda text, url, bg, fg, bd: (f"""<td style="padding:0 10px 0 0"><a href="{_e(url)}" style="display:inline-block;padding:13px 26px;border-radius:10px;font-size:15px;
        font-weight:700;text-decoration:none;background:{bg};color:{fg};border:1px solid {bd}">{text}</a></td>""")
    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{_e(subject)}</title></head>
<body style="margin:0;padding:0;background:#f5f6fb">
<div style="display:none;max-height:0;overflow:hidden">{_e(who)} needs your approval for {_e(label)} in VIRA.</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f5f6fb"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e8e7f3;font-family:'Segoe UI',Helvetica,Arial,sans-serif">
  <tr><td bgcolor="#5b5bd6" style="background:#5b5bd6;background-image:linear-gradient(135deg,#5b5bd6,#8b5cf6);padding:22px 28px">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
      <td style="color:#ffffff;font-size:18px;font-weight:700">VIRA <span style="font-weight:400;opacity:.85">&middot; Approval needed</span></td>
      <td align="right" style="color:#ffffff;font-size:13px;opacity:.85">#{rid}</td></tr></table></td></tr>
  <tr><td style="padding:30px 28px 8px">
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      <td style="width:52px;height:52px;border-radius:16px;background:#fdf3e4;color:#d97706;font-size:26px;font-weight:700;text-align:center;vertical-align:middle">?</td>
      <td style="padding-left:14px"><div style="font-size:21px;font-weight:700;color:#14122a;line-height:1.25">{_e(who)} needs your approval</div>
        <div style="font-size:14px;color:#64748b;margin-top:2px">{_e(label)}</div></td></tr></table></td></tr>
  <tr><td style="padding:14px 28px 0;font-size:15px;line-height:1.6;color:#334155">
    <p style="margin:0 0 14px">Hi {_e(first)},</p>
    <p style="margin:0 0 18px">{"Reminder: " if reminder else ""}<b>{_e(who)}</b> asked for access to <b>{_e(label)}</b> in VIRA, and this module needs their
      manager's approval. As their manager in Microsoft 365, you decide. If you approve, they get access straight away
      ({_e(asked_for.lower() if asked_for == "Permanent" else asked_for[0].lower() + asked_for[1:])}).</p></td></tr>
  <tr><td style="padding:0 28px">
    <div style="font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#64748b;margin:4px 0 8px">The request</div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #eceaf6;border-radius:12px;border-collapse:separate;overflow:hidden">{table}</table></td></tr>
  <tr><td style="padding:24px 28px 6px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>
    {btn("&#10003;&nbsp; Approve", approve, "#0f9d58", "#ffffff", "#0f9d58")}{btn("&#10005;&nbsp; Reject", reject, "#ffffff", "#dc2626", "#f3b4b4")}</tr></table></td></tr>
  <tr><td style="padding:4px 28px 0;font-size:13px;color:#64748b;line-height:1.55">The buttons open VIRA, where you confirm after signing in with your work account.
    You can add a note for {_e(who.split()[0])}. You'll also find every request waiting for you under
    <a href="{_e(base)}/access?tab=approve" style="color:#5b5bd6">My access &rarr; To approve</a>.</td></tr>
  <tr><td style="padding:18px 28px 26px;font-size:12.5px;color:#94a3b8;line-height:1.55;border-top:1px solid #f0eff7;margin-top:18px">
    You're getting this because Microsoft 365 lists you as {_e(who)}'s manager. {_e(who.split()[0])} is copied on this email.
    Every decision is recorded. VIRA administrators can also see this request.</td></tr>
</table></td></tr></table></body></html>"""
    return subject, body


async def email_manager(req: dict, manager: dict, reminder: bool = False) -> str:
    """Send the approval email (requester copied). Never raises: returns 'sent' or why not, and records it on the timeline."""
    import access_module as A, access_mail, access_evidence
    sender = access_mail.MAIL_FROM or (sorted(A.ADMINS)[0] if A.ADMINS else "")
    if not sender:
        status = "not sent: no sender (set VIRA_MAIL_FROM)"
    else:
        subject, body = render(req, manager, reminder)
        try:
            await access_mail._send(sender, manager["email"], req.get("UserEmail") or "", subject, body, cc=req.get("UserEmail") or None)
            status = "sent"
        except Exception as ex:
            status = f"not sent: {str(ex)[:200]}"
    note = (f"Emailed {manager['name']} ({manager['email']})" + (", you were copied" if req.get("UserEmail") else "")) if status == "sent" else status
    await asyncio.to_thread(access_evidence.event, req["RequestId"], "to_manager" if status == "sent" else "email_failed", "VIRA", "VIRA", note)
    await asyncio.to_thread(A._audit, req.get("UserEmail") or "VIRA", "request.to_manager" if status == "sent" else "request.email_failed",
                            f"{A.label(req['ModuleKey'])} (request #{req['RequestId']}) -> {manager['name']} <{manager['email']}>: {status}")
    return status


async def hand_over(rid: int, manager: dict, reminder: bool = False) -> str:
    """After the request is saved with Status 'manager': email and message the manager."""
    import access_module as A
    rows = await asyncio.to_thread(lambda: A._db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ?", (rid,), fetch=True))
    if not rows:
        return "missing"
    r = rows[0]
    who = r.get("UserName") or "Someone"
    _tell(manager["email"], f"🔑 {who} asked for access to {A.label(r['ModuleKey'])} in VIRA ({A._until_text(r['RequestedUntil'])}) and needs your approval "
                                f"as their manager. Reason: {r['Reason']}\n\nApprove or reject it: {web_auth.public_url()}/access?approve={rid}")
    return await email_manager(r, manager, reminder)


# ---------------------------------------------------------------- the manager's side: My access -> To approve

def _item(r: dict, extra: dict) -> dict:
    import access_module as A
    return {"id": r["RequestId"], "user": r["UserObjectId"], "name": r["UserName"], "email": r["UserEmail"], "department": r["Department"],
            "module": r["ModuleKey"], "label": A.label(r["ModuleKey"]), "description": A.MODULES.get(r["ModuleKey"], {}).get("description", ""),
            "reason": r["Reason"], "until": A._iso(r["RequestedUntil"]), "status": r["Status"], "at": A._iso(r["CreatedDate"]),
            "by": r["DecidedBy"], "decided": A._iso(r["DecidedDate"]), "note": r["DecisionNote"], "granted": A._iso(r["GrantedUntil"]),
            "round": r.get("Round") or 1, "files": extra.get("files", []), "events": extra.get("events", [])}


def _tell(email: str, text: str) -> None:
    """A Teams message; never stops the request or the decision."""
    import access_module as A
    try:
        A._notify(email, text)
    except Exception as ex:
        print(f"[Access] Teams message to {email}: {ex}")


def waiting_count(oid: str) -> int:
    import access_module as A
    _ensure()
    return A._db("SELECT COUNT(*) AS n FROM dbo.AccessRequests WHERE ManagerOid = ? AND Status = 'manager'", ((oid or "").lower(),), fetch=True)[0]["n"]


async def api_list(request):
    """Requests waiting for the signed-in person as manager, and the ones they decided recently."""
    import access_module as A, access_evidence
    user = A._admin_user(request)
    oid = user["oid"].lower()

    def load():
        _ensure(); access_evidence._ensure()
        rows = A._db("""SELECT TOP 80 * FROM dbo.AccessRequests WHERE ManagerOid = ?
                        ORDER BY CASE Status WHEN 'manager' THEN 0 ELSE 1 END, COALESCE(DecidedDate, CreatedDate) DESC""", (oid,), fetch=True)
        extra = access_evidence.details([r["RequestId"] for r in rows])
        return [_item(r, extra[r["RequestId"]]) for r in rows]
    items = await asyncio.to_thread(load)
    return web.json_response({"waiting": [i for i in items if i["status"] == "manager"],
                              "done": [i for i in items if i["status"] != "manager"][:40]})


async def api_decide(request):
    """The manager approves (access is given straight away, for the time asked for) or rejects."""
    import access_module as A, access_evidence, access_mail
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = A._admin_user(request)
    rid = int(request.match_info["id"])
    body = await request.json()
    decision = body.get("decision")
    if decision not in ("approve", "reject"):
        raise web.HTTPBadRequest()
    note = str(body.get("note") or "").strip()[:400] or None
    me = user["oid"].lower()
    try:
        info = await A.profile(me)
    except Exception:
        info = {}
    actor, name = info.get("email") or user.get("email"), info.get("name") or user.get("name")

    def run():
        _ensure()
        rows = A._db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ?", (rid,), fetch=True)
        if not rows or (rows[0]["ManagerOid"] or "").lower() != me:
            return "notyours"
        r = rows[0]
        if r["Status"] != "manager":
            return "done"
        if r["UserObjectId"].lower() == me:
            return "notyours"                                     # never your own request
        until = r["RequestedUntil"]
        if decision == "approve" and until and until <= dt.datetime.now():
            return "expired"
        # only the first decision counts (two clicks, two tabs): the status is checked again in the UPDATE
        changed = A._db("""SET NOCOUNT ON; UPDATE dbo.AccessRequests SET Status = ?, DecidedBy = ?, DecidedDate = GETDATE(), DecisionNote = ?, GrantedUntil = ?
                           WHERE RequestId = ? AND Status = 'manager'; SELECT @@ROWCOUNT AS n""",
                        ("approved" if decision == "approve" else "rejected", actor, note, until if decision == "approve" else None, rid), fetch=True)
        if not changed or not changed[0]["n"]:
            return "done"
        if decision == "approve":
            A._grant_module(actor, "user", r["UserObjectId"], r["UserName"], " · ".join(x for x in (r["UserEmail"], r["Department"]) if x),
                            r["ModuleKey"], until, (f"Approved by their manager {name}" + (f": {note}" if note else "")), rid)
        access_evidence.event(rid, "approved" if decision == "approve" else "rejected", actor, name,
                              (f"As manager. " + (f"{A._until_text(until).capitalize()}. " if decision == "approve" else "") + (note or "")).strip())
        A._audit(actor, f"request.manager_{'approved' if decision == 'approve' else 'rejected'}",
                 f"{A.label(r['ModuleKey'])} for {r['UserName']}" + (f" ({A._until_text(until)})" if decision == "approve" else "") + (f": {note}" if note else ""))
        r.update(Status="approved" if decision == "approve" else "rejected", GrantedUntil=until if decision == "approve" else None)
        return r
    r = await asyncio.to_thread(run)
    if r == "notyours":
        return web.json_response({"error": "This request isn't waiting for your approval."}, status=403)
    if r == "done":
        return web.json_response({"error": "This request has already been decided."}, status=409)
    if r == "expired":
        return web.json_response({"error": "The end date they asked for has passed. Reject it so they can ask again with a new date."}, status=409)
    A._forget()
    until = r["GrantedUntil"]
    label = A.label(r["ModuleKey"])
    if r["UserEmail"]:
        _tell(r["UserEmail"], (f"✅ {name} approved your request for {label} in VIRA ({A._until_text(until)}). You can use it now."
                                   if decision == "approve" else f"{name} didn't approve your request for {label} in VIRA.") + (f" Note: {note}" if note else ""))
    emailed = await access_mail.send_decision(r, decision == "approve", until, note, name, actor, by_manager=True)
    return web.json_response({"ok": True, "email": emailed, "name": r["UserName"], "label": label})


async def api_remind(request):
    """The requester sends their manager a reminder (at most once a day)."""
    import access_module as A, access_evidence
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = A._admin_user(request)
    rid = int(request.match_info["id"])

    def check():
        _ensure(); access_evidence._ensure()
        rows = A._db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ? AND UserObjectId = ? AND Status = 'manager'", (rid, user["oid"]), fetch=True)
        if not rows:
            return None, False
        recent = A._db("""SELECT 1 AS x FROM dbo.AccessRequestEvents WHERE RequestId = ? AND Kind IN ('to_manager', 'reminded')
                          AND At > DATEADD(hour, -20, GETDATE())""", (rid,), fetch=True)
        return rows[0], bool(recent)
    r, recent = await asyncio.to_thread(check)
    if not r:
        raise web.HTTPNotFound()
    if recent:
        return web.json_response({"error": "Your manager was emailed less than a day ago. You can remind them tomorrow."}, status=429)
    manager = {"oid": r["ManagerOid"], "name": r["ManagerName"], "email": r["ManagerEmail"]}
    status = await hand_over(rid, manager, reminder=True)
    if status == "sent":
        await asyncio.to_thread(access_evidence.event, rid, "reminded", r["UserEmail"], r["UserName"], f"Reminded {manager['name']}")
    return web.json_response({"ok": status == "sent", "email": status, "manager": manager["name"]})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/web/access/approvals", api_list)
    app.router.add_post(r"/api/web/access/approvals/{id:\d+}", api_decide)
    app.router.add_post(r"/api/web/access/requests/{id:\d+}/remind", api_remind)
