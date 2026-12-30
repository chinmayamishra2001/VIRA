"""
Emails about app feedback (Rate VIRA Web), to the person who sent it:

- "received": right after they send it, with everything they sent and a reference number.
- "status":   when a reviewer changes its status (reviewing, planned, done, closed).
- "reply":    when a reviewer replies (with the status at that moment).

Each email repeats the details of the feedback and shows where it is (Received > Reviewing > Planned > Done).
Sent with Microsoft Graph (application Mail.Send) from VIRA_MAIL_FROM when it is set; otherwise from the reviewer who
acted, or, for "received", from the first VIRA administrator. Every email (sent or not) is logged in dbo.AppFeedbackEmails.
"""

import asyncio
import html

import access_module as A
import web_auth

_ready = False
AREAS_TEXT = None
STEPS = [("new", "Received"), ("reviewing", "Reviewing"), ("planned", "Planned"), ("done", "Done")]
STATUS_TEXT = {"new": "Received", "reviewing": "Being reviewed", "planned": "Planned", "done": "Done", "closed": "Closed"}
KIND_TEXT = {"feedback": "Feedback", "idea": "Idea", "problem": "Problem"}


def _ensure() -> None:
    global _ready
    if _ready:
        return
    A._db("""
IF OBJECT_ID('dbo.AppFeedbackEmails') IS NULL
BEGIN
    CREATE TABLE dbo.AppFeedbackEmails (
        EmailId INT IDENTITY(1,1) PRIMARY KEY,
        FeedbackId INT NOT NULL,
        At DATETIME NOT NULL CONSTRAINT DF_AppFeedbackEmails_At DEFAULT GETDATE(),
        Kind NVARCHAR(12) NOT NULL,                   -- received | status | reply
        ToEmail NVARCHAR(200) NULL,
        FromEmail NVARCHAR(200) NULL,
        Subject NVARCHAR(300) NULL,
        Result NVARCHAR(300) NOT NULL,                -- sent | not sent: ... | failed: ...
        Actor NVARCHAR(200) NULL);
    CREATE INDEX IX_AppFeedbackEmails_Feedback ON dbo.AppFeedbackEmails (FeedbackId, EmailId);
END""")
    _ready = True


def emails_for(ids: list) -> dict:
    _ensure()
    out = {i: [] for i in ids}
    if ids:
        for e in A._db(f"SELECT * FROM dbo.AppFeedbackEmails WHERE FeedbackId IN ({','.join('?' * len(ids))}) ORDER BY EmailId",
                       tuple(ids), fetch=True):
            out[e["FeedbackId"]].append({"kind": e["Kind"], "at": A._iso(e["At"]), "to": e["ToEmail"], "result": e["Result"]})
    return out


def _e(v) -> str:
    return html.escape(str(v or ""), quote=True)


def _tracker(status: str) -> str:
    if status == "closed":
        return ('<div style="display:inline-block;padding:6px 14px;border-radius:99px;background:#f1f1f8;color:#64748b;font-size:13px;font-weight:700">'
                'Closed</div>')
    reached = [k for k, _ in STEPS].index(status) if status in [k for k, _ in STEPS] else 0
    cells = []
    for i, (_, text) in enumerate(STEPS):
        on = i <= reached
        cells.append(f"""<td align="center" style="padding:0 2px;width:25%">
          <div style="height:6px;border-radius:99px;background:{'#5b5bd6' if on else '#e8e7f3'}"></div>
          <div style="margin-top:6px;font-size:12px;font-weight:{'700' if i == reached else '500'};color:{'#14122a' if on else '#94a3b8'}">{'&#10003; ' if on and i < reached else ''}{text}</div></td>""")
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{"".join(cells)}</tr></table>'


