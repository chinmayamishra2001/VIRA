"""VIRA Automations: people set up work that VIRA does for them in Microsoft 365, on its own.

An automation is: WHEN (a schedule, a new email, a new file in a OneDrive folder) -> optional AI step (an instruction,
and/or a condition that decides whether to go on) -> DO (one or more actions). People describe it in plain English in
the chat (tool create_automation: a review card, nothing runs until they press Turn on) or on the Automations page
(/automations, automations_page.py), or start from a template.

Safety:
- Steps that reach other people (reply, send an email) make a draft in the owner's Outlook unless the owner switched
  that step to automatic. Executive protection applies to every address; protected people are never mailed
  automatically. Notifying yourself, filing and saving are always automatic.
- An automation acts only in its owner's own mailbox and OneDrive, and only while the owner still has the Automations
  module (Roles and permissions). AI steps are billed to the owner's token allowance and use the models they may use.
- Limits: MAX_PER_PERSON automations, MAX_RUNS_PER_DAY runs each, MAX_ITEMS emails / files per check. Email triggers
  ignore mail the owner sent (so an automation can't set itself off). A new automation starts from "now": old mail
  and files are not processed.
- Runs are claimed in the database before they start, so two VIRA servers never run the same automation twice. The
  runner is off on PLAYGROUND (developer) servers unless AUTOMATIONS_RUNNER=on; AUTOMATIONS_RUNNER=off turns it off.

Tables: dbo.Automations (one row per automation; Spec holds the steps as JSON) and dbo.AutomationRuns (history).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import html
import io
import json
import os
import re
import time
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

import access_module as A

MODULE = "automations"
MAX_PER_PERSON = int(os.getenv("AUTOMATIONS_MAX_PER_PERSON", "20"))
MAX_RUNS_PER_DAY = int(os.getenv("AUTOMATIONS_MAX_RUNS_PER_DAY", "100"))
MAX_ITEMS = 10                                    # emails / files handled per check (the rest wait for the next)
POLL_MINUTES = int(os.getenv("AUTOMATIONS_POLL_MINUTES", "5"))   # how often email and file triggers look for new items
RUN_TIMEOUT = 300                                 # seconds one run may take
GRAPH = "https://graph.microsoft.com/v1.0"

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
EVERY = ("hour", "day", "weekdays", "week", "month")
GATHER = {                                        # what a scheduled automation looks at
    "none": "nothing (a reminder or a fixed message)",
    "unread_mail": "your unread emails from the last 24 hours",
    "new_mail": "emails that arrived since the last run",
    "old_unread": "unread emails older than 2 days",
    "week_mail": "the emails from the last 7 days",
    "flagged_mail": "your flagged emails (not yet completed)",
    "today_meetings": "today's meetings",
    "tomorrow_meetings": "tomorrow's meetings",
    "week_meetings": "the next 7 days of meetings",
    "last_week_meetings": "your meetings in the last 7 days",
}
ACTIONS = {                                       # type: (label, needs an email that set it off)
    "notify_me": ("Send me a message in Teams", False),
    "email_me": ("Email it to me", False),
    "save_document": ("Save it as a Word document in OneDrive", False),
    "send_email": ("Send an email", False),
    "save_attachments": ("Save the attachments to OneDrive", True),
    "reply": ("Reply to the email", True),
    "move_email": ("Move the email to a folder", True),
    "mark_read": ("Mark the email as read", True),
    "flag": ("Flag the email", True),
    "categorize": ("Add an Outlook category", True),
    "forward": ("Forward the email", True),
}
OUTWARD = {"reply", "send_email", "forward"}                 # reach other people: a draft unless the owner chose automatic
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_FOLDER_RE = re.compile(r"^[^\\:*?\"<>|#%]{1,120}$")


def _db(sql, params=(), fetch=False):
    return A._db(sql, params, fetch)


# ---------------------------------------------------------------- tables

_ready = False


def _ensure() -> None:
    global _ready
    if _ready:
        return
    _db("""IF OBJECT_ID('dbo.Automations', 'U') IS NULL
    BEGIN
    CREATE TABLE dbo.Automations (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        OwnerOid NVARCHAR(100) NOT NULL, OwnerEmail NVARCHAR(256) NOT NULL, OwnerName NVARCHAR(200) NULL,
        Name NVARCHAR(120) NOT NULL,
        Spec NVARCHAR(MAX) NOT NULL,                    -- the steps (JSON): trigger, ai, actions
        Request NVARCHAR(1000) NULL,                    -- what the person asked for, in their words
        Enabled BIT NOT NULL CONSTRAINT DF_Automations_Enabled DEFAULT 0,
        Draft BIT NOT NULL CONSTRAINT DF_Automations_Draft DEFAULT 1,     -- 1: not turned on yet
        PausedBy NVARCHAR(256) NULL, PausedReason NVARCHAR(300) NULL,    -- an administrator (or VIRA) paused it
        NextRunAt DATETIME NULL, LastRunAt DATETIME NULL, LastStatus NVARCHAR(20) NULL, LastSummary NVARCHAR(500) NULL,
        LastSeen NVARCHAR(40) NULL,                     -- email / file triggers: the newest item already handled (UTC ISO)
        RunCount INT NOT NULL CONSTRAINT DF_Automations_Runs DEFAULT 0,
        RunsDay DATE NULL, RunsToday INT NOT NULL CONSTRAINT DF_Automations_Today DEFAULT 0,
        ClaimedUntil DATETIME NULL,                     -- a server is running it until then
        CreatedAt DATETIME NOT NULL CONSTRAINT DF_Automations_Created DEFAULT GETDATE(),
        UpdatedAt DATETIME NOT NULL CONSTRAINT DF_Automations_Updated DEFAULT GETDATE());
    CREATE INDEX IX_Automations_Owner ON dbo.Automations (OwnerOid, Id DESC);
    CREATE INDEX IX_Automations_Due ON dbo.Automations (Enabled, NextRunAt);
    END
    IF OBJECT_ID('dbo.AutomationRuns', 'U') IS NULL
    BEGIN
    CREATE TABLE dbo.AutomationRuns (
        RunId BIGINT IDENTITY(1,1) PRIMARY KEY,
        AutomationId INT NOT NULL,
        At DATETIME NOT NULL CONSTRAINT DF_AutomationRuns_At DEFAULT GETDATE(),
        Status NVARCHAR(20) NOT NULL,                   -- done | nothing | skipped | failed | paused
        Manual BIT NOT NULL CONSTRAINT DF_AutomationRuns_Manual DEFAULT 0,
        Summary NVARCHAR(500) NULL, Steps NVARCHAR(MAX) NULL);   -- Steps: what each action did (JSON), never message text
    CREATE INDEX IX_AutomationRuns_Auto ON dbo.AutomationRuns (AutomationId, RunId DESC);
    END
    -- given by an administrator (automation_assign.py): the person can turn it off, not change or delete it
    IF COL_LENGTH('dbo.Automations', 'AssignmentId') IS NULL ALTER TABLE dbo.Automations ADD AssignmentId INT NULL;
    IF COL_LENGTH('dbo.Automations', 'AssignedBy') IS NULL ALTER TABLE dbo.Automations ADD AssignedBy NVARCHAR(256) NULL;""")
    A._ensure_tables()                                # (the change history, dbo.AccessAudit)
    _ready = True


# ---------------------------------------------------------------- the steps: check, describe, schedule

def _text(value, limit: int) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _folder(value, what: str) -> str:
    folder = "/".join(p.strip() for p in str(value or "").replace("\\", "/").split("/") if p.strip())
    if not folder or not _FOLDER_RE.match(folder) or ".." in folder:
        raise ValueError(f"Give a {what} name (letters, numbers, spaces; use / for a subfolder).")
    return folder


def _time(value) -> str:
    m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*", str(value or "08:00").lower())
    if not m:
        raise ValueError("Give the time as HH:MM, for example 08:00.")
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    if m.group(3) == "pm" and h < 12:
        h += 12
    if m.group(3) == "am" and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        raise ValueError("Give the time as HH:MM, for example 08:00.")
    return f"{h:02d}:{mi:02d}"


def _emails(value) -> list[str]:
    items = value if isinstance(value, list) else str(value or "").replace(";", ",").split(",")
    return [str(i).strip() for i in items if str(i).strip()][:10]


def clean_spec(spec: Any) -> dict:
    """Check the steps; returns them tidied, or raises ValueError with a message for the person."""
    if not isinstance(spec, dict):
        raise ValueError("The automation has no steps.")
    t = spec.get("trigger") if isinstance(spec.get("trigger"), dict) else {}
    kind = t.get("type")
    if kind == "schedule":
        every = t.get("every") if t.get("every") in EVERY else "day"
        trig = {"type": "schedule", "every": every, "time": _time(t.get("time")),
                "gather": t.get("gather") if t.get("gather") in GATHER else "none"}
        if every == "week":
            trig["day"] = str(t.get("day") or "mon").lower()[:3] if str(t.get("day") or "mon").lower()[:3] in DAYS else "mon"
        if every == "month":
            try:
                trig["date"] = max(1, min(28, int(t.get("date") or 1)))
            except (TypeError, ValueError):
                trig["date"] = 1
    elif kind == "email":
        trig = {"type": "email", "from": _text(t.get("from"), 200), "subject_has": _text(t.get("subject_has"), 120),
                "has_attachments": t.get("has_attachments") is True}
    elif kind == "file":
        trig = {"type": "file", "folder": _folder(t.get("folder"), "OneDrive folder")}
    else:
        raise ValueError("Choose when it runs: on a schedule, when an email arrives, or when a file is added to a OneDrive folder.")

    ai = spec.get("ai") if isinstance(spec.get("ai"), dict) else None
    if ai:
        ai = {"instruction": _text(ai.get("instruction"), 1000), "condition": _text(ai.get("condition"), 400)}
        ai = ai if (ai["instruction"] or ai["condition"]) else None

    actions = []
    for a in (spec.get("actions") or [])[:8]:
        if not isinstance(a, dict) or a.get("type") not in ACTIONS:
            continue
        kind_a = a["type"]
        if ACTIONS[kind_a][1] and trig["type"] != "email":
            raise ValueError(f"'{ACTIONS[kind_a][0]}' only works when the automation runs on a new email.")
        step = {"type": kind_a}
        if kind_a in ("notify_me", "email_me"):
            step["text"] = _text(a.get("text"), 600)
        if kind_a in ("save_attachments", "save_document"):
            step["folder"] = _folder(a.get("folder") or ("VIRA/Automations"), "OneDrive folder")
        if kind_a == "move_email":
            step["folder"] = _folder(a.get("folder"), "mail folder")
            if "/" in step["folder"]:
                raise ValueError("Mail folders: give one folder name (a folder at the top of the mailbox).")
        if kind_a == "categorize":
            step["category"] = _text(a.get("category"), 50)       # empty: the AI result's first line names it
        if kind_a == "forward":
            step["to"] = _emails(a.get("to"))
            if not step["to"]:
                raise ValueError("Say who the email is forwarded to.")
            step["text"] = _text(a.get("text"), 2000)
        if kind_a == "send_email":
            step["to"] = _emails(a.get("to"))
            if not step["to"]:
                raise ValueError("Say who the email goes to.")
            step["subject"] = _text(a.get("subject"), 200)
            step["text"] = _text(a.get("text"), 2000)
        if kind_a in OUTWARD:
            step["mode"] = "auto" if a.get("mode") == "auto" else "draft"
        if kind_a == "reply":
            step["text"] = _text(a.get("text"), 2000)
        actions.append(step)
    if not actions:
        raise ValueError("Add at least one thing for VIRA to do.")
    if trig["type"] == "schedule" and trig["gather"] == "none" and not ai and not any(a.get("text") for a in actions):
        raise ValueError("Tell VIRA what to say, or what to look at (emails or meetings).")
    return {"trigger": trig, "ai": ai, "actions": actions}


DAY_NAMES = dict(zip(DAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")))


def describe(spec: dict) -> dict:
    """The steps in plain words: {when, ai, do: [...]}."""
    t = spec["trigger"]
    if t["type"] == "schedule":
        when = {"hour": f"Every hour at :{t['time'][3:]}", "day": f"Every day at {t['time']}",
                "weekdays": f"Every weekday at {t['time']}", "week": f"Every {DAY_NAMES.get(t.get('day'), 'Monday')} at {t['time']}",
                "month": f"On day {t.get('date', 1)} of every month at {t['time']}"}[t["every"]]
        if t["gather"] != "none":
            when += f", looking at {GATHER[t['gather']]}"
    elif t["type"] == "email":
        bits = ["When an email arrives"]
        if t.get("from"):
            bits.append(f"from {t['from']}")
        if t.get("subject_has"):
            bits.append(f"with \"{t['subject_has']}\" in the subject")
        if t.get("has_attachments"):
            bits.append("with attachments")
        when = " ".join(bits)
    else:
        when = f"When a file is added to OneDrive › {t['folder']}"
    ai = None
    if spec.get("ai"):
        parts = []
        if spec["ai"].get("condition"):
            parts.append(f"Only go on if: {spec['ai']['condition']}")
        if spec["ai"].get("instruction"):
            parts.append(spec["ai"]["instruction"])
        ai = " · ".join(parts)
    do = []
    for a in spec["actions"]:
        label = ACTIONS[a["type"]][0]
        if a["type"] in ("save_attachments", "save_document"):
            label += f" › {a['folder']}"
        if a["type"] == "move_email":
            label = f"Move the email to \"{a['folder']}\""
        if a["type"] == "send_email":
            label = f"Email {', '.join(a['to'])}"
        if a["type"] == "forward":
            label = f"Forward the email to {', '.join(a['to'])}"
        if a["type"] == "categorize":
            label = f"Add the Outlook category \"{a['category']}\"" if a.get("category") else "Add the Outlook category the AI chooses"
        if a["type"] in OUTWARD:
            label += " (sent automatically)" if a.get("mode") == "auto" else " (as a draft for you to send)"
        do.append(label)
    return {"when": when, "ai": ai, "do": do}


def next_run(spec: dict, after: dt.datetime) -> dt.datetime:
    """When it should run next, after `after` (server local time)."""
    t = spec["trigger"]
    if t["type"] != "schedule":
        return after + dt.timedelta(minutes=POLL_MINUTES)
    h, m = (int(x) for x in t["time"].split(":"))
    if t["every"] == "hour":
        at = after.replace(minute=m, second=0, microsecond=0)
        return at if at > after else at + dt.timedelta(hours=1)
    day = after.replace(hour=h, minute=m, second=0, microsecond=0)
    for _ in range(400):
        if day > after and (
                t["every"] == "day"
                or (t["every"] == "weekdays" and day.weekday() < 5)
                or (t["every"] == "week" and DAYS[day.weekday()] == t.get("day", "mon"))
                or (t["every"] == "month" and day.day == t.get("date", 1))):
            return day
        day += dt.timedelta(days=1)
    return after + dt.timedelta(days=1)


# ---------------------------------------------------------------- templates

def _t(name, icon, group, about, trigger, ai=None, actions=None):
    return (name, icon, about, {"trigger": trigger, "ai": ai, "actions": actions or [{"type": "notify_me"}]}, group)


EMAIL = {"type": "email"}
TEMPLATES = {
    # ---- inbox
    "inbox_digest": _t("Daily inbox digest", "inbox", "inbox", "Every weekday at 08:00: a short summary of your unread emails, most urgent first, in Teams",
                       {"type": "schedule", "every": "weekdays", "time": "08:00", "gather": "unread_mail"},
                       {"instruction": "Summarise these emails in a short list: who wrote, what they want, and anything urgent first."}),
    "urgent_alert": _t("Urgent email alert", "bell", "inbox", "The moment an email needs action today, VIRA tells you in Teams why, and flags it",
                       EMAIL, {"condition": "A person (not an automated system or newsletter) needs me to act or reply today, or it is marked urgent",
                               "instruction": "In one or two lines: who it is from, what they need and by when."},
                       [{"type": "notify_me"}, {"type": "flag"}]),
    "auto_categorize": _t("Sort my inbox with categories", "list", "inbox", "Every new email gets an Outlook category: Action, FYI, Finance, Meeting or Newsletter",
                          EMAIL, {"instruction": "Choose exactly one category for this email from: Action, FYI, Finance, Meeting, Newsletter. Reply with only the category name."},
                          [{"type": "categorize"}]),
    "draft_replies": _t("Draft replies to questions", "reply", "inbox", "When someone asks you a question by email, VIRA drafts a reply in Outlook for you to check",
                        EMAIL, {"condition": "Someone is asking me a direct question or asking me to do something",
                                "instruction": "Write a short, polite reply that answers or acknowledges the request. Don't make promises or invent facts; leave [brackets] for anything I must fill in."},
                        [{"type": "reply", "mode": "draft"}, {"type": "notify_me", "text": "I drafted a reply in Outlook."}]),
    "complaints": _t("Unhappy customer watch", "heart", "inbox", "Complaints and unhappy customers: a summary, a suggested response, and a flag",
                     EMAIL, {"condition": "The email is a complaint, or the sender is unhappy, frustrated or escalating",
                             "instruction": "Summarise the problem in 2 lines, rate how serious it is (low/medium/high), and suggest how to respond."},
                     [{"type": "notify_me"}, {"type": "flag"}, {"type": "categorize", "category": "Complaint"}]),
    "meeting_requests": _t("Meeting request triage", "calendar-plus", "inbox", "Emails asking to meet: who, what about and the proposed times, in one Teams note",
                           EMAIL, {"condition": "The email asks me to meet, have a call, or find a time",
                                   "instruction": "Summarise: who wants to meet, about what, how long, and any proposed dates or times."},
                           [{"type": "notify_me"}, {"type": "categorize", "category": "Meeting"}]),
    "translate": _t("Translate foreign-language emails", "languages", "inbox", "Emails not written in English: an English translation and summary in Teams",
                    EMAIL, {"condition": "The email is mainly written in a language other than English",
                            "instruction": "Translate the email into English, then add a one-line summary of what the sender wants."}),
    "file_newsletters": _t("File newsletters", "folder", "inbox", "Newsletters and marketing mail go to a Newsletters folder, marked as read",
                           EMAIL, {"condition": "The email is a newsletter, marketing or promotional email"},
                           [{"type": "move_email", "folder": "Newsletters"}, {"type": "mark_read"}]),
    "unread_reminder": _t("Emails waiting on you", "clock", "inbox", "Every afternoon: unread emails older than 2 days that may need an answer",
                          {"type": "schedule", "every": "weekdays", "time": "15:00", "gather": "old_unread"},
                          {"instruction": "List the emails that look like they need an answer from me, most important first. Leave out newsletters and notifications."}),
    "flagged_followups": _t("Flagged follow-ups", "star", "inbox", "Every weekday at 09:00: your flagged emails with a suggested next step for each",
                            {"type": "schedule", "every": "weekdays", "time": "09:00", "gather": "flagged_mail"},
                            {"instruction": "For each flagged email, one line: what it is about and the next step I should take. Put the oldest first."}),
    "weekly_email_recap": _t("Weekly email recap", "mail-open", "inbox", "Friday 16:00: the week's emails in themes, decisions made and requests still open",
                             {"type": "schedule", "every": "week", "day": "fri", "time": "16:00", "gather": "week_mail"},
                             {"instruction": "Give me a recap of this week's email: the main themes, decisions made, and requests to me that may still be open."}),
    # ---- documents and files
    "save_invoices": _t("Save invoice attachments", "paperclip", "files", "Invoice attachments go to OneDrive › Invoices, with a one-line note in Teams",
                        {"type": "email", "has_attachments": True},
                        {"condition": "The email is an invoice or contains an invoice",
                         "instruction": "In one line: supplier, invoice number, amount and due date if given."},
                        [{"type": "save_attachments", "folder": "Invoices"}, {"type": "notify_me"}]),
    "receipts": _t("Receipts to Finance folder", "file-text", "files", "Receipts and payment confirmations: attachments saved to OneDrive › Receipts, email tagged Finance",
                   {"type": "email", "has_attachments": True},
                   {"condition": "The email is a receipt, expense, booking or payment confirmation",
                    "instruction": "One line: what was bought, from whom, the amount and date."},
                   [{"type": "save_attachments", "folder": "Receipts"}, {"type": "categorize", "category": "Finance"}, {"type": "notify_me"}]),
    "contract_review": _t("Contract and proposal review", "book-open-text", "files", "Contracts, agreements or proposals by email: key terms, dates and risks, saved as a Word note",
                          {"type": "email", "has_attachments": True},
                          {"condition": "The email or its attachment is a contract, agreement, proposal, quotation or terms",
                           "instruction": "Summarise the document: parties, what is agreed, prices, key dates and deadlines, obligations on us, and anything risky or unusual to check."},
                          [{"type": "save_document", "folder": "VIRA/Contract reviews"}, {"type": "notify_me"}]),
    "summarise_folder": _t("Summarise new documents", "folder-open", "files", "Drop a PDF or Word file in OneDrive › VIRA/To summarise and get a summary in Teams and as a Word note",
                           {"type": "file", "folder": "VIRA/To summarise"},
                           {"instruction": "Summarise this document: what it is, the key points in bullets, and any actions or deadlines."},
                           [{"type": "notify_me"}, {"type": "save_document", "folder": "VIRA/Summaries"}]),
    "invoice_folder": _t("Read invoices dropped in OneDrive", "table-2", "files", "New files in OneDrive › Invoices: supplier, number, amount and due date sent to you",
                         {"type": "file", "folder": "Invoices"},
                         {"condition": "The file is an invoice",
                          "instruction": "Extract: supplier, invoice number, invoice date, amount with currency, due date, and PO number if any, as a short list."}),
    # ---- calendar
    "morning_agenda": _t("Morning agenda", "sun", "calendar", "Every weekday at 07:30: today's meetings, what to prepare and your free time",
                         {"type": "schedule", "every": "weekdays", "time": "07:30", "gather": "today_meetings"},
                         {"instruction": "Give me today's agenda in time order with who is attending, one preparation tip per meeting, and my free gaps for focused work."}),
    "meeting_prep": _t("Tomorrow's meetings", "calendar", "calendar", "Every weekday at 17:00: tomorrow's meetings and what to prepare",
                       {"type": "schedule", "every": "weekdays", "time": "17:00", "gather": "tomorrow_meetings"},
                       {"instruction": "List tomorrow's meetings in time order with who is attending, and suggest one thing to prepare for each."}),
    "busy_day_warning": _t("Busy day warning", "activity", "calendar", "The evening before a day with back-to-back meetings, VIRA warns you and suggests what to move",
                           {"type": "schedule", "every": "weekdays", "time": "18:00", "gather": "tomorrow_meetings"},
                           {"condition": "Tomorrow has more than 5 hours of meetings, or three or more meetings back-to-back with no break",
                            "instruction": "Warn me briefly about tomorrow's load and suggest which meetings could be moved, shortened or declined."}),
    "week_ahead": _t("My week ahead", "calendar", "calendar", "Monday 08:00: your meetings for the week, busy days and focus time, saved as a Word document",
                     {"type": "schedule", "every": "week", "day": "mon", "time": "08:00", "gather": "week_meetings"},
                     {"instruction": "Give me an overview of my week: the meetings by day, busy days, and gaps for focused work."},
                     [{"type": "notify_me"}, {"type": "save_document", "folder": "VIRA/Automations"}]),
    "weekly_report": _t("Weekly status report draft", "presentation", "calendar", "Friday 15:00: a draft status report from this week's meetings, saved in OneDrive",
                        {"type": "schedule", "every": "week", "day": "fri", "time": "15:00", "gather": "last_week_meetings"},
                        {"instruction": "Draft my weekly status report from these meetings: headings 'This week', 'Key discussions', 'Next week'. Keep it factual and short; use [brackets] where I should add results."},
                        [{"type": "save_document", "folder": "VIRA/Weekly reports"}, {"type": "notify_me", "text": "Your weekly report draft is ready in OneDrive › VIRA/Weekly reports."}]),
    # ---- reminders
    "timesheet": _t("Friday timesheet reminder", "bell", "reminders", "Every Friday at 15:00: a reminder to submit your timesheet",
                    {"type": "schedule", "every": "week", "day": "fri", "time": "15:00", "gather": "none"}, None,
                    [{"type": "notify_me", "text": "Reminder: please submit your timesheet before the end of today."}]),
    "month_end": _t("Month-end reminder", "calendar-plus", "reminders", "On the 25th of every month: a reminder to prepare month-end reports and expenses",
                    {"type": "schedule", "every": "month", "date": 25, "time": "09:00", "gather": "none"}, None,
                    [{"type": "notify_me", "text": "Month-end is coming: prepare your reports and submit your expenses this week."}]),
}
GROUPS = {"inbox": "Email", "calendar": "Calendar", "files": "Files", "reminders": "Reminders"}


def templates() -> list[dict]:
    return [{"key": k, "name": n, "icon": ic, "about": about, "group": g, "ai": bool(spec.get("ai"))} for k, (n, ic, about, spec, g) in TEMPLATES.items()]


# ---------------------------------------------------------------- the AI builder (from plain English)

BUILDER = """You turn a request for an automation into VIRA's automation steps. Reply with JSON only:
{"name": "<short name, max 6 words>", "spec": {...}}  or, if it can't be done with these steps, {"error": "<one sentence why, and what is possible>"}.

