"""
Emails about access requests: when an administrator approves or rejects a request in Roles and permissions,
the person gets a personal email with every detail of the decision (module, what they asked for, what they got,
until when, who decided, the administrator's message) and buttons back into VIRA.

Sent with Microsoft Graph (application Mail.Send, the same as VIRA's other emails) from VIRA_MAIL_FROM when it is
set (e.g. a shared mailbox such as it-support@...), otherwise from the administrator who decided. Replies go to the
administrator. Each email is recorded on the request (EmailedAt / EmailStatus) and in AccessAudit.
"""

import asyncio
import datetime as dt
import html
import os

import aiohttp

import web_auth
from net_tls import tls_context

GRAPH = "https://graph.microsoft.com/v1.0"
MAIL_FROM = os.getenv("VIRA_MAIL_FROM", "").strip()
_ready = False


def _ensure_columns() -> None:
    global _ready
    if _ready:
        return
    import access_module as A
    A._ensure_tables()
    A._db("""IF COL_LENGTH('dbo.AccessRequests', 'EmailedAt') IS NULL ALTER TABLE dbo.AccessRequests ADD EmailedAt DATETIME NULL;
             IF COL_LENGTH('dbo.AccessRequests', 'EmailStatus') IS NULL ALTER TABLE dbo.AccessRequests ADD EmailStatus NVARCHAR(300) NULL;""")
    _ready = True


def _e(value) -> str:
    return html.escape(str(value or ""), quote=True)


def _date(value) -> str:
    return value.strftime("%a %d %b %Y") if value else ""


def _when(value) -> str:
    return value.strftime("%d %b %Y, %H:%M") if value else ""


def _days(until) -> int:
    return max(0, (until.date() - dt.date.today()).days)


