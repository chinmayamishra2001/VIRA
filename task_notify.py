"""VIRA Tasks: the outbox sender, message wording, cards, emails, digests, reminders, escalation and the background loop.

Messages are written to dbo.VTaskOutbox in the same transaction as the change (task_store). This loop sends them:
- important kinds (approval requests, new assignments, rejections, delegations, completions, escalations) go by Teams
  AND email, because Teams only reaches people who have chatted with VIRA; the rest go by Teams, or email when Teams
  can't reach them;
- never to a Teams group chat: if the stored conversation is a group (is_group, or an id starting with "19:"), email;
- never to protected executives (the row is marked 'skipped' and the history says so);
- with VIRA_TASKS_NOTIFY off nothing is sent (rows are 'held' when they are written);
- 3 retries (after 1, 5 and 30 minutes), then 'failed'; each row is checked again just before sending.
The loop runs every 60 seconds; daily and weekly jobs are claimed in the database (VTaskJobs), so they run once even
with two servers and catch up after a restart. It uses no AI.
No task text is ever written to the logs: only ids, kinds and error types.
"""
import asyncio
import html
import time as _time
from datetime import date, datetime, timedelta

import task_rules as R
import task_store as S

CARD_ACTION = "vira_task"
BOTH = {"approval_request", "accept_request", "approval_reminder", "assigned", "rejected", "delegated", "completed", "escalation"}
RETRY_MINUTES = (1, 5, 30)
TICK_SECONDS = 60
ESCALATION_EVERY = 300
DECIDE_KINDS = {"approval_request", "accept_request", "approval_reminder"}

# ---------------------------------------------------------------- senders (tests replace these)


def session_conversation(email: str):
    """The stored Teams conversation for this person (None if VIRA never chatted with them in Teams)."""
    from config import bot_storage
    data = bot_storage.get_session(email) or {}
    return ((data.get("reference") or {}).get("conversation")) or None


def teams_allowed(email: str) -> bool:
    """Teams only to a one-to-one chat: a group chat could show a private approval to others."""
    try:
        conv = SESSION(email)
    except Exception as ex:
        print(f"[Tasks] Couldn't read the Teams conversation: {type(ex).__name__}")
        return False
    if not conv:
        return False
    return not (conv.get("is_group") or str(conv.get("id") or "").startswith("19:"))


async def send_teams(email: str, text: str, card: dict | None) -> bool:
    from notifications import send_proactive_notification
    return bool(await send_proactive_notification(email, text, card))


async def send_email(email: str, subject: str, body_html: str) -> bool:
    import access_mail
    import access_module as A
    sender = access_mail.MAIL_FROM or (sorted(A.ADMINS)[0] if A.ADMINS else "")
    if not sender:
        raise RuntimeError("no sender mailbox (VIRA_MAIL_FROM)")
    await access_mail._send(sender, email, None, subject, body_html)        # raises on failure
    return True


SESSION, TEAMS, EMAIL = session_conversation, send_teams, send_email


def page_url(task_id=None) -> str:
    import web_auth
    return f"{web_auth.public_url()}/tasks" + (f"?id={int(task_id)}" if task_id else "")


# ---------------------------------------------------------------- wording

def _due_text(t: dict) -> str:
    if not t.get("due"):
        return "no due date"
    return f"due {t['due']}" + (f" ({t['days_overdue']} day{'s' if t['days_overdue'] != 1 else ''} overdue)" if t.get("overdue") else "")


def _line(t: dict) -> str:
    return f"{t['key']} {t['title']} ({_due_text(t)})"


def _facts(t: dict, *extra) -> list:
    facts = [{"title": "Task", "value": f"{t['key']}: {t['title']}"},
             {"title": "From", "value": t["requester"].get("name") or t["requester"].get("email") or ""},
             {"title": "For", "value": t["assignee"].get("name") or t["assignee"].get("email") or ""},
             {"title": "Due", "value": t["due"] or "No due date"},
             {"title": "Priority", "value": t["priority"].title()}]
    return facts + [{"title": k, "value": v} for k, v in extra if v not in (None, "")]