spec = {"trigger": TRIGGER, "ai": AI or null, "actions": [ACTION, ...]}
TRIGGER is one of:
  {"type": "schedule", "every": "hour|day|weekdays|week|month", "time": "HH:MM", "day": "mon..sun (week only)", "date": 1-28 (month only),
   "gather": "none|unread_mail|new_mail|old_unread|week_mail|flagged_mail|today_meetings|tomorrow_meetings|week_meetings|last_week_meetings"}
     gather = what VIRA looks at when it runs: none (a reminder), unread_mail (unread, last 24 hours), new_mail (since the last run),
     old_unread (unread for more than 2 days), week_mail (all email of the last 7 days), flagged_mail (flagged, not completed),
     today_meetings, tomorrow_meetings, week_meetings (next 7 days), last_week_meetings (the past 7 days, e.g. for a weekly report).
  {"type": "email", "from": "<address or part of it, optional>", "subject_has": "<words, optional>", "has_attachments": true|false}
     runs on each new email in the inbox that matches.
  {"type": "file", "folder": "<OneDrive folder path>"}   runs on each new file in that OneDrive folder.
AI (optional): {"instruction": "<what to write/summarise/extract/draft from the email, file or gathered items>",
                "condition": "<only go on when this is true, judged from the email/file>"}
