import asyncio
import base64
import json
import os
import re
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import csat_export

VIEWS = ("status", "pending", "complaints", "top_issues", "all")
OPEN_STATUSES = (2, 3, 15)
DONE_STATUSES = (4, 5)
CANCELLED = 28
STATUS_NAMES = {2: "Open", 3: "Pending", 4: "Resolved", 5: "Closed", 15: "Work in progress", 28: "Cancelled"}
DEFAULT_DAYS, MAX_DAYS = 30, 90
FILTER_PAGE, FILTER_MAX = 30, 300
MAX_FILTER_CALLS = 220
TIMED_SAMPLE = 60
CSAT_SCAN = 120
MAX_GROUPS = 6
OLDEST_SHOWN = 15
LOW_SCORES_SHOWN = 8
CACHE_SECONDS = 1800
RATE_RESERVE = 40
AGE_BUCKETS = ((2, "0-2 days"), (7, "3-7 days"), (14, "8-14 days"), (30, "15-30 days"), (None, "Over 30 days"))
NEGATIVE_WORDS = ("partially", "no", "not", "neutral", "dissatisfied", "unsatisfied", "slow", "poor", "bad",
                  "unhelpful", "never", "late")

ISSUES_SHOWN = 5
DRILL_ROWS = 40

_deps = {}
_cache = {}
_lists = {}
_gate = asyncio.Semaphore(3)


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)


class FreshserviceError(Exception):
    pass


async def _get(path: str):
    url = f"https://{_deps['domain']}/api/v2/{path}"
    auth = "Basic " + base64.b64encode(f"{_deps['api_key']}:X".encode()).decode()
    for attempt in range(4):
        async with _gate:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers={"Authorization": auth}, timeout=aiohttp.ClientTimeout(total=60)) as resp:
                    remaining = resp.headers.get("X-RateLimit-Remaining")
                    if resp.status == 429:
                        wait = int(resp.headers.get("Retry-After") or 30)
                        print(f"[Service Performance] Freshservice rate limit reached; waiting {wait}s")
                        await asyncio.sleep(min(wait, 60))
                        continue
                    if resp.status == 204:
                        body = None
                    elif resp.status == 200:
                        text = await resp.text()
                        body = json.loads(text) if text.strip() else None
                    elif resp.status == 404:
                        return None
                    else:
                        raise FreshserviceError(f"HTTP {resp.status} for {path.split('?')[0]}")
            if remaining is not None and remaining.isdigit() and int(remaining) < RATE_RESERVE:
                await asyncio.sleep(15)
            return body
    raise FreshserviceError(f"rate limit for {path.split('?')[0]}")


async def _filter(query: str, page: int) -> dict:
    ws = _deps.get("workspace_id")
    return await _get(f"tickets/filter?query={urllib.parse.quote(chr(34) + query + chr(34))}&page={page}"
                      + (f"&workspace_id={ws}" if ws else "")) or {}


class _Budget:
    def __init__(self, calls):
        self.left, self.truncated = calls, False

    def take(self) -> bool:
        if self.left <= 0:
            self.truncated = True
            return False
        self.left -= 1
        return True


