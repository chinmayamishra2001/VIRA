import asyncio
import re
import time
from datetime import datetime, timedelta, timezone

import service_performance as sp

DEFAULT_DAYS, MAX_DAYS = 30, 90
MIN_REPEATS = 3
SIMILAR = 0.6
ROWS_SHOWN = 10
EXAMPLES = 3
CACHE_SECONDS = 1800
STOP_WORDS = {"a", "an", "the", "is", "are", "not", "to", "in", "on", "at", "of", "for", "and", "or", "with", "my", "i",
              "me", "we", "our", "it", "this", "that", "please", "pls", "kindly", "urgent", "issue", "problem", "request",
              "help", "need", "unable", "cannot", "cant", "can't", "be", "from", "by", "re", "fw", "fwd", "hi", "dear",
              "team", "sir", "madam", "regarding", "reg", "required", "support"}
_cache = {}


def subject_key(subject: str) -> str:
    return " ".join(sorted(words_of(subject)))


def ticket_text(ticket) -> str:
    text = str(ticket.get("subject") or "").strip() or str(ticket.get("description_text") or "").strip()
    return re.sub(r"\s+", " ", text)[:200]


def words_of(text: str) -> set:
    words = []
    for w in re.findall(r"[a-z]+", str(text or "").lower()):
        if w not in STOP_WORDS and len(w) > 2 and w not in words:
            words.append(w)
    return set(words[:12])


def similar(a: set, b: set) -> bool:
    return bool(a) and bool(b) and len(a & b) / len(a | b) >= SIMILAR


def text_clusters(incidents: list) -> list:
    clusters = []
    for t in sorted(incidents, key=lambda t: t.get("created_at") or "", reverse=True):
        words = words_of(ticket_text(t))
        if len(words) < 2:
            continue
        home = next((c for c in clusters if similar(words, c["words"])), None)
        if home:
            home["tickets"].append(t)
        else:
            clusters.append({"words": words, "tickets": [t]})
    return [c["tickets"] for c in clusters]


def location(ticket) -> str:
    cf = ticket.get("custom_fields") or {}
    office, building = str(cf.get("office") or "").strip(), str(cf.get("building") or "").strip()
    if office and building:
        return f"{office}, {building}"
    return office or building or "Location not set"


def find_recurring(tickets: list, now: datetime) -> dict:
    incidents = [t for t in tickets if "incident" in str(t.get("type") or "").lower() and t.get("status") != sp.CANCELLED]
    week_ago = now - timedelta(days=7)

    def summary(group):
        group = sorted(group, key=lambda t: t.get("created_at") or "", reverse=True)
        return {"tickets": len(group),
                "last_7_days": sum(1 for t in group if (sp._when(t.get("created_at")) or now) >= week_ago),
                "open": sum(1 for t in group if t.get("status") in sp.OPEN_STATUSES),
                "examples": group[:EXAMPLES]}

    by_place, by_person = {}, {}
    for t in incidents:
        by_place.setdefault((sp._issue(t), location(t)), []).append(t)
        if t.get("requester_id"):
            by_person.setdefault((t["requester_id"], sp._issue(t)), []).append(t)

    places = [{"issue": i, "location": l, **summary(g)} for (i, l), g in by_place.items() if len(g) >= MIN_REPEATS]
    people = [{"issue": i, **summary(g)} for (_, i), g in by_person.items() if len(g) >= 2]
    subjects = [{"subject": ticket_text(g[0]), **summary(g)} for g in text_clusters(incidents) if len(g) >= MIN_REPEATS]
    rank = lambda rows: sorted(rows, key=lambda r: (-r["tickets"], -r["last_7_days"]))
    return {"incidents": len(incidents),
            "places": rank(places)[:ROWS_SHOWN], "places_total": len(places),
            "people": rank(people)[:ROWS_SHOWN], "people_total": len(people),
            "people_tickets": sum(len(g) for g in by_person.values() if len(g) >= 2),
            "subjects": rank(subjects)[:ROWS_SHOWN], "subjects_total": len(subjects)}