ACTION is one of:
  {"type": "notify_me", "text": "<optional fixed text; else the AI result>"}     a Teams message to the person
  {"type": "email_me", "text": "<optional>"}                                     an email to the person
  {"type": "save_document", "folder": "<OneDrive folder>"}                       the AI result as a Word document
  {"type": "send_email", "to": ["<address or full name>"], "subject": "<subject>", "mode": "draft"}   body = AI result or "text"
  only with an email trigger: {"type": "save_attachments", "folder": "<OneDrive folder>"}, {"type": "reply", "mode": "draft"},
     {"type": "move_email", "folder": "<one mail folder name>"}, {"type": "mark_read"}, {"type": "flag"},
     {"type": "categorize", "category": "<Outlook category, or empty to use the first line the AI writes>"},
     {"type": "forward", "to": ["<address or full name>"], "text": "<optional note>", "mode": "draft"}
Rules: times in 24h HH:MM (default 08:00). "mode" is always "draft" unless the person explicitly says to send automatically without checking.
Use an AI condition to pick the right emails (e.g. "it is an invoice") rather than guessing words. When the person wants a summary,
digest or analysis, put it in ai.instruction and deliver it with notify_me (unless they asked for email or a document).
To sort or label emails, let the AI choose ("Reply with only one of: A, B, C") and use categorize with an empty category.
Not possible yet (answer with error): Teams channel posts, Excel or Planner, SharePoint lists, other people's mailboxes, meeting
transcripts, anything outside the person's own Microsoft 365."""


async def _ask(messages: list, json_out: bool = True) -> str:
    import llm
    return await llm.call_gemini_chat(messages, json_out=json_out, min_level="moderate", purpose="automations")


def _json(text: str) -> dict | None:
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    try:
        value = json.loads(m.group(0) if m else text)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