async def filter_all(base: str, start: date, end: date, budget: _Budget) -> list:
    query = f"{base} AND created_at:>'{start.isoformat()}' AND created_at:<'{end.isoformat()}'"
    if not budget.take():
        return []
    first = await _filter(query, 1)
    total, tickets = int(first.get("total") or 0), list(first.get("tickets") or [])
    if total > FILTER_MAX and start < end:
        mid = start + (end - start) // 2
        halves = await asyncio.gather(filter_all(base, start, mid, budget),
                                      filter_all(base, mid + timedelta(days=1), end, budget))
        return halves[0] + halves[1]
    pages = min(-(-total // FILTER_PAGE), FILTER_MAX // FILTER_PAGE)
    if total > FILTER_MAX:
        budget.truncated = True
    for page in range(2, pages + 1):
        if not budget.take():
            break
        tickets += (await _filter(query, page)).get("tickets") or []
    return tickets


def _when(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration(hours) -> str:
    if hours is None:
        return "-"
    return f"{hours:.1f} hours" if hours < 48 else f"{hours / 24:.1f} days"


def _pct(part, whole) -> str:
    return f"{round(100 * part / whole)}%" if whole else "-"


def _issue(ticket) -> str:
    cf = ticket.get("custom_fields") or {}
    parts = [str(cf.get(k) or "").strip() for k in ("tower", "towercategory", "towersubcategory")]
    parts = [p for p in parts if p]
    return " > ".join(parts) if parts else "Not categorised"


def _age_days(ticket, now) -> int:
    return (now - (_when(ticket.get("created_at")) or now)).days


def is_negative(answer: str) -> bool:
    text = str(answer or "").strip().lower()
    number = re.match(r"^(\d+)\s*(?:[-–]|$)", text)
    if number:
        return int(number.group(1)) <= 2
    return any(re.search(rf"\b{w}\b", text) for w in NEGATIVE_WORDS)


async def _agent(email: str):
    res = await _get(f"agents?email={urllib.parse.quote(email.strip())}") or {}
    agents = res.get("agents") or []
    return agents[0] if agents else None


async def _all_groups() -> list:
    groups, page, ws = [], 1, _deps.get("workspace_id")
    while page <= 10:
        try:
            batch = (await _get(f"groups?per_page=100&page={page}" + (f"&workspace_id={ws}" if ws else "")) or {}).get("groups") or []
        except FreshserviceError:
            if ws and page == 1:
                ws = None
                continue
            raise
        groups += batch
        if len(batch) < 100:
            break
        page += 1
    return groups


def my_groups(agent: dict, groups: list) -> list:
    me = agent.get("id")
    ids = set(agent.get("member_of") or []) | set(agent.get("observer_of") or []) | set(agent.get("leader_of") or [])
    return [g for g in groups
            if g.get("id") in ids or me in (set(g.get("members") or []) | set(g.get("observers") or []) | set(g.get("leaders") or []))]


def pick_groups(team: str, mine: list, all_groups: list):
    if not team:
        return mine[:MAX_GROUPS], None
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()
    want = re.sub(r"\b(team|group)\b", " ", norm(team)).split()
    hit = lambda g: bool(want) and all(w in norm(g.get("name")).split() or w in norm(g.get("name")) for w in want)
    chosen = [g for g in mine if hit(g)]
    names = ", ".join(g["name"] for g in mine)
    if chosen:
        return chosen[:MAX_GROUPS], None
    if any(hit(g) for g in all_groups):
        return [], f"You're not a member of the '{team}' group in Freshservice, so I can't show its performance. Your groups: {names}."
    return [], f"I couldn't find a group called '{team}' among your Freshservice groups ({names})."


def team_status(period: list, open_now: list, now: datetime, timed: list, surveys: list) -> dict:
    live = [t for t in period if t.get("status") != CANCELLED]
    done = [t for t in live if t.get("status") in DONE_STATUSES]
    hours = sorted(x["hours"] for x in timed if x and x.get("hours") is not None)
    res = [x["resolution_met"] for x in timed if x and x.get("resolution_met") is not None]
    fr = [x["first_response_met"] for x in timed if x and x.get("first_response_met") is not None]
    pct = [s["percent"] for s in surveys]
    return {
        "created": len(live), "cancelled": len(period) - len(live), "resolved": len(done),
        "still_open": sum(1 for t in live if t.get("status") in OPEN_STATUSES),
        "resolution_sla_met": sum(res), "resolution_sla_total": len(res),
        "first_response_sla_met": sum(fr), "first_response_sla_total": len(fr),
        "open_now": len(open_now), "overdue_now": sum(1 for t in open_now if (_when(t.get("due_by")) or now) < now),
        "mttr_hours": round(sum(hours) / len(hours), 1) if hours else None,
        "median_hours": round(hours[len(hours) // 2], 1) if hours else None, "timed": len(hours),
        "csat_percent": round(sum(pct) / len(pct)) if pct else None, "csat_responses": len(surveys),
    }


def pending(open_now: list, now: datetime) -> dict:
    buckets = {label: 0 for _, label in AGE_BUCKETS}
    by_status = {}
    for t in open_now:
        age = _age_days(t, now)
        buckets[next(label for limit, label in AGE_BUCKETS if limit is None or age <= limit)] += 1
        name = STATUS_NAMES.get(t.get("status"), str(t.get("status")))
        by_status[name] = by_status.get(name, 0) + 1
    return {"total": len(open_now), "age": buckets, "by_status": by_status,
            "unassigned": sum(1 for t in open_now if not t.get("responder_id")),
            "overdue": sum(1 for t in open_now if (_when(t.get("due_by")) or now) < now),
            "oldest": sorted(open_now, key=lambda t: t.get("created_at") or "")[:OLDEST_SHOWN]}


def complaints(surveys: list) -> dict:
    questions = {}
    for s in surveys:
        for q, a in s["answers"]:
            entry = questions.setdefault(q, {"answers": {}, "concerns": 0, "total": 0})
            entry["answers"][a] = entry["answers"].get(a, 0) + 1
            entry["total"] += 1
            entry["concerns"] += is_negative(a)
    low = sorted([s for s in surveys if s["percent"] < 100 or s["concerns"]], key=lambda s: (s["percent"], -s["concerns"]))
    return {"responses": len(surveys), "with_concern": sum(1 for s in surveys if s["concerns"]),
            "questions": questions, "lowest": low[:LOW_SCORES_SHOWN]}


def issue_counts(period: list) -> dict:
    counts = {}
    for t in period:
        if t.get("status") != CANCELLED:
            counts[_issue(t)] = counts.get(_issue(t), 0) + 1
    return counts


def top_issues(period: list, limit: int = ISSUES_SHOWN, previous: dict = None) -> dict:
    live = [t for t in period if t.get("status") != CANCELLED]
    counts, still_open = issue_counts(live), {}
    for t in live:
        key = _issue(t)
        still_open[key] = still_open.get(key, 0) + (t.get("status") in OPEN_STATUSES)
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return {"total": len(live), "top": [{"issue": k, "tickets": n, "share": _pct(n, len(live)), "still_open": still_open[k],
                                         "previous": (previous or {}).get(k, 0) if previous is not None else None}
                                        for k, n in top]}


def open_summary(open_now: list, now: datetime) -> dict:
    overdue = [t for t in open_now if (_when(t.get("due_by")) or now) < now]
    return {"open": len(open_now), "overdue": len(overdue),
            "unassigned": sum(1 for t in open_now if not t.get("responder_id")),
            "overdue_unassigned": sum(1 for t in overdue if not t.get("responder_id")),
            "over_30": sum(1 for t in open_now if _age_days(t, now) > 30)}


def _target(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def _rate(part, whole):
    return round(100 * part / whole) if whole else None


def attention(report: dict) -> list:
    days, points = report["days"], []
    o = report.get("open_summary") or {}
    s, prev = report.get("status"), report.get("previous") or {}
    plural = lambda n, word: f"{n} {word}" + ("" if n == 1 else "s")
    if o.get("overdue"):
        text = f"{plural(o['overdue'], 'open ticket')} {'is' if o['overdue'] == 1 else 'are'} past the due date"
        if o.get("overdue_unassigned"):
            text += f", {o['overdue_unassigned']} of them with no agent assigned"
        points.append(text + ".")
    loose = (o.get("unassigned") or 0) - (o.get("overdue_unassigned") or 0)
    if loose > 0:
        lead = "Another " if o.get("overdue_unassigned") else ""
        points.append(f"{lead}{plural(loose, 'open ticket')} {'has' if loose == 1 else 'have'} no agent assigned.")
    if s:
        for label, now_pct, then_pct, total, target in (
                ("Resolution SLA met", _rate(s["resolution_sla_met"], s["resolution_sla_total"]),
                 _rate(prev.get("resolution_sla_met", 0), prev.get("resolution_sla_total", 0)), s["resolution_sla_total"],
                 _target("SERVICE_SLA_TARGET", 90)),
                ("CSAT", s["csat_percent"], prev.get("csat_percent"), s["csat_responses"], _target("SERVICE_CSAT_TARGET", 85))):
            if now_pct is None or total < 5:
                continue
            drop = then_pct - now_pct if then_pct is not None else 0
            if now_pct < target:
                points.append(f"{label} is {now_pct}%, below the {target}% target"
                              + (f" (down {drop} points from the previous {days} days)." if drop >= 5 else "."))
            elif drop >= 5:
                points.append(f"{label} dropped {drop} points to {now_pct}% compared with the previous {days} days.")
    t = report.get("top_issues")
    if t and t["top"]:
        first = t["top"][0]
        rising = [x for x in t["top"] if x["previous"] is not None and x["tickets"] - x["previous"] >= 5
                  and x["tickets"] >= 1.5 * max(x["previous"], 1)]
        grew = max(rising, key=lambda x: x["tickets"] - x["previous"]) if rising else None
        if t["total"] >= 10 and first["tickets"] * 4 >= t["total"]:
            points.append(f"'{first['issue']}' is {first['share']} of all tickets ({first['tickets']} of {t['total']})"
                          + (f", up from {first['previous']} in the previous {days} days." if grew is first else "."))
        if grew and not (grew is first and t["total"] >= 10 and first["tickets"] * 4 >= t["total"]):
            points.append(f"'{grew['issue']}' tickets rose from {grew['previous']} to {grew['tickets']} compared with the previous {days} days.")
    if o.get("over_30"):
        points.append(f"{plural(o['over_30'], 'ticket')} {'has' if o['over_30'] == 1 else 'have'} been open for more than 30 days.")
    if s and prev.get("created", 0) >= 10 and s["created"] >= prev["created"] * 1.25:
        points.append(f"Tickets created rose {round(100 * (s['created'] - prev['created']) / prev['created'])}% "
                      f"({prev['created']} to {s['created']}) compared with the previous {days} days.")
    c = report.get("complaints")
    if c and c["responses"] >= 5 and c["with_concern"]:
        worst = max(c["questions"].items(), key=lambda kv: kv[1]["concerns"])
        points.append(f"{c['with_concern']} of {c['responses']} survey responses raised a concern, most often on '{worst[0]}'.")
    if not points and o and not o.get("overdue") and not o.get("unassigned"):
        points.append("Nothing needs urgent attention: no open ticket is overdue or unassigned.")
    return points[:5]


def _change(now, then, unit="") -> str:
    if then is None or now is None:
        return ""
    diff = now - then
    if diff == 0:
        return " · no change"
    return f" · {'↑' if diff > 0 else '↓'} {abs(diff)}{unit} vs previous"


def ticket_link(ticket_id, label=None) -> str:
    number = re.sub(r"\D", "", str(ticket_id or ""))
    shown = label or str(ticket_id or "")
    if not number or not _deps.get("domain"):
        return shown
    return f"[{shown}](https://{_deps['domain']}/a/tickets/{number})"


async def _timing(ticket) -> dict:
    res = await _get(f"tickets/{ticket['id']}?include=stats") or {}
    t = res.get("ticket") or {}
    stats = t.get("stats") or {}
    start, done, first = _when(t.get("created_at")), _when(stats.get("resolved_at")), _when(stats.get("first_responded_at"))
    due, fr_due = _when(t.get("due_by")), _when(t.get("fr_due_by"))
    return {"group_id": ticket.get("group_id"),
            "hours": (done - start).total_seconds() / 3600 if start and done and done >= start else None,
            "resolution_met": (done <= due) if done and due else None,
            "first_response_met": (first <= fr_due) if first and fr_due else None}


async def _survey(ticket):
    res = await _get(f"tickets/{ticket['id']}/csat_response")
    r = (res or {}).get("csat_response") if isinstance(res, dict) else None
    if not r:
        return None
    score = r.get("score") or {}
    got, total = score.get("acquired_score"), score.get("total_score")
    answers = [(str((qa.get("question") or {}).get("question_text") or "Question").strip(), str(a.get("answer_text") or "").strip())
               for qa in r.get("questionnaire_responses") or [] for a in qa.get("answers") or [] if a.get("answer_text")]
    return {"ticket": ticket, "percent": 100 * got / total if isinstance(got, (int, float)) and total else 0,
            "score": f"{got}/{total}" if total else str(r.get("overall_rating_text") or "-"),
            "answers": answers, "concerns": sum(1 for _, a in answers if is_negative(a))}


def _text(text, **kw):
    return {"type": "TextBlock", "text": text, "wrap": True, **kw}


def _facts(pairs):
    return {"type": "FactSet", "facts": [{"title": str(a), "value": str(b)} for a, b in pairs]}


def _table(headers, rows, widths=None):
    cell = lambda v, bold=False: {"type": "TableCell", "items": [_text(str(v), size="Small", weight="Bolder" if bold else "Default")]}
    return {"type": "Table", "firstRowAsHeader": True, "showGridLines": True,
            "columns": [{"width": w} for w in (widths or [1] * len(headers))],
            "rows": [{"type": "TableRow", "cells": [cell(h, True) for h in headers]}]
                    + [{"type": "TableRow", "cells": [cell(v) for v in r]} for r in rows]}


def _heading(text):
    return _text(text, size="Medium", weight="Bolder", spacing="Large", separator=True)


def _drill(kind, report, title, **extra):
    return {"type": "Action.Submit", "title": title,
            "data": {"action": "sp_drill", "kind": kind, "team": report.get("team") or "", "days": report["days"], **extra}}


def build_card(report: dict) -> dict:
    days = report["days"]
    body = [_text("Service Performance", size="Large", weight="Bolder"),
            _text(f"{', '.join(report['groups'])} · last {days} days · as of {report['as_of']}", isSubtle=True, spacing="None")]
    points = attention(report)
    if points:
        body += [_heading("What needs attention")] + [_text(f"• {x}", spacing="Small") for x in points]
    s, prev = report.get("status"), report.get("previous")
    if s:
        p = prev or {}
        mttr_change = ""
        if prev and s["mttr_hours"] is not None and p.get("mttr_hours") is not None:
            diff = round(s["mttr_hours"] - p["mttr_hours"], 1)
            mttr_change = " · no change" if diff == 0 else f" · {'↑' if diff > 0 else '↓'} {_duration(abs(diff))} vs previous"
        body += [_heading("Team Status"), _facts([
            ("Tickets created", (str(s["created"]) if not s["cancelled"] else f"{s['created']} (+{s['cancelled']} cancelled)")
             + (_change(s["created"], p.get("created")) if prev else "")),
            ("Resolved / closed", f"{s['resolved']} ({_pct(s['resolved'], s['created'])})"
             + (_change(_rate(s["resolved"], s["created"]), _rate(p.get("resolved", 0), p.get("created", 0)), " pts") if prev else "")),
            ("Still open from these", s["still_open"]),
            ("Resolution SLA met", f"{_pct(s['resolution_sla_met'], s['resolution_sla_total'])} ({s['resolution_sla_met']} of {s['resolution_sla_total']} latest resolved)"
             + (_change(_rate(s["resolution_sla_met"], s["resolution_sla_total"]),
                        _rate(p.get("resolution_sla_met", 0), p.get("resolution_sla_total", 0)), " pts") if prev else "")),
            ("First response SLA met", f"{_pct(s['first_response_sla_met'], s['first_response_sla_total'])} ({s['first_response_sla_met']} of {s['first_response_sla_total']} latest resolved)"
             + (_change(_rate(s["first_response_sla_met"], s["first_response_sla_total"]),
                        _rate(p.get("first_response_sla_met", 0), p.get("first_response_sla_total", 0)), " pts") if prev else "")),
            ("Average time to resolve (MTTR)", (f"{_duration(s['mttr_hours'])} (latest {s['timed']} resolved)" if s["timed"] else "-") + mttr_change),
            ("Median time to resolve", _duration(s["median_hours"])),
            ("Open now (all dates)", f"{s['open_now']} ({s['overdue_now']} overdue)"),
            ("CSAT score", (f"{s['csat_percent']}% from {s['csat_responses']} survey responses" if s["csat_responses"] else "No survey responses in this period")
             + (_change(s["csat_percent"], p.get("csat_percent"), " pts") if prev and s["csat_responses"] else ""))])]
        if prev:
            body.append(_text(f"Compared with the previous {days} days.", isSubtle=True, size="Small", spacing="Small"))
        if len(report.get("per_group") or []) > 1:
            body.append(_table(["Group", "Created", "Resolved", "SLA met", "Open now", "CSAT"],
                               [[g["name"], g["created"], g["resolved"], _pct(g["resolution_sla_met"], g["resolution_sla_total"]), g["open_now"],
                                 f"{g['csat_percent']}%" if g["csat_responses"] else "-"] for g in report["per_group"]], [4, 1, 1, 1, 1, 1]))
    p = report.get("pending")
    if p:
        body += [_heading("Team Pending Action"),
                 _facts([("Open tickets", p["total"]), ("Overdue (past due date)", p["overdue"]), ("Unassigned", p["unassigned"])]
                        + [(f"Age {k}", v) for k, v in p["age"].items()]
                        + [(f"Status: {k}", v) for k, v in sorted(p["by_status"].items(), key=lambda kv: -kv[1])])]
        if p["oldest_rows"]:
            body += [_text(f"Oldest {len(p['oldest_rows'])} open tickets", weight="Bolder", spacing="Medium"),
                     _table(["Ticket", "Subject", "Status", "Agent", "Age (days)"], p["oldest_rows"], [2, 5, 2, 3, 1])]
    c = report.get("complaints")
    if c is not None:
        body.append(_heading("What users are saying"))
        if not c["responses"]:
            body.append(_text("No satisfaction survey responses were found for the recently resolved tickets."))
        else:
            body.append(_text(f"{c['responses']} survey responses; {c['with_concern']} raised at least one concern."))
            rows = []
            for q, e in sorted(c["questions"].items(), key=lambda kv: -kv[1]["concerns"]):
                ans = ", ".join(f"{a}: {n}" for a, n in sorted(e["answers"].items(), key=lambda kv: -kv[1]))
                rows.append([q, ans, f"{e['concerns']} of {e['total']}"])
            body.append(_table(["Question", "Answers", "Concerns"], rows, [4, 5, 2]))
            if c["lowest_rows"]:
                body += [_text("Lowest-scored tickets", weight="Bolder", spacing="Medium"),
                         _table(["Ticket", "Subject", "Score", "Concern"], c["lowest_rows"], [2, 4, 1, 4])]
    t = report.get("top_issues")
    if t:
        body.append(_heading(f"Top {len(t['top'])} issues reported" if t["top"] else "Top issues reported"))
        if t["top"]:
            compare = any(x["previous"] is not None for x in t["top"])
            body.append(_table(["#", "Tower > Category > Sub-category", "Tickets", "Share", "Still open"] + (["Previous"] if compare else []),
                               [[n, x["issue"], x["tickets"], x["share"], x["still_open"]]
                                + ([f"{x['previous']} ({_change(x['tickets'], x['previous']).replace(' vs previous', '').replace(' · ', '')})"] if compare else [])
                                for n, x in enumerate(t["top"], 1)], [1, 6, 1, 1, 1] + ([2] if compare else [])))
            body.append(_text(f"Out of {t['total']} tickets created in the period"
                              + (f"; 'Previous' is the same issue in the {days} days before." if compare else "."), isSubtle=True, size="Small"))
            body.append({"type": "ActionSet", "actions": [_drill("issue", report, f"Issue {n} tickets", issue=x["issue"])
                                                          for n, x in enumerate(t["top"], 1)]})
        else:
            body.append(_text("No tickets were created for this team in the period."))
    notes = ["Counted from Freshservice tickets created in the period. SLA met compares the actual resolution and first-response "
             "times with each ticket's due dates; time to resolve is calendar time from creation to resolution."]
    if report.get("survey_note"):
        notes.append(report["survey_note"])
    if report.get("truncated"):
        notes.append("This team has a very large number of tickets, so some were not read; narrow the period for exact figures.")
    body.append(_text(" ".join(notes), isSubtle=True, size="Small", spacing="Large"))
    o = report.get("open_summary") or {}
    actions = []
    if o.get("overdue"):
        actions.append(_drill("overdue", report, f"Show overdue tickets ({o['overdue']})"))
    if o.get("unassigned"):
        actions.append(_drill("unassigned", report, f"Show unassigned tickets ({o['unassigned']})"))
    actions.append({"type": "Action.Submit", "title": "Download as Excel",
                    "data": {"action": "sp_excel", "team": report.get("team") or "", "days": days}})
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body, "actions": actions}


CARD_BUDGET = 24000


def fitted_card(report: dict) -> dict:
    card = build_card(report)
    for oldest, lowest in ((10, 6), (6, 4), (3, 2), (0, 0)):
        if len(json.dumps(card, separators=(",", ":"))) <= CARD_BUDGET:
            break
        if report.get("pending"):
            report["pending"]["oldest_rows"] = report["pending"]["oldest_rows"][:oldest]
        if report.get("complaints"):
            report["complaints"]["lowest_rows"] = report["complaints"]["lowest_rows"][:lowest]
        card = build_card(report)
    return card


def _card_activity(card):
    return Activity(type=ActivityTypes.message,
                    attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)])


def _survey_group(survey: dict, group: dict) -> bool:
    t = survey["ticket"]
    if "group" in t:
        return str(t["group"]).strip().lower() == str(group.get("name") or "").strip().lower()
    return t.get("group_id") == group.get("id")


async def ticket_lists(chosen: list, days: int) -> dict:
    key = (tuple(sorted(g["id"] for g in chosen)), days)
    hit = _lists.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    now = datetime.now(timezone.utc)
    today, since = now.date(), (now - timedelta(days=days - 1)).date()
    budget = _Budget(MAX_FILTER_CALLS)
    open_base = " OR ".join(f"status:{s}" for s in OPEN_STATUSES)
    open_lists, period_lists = await asyncio.gather(
        asyncio.gather(*[filter_all(f"group_id:{g['id']} AND ({open_base})", date(2015, 1, 1), today, budget) for g in chosen]),
        asyncio.gather(*[filter_all(f"group_id:{g['id']}", since, today, budget) for g in chosen]))
    data = {"open": [t for lst in open_lists for t in lst], "period": [t for lst in period_lists for t in lst],
            "since": since, "today": today, "truncated": budget.truncated, "as_of": now}
    _lists[key] = (time.time(), data)
    return data


async def report_for_groups(chosen: list, view: str, days: int, team: str = None) -> dict:
    now = datetime.now(timezone.utc)
    today, since = now.date(), (now - timedelta(days=days - 1)).date()
    before = since - timedelta(days=days)
    budget = _Budget(MAX_FILTER_CALLS)
    report = {"view": view, "days": days, "groups": [g["name"] for g in chosen], "as_of": now.strftime("%d %b %Y %H:%M UTC"),
              "team": team or ""}

    open_base = " OR ".join(f"status:{s}" for s in OPEN_STATUSES)
    open_lists = await asyncio.gather(*[filter_all(f"group_id:{g['id']} AND ({open_base})", date(2015, 1, 1), today, budget)
                                        for g in chosen])
    exported, export_time = (None, None)
    if view in ("status", "complaints", "all"):
        exported, export_time = await csat_export.responses(_deps.get("api_key"), _deps.get("domain"))
    period_lists = [[] for _ in chosen]
    if view in ("status", "top_issues", "all") or (view == "complaints" and exported is None):
        period_lists = await asyncio.gather(*[filter_all(f"group_id:{g['id']}", since, today, budget) for g in chosen])
    previous = []
    if view in ("status", "top_issues", "all"):
        previous = [t for lst in await asyncio.gather(*[filter_all(f"group_id:{g['id']}", before, since, budget) for g in chosen])
                    for t in lst]
    period = [t for lst in period_lists for t in lst]
    open_all = [t for lst in open_lists for t in lst]
    report["open_summary"] = open_summary(open_all, now)
    if view in ("status", "top_issues", "all"):
        _lists[(tuple(sorted(g["id"] for g in chosen)), days)] = (time.time(), {
            "open": open_all, "period": period, "since": since, "today": today, "truncated": budget.truncated, "as_of": now})
    recently_done = sorted([t for t in period if t.get("status") in DONE_STATUSES],
                           key=lambda t: t.get("updated_at") or "", reverse=True)

    timed, surveys = [], []
    if view in ("status", "all"):
        timed = await asyncio.gather(*[_timing(t) for t in recently_done[:TIMED_SAMPLE]])
    if view in ("status", "complaints", "all"):
        if exported is not None:
            surveys = csat_export.for_groups(exported, [g["name"] for g in chosen], since)
            for sv in surveys:
                sv["concerns"] = sum(1 for _, a in sv["answers"] if is_negative(a))
            report["survey_note"] = (f"Survey figures cover all {len(surveys)} survey responses in the period "
                                     f"(Freshservice CSAT export, downloaded {export_time}).")
        else:
            scan = recently_done[:CSAT_SCAN]
            surveys = [s for s in await asyncio.gather(*[_survey(t) for t in scan]) if s]
            report["survey_note"] = f"Survey figures come from the {len(scan)} most recently resolved tickets."

    if view in ("status", "all"):
        report["status"] = team_status(period, open_all, now, list(timed), surveys)
        before_done = sorted([t for t in previous if t.get("status") in DONE_STATUSES],
                             key=lambda t: t.get("updated_at") or "", reverse=True)
        before_timed = await asyncio.gather(*[_timing(t) for t in before_done[:TIMED_SAMPLE]])
        before_surveys = []
        if exported is not None:
            before_surveys = [sv for sv in csat_export.for_groups(exported, [g["name"] for g in chosen], before)
                              if sv["when"].date() < since]
        old = team_status(previous, [], now, list(before_timed), before_surveys)
        report["previous"] = {k: old[k] for k in ("created", "resolved", "resolution_sla_met", "resolution_sla_total",
                                                  "first_response_sla_met", "first_response_sla_total", "mttr_hours")}
        report["previous"]["csat_percent"] = old["csat_percent"] if exported is not None else None
        if len(chosen) > 1:
            report["per_group"] = [{"name": g["name"], **team_status(pl, ol, now, [x for x in timed if x["group_id"] == g["id"]],
                                                                     [sv for sv in surveys if _survey_group(sv, g)])}
                                   for g, pl, ol in zip(chosen, period_lists, open_lists)]
    if view in ("pending", "all"):
        p = pending(open_all, now)
        p["oldest_rows"] = [[ticket_link(t.get("id"), _deps["display_id"](t)), str(t.get("subject") or "")[:90], STATUS_NAMES.get(t.get("status"), str(t.get("status"))),
                             await _deps["agent_name"](t.get("responder_id")) if t.get("responder_id") else "Unassigned",
                             _age_days(t, now)] for t in p.pop("oldest")]
        report["pending"] = p
    if view in ("complaints", "all"):
        c = complaints(surveys)
        c["lowest_rows"] = [[ticket_link(s["ticket"].get("id") or s["ticket"].get("display"), s["ticket"].get("display") or _deps["display_id"](s["ticket"])), str(s["ticket"].get("subject") or "")[:70], s["score"],
                             "; ".join(f"{q}: {a}" for q, a in s["answers"] if is_negative(a)) or "-"] for s in c.pop("lowest")]
        report["complaints"] = c
    if view in ("top_issues", "all"):
        report["top_issues"] = top_issues(period, previous=issue_counts(previous))
    report["truncated"] = budget.truncated
    return report


async def team_access(user_email: str, team: str = None, feature: str = "Team service performance"):
    if not user_email:
        return None, "I couldn't confirm your email address, so I can't look up your team."
    agent = await _agent(user_email)
    if not agent:
        return None, (f"{feature} is available to Freshservice agents for their own groups. "
                      "Your account isn't a Freshservice agent, so I can't show team data. I can still show your own tickets.")
    all_groups = await _all_groups()
    mine = my_groups(agent, all_groups)
    if await is_admin(agent):
        if team:
            chosen, problem = pick_groups(team, all_groups, all_groups)
            return (None, problem) if problem else (chosen, None)
        if mine:
            return mine[:MAX_GROUPS], None
        names = ", ".join(sorted(g["name"].strip() for g in all_groups))
        return None, f"As a Freshservice admin you can view any team. Which team would you like? Teams: {names}."
    if not mine:
        return None, "You're a Freshservice agent but not a member of any group, so there's no team to report on."
    chosen, problem = pick_groups(team, mine, all_groups)
    return (None, problem) if problem else (chosen, None)


_role_names = {"at": 0, "value": {}}


async def is_admin(agent: dict) -> bool:
    wanted = {r.strip().lower() for r in (os.getenv("SERVICE_PERFORMANCE_ADMIN_ROLES") or "Account Admin,Super Account Admin").split(",") if r.strip()}
    if time.time() - _role_names["at"] > 6 * 3600 or not _role_names["value"]:
        roles = ((await _get("roles?per_page=100")) or {}).get("roles") or []
        _role_names.update(at=time.time(), value={r["id"]: str(r.get("name") or "").strip().lower() for r in roles})
    home = {str(_deps.get("workspace_id") or ""), "1", "None", ""}
    return any(_role_names["value"].get(r.get("role_id")) in wanted and str(r.get("workspace_id")) in home
               for r in agent.get("roles") or [])


async def build_report(user_email: str, view: str = "all", team: str = None, days: int = None) -> dict:
    view = view if view in VIEWS else "all"
    try:
        days = max(1, min(int(days or DEFAULT_DAYS), MAX_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    chosen, problem = await team_access(user_email, team)
    if problem:
        return {"message": problem}
    key = (tuple(sorted(g["id"] for g in chosen)), days, view)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    report = await report_for_groups(chosen, view, days, team)
    _cache[key] = (time.time(), report)
    return report


async def run(chat, user_email: str, view: str = "all", team: str = None, days: int = None) -> None:
    started = time.time()
    try:
        report = await build_report(user_email, view, team, days)
    except Exception as e:
        print(f"[Service Performance] Failed for {user_email}: {type(e).__name__}: {e}")
        await chat.send_activity("Sorry, I couldn't read the team's tickets from Freshservice just now. Please try again in a few minutes.")
        return
    if report.get("message"):
        await chat.send_activity(report["message"])
        return
    print(f"[Service Performance] {user_email} viewed {report['view']} for {report['groups']} "
          f"({report['days']} days) in {time.time() - started:.0f}s")
    await chat.send_activity(_card_activity(fitted_card(report)))