def render(req: dict, approved: bool, until, note: str, admin_name: str, admin_email: str, decided=None, by_manager: bool = False) -> tuple:
    """(subject, html) for one decision. req is an AccessRequests row."""
    import access_module as A
    module = A.MODULES.get(req["ModuleKey"], {})
    label, about = module.get("label", req["ModuleKey"]), module.get("description", "")
    first = (req.get("UserName") or "there").split()[0]
    admin = admin_name or admin_email or "Your VIRA administrator"
    who = f"{_e(admin)}</b>, your manager,<b>" if by_manager else _e(admin)     # "<b>Jane Doe</b>, your manager, approved ..."
    base = web_auth.public_url()
    decided = decided or dt.datetime.now()
    asked_for = f"Until {_date(req['RequestedUntil'])}" if req.get("RequestedUntil") else "Permanent"

    info = approved == "info"                                     # "Ask for approval": the administrator needs something first
    approved = approved is True
    resend = f"{base}/access?resubmit={req['RequestId']}"
    if info:
        color, soft, mark, title = "#d97706", "#fdf3e4", "!", "Your access request needs one more thing"
        subject = f"Action needed: your request for {label} in VIRA"
        lead = (f"<b>{_e(admin)}</b> looked at your request for <b>{_e(label)}</b> and needs something from you before deciding"
                + (", see their message below." if note else ".")
                + "</p><p style=\"margin:0 0 14px\">You don't need to start again: open your request, attach it (a screenshot of your "
                  "manager's approval is fine) and send it back. It keeps its number and history.")
        access = "Waiting for you"
        buttons = [("Add it and send again", resend, True), ("See my access", f"{base}/access", False)]
    elif approved:
        color, soft, mark, title = "#0f9d58", "#e7f6ee", "&#10003;", "Your access request was approved"
        subject = f"Approved: your access to {label} in VIRA"
        if until:
            n = _days(until)
            lead = (f"Good news: <b>{who}</b> approved your request for <b>{_e(label)}</b>. You can use it now in the VIRA web app "
                    f"and in Teams.</p><p style=\"margin:0 0 14px\">This access is <b>temporary</b>: it ends on <b>{_date(until)}</b> "
                    f"({'today' if n == 0 else '1 day from now' if n == 1 else f'{n} days from now'}). If you need it for longer, "
                    f"request it again from <i>My access</i> before then.")
            access = f"Temporary, until {_date(until)}"
        else:
            lead = (f"Good news: <b>{who}</b> approved your request for <b>{_e(label)}</b>. You can use it now in the VIRA web app "
                    f"and in Teams. Your access is <b>permanent</b>.")
            access = "Permanent"
        buttons = [("Open VIRA", f"{base}/app", True), ("See my access", f"{base}/access", False)]
    else:
        color, soft, mark, title = "#dc2626", "#fdecec", "&#10005;", "Your access request wasn't approved"
        subject = f"Not approved: your request for {label} in VIRA"
        if by_manager:
            lead = (f"<b>{who}</b> reviewed your request for <b>{_e(label)}</b> and decided not to approve it at this time."
                    "</p><p style=\"margin:0 0 14px\">If things change, you don't have to start again: open the request, say what changed "
                    "and send it again. It goes back to your manager and keeps its number and history.")
            buttons = [("Send it again", resend, True), ("See my access", f"{base}/access", False)]
        else:
            lead = (f"<b>{_e(admin)}</b> reviewed your request for <b>{_e(label)}</b> and decided not to give access at this time."
                    "</p><p style=\"margin:0 0 14px\">If you get the approval that's needed (for example from your manager), you don't have to "
                    "start again: attach it to this request (a screenshot is fine) and send it back. It keeps its number and history.")
            buttons = [("Attach approval and send again", resend, True), ("See my access", f"{base}/access", False)]
        access = "Not given"

    rnd = req.get("Round") or 1
    rows = [("Request", f"#{req['RequestId']}" + (f" &middot; sent {rnd} times" if rnd > 1 else "")),("Module", f"<b>{_e(label)}</b>" + (f"<br><span style=\"color:#64748b\">{_e(about)}</span>" if about else "")),
            ("Requested on", _when(req.get("CreatedDate") or req.get("RequestedAt"))), ("Your reason", _e(req.get("Reason"))), ("You asked for", asked_for),
            ("Decision", f"<span style=\"color:{color};font-weight:700\">{'More information needed' if info else 'Approved' if approved else 'Not approved'}</span>"),
            ("Access", access), ("Asked by" if info else "Decided by", _e(admin) + (" (your manager)" if by_manager else "") + (f" &middot; <a href=\"mailto:{_e(admin_email)}\" style=\"color:#5b5bd6\">{_e(admin_email)}</a>" if admin_email else "")),
            ("Asked on" if info else "Decided on", _when(decided))]
    rows = [(k, v) for k, v in rows if v]
    table = "".join(f"""<tr><td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#64748b;font-size:13px;width:140px;vertical-align:top">{k}</td>
        <td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#14122a;font-size:14px;vertical-align:top">{v}</td></tr>""" for k, v in rows)
    message = (f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 20px"><tr>
        <td style="border-left:4px solid #5b5bd6;background:#f4f3ff;border-radius:0 10px 10px 0;padding:12px 16px">
        <div style="font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#5b5bd6;margin-bottom:4px">Message from {_e(admin)}</div>
        <div style="font-size:14px;color:#14122a;line-height:1.55">{_e(note).replace(chr(10), "<br>")}</div></td></tr></table>""") if note else ""
    btns = "".join(f"""<td style="padding:0 8px 0 0"><a href="{_e(url)}" style="display:inline-block;padding:11px 20px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;
        {'background:#5b5bd6;color:#ffffff;border:1px solid #5b5bd6' if main else 'background:#ffffff;color:#14122a;border:1px solid #d9d7ea'}">{text}</a></td>""" for text, url, main in buttons)

    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{_e(subject)}</title></head>