async def build(request: str) -> dict:
    """{"name", "spec"} from what the person asked for; raises ValueError with a message for them."""
    request = _text(request, 1000)
    if len(request) < 8:
        raise ValueError("Describe what you'd like automated, for example: every Monday at 8, summarise my unread emails.")
    messages = [{"role": "system", "content": BUILDER}, {"role": "user", "content": request}]
    last_error = None
    for _ in range(2):
        reply = await _ask(messages)
        data = _json(reply)
        if not data:
            last_error = "I couldn't work that out."
        elif data.get("error"):
            raise ValueError(str(data["error"])[:300])
        else:
            try:
                return {"name": _text(data.get("name") or "My automation", 120) or "My automation", "spec": clean_spec(data.get("spec"))}
            except ValueError as exc:
                last_error = str(exc)
        messages += [{"role": "assistant", "content": reply or ""},
                     {"role": "user", "content": f"That didn't work: {last_error} Reply again with corrected JSON only."}]
    raise ValueError(f"{last_error} Try describing it differently, or start from a template on the Automations page.")


# ---------------------------------------------------------------- storing

def _row(r: dict, full: bool = True) -> dict:
    try:
        spec = json.loads(r["Spec"])
        steps = describe(spec)
    except (ValueError, KeyError, TypeError):
        spec, steps = None, {"when": "", "ai": None, "do": []}
    out = {"id": r["Id"], "name": r["Name"], "enabled": bool(r["Enabled"]), "draft": bool(r["Draft"]),
           "paused": {"by": r["PausedBy"], "reason": r["PausedReason"]} if r.get("PausedBy") else None,
           "next": r["NextRunAt"].isoformat(timespec="minutes") if r.get("NextRunAt") and r["Enabled"] else None,
           "last": r["LastRunAt"].isoformat(timespec="minutes") if r.get("LastRunAt") else None,
           "last_status": r.get("LastStatus"), "last_summary": r.get("LastSummary"), "runs": r.get("RunCount") or 0,
           "steps": steps, "kind": (spec or {}).get("trigger", {}).get("type"),
           "assigned": {"id": r["AssignmentId"], "by": r.get("AssignedBy")} if r.get("AssignmentId") else None}
    if full:
        out.update(spec=spec, request=r.get("Request"), created=r["CreatedAt"].isoformat(timespec="minutes"))
    return out


COLS = ("Id, OwnerOid, OwnerEmail, OwnerName, Name, Spec, Request, Enabled, Draft, PausedBy, PausedReason, NextRunAt, LastRunAt, "
        "LastStatus, LastSummary, LastSeen, RunCount, RunsDay, RunsToday, CreatedAt, AssignmentId, AssignedBy")
ASSIGNED = "An administrator gave you this automation, so it can't be changed or deleted. You can turn it off."


def list_for(oid: str) -> list[dict]:
    _ensure()
    return [_row(r) for r in _db(f"SELECT {COLS} FROM dbo.Automations WHERE OwnerOid = ? ORDER BY Id DESC", (oid.lower(),), fetch=True)]


def get(aid: int, oid: str | None = None) -> dict | None:
    """The row (raw), only if it belongs to oid when given."""
    _ensure()
    rows = _db(f"SELECT {COLS} FROM dbo.Automations WHERE Id = ?" + (" AND OwnerOid = ?" if oid else ""),
               (aid, oid.lower()) if oid else (aid,), fetch=True)
    return rows[0] if rows else None


def create(owner: dict, name: str, spec: dict, request: str | None = None) -> int:
    """A new automation, switched off (a draft) until the owner turns it on."""
    _ensure()
    oid = owner["oid"].lower()
    n = _db("SELECT COUNT(*) AS n FROM dbo.Automations WHERE OwnerOid = ? AND AssignmentId IS NULL", (oid,), fetch=True)[0]["n"]
    if n >= MAX_PER_PERSON:
        raise ValueError(f"You have {n} automations, the most one person can have. Delete one you no longer need first.")
    spec = clean_spec(spec)
    rows = _db("""INSERT INTO dbo.Automations (OwnerOid, OwnerEmail, OwnerName, Name, Spec, Request) OUTPUT inserted.Id
                  VALUES (?, ?, ?, ?, ?, ?)""",
               (oid, owner["email"].lower(), owner.get("name"), _text(name, 120) or "My automation", json.dumps(spec),
                _text(request, 1000) or None), fetch=True)
    return rows[0]["Id"]


def update(aid: int, oid: str, *, name: str | None = None, spec: dict | None = None) -> None:
    sets, params = [], []
    if name is not None or spec is not None:
        mine = get(aid, oid)
        if mine and mine.get("AssignmentId"):
            raise ValueError(ASSIGNED)
    if name is not None:
        sets.append("Name = ?"); params.append(_text(name, 120) or "My automation")
    if spec is not None:
        spec = clean_spec(spec)
        sets.append("Spec = ?"); params.append(json.dumps(spec))
        row = get(aid, oid)
        if row and row["Enabled"]:                    # new steps: the schedule starts again from now
            sets.append("NextRunAt = ?"); params.append(_first_run(spec))
    if sets:
        _db(f"UPDATE dbo.Automations SET {', '.join(sets)}, UpdatedAt = GETDATE() WHERE Id = ? AND OwnerOid = ?", (*params, aid, oid.lower()))


def _first_run(spec: dict) -> dt.datetime:
    now = dt.datetime.now()
    return now + dt.timedelta(seconds=20) if spec["trigger"]["type"] != "schedule" else next_run(spec, now)


def set_enabled(aid: int, oid: str, on: bool) -> None:
    """Turn on (from now: earlier mail and files are not processed) or off."""
    row = get(aid, oid)
    if not row:
        raise LookupError("not found")
    if on and row.get("PausedBy") and row["PausedBy"] not in ("VIRA", row["OwnerEmail"]):
        raise ValueError(f"An administrator paused this automation ({row['PausedReason'] or 'no reason given'}). Ask them to resume it.")
    spec = clean_spec(json.loads(row["Spec"]))
    if on:
        _db("""UPDATE dbo.Automations SET Enabled = 1, Draft = 0, PausedBy = NULL, PausedReason = NULL, NextRunAt = ?, LastSeen = ?,
               UpdatedAt = GETDATE() WHERE Id = ?""",
            (_first_run(spec), dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), aid))
    else:
        _db("UPDATE dbo.Automations SET Enabled = 0, NextRunAt = NULL, UpdatedAt = GETDATE() WHERE Id = ?", (aid,))


def delete(aid: int, oid: str) -> bool:
    _ensure()
    row = get(aid, oid)
    if not row:
        return False
    if row.get("AssignmentId"):
        raise ValueError(ASSIGNED)
    _db("DELETE FROM dbo.AutomationRuns WHERE AutomationId = ?", (aid,))
    _db("DELETE FROM dbo.Automations WHERE Id = ?", (aid,))
    return True


def runs(aid: int, limit: int = 30) -> list[dict]:
    _ensure()
    out = []
    for r in _db("SELECT TOP (?) RunId, At, Status, Manual, Summary, Steps FROM dbo.AutomationRuns WHERE AutomationId = ? ORDER BY RunId DESC",
                 (limit, aid), fetch=True):
        try:
            steps = json.loads(r["Steps"]) if r["Steps"] else []
        except ValueError:
            steps = []
        out.append({"at": r["At"].isoformat(timespec="seconds"), "status": r["Status"], "manual": bool(r["Manual"]),
                    "summary": r["Summary"], "steps": steps})
    return out


# administrators: everyone's automations, pause / resume

def list_all(q: str = "") -> list[dict]:
    _ensure()
    like = f"%{q.strip().lower()}%" if q.strip() else None
    rows = _db(f"""SELECT TOP 300 {COLS} FROM dbo.Automations WHERE Draft = 0
                   {"AND (LOWER(Name) LIKE ? OR OwnerEmail LIKE ? OR LOWER(OwnerName) LIKE ?)" if like else ""}
                   ORDER BY CASE WHEN LastStatus = 'failed' THEN 0 ELSE 1 END, Id DESC""", (like, like, like) if like else (), fetch=True)
    return [{**_row(r, full=False), "owner": {"email": r["OwnerEmail"], "name": r["OwnerName"]}} for r in rows]


def pause(aid: int, by: str, reason: str) -> bool:
    _ensure()
    row = get(aid)
    if not row:
        return False
    _db("UPDATE dbo.Automations SET Enabled = 0, NextRunAt = NULL, PausedBy = ?, PausedReason = ?, UpdatedAt = GETDATE() WHERE Id = ?",
        (by, _text(reason, 300) or None, aid))
    A._audit(by, "automation.pause", f"{row['Name']} (#{aid}, {row['OwnerEmail']}): {reason or 'paused'}")
    return True


def resume(aid: int, by: str) -> bool:
    row = get(aid)
    if not row:
        return False
    _db("UPDATE dbo.Automations SET PausedBy = NULL, PausedReason = NULL WHERE Id = ?", (aid,))
    set_enabled(aid, row["OwnerOid"], True)
    A._audit(by, "automation.resume", f"{row['Name']} (#{aid}, {row['OwnerEmail']})")
    return True


# ---------------------------------------------------------------- Microsoft Graph (app access, the owner's own mailbox and OneDrive)

class GraphError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"Microsoft 365 answered {status}: {text[:200]}")
        self.status = status


async def _graph(method: str, path: str, body: Any = None, *, raw: bool = False, data: bytes | None = None,
                 headers: dict | None = None) -> Any:
    """One Graph call with VIRA's app token. raw: return bytes."""
    import aiohttp
    from clients import get_graph_token
    from net_tls import tls_context
    token = await get_graph_token()
    if not token:
        raise GraphError(0, "VIRA couldn't sign in to Microsoft 365")
    h = {"Authorization": f"Bearer {token}", **(headers or {})}
    if body is not None:
        h["Content-Type"] = "application/json"
    url = path if path.startswith("https://") else GRAPH + path
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=60)) as s:
        for attempt in range(3):
            async with s.request(method, url, headers=h, json=body if body is not None else None, data=data) as r:
                if r.status in (429, 503) and attempt < 2:
                    await asyncio.sleep(int(r.headers.get("Retry-After", "3") or 3))
                    continue
                if r.status >= 400:
                    raise GraphError(r.status, await r.text())
                if raw:
                    return await r.read()
                if r.status == 204:
                    return {}
                text = await r.text()
                return json.loads(text) if text else {}
    raise GraphError(429, "Microsoft 365 is busy")


