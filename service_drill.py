import asyncio
import io
from datetime import datetime

from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import csat_export
import doc_module
import service_performance as sp
from ld_module import FILE_CONSENT_CARD, _is_personal_chat

ACTIONS = ("sp_drill", "sp_excel")
TITLES = {"overdue": "Overdue tickets", "unassigned": "Unassigned tickets", "issue": "Tickets for this issue"}


def _naive(value):
    when = sp._when(value)
    return when.replace(tzinfo=None) if when else None


def _due_text(ticket, now):
    due = sp._when(ticket.get("due_by"))
    if not due:
        return "-"
    late = (now - due).days
    return f"{due:%d %b} ({late} days late)" if due < now and late >= 1 else f"{due:%d %b}" + (" (late)" if due < now else "")


def pick(kind: str, lists: dict, issue: str = None) -> list:
    now = lists["as_of"]
    if kind == "overdue":
        chosen = [t for t in lists["open"] if (sp._when(t.get("due_by")) or now) < now]
    elif kind == "unassigned":
        chosen = [t for t in lists["open"] if not t.get("responder_id")]
    else:
        chosen = [t for t in lists["period"] if t.get("status") != sp.CANCELLED and sp._issue(t) == issue]
    return sorted(chosen, key=lambda t: t.get("created_at") or "")


async def _names(tickets: list) -> dict:
    ids = sorted({t.get("responder_id") for t in tickets if t.get("responder_id")})
    found = await asyncio.gather(*[sp._deps["agent_name"](i) for i in ids])
    return dict(zip(ids, found))


async def drill_card(kind: str, lists: dict, groups: list, days: int, team: str, issue: str = None) -> dict:
    tickets = pick(kind, lists, issue)
    now = lists["as_of"]
    shown = tickets[:sp.DRILL_ROWS]
    names = await _names(shown)
    title = TITLES.get(kind, "Tickets")
    scope = f"{', '.join(groups)} · " + ("open now" if kind != "issue" else f"created in the last {days} days")
    body = [sp._text(title, size="Large", weight="Bolder"), sp._text(scope, isSubtle=True, spacing="None")]
    if kind == "issue":
        body.append(sp._text(issue, weight="Bolder", spacing="Small"))
    if not tickets:
        body.append(sp._text("No tickets match right now."))
    else:
        body.append(sp._text(f"{len(tickets)} ticket" + ("" if len(tickets) == 1 else "s")
                             + (f"; showing the oldest {len(shown)}." if len(tickets) > len(shown) else "."), spacing="Small"))
        rows = [[sp.ticket_link(t.get("id"), sp._deps["display_id"](t)), str(t.get("subject") or "")[:80],
                 sp.STATUS_NAMES.get(t.get("status"), str(t.get("status"))),
                 names.get(t.get("responder_id"), "Unassigned"), sp._age_days(t, now), _due_text(t, now)] for t in shown]
        body.append(sp._table(["Ticket", "Subject", "Status", "Agent", "Age (days)", "Due"], rows, [2, 5, 2, 3, 1, 2]))
    if lists.get("truncated"):
        body.append(sp._text("This team has a very large number of tickets, so some were not read.", isSubtle=True, size="Small"))
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body,
            "actions": [{"type": "Action.Submit", "title": "Download as Excel", "data": {"action": "sp_excel", "team": team, "days": days}}]}