def render(r: dict, kind: str, actor_name: str = None, reply: str = None, old_status: str = None) -> tuple:
    """(subject, html) for one feedback email. r is an AppFeedback row (Status already updated)."""
    import app_feedback as F
    base = web_auth.public_url()
    first = (r.get("UserName") or "there").split()[0]
    who = actor_name or "The VIRA team"
    status = r["Status"]
    ref = f"#{r['FeedbackId']}"
    if kind == "received":
        subject = f"Thanks for your feedback about VIRA ({ref})"
        title, lead = "We've got your feedback", (
            "Thank you for taking the time to tell us what you think. It goes straight to the team that builds VIRA. "
            "Here's a copy of what you sent. We'll email you when someone looks at it, replies, or plans a change.")
        if r["Rating"] <= 2 or r["Kind"] == "problem":
            lead += " We're sorry it hasn't been great; we'll look into it."
    elif kind == "reply":
        subject = f"Re: your feedback about VIRA ({ref})"
        title, lead = f"{who} replied to your feedback", f"Thanks for helping us make VIRA better. <b>{_e(who)}</b> replied to what you sent:"
    else:
        msgs = {"reviewing": ("The team is looking at your feedback", "is now looking at what you sent."),
                "planned": ("Your feedback is planned", "has planned work based on what you sent. We'll let you know when it's done."),
                "done": ("Done: thanks to your feedback", "has finished the work on what you sent. It's in VIRA now."),
                "closed": ("Your feedback has been closed", "has closed what you sent. Thank you for taking the time to share it."),
                "new": ("Your feedback is back in the queue", "has put what you sent back in the queue.")}
        title, tail = msgs.get(status, ("Update on your feedback", "updated what you sent."))
        subject = f"{title} ({ref})"
        lead = f"<b>{_e(who)}</b> {tail}"
        if old_status and old_status != status:
            lead += f" Status: <b>{STATUS_TEXT.get(old_status, old_status)}</b> &rarr; <b>{STATUS_TEXT.get(status, status)}</b>."

    stars = ("<span style=\"color:#f59e0b;font-size:18px;letter-spacing:2px\">" + "&#9733;" * r["Rating"] + "</span>"
             "<span style=\"color:#d9d7ea;font-size:18px;letter-spacing:2px\">" + "&#9733;" * (5 - r["Rating"]) + f"</span> <span style=\"color:#64748b\">{r['Rating']} of 5</span>")
    tags = ", ".join(t for t in (r.get("Tags") or "").split("|") if t)
    rows = [("Reference", ref), ("Sent on", r["CreatedDate"].strftime("%d %b %Y, %H:%M")), ("Your rating", stars),
            ("Type", KIND_TEXT.get(r["Kind"], r["Kind"])), ("About", F.AREAS.get(r["Area"], r["Area"])),
            ("You picked", _e(tags)), ("Your feedback", _e(r.get("Comment")).replace("\n", "<br>")),
            ("Your recommendation", _e(r.get("Recommendation")).replace("\n", "<br>")), ("Status", f"<b>{STATUS_TEXT.get(status, status)}</b>")]
    table = "".join(f"""<tr><td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#64748b;font-size:13px;width:150px;vertical-align:top">{k}</td>
        <td style="padding:10px 14px;border-top:1px solid #eceaf6;color:#14122a;font-size:14px;vertical-align:top">{v}</td></tr>""" for k, v in rows if v)
    quote = (f"""<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 20px"><tr>
        <td style="border-left:4px solid #5b5bd6;background:#f4f3ff;border-radius:0 10px 10px 0;padding:12px 16px">
        <div style="font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#5b5bd6;margin-bottom:4px">Reply from {_e(who)}</div>
        <div style="font-size:14.5px;color:#14122a;line-height:1.55">{_e(reply).replace(chr(10), '<br>')}</div></td></tr></table>""") if reply else ""
    body = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{_e(subject)}</title></head>