def _plain(body_html: str, limit: int = 6000) -> str:
    try:
        from bs4 import BeautifulSoup
        text = BeautifulSoup(body_html or "", "html.parser").get_text("\n")
    except Exception:
        text = re.sub(r"<[^>]+>", " ", body_html or "")
    return re.sub(r"\n\s*\n+", "\n\n", html.unescape(text)).strip()[:limit]


def _utc(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _local(iso: str) -> str:
    try:
        return _utc(iso).astimezone().strftime("%a %d %b %H:%M")
    except (ValueError, TypeError):
        return iso or ""


async def _mail_list(email: str, flt: str, top: int, order: str = "receivedDateTime desc") -> list[dict]:
    path = (f"/users/{quote(email)}/mailFolders/inbox/messages?$top={top}&$orderby={quote(order)}&$filter={quote(flt)}"
            "&$select=id,subject,from,receivedDateTime,bodyPreview,hasAttachments,isRead,webLink,importance,categories")
    return (await _graph("GET", path)).get("value", [])


def _sender(m: dict) -> tuple[str, str]:
    a = (m.get("from") or {}).get("emailAddress") or {}
    return a.get("name") or a.get("address") or "", (a.get("address") or "").lower()


def _mail_lines(msgs: list[dict]) -> str:
    return "\n".join(f"- {_local(m.get('receivedDateTime'))} · {_sender(m)[0]} · {m.get('subject') or '(no subject)'}"
                     f"{' · important' if m.get('importance') == 'high' else ''}{' · attachment' if m.get('hasAttachments') else ''}\n"
                     f"  {_text(m.get('bodyPreview'), 220)}" for m in msgs)


async def _meetings(email: str, start: dt.datetime, end: dt.datetime) -> list[dict]:
    path = (f"/users/{quote(email)}/calendarView?startDateTime={quote(start.astimezone().isoformat())}"
            f"&endDateTime={quote(end.astimezone().isoformat())}&$top=60&$orderby=start/dateTime"
            "&$select=subject,start,end,location,attendees,isCancelled,isAllDay,organizer")
    return [e for e in (await _graph("GET", path, headers={"Prefer": 'outlook.timezone="UTC"'})).get("value", []) if not e.get("isCancelled")]


def _meeting_lines(events: list[dict]) -> str:
    out = []
    for e in events:
        when = "all day" if e.get("isAllDay") else f"{_local(e['start']['dateTime'] + 'Z')}–{_local(e['end']['dateTime'] + 'Z')[-5:]}"
        people = [((a.get("emailAddress") or {}).get("name") or "") for a in (e.get("attendees") or [])][:8]
        out.append(f"- {when} · {e.get('subject') or '(no subject)'}"
                   + (f" · {(e.get('location') or {}).get('displayName')}" if (e.get("location") or {}).get("displayName") else "")
                   + (f" · with {', '.join(p for p in people if p)}" if any(people) else ""))
    return "\n".join(out)


async def _gather(kind: str, email: str, since: dt.datetime | None) -> tuple[str, int]:
    """(text for the AI / the message, how many items)."""
    now = dt.datetime.now(dt.timezone.utc)
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    if kind == "unread_mail":
        msgs = await _mail_list(email, f"receivedDateTime ge {iso(now - dt.timedelta(days=1))} and isRead eq false", 30)
        return (f"Unread emails from the last 24 hours ({len(msgs)}):\n" + _mail_lines(msgs)) if msgs else "", len(msgs)
    if kind == "new_mail":
        start = since or now - dt.timedelta(days=1)
        msgs = await _mail_list(email, f"receivedDateTime gt {iso(start)}", 30)
        return (f"Emails since {_local(iso(start))} ({len(msgs)}):\n" + _mail_lines(msgs)) if msgs else "", len(msgs)
    if kind == "old_unread":
        msgs = await _mail_list(email, f"receivedDateTime le {iso(now - dt.timedelta(days=2))} and receivedDateTime ge "
                                       f"{iso(now - dt.timedelta(days=30))} and isRead eq false", 30)
        return (f"Unread emails older than 2 days ({len(msgs)}):\n" + _mail_lines(msgs)) if msgs else "", len(msgs)
    if kind == "week_mail":
        msgs = await _mail_list(email, f"receivedDateTime ge {iso(now - dt.timedelta(days=7))}", 60)
        return (f"Emails from the last 7 days ({len(msgs)}, newest first):\n" + _mail_lines(msgs)) if msgs else "", len(msgs)
    if kind == "flagged_mail":
        msgs = await _mail_list(email, f"receivedDateTime ge {iso(now - dt.timedelta(days=90))} and flag/flagStatus eq 'flagged'", 30)
        return (f"Flagged emails not yet completed ({len(msgs)}):\n" + _mail_lines(msgs)) if msgs else "", len(msgs)
    if kind.endswith("_meetings"):
        today = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        start, days, label = {"today_meetings": (today, 1, "Today's meetings"), "tomorrow_meetings": (today + dt.timedelta(days=1), 1, "Tomorrow's meetings"),
                              "week_meetings": (today, 7, "Meetings in the next 7 days"),
                              "last_week_meetings": (today - dt.timedelta(days=7), 7, "Meetings in the last 7 days")}[kind]
        events = await _meetings(email, start, start + dt.timedelta(days=days))
        return (f"{label} ({len(events)}):\n" + _meeting_lines(events)) if events else "", len(events)
    return "", 1


# documents: text of attachments and OneDrive files, for the AI step (PDF, Word, text)

def _doc_text(name: str, data: bytes, limit: int = 6000) -> str:
    low = name.lower()
    try:
        if low.endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            return "\n".join((p.extract_text() or "") for p in reader.pages[:10])[:limit]
        if low.endswith(".docx"):
            import docx
            return "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)[:limit]
        if low.endswith((".txt", ".csv", ".md", ".json", ".xml", ".html", ".htm")):
            return data.decode("utf-8", "replace")[:limit]
    except Exception as exc:
        return f"(couldn't read {name}: {exc.__class__.__name__})"
    return ""


async def _attachments(email: str, msg_id: str, with_bytes: bool) -> list[dict]:
    path = f"/users/{quote(email)}/messages/{quote(msg_id, safe='')}/attachments?$select=id,name,size,isInline,contentType"
    out = []
    for a in (await _graph("GET", path)).get("value", []):
        if "@odata.type" in a and not a["@odata.type"].endswith("fileAttachment"):
            continue                                   # attached emails and links: not files
        if a.get("isInline") or not a.get("name"):
            continue
        item = {"id": a["id"], "name": a["name"], "size": a.get("size") or 0}
        if with_bytes and item["size"] <= 25 * 1024 * 1024:
            item["data"] = await _graph("GET", f"/users/{quote(email)}/messages/{quote(msg_id, safe='')}/attachments/{quote(a['id'], safe='')}/$value", raw=True)
        out.append(item)
    return out[:10]


# ---------------------------------------------------------------- one run

async def _items(row: dict, spec: dict) -> tuple[list[dict], str | None]:
    """What this run works on, and the new LastSeen. Each item: {kind, title, text, link, message?}."""
    email, t = row["OwnerEmail"], spec["trigger"]
    since = _utc(row["LastSeen"]) if row.get("LastSeen") else None
    if t["type"] == "schedule":
        if t["gather"] == "none":
            return [{"kind": "schedule", "title": row["Name"], "text": "", "link": None}], None
        last = row["LastRunAt"].astimezone(dt.timezone.utc) if row.get("LastRunAt") else None
        text, n = await _gather(t["gather"], email, last)
        return ([{"kind": "schedule", "title": row["Name"], "text": text, "link": None}] if n else []), None
    start = since or dt.datetime.now(dt.timezone.utc)
    stamp = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    if t["type"] == "email":
        flt = f"receivedDateTime gt {stamp}" + (" and hasAttachments eq true" if t.get("has_attachments") else "")
        msgs = await _mail_list(email, flt, 40, "receivedDateTime asc")
        newest = msgs[-1]["receivedDateTime"] if msgs else None
        items = []
        for m in msgs:
            name, address = _sender(m)
            if address == email.lower():
                continue                               # the owner's own mail (and what VIRA sent for them): never a trigger
            if t.get("from") and t["from"].lower() not in f"{name} {address}".lower():
                continue
            if t.get("subject_has") and t["subject_has"].lower() not in (m.get("subject") or "").lower():
                continue
            items.append({"kind": "email", "message": m, "title": m.get("subject") or "(no subject)", "link": m.get("webLink"),
                          "from": f"{name} <{address}>", "seen": m["receivedDateTime"]})
            if len(items) >= MAX_ITEMS:
                newest = m["receivedDateTime"]         # the rest next time
                break
        return items, newest
    # file
    folder = "/".join(quote(p) for p in t["folder"].split("/"))
    try:
        kids = (await _graph("GET", f"/users/{quote(email)}/drive/root:/{folder}:/children?$top=200"
                                    "&$select=id,name,size,createdDateTime,webUrl,file")).get("value", [])
    except GraphError as exc:
        if exc.status == 404:
            raise GraphError(404, f"the OneDrive folder '{t['folder']}' doesn't exist (yet)") from None
        raise
    new = sorted((k for k in kids if "file" in k and _utc(k["createdDateTime"]) > start), key=lambda k: k["createdDateTime"])[:MAX_ITEMS]
    return ([{"kind": "file", "file": k, "title": k["name"], "link": k.get("webUrl"), "seen": k["createdDateTime"]} for k in new],
            new[-1]["createdDateTime"] if new else None)


async def _content(row: dict, spec: dict, item: dict) -> str:
    """What the AI reads for this item."""
    email = row["OwnerEmail"]
    if item["kind"] == "schedule":
        return item["text"]
    if item["kind"] == "email":
        m = item["message"]
        full = await _graph("GET", f"/users/{quote(email)}/messages/{quote(m['id'], safe='')}?$select=body,toRecipients,ccRecipients")
        text = (f"From: {item['from']}\nSubject: {m.get('subject')}\nReceived: {_local(m.get('receivedDateTime'))}\n\n"
                f"{_plain((full.get('body') or {}).get('content') or m.get('bodyPreview') or '')}")
        if m.get("hasAttachments"):
            files = await _attachments(email, m["id"], with_bytes=True)
            item["files"] = files
            for f in files:
                text += f"\n\nAttachment: {f['name']}"
                body = _doc_text(f["name"], f.get("data") or b"", 4000) if f.get("data") else ""
                if body:
                    text += f"\n{body}"
        return text[:16000]
    k = item["file"]
    text = f"File: {k['name']} ({(k.get('size') or 0) // 1024} KB) in OneDrive › {spec['trigger']['folder']}"
    if (k.get("size") or 0) <= 10 * 1024 * 1024 and k["name"].lower().endswith((".pdf", ".docx", ".txt", ".csv", ".md")):
        data = await _graph("GET", f"/users/{quote(email)}/drive/items/{quote(k['id'], safe='')}/content", raw=True)
        body = _doc_text(k["name"], data, 10000)
        if body:
            text += f"\n\n{body}"
    return text


AI_STEP = """You are the AI step of an automation that runs for {name} in Microsoft 365. Today is {today}.
{condition_rule}{instruction_rule}
Reply with JSON only: {{"continue": true|false, "reason": "<one short sentence>", "output": "<the result, Markdown allowed; empty if none>"}}
Never invent facts that aren't in the content. Write in the language of the content."""


async def _ai_step(ai: dict, content: str, owner_name: str) -> dict:
    cond = (f"First decide whether this is true about the content: \"{ai['condition']}\". If it isn't, reply continue=false.\n"
            if ai.get("condition") else "Always continue=true.\n")
    inst = (f"Then do this with the content: {ai['instruction']}\n" if ai.get("instruction") else "Leave output empty.\n")
    reply = await _ask([{"role": "system", "content": AI_STEP.format(name=owner_name or "the person", today=dt.date.today().strftime("%A %d %B %Y"),
                                                                     condition_rule=cond, instruction_rule=inst)},
                        {"role": "user", "content": content or "(nothing)"}])
    import llm
    if reply in (llm.BUSY, llm.DECLINED):
        raise RuntimeError("the AI couldn't answer just now" if reply == llm.BUSY else "the AI declined this content")
    data = _json(reply)
    if data is None:
        raise RuntimeError("the AI's answer couldn't be read")
    return {"continue": data.get("continue") is not False, "reason": _text(data.get("reason"), 200),
            "output": str(data.get("output") or "").strip()[:8000]}


def _md_html(text: str) -> str:
    """Markdown-ish text to simple HTML for emails."""
    out, in_list = [], False
    for line in html.escape(text or "").splitlines():
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        m = re.match(r"\s*(?:[-*•]|\d+\.)\s+(.*)", line)
        if m:
            if not in_list:
                out.append("<ul>"); in_list = True
            out.append(f"<li>{m.group(1)}</li>")
            continue
        if in_list:
            out.append("</ul>"); in_list = False
        h = re.match(r"\s*#{1,6}\s+(.*)", line)
        out.append(f"<p><b>{h.group(1)}</b></p>" if h else (f"<p>{line}</p>" if line.strip() else ""))
    if in_list:
        out.append("</ul>")
    return "".join(out)


FOOTER = "<p style='color:#888;font-size:12px'>Sent by your VIRA automation “{name}”.</p>"


async def _notify(email: str, text: str) -> bool:
    """A Teams message to the owner. False when they've never chatted with VIRA in Teams."""
    try:
        import notifications
        return bool(await notifications.send_proactive_notification(email, text))
    except Exception as exc:
        print(f"[Automations] Teams message to {email} failed: {exc}")
        return False


async def _send_mail(owner_email: str, to: list[str], subject: str, body_html: str) -> None:
    await _graph("POST", f"/users/{quote(owner_email)}/sendMail", {"message": {
        "subject": subject, "body": {"contentType": "HTML", "content": body_html},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to]}, "saveToSentItems": True})