async def build_excel(lists: dict, groups: list, days: int) -> bytes:
    import xlsxwriter
    now = lists["as_of"]
    tickets = lists["open"] + lists["period"]
    names = await _names(tickets)
    exported, _ = await csat_export.responses(sp._deps.get("api_key"), sp._deps.get("domain"))
    surveys = csat_export.for_groups(exported, groups, lists["since"]) if exported is not None else None
    period = [t for t in lists["period"] if t.get("status") != sp.CANCELLED]
    summary = sp.open_summary(lists["open"], now)
    counts = sorted(sp.issue_counts(period).items(), key=lambda kv: (-kv[1], kv[0]))

    buffer = io.BytesIO()
    book = xlsxwriter.Workbook(buffer, {"in_memory": True, "remove_timezone": True})
    head = book.add_format({"bold": True, "bg_color": "#1F4E79", "font_color": "#FFFFFF", "border": 1})
    bold = book.add_format({"bold": True})
    when = book.add_format({"num_format": "dd mmm yyyy hh:mm"})
    link = book.add_format({"font_color": "#0563C1", "underline": 1})

    def sheet(name, headers, rows, widths):
        ws = book.add_worksheet(name)
        ws.write_row(0, 0, headers, head)
        for r, row in enumerate(rows, 1):
            for c, value in enumerate(row):
                if isinstance(value, datetime):
                    ws.write_datetime(r, c, value, when)
                elif isinstance(value, tuple):
                    ws.write_url(r, c, value[1], link, value[0])
                elif value is None:
                    ws.write_blank(r, c, None)
                else:
                    ws.write(r, c, value)
        for c, w in enumerate(widths):
            ws.set_column(c, c, w)
        ws.freeze_panes(1, 0)
        if rows:
            ws.autofilter(0, 0, len(rows), len(headers) - 1)

    def url(t):
        return (sp._deps["display_id"](t), f"https://{sp._deps['domain']}/a/tickets/{t.get('id')}") if sp._deps.get("domain") else sp._deps["display_id"](t)

    info = book.add_worksheet("Summary")
    info.set_column(0, 0, 42)
    info.set_column(1, 3, 14)
    lines = [("Service Performance", None), ("Teams", ", ".join(groups)),
             ("Period", f"Tickets created {lists['since']:%d %b %Y} to {lists['today']:%d %b %Y} ({days} days)"),
             ("Generated", now.strftime("%d %b %Y %H:%M UTC")), ("", None),
             ("Tickets created in the period", len(period)),
             ("Resolved / closed from these", sum(1 for t in period if t.get("status") in sp.DONE_STATUSES)),
             ("Still open from these", sum(1 for t in period if t.get("status") in sp.OPEN_STATUSES)),
             ("Open now (all dates)", summary["open"]), ("Overdue now", summary["overdue"]),
             ("Unassigned now", summary["unassigned"]), ("Open for more than 30 days", summary["over_30"])]
    for r, (label, value) in enumerate(lines):
        info.write(r, 0, label, bold if r == 0 or value is not None else None)
        if value is not None:
            info.write(r, 1, value)
    start = len(lines) + 1
    info.write_row(start, 0, ["Issue (Tower > Category > Sub-category)", "Tickets", "Share"], head)
    for r, (issue, n) in enumerate(counts, start + 1):
        info.write_row(r, 0, [issue, n, sp._pct(n, len(period))])
    if lists.get("truncated"):
        info.write(start + len(counts) + 2, 0, "This team has a very large number of tickets, so some were not read.")

    sheet("Open tickets", ["Ticket", "Subject", "Status", "Agent", "Issue", "Created", "Due", "Age (days)", "Overdue"],
          [[url(t), str(t.get("subject") or ""), sp.STATUS_NAMES.get(t.get("status"), str(t.get("status"))),
            names.get(t.get("responder_id"), "Unassigned"), sp._issue(t), _naive(t.get("created_at")), _naive(t.get("due_by")),
            sp._age_days(t, now), "Yes" if (sp._when(t.get("due_by")) or now) < now else "No"]
           for t in sorted(lists["open"], key=lambda t: t.get("created_at") or "")],
          [12, 50, 16, 22, 40, 18, 18, 10, 9])
    sheet("Tickets created", ["Ticket", "Subject", "Status", "Agent", "Issue", "Created", "Due"],
          [[url(t), str(t.get("subject") or ""), sp.STATUS_NAMES.get(t.get("status"), str(t.get("status"))),
            names.get(t.get("responder_id"), "Unassigned"), sp._issue(t), _naive(t.get("created_at")), _naive(t.get("due_by"))]
           for t in sorted(lists["period"], key=lambda t: t.get("created_at") or "")],
          [12, 50, 16, 22, 40, 18, 18])
    if surveys is not None:
        sheet("Survey responses", ["Ticket", "Subject", "Team", "Responded", "Score", "Concerns"],
              [[sv["ticket"]["display"], sv["ticket"]["subject"], sv["ticket"]["group"], sv["when"], sv["score"],
                "; ".join(f"{q}: {a}" for q, a in sv["answers"] if sp.is_negative(a)) or "-"]
               for sv in sorted(surveys, key=lambda sv: sv["when"])],
              [12, 50, 20, 18, 8, 60])
    book.close()
    return buffer.getvalue()