def build_card(report: dict) -> dict:
    ids = lambda r: ", ".join(sp._deps["display_id"](t) for t in r["examples"])
    body = [sp._text("Recurring incidents", size="Large", weight="Bolder"),
            sp._text(f"{', '.join(report['groups'])} · last {report['days']} days · {report['incidents']} incidents · as of {report['as_of']}",
                     isSubtle=True, spacing="None")]
    r = report["recurring"]
    body.append(sp._heading("Same issue at the same location"))
    if r["places"]:
        body.append(sp._table(["Issue", "Location", "Tickets", "Last 7 days", "Open", "Examples"],
                              [[x["issue"], x["location"], x["tickets"], x["last_7_days"], x["open"], ids(x)] for x in r["places"]],
                              [4, 3, 1, 1, 1, 3]))
        if r["places_total"] > len(r["places"]):
            body.append(sp._text(f"{r['places_total'] - len(r['places'])} smaller repeating groups not shown.", isSubtle=True, size="Small"))
    else:
        body.append(sp._text(f"No issue was reported {MIN_REPEATS} or more times at the same location."))
    body.append(sp._heading("Same person, same issue again"))
    if r["people"]:
        body.append(sp._text(f"{r['people_total']} people reported the same issue more than once ({r['people_tickets']} incidents)."))
        body.append(sp._table(["Issue", "Times", "Open", "Tickets"],
                              [[x["issue"], x["tickets"], x["open"], ids(x)] for x in r["people"]], [5, 1, 1, 4]))
    else:
        body.append(sp._text("Nobody reported the same issue twice in this period."))
    body.append(sp._heading("Same problem described again"))
    if r["subjects"]:
        body.append(sp._table(["Latest description", "Tickets", "Last 7 days", "Examples"],
                              [[str(x["subject"])[:80], x["tickets"], x["last_7_days"], ids(x)] for x in r["subjects"]], [5, 1, 1, 3]))
    else:
        body.append(sp._text(f"No description was repeated {MIN_REPEATS} or more times."))
    note = (f"Incidents created in the period (service requests and cancelled tickets left out). Groups need at least {MIN_REPEATS} "
            "incidents (2 for the same person). "
            f"Descriptions match when they share at least {round(SIMILAR * 100)}% of their words (subject, or the start of the description). "
            "The top rows are candidates for a Problem record.")
    if report.get("truncated"):
        note += " This team has a very large number of tickets, so some were not read; narrow the period for exact figures."
    body.append(sp._text(note, isSubtle=True, size="Small", spacing="Large"))
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body}


def fitted_card(report: dict) -> dict:
    card = build_card(report)
    for rows in (8, 6, 4, 2):
        if len(sp.json.dumps(card, separators=(",", ":"))) <= sp.CARD_BUDGET:
            break
        for key in ("places", "people", "subjects"):
            report["recurring"][key] = report["recurring"][key][:rows]
        card = build_card(report)
    return card


async def build_report(user_email: str, team: str = None, days: int = None) -> dict:
    try:
        days = max(1, min(int(days or DEFAULT_DAYS), MAX_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    chosen, problem = await sp.team_access(user_email, team, "Recurring incident analysis")
    if problem:
        return {"message": problem}
    key = (tuple(sorted(g["id"] for g in chosen)), days)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days - 1)).date()
    budget = sp._Budget(sp.MAX_FILTER_CALLS)
    lists = await asyncio.gather(*[sp.filter_all(f"group_id:{g['id']}", since, now.date(), budget) for g in chosen])
    report = {"days": days, "groups": [g["name"] for g in chosen], "as_of": now.strftime("%d %b %Y %H:%M UTC"),
              "recurring": find_recurring([t for lst in lists for t in lst], now), "truncated": budget.truncated}
    report["incidents"] = report["recurring"]["incidents"]
    _cache[key] = (time.time(), report)
    return report


async def run(chat, user_email: str, team: str = None, days: int = None) -> None:
    started = time.time()
    try:
        report = await build_report(user_email, team, days)
    except Exception as e:
        print(f"[Recurring Incidents] Failed for {user_email}: {type(e).__name__}: {e}")
        await chat.send_activity("Sorry, I couldn't read the team's tickets from Freshservice just now. Please try again in a few minutes.")
        return
    if report.get("message"):
        await chat.send_activity(report["message"])
        return
    print(f"[Recurring Incidents] {user_email} viewed {report['groups']} ({report['days']} days) in {time.time() - started:.0f}s")
    await chat.send_activity(sp._card_activity(fitted_card(report)))