async def _mail_folder_id(email: str, name: str) -> str:
    """The id of a top-level mail folder with this name, created when missing."""
    base = f"/users/{quote(email)}/mailFolders"
    safe = name.replace("'", "''")
    found = (await _graph("GET", f"{base}?$filter={quote(f'displayName eq {chr(39)}{safe}{chr(39)}')}&$select=id,displayName")).get("value", [])
    if found:
        return found[0]["id"]
    return (await _graph("POST", base, {"displayName": name}))["id"]


async def _upload(oid_or_email: str, folder: str, name: str, data: bytes) -> dict:
    """Into the owner's OneDrive; a file with the same name is kept (the new one is renamed)."""
    name = re.sub(r'[\\/:*?"<>|#%]+', "_", name).strip() or "file"
    path = "/".join(quote(p) for p in (*folder.split("/"), name))
    if len(data) <= 4 * 1024 * 1024:
        return await _graph("PUT", f"/users/{quote(oid_or_email)}/drive/root:/{path}:/content?@microsoft.graph.conflictBehavior=rename",
                            data=data, headers={"Content-Type": "application/octet-stream"})
    import onedrive_store
    from clients import get_graph_token
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / name
        f.write_bytes(data)
        token = await get_graph_token()
        return await onedrive_store._upload(token, oid_or_email, f"{folder}/{name}", f)


def _word(title: str, text: str) -> bytes:
    import docx
    d = docx.Document()
    d.add_heading(title, level=1)
    d.add_paragraph(dt.datetime.now().strftime("%A %d %B %Y, %H:%M")).italic = True
    for line in (text or "").splitlines():
        m = re.match(r"\s*(?:[-*•]|\d+\.)\s+(.*)", line)
        h = re.match(r"\s*#{1,6}\s+(.*)", line)
        if h:
            d.add_heading(h.group(1).replace("**", ""), level=2)
        elif m:
            d.add_paragraph(m.group(1).replace("**", ""), style="List Bullet")
        elif line.strip():
            d.add_paragraph(line.replace("**", ""))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