def _card(title: str, t: dict | None, text: str = "", facts=None, actions=None, inputs=None) -> dict:
    body = [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}]
    if text:
        body.append({"type": "TextBlock", "text": text, "wrap": True})
    if facts:
        body.append({"type": "FactSet", "facts": facts})
    body += inputs or []
    acts = list(actions or [])
    if t:
        acts.append({"type": "Action.OpenUrl", "title": "Open", "url": page_url(t["id"])})
    return {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": body, "actions": acts}


def approval_card(t: dict, approval_id: int, kind: str, workload=(0, 0), note: str = "", web: bool = False,
                  state: str = "", accept: bool = False) -> dict:
    """Approve / Reject with a reason box. The buttons carry only the approval's id: who clicked is checked against the
    open approval when the click arrives (task_module.handle_card_action)."""
    who = t["assignee"].get("name") or "them"
    delegate = kind == "delegate"
    if accept:
        title = f"✋ {t['requester'].get('name') or 'Someone'} asked you to do a task"
        text = "Your manager can't be asked to approve it, so you can accept or decline it yourself."
    elif delegate:
        title = f"🔁 Approve a delegation to {who}?"
        text = "Someone wants to hand over a task to a person in your team."
    else:
        title = f"✅ Approve a task for {who}?"
        text = f"{t['requester'].get('name') or 'Someone'} asked for {who} to do this."
    facts = _facts(t, ("Description", (t.get("description") or "")[:500]),
                   ("Their tasks", f"{workload[0]} open, {workload[1]} overdue" if not accept else ""), ("Note", note))
    if state:
        return _card(title, t, state, facts)
    url = (f"/tasks?id={t['id']}" if web else page_url(t["id"]))
    yes, no = ("Accept", "Decline") if accept else ("Approve", "Reject")
    inputs = [{"type": "Input.Text", "id": "reason", "placeholder": "Reason (needed to " + no.lower() + ")", "isMultiline": True,
               "maxLength": S.MAX_REASON}]
    actions = [{"type": "Action.Submit", "title": yes, "style": "positive", "data": {"action": CARD_ACTION, "op": "approve", "approval": approval_id}},
               {"type": "Action.Submit", "title": no, "style": "destructive", "data": {"action": CARD_ACTION, "op": "reject", "approval": approval_id}},
               {"type": "Action.OpenUrl", "title": "Open", "url": url}]
    card = _card(title, None, text, facts, actions, inputs)
    return card


def completed_card(t: dict, note: str, by: str, on_time) -> dict:
    when = "on time" if on_time else "late" if on_time is False else "(no due date)"
    inputs = [{"type": "Input.Text", "id": "reason", "placeholder": "Why reopen? (needed to reopen)", "isMultiline": True, "maxLength": S.MAX_REASON}]
    actions = [{"type": "Action.Submit", "title": "Reopen", "data": {"action": CARD_ACTION, "op": "reopen", "id": t["id"]}}]
    return _card(f"🎉 {by or 'The assignee'} finished {t['key']}", t, f"{t['title']}: finished {when}.",
                 [{"title": "Completion note", "value": note or ""}], actions, inputs)


def render(kind: str, t: dict | None, payload: dict, items: list | None = None, workload=(0, 0)) -> dict:
    """subject, text (Teams), html (email) and card for one message. t: task_store.task_dict (or None for digests)."""
    p = payload or {}
    card = None
    if kind in DECIDE_KINDS:
        remind = "Reminder: " if kind == "approval_reminder" else ""
        accept = kind == "accept_request" or p.get("accept")
        subject = f"{remind}{'Please accept' if accept else 'Approval needed'}: {t['key']} {t['title']}"
        text = (f"{remind}{t['requester'].get('name')} asked for {t['assignee'].get('name')} to do {_line(t)}. "
                + ("You can accept or decline it." if accept else "Please approve or reject it."))
        if p.get("escalated"):
            text = f"This request has waited 3 working days, so you can now decide too. {text}"
        card = approval_card(t, p.get("approval_id"), p.get("kind") or "assign", workload, accept=bool(accept))
    elif kind == "assigned":
        by = p.get("delegated_by")
        subject = f"New task: {t['key']} {t['title']}"
        text = (f"{by} delegated a task to you: " if by else f"{t['requester'].get('name')} gave you a task: ") + _line(t) + "."
        if p.get("note"):
            text += f" Note: {p['note']}"
        card = _card(f"📌 {subject}", t, text, _facts(t))
    elif kind == "assigned_info":
        subject = f"For your information: {t['key']} for {t['assignee'].get('name')}"
        text = f"{t['requester'].get('name')} gave {t['assignee'].get('name')} (in your team) a task: {_line(t)}. No action is needed."
    elif kind == "approved":
        subject = f"Approved: {t['key']} {t['title']}"
        text = f"Your task {t['key']} for {t['assignee'].get('name')} was approved and has reached them."
    elif kind == "rejected":
        subject = f"Not approved: {t['key']} {t['title']}"
        text = (f"Your task {t['key']} for {t['assignee'].get('name') if not p.get('reassign') else 'the new assignee'} was not approved"
                f"{' by ' + p['by'] if p.get('by') else ''}. Reason: {p.get('reason') or '-'}. You can reassign or cancel it on the Tasks page.")
    elif kind == "delegated":
        subject = f"Delegated: {t['key']} {t['title']}"
        text = f"{p.get('from') or 'The assignee'} delegated {t['key']} to {p.get('to') or t['assignee'].get('name')}."
    elif kind == "delegation_approved":
        subject = f"Delegation approved: {t['key']}"
        text = f"Your delegation of {t['key']} to {p.get('to')} was approved. You now watch the task."
    elif kind == "delegation_rejected":
        subject = f"Delegation not approved: {t['key']}"
        text = f"Your delegation of {t['key']} to {p.get('to')} was not approved. Reason: {p.get('reason') or '-'}. The task stays with you."
    elif kind == "unassigned":
        subject = f"Reassigned: {t['key']}"
        text = f"{t['key']} {t['title']} was given to {p.get('to') or 'someone else'}. You no longer need to work on it."
    elif kind == "completed":
        when = "on time" if p.get("on_time") else "late" if p.get("on_time") is False else "(no due date)"
        subject = f"Done: {t['key']} {t['title']}"
        text = f"{p.get('by') or 'The assignee'} finished {t['key']} {t['title']} {when}. Completion note: {p.get('note') or '-'}"
        card = completed_card(t, p.get("note"), p.get("by"), p.get("on_time"))
    elif kind == "reopened":
        subject = f"Reopened: {t['key']} {t['title']}"
        text = f"{p.get('by') or 'The requester'} reopened {_line(t)}. Reason: {p.get('reason') or '-'}"
    elif kind == "cancelled":
        subject = f"Cancelled: {t['key']} {t['title']}"
        text = f"{p.get('by') or 'The requester'} cancelled {t['key']} {t['title']}. You no longer need to work on it."
    elif kind == "blocked":
        subject = f"Blocked: {t['key']} {t['title']}"
        text = f"{p.get('by') or 'The assignee'} marked {t['key']} {t['title']} as blocked. Reason: {p.get('reason') or '-'}"
    elif kind in ("due_changed", "priority_changed"):
        what = "due date" if kind == "due_changed" else "priority"
        subject = f"New {what}: {t['key']} {t['title']}"
        text = f"{p.get('by') or 'The requester'} changed the {what} of {t['key']} {t['title']} from {p.get('old') or 'none'} to {p.get('new') or 'none'}."
    elif kind == "assignee_disabled":
        subject = f"Needs a new assignee: {t['key']}"
        text = f"The account of {t['assignee'].get('name')}, who has {t['key']} {t['title']}, is disabled. Please reassign it on the Tasks page."
    elif kind == "approval_escalated_info":
        subject = f"Still waiting for approval: {t['key']}"
        text = (f"Your request {t['key']} has waited 3 working days for approval. "
                + (f"{p['to']} can now decide too." if p.get("to") else "There is no one above the approver to ask, so it is still with them."))
    elif kind == "escalation":
        stages = {i.get("stage") for i in items or []}
        top = max(stages) if stages else 1
        subject = {1: "Due tomorrow", 2: "Due today", 3: "Overdue", 4: "Overdue: escalated"}[top] + \
            (f": {items[0]['task']['key']}" if len(items) == 1 else f": {len(items)} tasks")
        lines = []
        for i in items:
            tt = i["task"]
            why = {1: "due tomorrow: finish it and add your completion note", 2: "due today",
                   3: "overdue (escalated to the direct manager)", 4: "overdue (escalated to the head of department)"}[i["stage"]]
            extra = f"; last activity {i['last_activity']}" if i.get("last_activity") else ""
            if i.get("blocked_reason"):
                extra += f"; blocked: {i['blocked_reason']}"
            lines.append(f"• {tt['key']} {tt['title']} ({tt['assignee'].get('name')}): {why}, {_due_text(tt)}{extra}")
        text = "Tasks that need attention:\n" + "\n".join(lines)
    elif kind == "digest":
        sections = [(name, rows) for name, rows in (("Due today", p.get("due_today")), ("Overdue", p.get("overdue")),
                                                     ("No activity for 5 working days", p.get("idle"))) if rows]
        subject = "Your tasks today"
        text = "\n\n".join(f"{name}:\n" + "\n".join(f"• {_line(x)}" for x in rows) for name, rows in sections)
    elif kind == "weekly":
        subject = "Your team's tasks this week"
        text = (f"Open: {p.get('open', 0)} · Overdue: {p.get('overdue', 0)} · Completed last week: {p.get('completed', 0)} · "
                f"On time: {p.get('on_time_text', '–')}")
        if p.get("overdue_tasks"):
            text += "\nOverdue:\n" + "\n".join(f"• {o['key']} {o['title']} ({o['assignee']}, due {o['due']})" for o in p["overdue_tasks"][:10])
    else:
        subject, text = "VIRA Tasks", (_line(t) if t else "")
    link = page_url(t["id"]) if t else page_url()
    body = "<br>".join(html.escape(x) for x in text.split("\n"))
    mail = (f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#14122a">'
            f'<p style="margin:0 0 12px">{body}</p>'
            f'<p><a href="{html.escape(link)}" style="display:inline-block;background:#5b5bd6;color:#fff;padding:8px 14px;'
            f'border-radius:8px;text-decoration:none">Open in VIRA Tasks</a></p>'
            f'<p style="color:#625f7d;font-size:12px">Decisions are made on the page after you sign in; opening this link changes nothing.</p></div>')
    return {"subject": subject, "text": text, "html": mail, "card": card}


# ---------------------------------------------------------------- is it still worth sending?

ESCALATION_KINDS = {"escalation"}


def still_relevant(kind: str, row: dict | None, payload: dict, approval: dict | None = None) -> bool:
    """Checked just before sending: a message about a task that was finished, cancelled or moved is skipped."""
    if kind in ("digest", "weekly"):
        return True
    if not row:
        return False
    status = row["Status"]
    if kind in ESCALATION_KINDS:
        due = R.parse_due(row.get("DueDate"))
        return status in R.OPEN and bool(due) and due.isoformat() == payload.get("due") and \
            (row.get("AssigneeOid") or "").lower() == (payload.get("assignee") or (row.get("AssigneeOid") or "")).lower()
    if kind in DECIDE_KINDS:
        return bool(approval) and approval.get("Status") == "pending"
    if kind == "assigned":
        return status not in ("cancelled", "rejected")
    if kind == "assignee_disabled":
        return status in R.OPEN
    return True


# ---------------------------------------------------------------- sending the outbox

def _retry(attempts: int):
    """Minutes until the next try, or None when the retries are used up."""
    return RETRY_MINUTES[attempts - 1] if 1 <= attempts <= len(RETRY_MINUTES) else None


async def deliver(email: str, kind: str, message: dict) -> tuple:
    """(teams_ok, email_ok, error). Important kinds by both; the rest by Teams, else email. Never to a group chat."""
    import executive_protection
    if executive_protection.is_protected(email):
        return None, None, "protected"
    teams_ok = email_ok = None
    error = None
    if teams_allowed(email):
        try:
            teams_ok = await TEAMS(email, message["text"], message.get("card"))
        except Exception as ex:
            teams_ok, error = False, f"teams: {type(ex).__name__}"
    if kind in BOTH or not teams_ok:
        try:
            email_ok = await EMAIL(email, message["subject"], message["html"])
        except Exception as ex:
            email_ok, error = False, f"email: {type(ex).__name__}: {str(ex)[:120]}"
    return teams_ok, email_ok, error


async def send_outbox(today: date | None = None) -> int:
    """Send what is waiting. Escalations for the same person claimed together go as one message."""
    today = today or date.today()
    rows = await asyncio.to_thread(S.claim_outbox)
    if not rows:
        return 0
    tasks = await asyncio.to_thread(S.rows_by_id, {r["TaskId"] for r in rows if r.get("TaskId")})
    approvals = {}
    for r in rows:
        aid = (r["Payload"] or {}).get("approval_id")
        if r["Kind"] in DECIDE_KINDS and aid:
            approvals[aid] = await asyncio.to_thread(S.approval, aid)
    groups, singles = {}, []
    for r in rows:
        if r["Kind"] == "escalation":
            groups.setdefault(r["ToEmail"], []).append(r)
        else:
            singles.append([r])
    for batch in list(groups.values()) + singles:
        try:
            await _send_batch(batch, tasks, approvals, today)
        except Exception as ex:                       # one failing message must not stop the rest
            print(f"[Tasks] Couldn't send outbox {[b['Id'] for b in batch]}: {type(ex).__name__}")
            for b in batch:
                await asyncio.to_thread(S.finish_outbox, b["Id"], "waiting", b["Attempts"] + 1, error=type(ex).__name__,
                                        retry_minutes=_retry(b["Attempts"] + 1) or 30)
    return len(rows)


async def _send_batch(batch: list, tasks: dict, approvals: dict, today: date) -> None:
    kind, email = batch[0]["Kind"], batch[0]["ToEmail"]
    live = []
    for r in batch:
        row = tasks.get(r.get("TaskId"))
        ap = approvals.get((r["Payload"] or {}).get("approval_id"))
        if still_relevant(kind, row, r["Payload"], ap):
            live.append(r)
        else:
            await asyncio.to_thread(S.finish_outbox, r["Id"], "skipped", r["Attempts"], error="no longer relevant")
    if not live:
        return
    first = live[0]
    t = S.task_dict(tasks[first["TaskId"]], today) if first.get("TaskId") in tasks else None
    if kind == "escalation":
        items = []
        for r in live:
            tt = S.task_dict(tasks[r["TaskId"]], today)
            items.append({"task": tt, "stage": r["Payload"].get("stage"), "last_activity": (tt.get("last_activity_at") or "")[:10],
                          "blocked_reason": r["Payload"].get("blocked_reason")})
        message = render(kind, t, first["Payload"], items)
    elif kind == "digest":
        payload = dict(first["Payload"])
        ids = {i for k in ("due_today", "overdue", "idle") for i in payload.get(k) or []}
        rows = await asyncio.to_thread(S.rows_by_id, ids) if ids else {}
        for k in ("due_today", "overdue", "idle"):
            payload[k] = [S.task_dict(rows[i], today) for i in payload.get(k) or [] if i in rows and rows[i]["Status"] in R.OPEN]
        if not any(payload[k] for k in ("due_today", "overdue", "idle")):
            await asyncio.to_thread(S.finish_outbox, first["Id"], "skipped", first["Attempts"], error="nothing left to say")
            return
        message = render(kind, None, payload)
    else:
        workload = (0, 0)
        if kind in DECIDE_KINDS and t:
            ap = approvals.get(first["Payload"].get("approval_id")) or {}
            workload = await asyncio.to_thread(S.workload, ap.get("ToOid") or t["assignee"]["oid"], today)
            if ap.get("Kind") == "assign" and t["status"] == "pending_approval":
                t = dict(t, assignee={"oid": ap.get("ToOid"), "email": ap.get("ToEmail"), "name": ap.get("ToName")})
            elif ap.get("ToOid"):
                t = dict(t, assignee={"oid": ap.get("ToOid"), "email": ap.get("ToEmail"), "name": ap.get("ToName")})
        message = render(kind, t, first["Payload"], workload=workload)
    teams_ok, email_ok, error = await deliver(email, kind, message)
    for r in live:
        attempts = r["Attempts"] + 1
        if error == "protected":
            await asyncio.to_thread(S.finish_outbox, r["Id"], "skipped", r["Attempts"], error="protected executive",
                                    task_id=r.get("TaskId"), event=("message_skipped", {"kind": kind, "why": "protected executive"}))
        elif teams_ok or email_ok:
            await asyncio.to_thread(S.finish_outbox, r["Id"], "sent", attempts, teams_ok, email_ok, error)
        else:
            wait = _retry(attempts)
            await asyncio.to_thread(S.finish_outbox, r["Id"], "waiting" if wait else "failed", attempts, teams_ok, email_ok,
                                    error or "not delivered", wait)
    if not (teams_ok or email_ok) and error != "protected":
        print(f"[Tasks] Message {kind} not delivered ({error or 'no channel'}); outbox {[r['Id'] for r in live]}")


# ---------------------------------------------------------------- planning (pure: tested with a fake clock)

def plan_escalations(rows: list, chains: dict, now: datetime) -> list:
    """For each open task with a due date: the latest stage that applies now, and who gets it (one entry per person,
    whatever roles they fill). [{"task_id", "stage", "oid", "email", "due", "roles"}]"""
    out = []
    for row in rows:
        due = R.parse_due(row.get("DueDate"))
        stage = R.escalation_stage(due, row["Status"], now)
        if not stage:
            continue
        chain = chains.get(row["Id"]) or []
        people = {"assignee": (row.get("AssigneeOid"), row.get("AssigneeEmail")),
                  "requester": (row.get("RequesterOid"), row.get("RequesterEmail")),
                  "requester_info": (row.get("RequesterOid"), row.get("RequesterEmail")),
                  "direct_manager": (chain[0]["oid"], chain[0]["email"]) if len(chain) > 0 else (None, None),
                  "next_manager": (chain[1]["oid"], chain[1]["email"]) if len(chain) > 1 else (None, None)}
        by_oid = {}
        for role in R.STAGE_TO[stage]:
            oid, email = people[role]
            if not oid or not email:
                continue
            entry = by_oid.setdefault(str(oid).lower(), {"task_id": row["Id"], "stage": stage, "oid": str(oid).lower(),
                                                        "email": str(email).lower(), "due": due.isoformat(), "roles": []})
            entry["roles"].append(role)
        out += list(by_oid.values())
    return out


def plan_digest(rows: list, today: date) -> dict:
    """assignee email -> {"due_today": [ids], "overdue": [ids], "idle": [ids]} (empty sections left out; nobody with
    nothing to hear about is listed)."""
    out = {}
    if not R.is_working_day(today):
        return out
    for row in rows:
        if row["Status"] not in R.OPEN or not row.get("AssigneeEmail"):
            continue
        due = R.parse_due(row.get("DueDate"))
        section = "due_today" if due == today else "overdue" if R.is_overdue(due, row["Status"], today) else None
        idle = R.is_stale(row["Status"], S._local_date(row.get("LastActivityAt")) or today, today)
        if not section and not idle:
            continue
        mine = out.setdefault(row["AssigneeEmail"].lower(), {})
        if section:
            mine.setdefault(section, []).append(row["Id"])
        if idle:
            mine.setdefault("idle", []).append(row["Id"])
    return out


# ---------------------------------------------------------------- the jobs

async def run_escalations(now: datetime) -> int:
    rows = await asyncio.to_thread(S.open_tasks)
    rows = [r for r in rows if r.get("DueDate")]
    if not rows:
        return 0
    chains = await asyncio.to_thread(S.chains, [r["Id"] for r in rows])
    plan = plan_escalations(rows, chains, now)
    by_id = {r["Id"]: r for r in rows}
    new = 0
    for p in plan:
        try:
            row = by_id[p["task_id"]]
            reason = await asyncio.to_thread(S.last_reason, row["Id"]) if row["Status"] == "blocked" else None
            key = R.escalation_key(row["Id"], p["stage"], R.parse_due(row["DueDate"]), p["oid"])
            payload = {"stage": p["stage"], "due": p["due"], "roles": p["roles"], "assignee": (row.get("AssigneeOid") or "").lower(),
                       "blocked_reason": reason}
            new += await asyncio.to_thread(S.queue, row["Id"], p["email"], "escalation", payload, key,
                                           ("escalation", {"stage": p["stage"], "due": p["due"]}) if "assignee" in p["roles"] else None)
        except Exception as ex:
            print(f"[Tasks] Escalation for VT-{p['task_id']} failed: {type(ex).__name__}")
    return new


async def run_digest(today: date) -> int:
    rows = await asyncio.to_thread(S.open_tasks)
    sent = 0
    for email, sections in plan_digest(rows, today).items():
        try:
            sent += await asyncio.to_thread(S.queue, None, email, "digest", sections, f"digest:{today.isoformat()}:{email}")
        except Exception as ex:
            print(f"[Tasks] Digest failed: {type(ex).__name__}")
    return sent


async def run_approvals(today: date) -> int:
    """Approvals waiting: a reminder after 1 working day; after 3 the next manager up may also decide, and the
    requester is told (only told, when there is nobody above or they are protected)."""
    import task_hierarchy as H
    done = 0
    pending = await asyncio.to_thread(S.pending_approvals)
    tasks = await asyncio.to_thread(S.rows_by_id, {a["TaskId"] for a in pending}) if pending else {}
    admins = await asyncio.to_thread(_admins) if pending else []
    for a in pending:
        try:
            row = tasks.get(a["TaskId"])
            if not row:
                continue
            stage = R.approval_stage(S._local_date(a["CreatedAt"]), today)
            requester_email = row["RequesterEmail"] if a["Kind"] == "assign" else row.get("AssigneeEmail")
            if stage and not a.get("RemindedAt"):
                to = ([a["ApproverEmail"]] if a["ApproverKind"] == "manager" else [a["ToEmail"]] if a["ApproverKind"] == "receiver" else admins)
                for email in to:
                    await asyncio.to_thread(S.queue, a["TaskId"], email, "approval_reminder",
                                            {"approval_id": a["Id"], "kind": a["Kind"], "accept": a["ApproverKind"] == "receiver"},
                                            f"VT-{a['TaskId']}:apremind:{a['Id']}:{(email or '').lower()}")
                await asyncio.to_thread(S.mark_reminded, a["Id"])
                done += 1
            if stage == "escalate" and not a.get("EscalatedOid"):
                nxt = None
                if a["ApproverKind"] == "manager":
                    chain = await H.chain(a["ToOid"])
                    if chain is not None:
                        oids = [str(m.get("oid") or "").lower() for m in chain]
                        at = oids.index((a["ApproverOid"] or "").lower()) if (a["ApproverOid"] or "").lower() in oids else -1
                        above = [m for m in chain[at + 1:] if m.get("enabled", True) is not False] if at >= 0 else []
                        nxt = above[0] if above and not above[0].get("protected") else None
                if nxt:
                    await asyncio.to_thread(S.set_escalated, a["Id"], nxt)
                    await asyncio.to_thread(S.queue, a["TaskId"], nxt["email"], "approval_request",
                                            {"approval_id": a["Id"], "kind": a["Kind"], "escalated": True},
                                            f"VT-{a['TaskId']}:apesc:{a['Id']}:{nxt['email']}",
                                            ("approval_escalated", {"to": nxt.get("name")}))
                await asyncio.to_thread(S.queue, a["TaskId"], requester_email, "approval_escalated_info",
                                        {"to": nxt.get("name") if nxt else None},
                                        f"VT-{a['TaskId']}:apescinfo:{a['Id']}:{(requester_email or '').lower()}")
                done += 1
        except Exception as ex:
            print(f"[Tasks] Approval reminder for VT-{a.get('TaskId')} failed: {type(ex).__name__}")
    return done


def _admins() -> list:
    import access_module as A
    try:
        return sorted(A._admin_emails())
    except Exception as ex:
        print(f"[Tasks] Couldn't list administrators: {type(ex).__name__}")
        return sorted(A.ADMINS)


async def run_weekly(today: date) -> int:
    """Monday: each manager's team summary for last week, only if the team has tasks."""
    start = today - timedelta(days=today.weekday() + 7)
    end = start + timedelta(days=6)
    sent = 0
    for m in await asyncio.to_thread(S.team_managers):
        try:
            rep = await asyncio.to_thread(S.report, m["ManagerOid"], "team", start, end, today)
            if not (rep["open"] or rep["completed"] or rep["overdue"]):
                continue
            payload = {k: rep[k] for k in ("open", "overdue", "completed", "on_time_text")}
            payload["overdue_tasks"] = rep["overdue_tasks"][:10]
            sent += await asyncio.to_thread(S.queue, None, m["ManagerEmail"], "weekly", payload,
                                            f"weekly:{start.isoformat()}:{m['ManagerEmail'].lower()}")
        except Exception as ex:
            print(f"[Tasks] Weekly summary failed: {type(ex).__name__}")
    return sent


async def run_refresh(today: date) -> int:
    """Overnight: refresh each open task's chain; flag tasks whose assignee's account is now disabled. A directory
    failure keeps the existing chain (tried again the next night)."""
    import task_hierarchy as H
    rows = await asyncio.to_thread(S.open_tasks)
    by_assignee = {}
    for r in rows:
        by_assignee.setdefault((r["AssigneeOid"] or "").lower(), []).append(r)
    chains = await asyncio.to_thread(S.chains, [r["Id"] for r in rows]) if rows else {}
    refreshed = 0
    for oid, tasks in by_assignee.items():
        try:
            status, person = await H.user(oid)
            if status == "ok" and person and person.get("enabled") is False:
                for r in tasks:
                    chain = chains.get(r["Id"]) or []
                    for email in {(r.get("RequesterEmail") or "").lower(), (chain[0]["email"] or "").lower() if chain else ""} - {""}:
                        await asyncio.to_thread(S.queue, r["Id"], email, "assignee_disabled", {},
                                                f"VT-{r['Id']}:disabled:{oid}:{email}", ("assignee_disabled", {}))
            chain = await H.chain(oid, fresh=True)
            if chain is not None:
                refreshed += await asyncio.to_thread(S.refresh_chain, oid, chain)
        except Exception as ex:
            print(f"[Tasks] Chain refresh failed for one assignee: {type(ex).__name__}")
    return refreshed


# ---------------------------------------------------------------- the loop

async def tick(now: datetime | None = None, state: dict | None = None) -> None:
    """One pass: send, then the jobs that are due. Each job is claimed in the database (once per day or week)."""
    now = now or datetime.now()
    state = state if state is not None else {}
    today = now.date()
    await asyncio.to_thread(S._ensure)
    await send_outbox(today)
    if _time.time() - state.get("escalated", 0) >= ESCALATION_EVERY:
        state["escalated"] = _time.time()
        await run_escalations(now)
    if R.digest_due(now) and await asyncio.to_thread(S.claim_job, f"digest:{today.isoformat()}"):
        await run_digest(today)
    if R.digest_due(now) and await asyncio.to_thread(S.claim_job, f"approvals:{today.isoformat()}"):
        await run_approvals(today)
    if R.weekly_due(now) and await asyncio.to_thread(S.claim_job, f"weekly:{today.isoformat()}"):
        await run_weekly(today)
    if now.hour >= 1 and await asyncio.to_thread(S.claim_job, f"refresh:{today.isoformat()}"):
        await run_refresh(today)


async def loop() -> None:
    if not S.runner_on():
        print("[Tasks] The runner is off on this server (PLAYGROUND, or VIRA_TASKS_RUNNER=off): no task messages or reminders here.")
        return
    await asyncio.sleep(25)
    print("[Tasks] Runner started.")
    state = {}
    while True:
        try:
            await tick(state=state)
        except Exception as ex:
            print(f"[Tasks] Runner error: {type(ex).__name__}")
        await asyncio.sleep(TICK_SECONDS)