<body style="margin:0;padding:0;background:#f5f6fb">
<div style="display:none;max-height:0;overflow:hidden">{_e(title)}: {_e(label)}{f' until {_date(until)}' if approved and until else ''}.</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f5f6fb"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e8e7f3;font-family:'Segoe UI',Helvetica,Arial,sans-serif">
  <tr><td bgcolor="#5b5bd6" style="background:#5b5bd6;background-image:linear-gradient(135deg,#5b5bd6,#8b5cf6);padding:22px 28px">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
      <td style="color:#ffffff;font-size:18px;font-weight:700">VIRA <span style="font-weight:400;opacity:.85">&middot; Access request</span></td>
      <td align="right" style="color:#ffffff;font-size:13px;opacity:.85">#{req['RequestId']}</td></tr></table></td></tr>
  <tr><td style="padding:30px 28px 8px">
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      <td style="width:52px;height:52px;border-radius:16px;background:{soft};color:{color};font-size:26px;font-weight:700;text-align:center;vertical-align:middle">{mark}</td>
      <td style="padding-left:14px"><div style="font-size:21px;font-weight:700;color:#14122a;line-height:1.25">{title}</div>
        <div style="font-size:14px;color:#64748b;margin-top:2px">{_e(label)}</div></td></tr></table></td></tr>
  <tr><td style="padding:14px 28px 0;font-size:15px;line-height:1.6;color:#334155">
    <p style="margin:0 0 14px">Hi {_e(first)},</p><p style="margin:0 0 18px">{lead}</p>{message}</td></tr>
  <tr><td style="padding:0 28px">
    <div style="font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#64748b;margin:4px 0 8px">Details</div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #eceaf6;border-radius:12px;border-collapse:separate;overflow:hidden">{table}</table></td></tr>
  <tr><td style="padding:24px 28px 8px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>{btns}</tr></table></td></tr>
  <tr><td style="padding:18px 28px 26px;font-size:12.5px;color:#94a3b8;line-height:1.55;border-top:1px solid #f0eff7">
    You're getting this because you asked for access in VIRA. Questions about this decision? Reply to this email to reach {_e(admin)}.<br>
    Every change to your access is recorded. You can see what you can use at any time on <a href="{_e(base)}/access" style="color:#5b5bd6">My access</a>.</td></tr>
</table></td></tr></table></body></html>"""
    return subject, body


async def _send(sender: str, to: str, reply_to: str, subject: str, body: str, cc: str = None) -> None:
    from clients import get_graph_token
    token = await get_graph_token()
    if not token:
        raise RuntimeError("couldn't get a Microsoft Graph token")
    message = {"subject": subject, "body": {"contentType": "HTML", "content": body}, "toRecipients": [{"emailAddress": {"address": to}}]}
    if reply_to and reply_to.lower() != sender.lower():
        message["replyTo"] = [{"emailAddress": {"address": reply_to}}]
    if cc and cc.lower() != to.lower():
        message["ccRecipients"] = [{"emailAddress": {"address": cc}}]
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=25)) as http:
        async with http.post(f"{GRAPH}/users/{sender}/sendMail", json={"message": message, "saveToSentItems": True},
                             headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status not in (200, 202):
                data = await resp.json(content_type=None)
                raise RuntimeError(((data or {}).get("error") or {}).get("message") or f"HTTP {resp.status}")


async def send_decision(req: dict, approved: bool, until, note: str, admin_name: str, admin_email: str, by_manager: bool = False) -> str:
    """Email the person the decision. Never raises: returns 'sent' or why it wasn't, and records it."""
    import access_module as A
    to = (req.get("UserEmail") or "").strip()
    if by_manager:                                                # not sent as the manager: VIRA's mailbox (or an administrator's), replies go to the manager
        sender = MAIL_FROM or (sorted(A.ADMINS)[0] if A.ADMINS else "")
    else:
        sender = MAIL_FROM or (admin_email or "").strip()
    if not to or "@" not in to:
        status = "not sent: no email address for this person"
    elif not sender:
        status = "not sent: no sender (set VIRA_MAIL_FROM)"
    else:
        subject, body = render(req, approved, until, note, admin_name, admin_email, by_manager=by_manager)
        try:
            await _send(sender, to, admin_email, subject, body)
            status = "sent"
        except Exception as ex:
            status = f"failed: {ex}"[:300]
            print(f"[Access mail] Couldn't email {to}: {ex}")

    def record():
        _ensure_columns()
        A._db("UPDATE dbo.AccessRequests SET EmailedAt = GETDATE(), EmailStatus = ? WHERE RequestId = ?", (status, req["RequestId"]))
        A._audit(admin_email, "request.emailed" if status == "sent" else "request.email_failed",
                 f"{A.label(req['ModuleKey'])} for {req.get('UserName')} -> {to or 'no address'}" + ("" if status == "sent" else f" ({status})"))
    try:
        await asyncio.to_thread(record)
    except Exception as ex:                                       # the decision is already saved: don't fail it over the log
        print(f"[Access mail] Couldn't record the email status for request {req.get('RequestId')}: {ex}")
    return status