async def _act(step: dict, row: dict, item: dict, result: str) -> dict:
    """Do one action. Returns {type, ok, note} (no message text: the history keeps what happened, not the content)."""
    from executive_protection import is_protected
    email, name = row["OwnerEmail"], row["Name"]
    kind = step["type"]
    msg = item.get("message")
    body = result or step.get("text") or ""
    heading = f"⚡ {name}" + (f" · {item['title']}" if item["kind"] != "schedule" else "")
    try:
        if kind == "notify_me":
            text = f"**{heading}**\n\n{step.get('text') or result or item.get('text') or item['title']}"
            if item.get("link"):
                text += f"\n\n[Open]({item['link']})"
            if await _notify(email, text[:7000]):
                return {"type": kind, "ok": True, "note": "Teams message sent"}
            await _send_mail(email, [email], heading, _md_html(text) + FOOTER.format(name=html.escape(name)))
            return {"type": kind, "ok": True, "note": "emailed (no Teams chat with VIRA yet)"}
        if kind == "email_me":
            content = step.get("text") or result or item.get("text") or item["title"]
            if item.get("link"):
                content += f"\n\nOpen: {item['link']}"
            await _send_mail(email, [email], heading, _md_html(content) + FOOTER.format(name=html.escape(name)))
            return {"type": kind, "ok": True, "note": "email sent to you"}
        if kind == "save_document":
            content = result or step.get("text") or item.get("text") or ""
            if not content:
                return {"type": kind, "ok": False, "note": "nothing to save"}
            title = f"{name} {dt.datetime.now():%Y-%m-%d %H%M}"
            saved = await _upload(email, step["folder"], f"{title}.docx", await asyncio.to_thread(_word, name, content))
            return {"type": kind, "ok": True, "note": f"saved {saved.get('name', title)}", "link": saved.get("webUrl")}
        if kind == "send_email":
            import mail_calendar
            to, problems = await mail_calendar.resolve_recipients(step["to"])
            if problems or not to:
                return {"type": kind, "ok": False, "note": "; ".join(problems) or "no recipient"}
            if is_protected(to):
                return {"type": kind, "ok": False, "note": "a protected person can't be emailed by an automation"}
            subject = step.get("subject") or (item["title"] if item["kind"] != "schedule" else name)
            content = _md_html(body or item.get("text") or "") + FOOTER.format(name=html.escape(name))
            if step.get("mode") == "auto":
                await _send_mail(email, to, subject, content)
                return {"type": kind, "ok": True, "note": f"sent to {', '.join(to)}"}
            d = await _graph("POST", f"/users/{quote(email)}/messages", {"subject": subject, "body": {"contentType": "HTML", "content": content},
                                                                         "toRecipients": [{"emailAddress": {"address": a}} for a in to]})
            return {"type": kind, "ok": True, "note": f"draft to {', '.join(to)} in Outlook", "link": d.get("webLink")}
        # the rest act on the email that set the automation off
        mid = quote(msg["id"], safe="")
        base = f"/users/{quote(email)}/messages/{mid}"
        if kind == "save_attachments":
            files = item.get("files")
            if files is None:
                files = item["files"] = await _attachments(email, msg["id"], with_bytes=True)
            saved = [await _upload(email, step["folder"], f["name"], f["data"]) for f in files if f.get("data")]
            return {"type": kind, "ok": bool(saved) or not files,
                    "note": f"saved {len(saved)} file(s) to {step['folder']}" if saved else "no attachments to save"}
        if kind == "reply":
            if not body:
                return {"type": kind, "ok": False, "note": "no reply text (add an AI instruction or a fixed text)"}
            sender = _sender(msg)[1]
            mode = step.get("mode")
            if mode == "auto" and is_protected(sender):
                mode = "draft"                         # never automatic to a protected person
            comment = _md_html(body)
            if mode == "auto":
                await _graph("POST", f"{base}/reply", {"comment": comment})
                return {"type": kind, "ok": True, "note": f"replied to {sender}"}
            d = await _graph("POST", f"{base}/createReply", {"comment": comment})
            return {"type": kind, "ok": True, "note": "reply drafted in Outlook", "link": d.get("webLink")}
        if kind == "move_email":
            await _graph("POST", f"{base}/move", {"destinationId": await _mail_folder_id(email, step["folder"])})
            return {"type": kind, "ok": True, "note": f"moved to {step['folder']}"}
        if kind == "mark_read":
            await _graph("PATCH", base, {"isRead": True})
            return {"type": kind, "ok": True, "note": "marked as read"}
        if kind == "flag":
            await _graph("PATCH", base, {"flag": {"flagStatus": "flagged"}})
            return {"type": kind, "ok": True, "note": "flagged"}
        if kind == "categorize":
            name = step.get("category") or _text(re.sub(r"[*#`\[\]]", "", (result or "").strip().splitlines()[0] if (result or "").strip() else ""), 50)
            if not name:
                return {"type": kind, "ok": False, "note": "no category (give one, or let the AI step name it)"}
            cats = [c for c in (msg.get("categories") or []) if c.lower() != name.lower()] + [name]
            await _graph("PATCH", base, {"categories": cats[-25:]})
            return {"type": kind, "ok": True, "note": f"category {name}"}
        if kind == "forward":
            import mail_calendar
            to, problems = await mail_calendar.resolve_recipients(step["to"])
            if problems or not to:
                return {"type": kind, "ok": False, "note": "; ".join(problems) or "no recipient"}
            mode = step.get("mode")
            if is_protected(to):
                return {"type": kind, "ok": False, "note": "a protected person can't be emailed by an automation"}
            payload = {"toRecipients": [{"emailAddress": {"address": a}} for a in to], "comment": _md_html(body) if body else ""}
            if mode == "auto":
                await _graph("POST", f"{base}/forward", payload)
                return {"type": kind, "ok": True, "note": f"forwarded to {', '.join(to)}"}
            d = await _graph("POST", f"{base}/createForward", payload)
            return {"type": kind, "ok": True, "note": f"forward to {', '.join(to)} drafted in Outlook", "link": d.get("webLink")}
    except GraphError as exc:
        return {"type": kind, "ok": False, "note": str(exc)[:200]}
    return {"type": kind, "ok": False, "note": "unknown step"}


async def _owner_context(row: dict) -> str | None:
    """Bill AI steps to the owner and use only the models they may use. Returns why the run must stop, if it must."""
    from ai_router.service import set_user, allowed_providers, allowed_for, economy
    import token_allowance as TA
    set_user(row["OwnerOid"], row.get("OwnerName"), row["OwnerEmail"])
    allowed_providers.set(await allowed_for(row["OwnerOid"]))
    economy.set(False)
    try:
        state = await asyncio.to_thread(TA.status, "internal", {"oid": row["OwnerOid"], "name": row.get("OwnerName"), "email": row["OwnerEmail"]})
    except Exception as exc:
        print(f"[Automations] Allowance check failed for {row['OwnerEmail']}: {exc}")
        return None
    if TA.used_up(state):
        if state.get("blocked"):
            return "your AI allowance is blocked"
        economy.set(True)                              # used up: the cheapest model, as in the chat
    return None


async def run(row: dict, manual: bool = False) -> dict:
    """Run one automation now. Returns {status, summary, steps}. Never raises."""
    spec = clean_spec(json.loads(row["Spec"]))
    started_seen = row.get("LastSeen")
    steps_log, done, skipped, failed, new_seen = [], 0, 0, 0, None
    try:
        if not row.get("AssignmentId") and not await A.can(row["OwnerOid"], MODULE):     # given by an administrator: runs regardless
            await asyncio.to_thread(_db, "UPDATE dbo.Automations SET Enabled = 0, NextRunAt = NULL, PausedBy = 'VIRA', "
                                         "PausedReason = 'The owner no longer has access to Automations' WHERE Id = ?", (row["Id"],))
            return _finish(row, spec, "paused", "Paused: you no longer have access to Automations.", [], manual, started_seen)
        items, new_seen = await _items(row, spec)
        if not items:
            return _finish(row, spec, "nothing", "Nothing new.", [], manual, new_seen or started_seen)
        stop = await _owner_context(row) if spec.get("ai") else None
        if stop:
            return _finish(row, spec, "failed", f"Not run: {stop}.", [], manual, started_seen)
        for item in items:
            result = ""
            try:
                if spec.get("ai"):
                    ai = await _ai_step(spec["ai"], await _content(row, spec, item), row.get("OwnerName"))
                    if not ai["continue"]:
                        skipped += 1
                        steps_log.append({"item": _text(item["title"], 120), "skipped": ai["reason"] or "condition not met"})
                        continue
                    result = ai["output"]
                did = [await _act(step, row, item, result) for step in spec["actions"]]
            except (GraphError, RuntimeError) as exc:
                failed += 1
                steps_log.append({"item": _text(item["title"], 120), "error": str(exc)[:200]})
                if item.get("seen"):                   # stop here: this item and the rest are tried again next time
                    new_seen = _before(item["seen"])
                break
            steps_log.append({"item": _text(item["title"], 120), "did": did})
            if all(d["ok"] for d in did):
                done += 1
            else:
                failed += 1
        n = len(items)
        status = "failed" if failed and not done else "done" if done else "skipped" if skipped else "failed"
        what = "email" if spec["trigger"]["type"] == "email" else "file" if spec["trigger"]["type"] == "file" else None
        if what:
            summary = f"{n} {what}{'s' if n != 1 else ''}: {done} handled" + (f", {skipped} not matching" if skipped else "") + (f", {failed} failed" if failed else "")
        else:
            summary = "Done." if done else ("Condition not met: " + (steps_log[0].get("skipped") or "")) if skipped else "Failed."
        if failed:
            errs = [s.get("error") or "; ".join(f"{ACTIONS[d['type']][0]}: {d['note']}" for d in s.get("did", []) if not d["ok"]) for s in steps_log]
            summary += f" ({_text(next((e for e in errs if e), ''), 200)})"
        return _finish(row, spec, status, summary, steps_log, manual, new_seen or started_seen)
    except GraphError as exc:
        return _finish(row, spec, "failed", f"Microsoft 365: {str(exc)[:240]}", steps_log, manual, started_seen)
    except Exception as exc:                           # never let one automation stop the runner
        print(f"[Automations] #{row['Id']} failed: {exc.__class__.__name__}: {exc}")
        return _finish(row, spec, "failed", f"Something went wrong ({exc.__class__.__name__}).", steps_log, manual, started_seen)