async def handle_action(context, get_user_email, connect) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    if not isinstance(value, dict) or value.get("action") not in ACTIONS:
        return False
    if not _is_personal_chat(activity):
        await context.send_activity("Team performance details are only available in a 1:1 chat with VIRA.")
        return True
    email = await get_user_email(context, [])
    team = str(value.get("team") or "").strip() or None
    try:
        days = max(1, min(int(value.get("days") or sp.DEFAULT_DAYS), sp.MAX_DAYS))
    except (TypeError, ValueError):
        days = sp.DEFAULT_DAYS
    try:
        chosen, problem = await sp.team_access(email, team)
    except Exception as ex:
        print(f"[Service Performance] Access check failed: {ex}")
        chosen, problem = None, "I couldn't reach Freshservice just now. Please try again in a few minutes."
    if problem:
        await context.send_activity(problem)
        return True
    groups = [g["name"] for g in chosen]
    owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    conversation = getattr(getattr(activity, "conversation", None), "id", None)

    async def drill(chat):
        try:
            lists = await sp.ticket_lists(chosen, days)
            card = await drill_card(str(value.get("kind") or ""), lists, groups, days, team or "", str(value.get("issue") or ""))
        except Exception as ex:
            print(f"[Service Performance] Drill-down failed for {email}: {type(ex).__name__}: {ex}")
            await chat.send_activity("Sorry, I couldn't read the team's tickets from Freshservice just now. Please try again in a few minutes.")
            return
        print(f"[Service Performance] {email} opened {value.get('kind')} tickets for {groups}")
        await chat.send_activity(sp._card_activity(card))

    async def excel(chat):
        if not owner:
            await chat.send_activity("I couldn't confirm your account, so I can't prepare the file.")
            return
        try:
            lists = await sp.ticket_lists(chosen, days)
            content = await build_excel(lists, groups, days)
            name = f"Service Performance {' '.join(groups)[:40]} {lists['today']:%Y-%m-%d}.xlsx".replace("/", "-")
            user = {"email": email, "object_id": owner, "conversation_id": conversation}
            doc_id = await asyncio.to_thread(doc_module._save, connect, user, "Service performance Excel", [],
                                             {"title": name, "sections": []}, "xlsx", [], name, content, None)
        except Exception as ex:
            print(f"[Service Performance] Excel failed for {email}: {type(ex).__name__}: {ex}")
            await chat.send_activity("Sorry, I couldn't prepare the Excel file just now. Please try again in a few minutes.")
            return
        print(f"[Service Performance] {email} downloaded Excel for {groups}")
        card = Attachment(content_type=FILE_CONSENT_CARD, name=name, content={
            "description": f"Service performance tickets: {', '.join(groups)[:80]}", "sizeInBytes": len(content),
            "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}})
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
        import validation_module      # checks the file after it is sent (VIRA web)
        await validation_module.check_created(chat, name, content, layout=False)

    if value["action"] == "sp_excel":
        await background.run(context, excel, "Service performance Excel")
    else:
        await background.run(context, drill, "Service performance tickets")
    return True