<body style="margin:0;padding:0;background:#f5f6fb">
<div style="display:none;max-height:0;overflow:hidden">{_e(title)}. Reference {ref}.</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f5f6fb"><tr><td align="center" style="padding:28px 12px">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e8e7f3;font-family:'Segoe UI',Helvetica,Arial,sans-serif">
  <tr><td bgcolor="#7c3aed" style="background:#7c3aed;background-image:linear-gradient(135deg,#4f46e5,#8b5cf6 60%,#c026d3);padding:22px 28px">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
      <td style="color:#ffffff;font-size:18px;font-weight:700">VIRA <span style="font-weight:400;opacity:.85">&middot; Your feedback</span></td>
      <td align="right" style="color:#ffffff;font-size:13px;opacity:.85">{ref}</td></tr></table></td></tr>
  <tr><td style="padding:28px 28px 6px"><div style="font-size:21px;font-weight:700;color:#14122a;line-height:1.25">{_e(title)}</div></td></tr>
  <tr><td style="padding:12px 28px 0;font-size:15px;line-height:1.6;color:#334155">
    <p style="margin:0 0 14px">Hi {_e(first)},</p><p style="margin:0 0 18px">{lead}</p>{quote}</td></tr>
  <tr><td style="padding:0 28px 18px">{_tracker(status)}</td></tr>
  <tr><td style="padding:0 28px">
    <div style="font-size:12px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#64748b;margin:4px 0 8px">What you sent</div>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #eceaf6;border-radius:12px;border-collapse:separate;overflow:hidden">{table}</table></td></tr>
  <tr><td style="padding:24px 28px 8px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>
    <td style="padding:0 8px 0 0"><a href="{_e(base)}/feedback#mine" style="display:inline-block;padding:11px 20px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;background:#5b5bd6;color:#ffffff;border:1px solid #5b5bd6">See my feedback</a></td>
    <td><a href="{_e(base)}/feedback" style="display:inline-block;padding:11px 20px;border-radius:10px;font-size:14px;font-weight:600;text-decoration:none;background:#ffffff;color:#14122a;border:1px solid #d9d7ea">Send more</a></td></tr></table></td></tr>
  <tr><td style="padding:18px 28px 26px;font-size:12.5px;color:#94a3b8;line-height:1.55;border-top:1px solid #f0eff7">
    You're getting this because you sent feedback about VIRA. {"Reply to this email to reach " + _e(who) + "." if kind != "received" else "Keep this email for your records."}</td></tr>
</table></td></tr></table></body></html>"""
    return subject, body


async def send(r: dict, kind: str, actor: dict = None, reply: str = None, old_status: str = None) -> str:
    """Email the person who sent the feedback. Never raises; logs the result and returns it."""
    import access_mail
    actor = actor or {}
    to = (r.get("UserEmail") or "").strip()
    admins = sorted(A.ADMINS)
    sender = access_mail.MAIL_FROM or (actor.get("email") or "").strip() or (admins[0] if admins else "")
    subject = None
    if not to or "@" not in to:
        result = "not sent: no email address"
    elif not sender:
        result = "not sent: no sender (set VIRA_MAIL_FROM)"
    else:
        subject, body = render(r, kind, actor.get("name"), reply, old_status)
        try:
            await access_mail._send(sender, to, actor.get("email") or "", subject, body)
            result = "sent"
        except Exception as ex:
            result = f"failed: {ex}"[:300]
            print(f"[Feedback mail] Couldn't email {to}: {ex}")
    def log():
        _ensure()
        A._db("""INSERT INTO dbo.AppFeedbackEmails (FeedbackId, Kind, ToEmail, FromEmail, Subject, Result, Actor)
                 VALUES (?, ?, ?, ?, ?, ?, ?)""", (r["FeedbackId"], kind, to, sender or None, (subject or "")[:300] or None, result, actor.get("email")))
    try:
        await asyncio.to_thread(log)
    except Exception as ex:                                       # keep the promise above: never raises
        print(f"[Feedback mail] Couldn't log the email for feedback {r.get('FeedbackId')}: {ex}")
    return result