def _before(iso: str) -> str:
    return (_utc(iso) - dt.timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _finish(row: dict, spec: dict, status: str, summary: str, steps: list, manual: bool, seen: str | None) -> dict:
    """Record the run, move the schedule on and release the claim."""
    now = dt.datetime.now()
    nxt = next_run(spec, now)
    if status == "failed" and spec["trigger"]["type"] != "schedule":
        nxt = now + dt.timedelta(minutes=max(POLL_MINUTES, 15))      # Microsoft 365 or the AI trouble: wait a little longer
    try:
        quiet = status == "nothing" and not manual    # an email/file check with nothing new: no history row
        if not quiet:
            _db("INSERT INTO dbo.AutomationRuns (AutomationId, Status, Manual, Summary, Steps) VALUES (?, ?, ?, ?, ?)",
                (row["Id"], status, 1 if manual else 0, summary[:500], json.dumps(steps)[:60000] if steps else None))
        counted = 0 if status == "nothing" else 1
        _db("""UPDATE dbo.Automations SET
                 LastSeen = COALESCE(?, LastSeen),
                 NextRunAt = CASE WHEN Enabled = 1 THEN ? ELSE NULL END,
                 LastRunAt = CASE WHEN ? = 1 THEN GETDATE() ELSE LastRunAt END,
                 LastStatus = CASE WHEN ? = 1 THEN ? ELSE LastStatus END,
                 LastSummary = CASE WHEN ? = 1 THEN ? ELSE LastSummary END,
                 RunCount = RunCount + ?,
                 RunsToday = CASE WHEN RunsDay = CAST(GETDATE() AS DATE) THEN RunsToday + ? ELSE ? END,
                 RunsDay = CAST(GETDATE() AS DATE),
                 ClaimedUntil = NULL
               WHERE Id = ?""",
            (seen, nxt, 0 if quiet else 1, 0 if quiet else 1, status, 0 if quiet else 1, summary[:500], counted, counted, counted, row["Id"]))
    except Exception as exc:
        print(f"[Automations] Couldn't record the run of #{row['Id']}: {exc}")
    return {"status": status, "summary": summary, "steps": steps}


async def run_now(aid: int, oid: str) -> dict:
    """The owner pressed Run now (test it): runs even when off; email/file triggers look back 1 day on a first test."""
    row = get(aid, oid)
    if not row:
        raise LookupError("not found")
    if not _claim(aid):
        raise ValueError("It's running right now. Try again in a minute.")
    if not row.get("LastSeen") and json.loads(row["Spec"])["trigger"]["type"] != "schedule":
        row = {**row, "LastSeen": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        return await asyncio.wait_for(run(row, manual=True), RUN_TIMEOUT)
    except asyncio.TimeoutError:
        _db("UPDATE dbo.Automations SET ClaimedUntil = NULL WHERE Id = ?", (aid,))
        return {"status": "failed", "summary": "It took too long and was stopped.", "steps": []}


def _claim(aid: int) -> bool:
    """Take the automation for this server (False if another run holds it)."""
    rows = _db("""UPDATE dbo.Automations SET ClaimedUntil = DATEADD(second, ?, GETDATE()) OUTPUT inserted.Id
                  WHERE Id = ? AND (ClaimedUntil IS NULL OR ClaimedUntil < GETDATE())""", (RUN_TIMEOUT + 60, aid), fetch=True)
    return bool(rows)


# ---------------------------------------------------------------- the runner

def runner_on() -> bool:
    """AUTOMATIONS_RUNNER=on|off; by default on, except on PLAYGROUND (developer) servers."""
    setting = os.getenv("AUTOMATIONS_RUNNER", "").strip().lower()
    if setting in ("on", "true", "1", "yes"):
        return True
    if setting in ("off", "false", "0", "no"):
        return False
    return os.getenv("PLAYGROUND", "").strip().lower() not in ("true", "1", "yes", "on")


async def _tick() -> int:
    due = await asyncio.to_thread(_db, f"""SELECT TOP 20 {COLS} FROM dbo.Automations
        WHERE Enabled = 1 AND NextRunAt <= GETDATE() AND (ClaimedUntil IS NULL OR ClaimedUntil < GETDATE())
        ORDER BY NextRunAt""", (), True)
    gate = asyncio.Semaphore(4)

    async def one(row):
        async with gate:
            if not await asyncio.to_thread(_claim, row["Id"]):
                return
            if row.get("RunsDay") == dt.date.today() and (row.get("RunsToday") or 0) >= MAX_RUNS_PER_DAY:
                await asyncio.to_thread(_db, "UPDATE dbo.Automations SET NextRunAt = DATEADD(day, 1, CAST(CAST(GETDATE() AS DATE) AS DATETIME)), "
                                             "ClaimedUntil = NULL WHERE Id = ?", (row["Id"],))
                return                                 # its limit for today: tomorrow again
            try:
                await asyncio.wait_for(run(row), RUN_TIMEOUT)
            except asyncio.TimeoutError:
                await asyncio.to_thread(_finish, row, clean_spec(json.loads(row["Spec"])), "failed", "It took too long and was stopped.",
                                        [], False, row.get("LastSeen"))
    # each run in its own task: the owner's AI settings (who, models, allowance) never leak into another run
    await asyncio.gather(*(asyncio.create_task(one(r)) for r in due))
    return len(due)


async def loop() -> None:
    if not runner_on():
        print("[Automations] The runner is off on this server (PLAYGROUND, or AUTOMATIONS_RUNNER=off): automations don't run here.")
        return
    await asyncio.sleep(20)
    print("[Automations] Runner started.")
    import automation_assign
    synced = 0.0
    while True:
        try:
            await asyncio.to_thread(_ensure)
            await _tick()
            if time.time() - synced > automation_assign.SYNC_SECONDS:     # groups and departments change: keep assignments in step
                synced = time.time()
                await automation_assign.sync_all()
        except Exception as exc:
            print(f"[Automations] Runner error: {exc.__class__.__name__}: {exc}")
        await asyncio.sleep(30)


# ---------------------------------------------------------------- chat: create_automation and the review card

PROMPT = """
AUTOMATIONS (VIRA Automations: things VIRA does for the person in Outlook, Calendar and OneDrive on its own):
When the person asks VIRA to do something automatically, regularly, on a schedule, or "whenever/every time X happens"
(e.g. "every Monday summarise my unread emails", "whenever an invoice arrives save it to OneDrive", "remind me every Friday
to submit my timesheet"), call:
{
  "tool": "create_automation",
  "request": "<what they want automated, in their own words, with every detail they gave>"
}
VIRA shows a review card; nothing runs until the person presses Turn on. To see or manage their automations, open the
page "automations" with open_page.
"""


def _owner_of(turn) -> dict:
    who = turn.context.activity.from_property
    return {"oid": str(getattr(who, "aad_object_id", "") or "").lower(), "name": getattr(who, "name", None),
            "email": (turn.current_user_email or "").lower()}


CARD_ACTION = "vira_automation"


def card(aid: int, name: str, spec: dict, state: str = "draft", note: str | None = None, web: bool = True) -> dict:
    """The review card: WHEN / AI / DO and Turn on · Edit · Cancel (state: draft | on | cancelled)."""
    steps = describe(spec)
    rows = [{"title": "WHEN", "value": steps["when"]}]
    if steps["ai"]:
        rows.append({"title": "AI", "value": steps["ai"]})
    rows += [{"title": "DO" if i == 0 else "", "value": d} for i, d in enumerate(steps["do"])]
    import web_auth
    edit_url = f"/automations?id={aid}" if web else f"{web_auth.public_url()}/automations?id={aid}"
    body = [{"type": "TextBlock", "text": f"⚡ {name}", "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "FactSet", "facts": rows}]
    if state == "draft" and any(s.get("type") in OUTWARD and s.get("mode") != "auto" for s in spec["actions"]):
        body.append({"type": "TextBlock", "text": "Emails to other people are saved as drafts in Outlook for you to send.",
                     "wrap": True, "isSubtle": True, "size": "Small"})
    status = {"on": "✅ It's on. You can turn it off or change it on the Automations page.",
              "cancelled": "Cancelled. Nothing was set up."}.get(state)
    if status or note:
        body.append({"type": "TextBlock", "text": note or status, "wrap": True, "weight": "Bolder" if state == "on" else "Default",
                     "color": "Good" if state == "on" else "Default"})
    actions = []
    if state == "draft":
        actions = [{"type": "Action.Submit", "title": "Turn on", "style": "positive", "data": {"action": CARD_ACTION, "op": "on", "id": aid}},
                   {"type": "Action.OpenUrl", "title": "Edit on page", "url": edit_url},
                   {"type": "Action.Submit", "title": "Cancel", "data": {"action": CARD_ACTION, "op": "cancel", "id": aid}}]
    elif state == "on":
        actions = [{"type": "Action.OpenUrl", "title": "Open Automations", "url": edit_url}]
    return {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": body, "actions": actions}


def _web(turn) -> bool:
    return getattr(turn.context.activity, "channel_id", None) == "webchat"


async def handle_create_automation(turn, tool_call: dict) -> dict:
    request = str(tool_call.get("request") or turn.user_message or "").strip()
    owner = _owner_of(turn)
    if not owner["oid"] or not owner["email"]:
        return {"error": "VIRA couldn't confirm who the person is, so it can't set up an automation. Ask them to sign in again."}
    try:
        built = await build(request)
        aid = await asyncio.to_thread(create, owner, built["name"], built["spec"], request)
    except ValueError as exc:
        return {"error": f"{exc} Tell the user in one or two sentences; they can also start from a template on the Automations page."}
    turn.cards_to_send.append(("custom_adaptive_card", card(aid, built["name"], built["spec"], web=_web(turn))))
    return {"status": "Success", "message": "A review card with the automation's steps and Turn on / Edit / Cancel buttons is shown "
                                            "below your reply. Tell the user in one short sentence to check it and press Turn on. "
                                            "Don't repeat the steps."}


async def handle_card_action(turn) -> bool:
    """Turn on / Cancel pressed on the review card. True when handled."""
    value = turn.value_payload
    if not (isinstance(value, dict) and value.get("action") == CARD_ACTION):
        return False
    owner = _owner_of(turn)
    try:
        aid = int(value.get("id"))
    except (TypeError, ValueError):
        return True
    row = await asyncio.to_thread(get, aid, owner["oid"]) if owner["oid"] else None
    if not row:
        await turn.context.send_activity("That automation isn't yours, or it was deleted.")
        return True
    if not await A.allowed_in_turn(turn.context, MODULE, "automation card"):
        return True
    spec = json.loads(row["Spec"])
    op = value.get("op")
    try:
        if op == "on":
            await asyncio.to_thread(set_enabled, aid, owner["oid"], True)
            await asyncio.to_thread(A._audit, owner["email"], "automation.on", f"{row['Name']} (#{aid})")
            new = card(aid, row["Name"], spec, "on", web=_web(turn))
        elif op == "cancel":
            if row["Draft"]:
                await asyncio.to_thread(delete, aid, owner["oid"])
            new = card(aid, row["Name"], spec, "cancelled", web=_web(turn))
        else:
            return True
    except ValueError as exc:
        new = card(aid, row["Name"], spec, "draft", note=str(exc), web=_web(turn))
    await _redraw(turn, new)
    return True


async def _redraw(turn, content: dict) -> None:
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment
    target = turn.context.activity.reply_to_id
    activity = Activity(id=target, type=ActivityTypes.message,
                        attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=content)])
    if target:
        try:
            await turn.context.update_activity(activity)
            return
        except Exception as exc:
            print(f"[Automations] Couldn't update the card: {exc}")
    activity.id = None
    await turn.context.send_activity(activity)
