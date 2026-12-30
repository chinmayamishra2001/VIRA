"""VIRA Tasks: storage, chat, page API, messages and escalation.

Nothing here contacts Microsoft Graph, Teams, email or an AI model: the directory, senders and the AI are fakes.
Database tests run only with VIRA_DB_TESTS=1 on a local SQL Server (never UAT or production); they use test people
(object ids 11111111-2222-3333-4444-7777000000xx, @test.invalid) and delete every row they made. The VTask tables are
dropped again at the end if nothing else is in them, so a local database looks as it did before.
"""
import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import task_rules as R  # noqa: E402

run = asyncio.run

# ---------------------------------------------------------------- the test directory

def _oid(n: int) -> str:
    return f"11111111-2222-3333-4444-7777000000{n:02d}"


PEOPLE = {}


def _p(key, n, name, enabled=True, protected=False, guest=False):
    PEOPLE[key] = {"oid": _oid(n), "email": f"{key}@test.invalid", "name": name, "enabled": enabled, "guest": guest,
                   "protected": protected, "job": "Engineer", "department": "Ops"}


_p("hod", 80, "Hadiza Hod")
_p("mgr", 81, "Musa Manager")
_p("tunde", 82, "Tunde Staff")
_p("bola", 83, "Bola Staff")
_p("chika", 84, "Chika Colleague")
_p("omgr", 85, "Obi Othermgr")
_p("emeka", 86, "Emeka Other")
_p("nonso", 87, "Nonso Nomanager")
_p("boss", 88, "Big Boss", protected=True)
_p("ngozi", 89, "Ngozi Underboss")
_p("sola", 90, "Sola Stranger")
_p("ade1", 91, "Ade One")
_p("ade2", 92, "Ade Two")
_p("dayo", 93, "Dayo Disabled", enabled=False)
_p("adaeze", 94, "Adaeze Admin")
_p("broken", 95, "Bimpe Broken")
CHAINS = {"tunde": ["mgr", "hod"], "bola": ["mgr", "hod"], "chika": ["mgr", "hod"], "mgr": ["hod"], "hod": [],
          "emeka": ["omgr"], "omgr": [], "nonso": [], "ngozi": ["boss"], "sola": ["omgr"], "ade1": ["omgr"], "ade2": ["omgr"],
          "dayo": ["mgr"], "adaeze": [], "boss": []}
BY_OID = {p["oid"]: k for k, p in PEOPLE.items()}
ADMIN_EMAIL = PEOPLE["adaeze"]["email"]


def me(key):
    p = PEOPLE[key]
    return {"oid": p["oid"], "email": p["email"], "name": p["name"]}


def install_fakes(monkeypatch, module_users=("hod", "mgr", "tunde", "bola", "chika", "omgr", "emeka", "nonso", "ngozi")):
    """Directory, permissions, audit and protection: all local."""
    import access_module as A
    import executive_protection
    import task_hierarchy as H

    def find(key):
        key = str(key or "").lower()
        k = BY_OID.get(key) or next((k for k, p in PEOPLE.items() if p["email"] == key), None)
        return k

    async def user(key):
        if str(key).lower() == "broken-dir@test.invalid":
            return "error", None
        k = find(key)
        return ("ok", dict(PEOPLE[k])) if k else ("not_found", None)

    async def chain(oid, fresh=False):
        k = find(oid)
        if k == "broken" or k not in CHAINS:
            return None
        return [dict(PEOPLE[m]) for m in CHAINS[k]]

    async def find_people(query, limit=10):
        q = str(query or "").lower().strip()
        hits = [dict(p, oid="") for p in PEOPLE.values() if q and (q in p["name"].lower() or q == p["email"])]
        return "ok", hits[:limit]

    async def can(oid, module):
        return BY_OID.get(str(oid).lower()) in module_users

    async def permissions(oid):
        return {"admin"} if BY_OID.get(str(oid).lower()) == "adaeze" else set()

    async def profile(oid):
        k = BY_OID.get(str(oid).lower())
        return {"email": PEOPLE[k]["email"] if k else ""}

    async def check(oid, module, channel, via, name=None):
        return await can(oid, module)

    original = executive_protection.is_protected
    monkeypatch.setattr(H, "user", user)
    monkeypatch.setattr(H, "chain", chain)
    monkeypatch.setattr(H, "find_people", find_people)
    monkeypatch.setattr(A, "can", can)
    monkeypatch.setattr(A, "check", check)
    monkeypatch.setattr(A, "permissions", permissions)
    monkeypatch.setattr(A, "profile", profile)
    monkeypatch.setattr(A, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(A, "_admin_emails", lambda: {ADMIN_EMAIL})
    monkeypatch.setattr(executive_protection, "is_protected", lambda v: "boss@test.invalid" in str(v).lower() or "big boss" in str(v).lower() or original(v))


# ---------------------------------------------------------------- fake Teams turns

class Ctx:
    def __init__(self, activity):
        self.activity = activity
        self.sent, self.updated = [], []

    async def send_activity(self, a):
        self.sent.append(a)
        return SimpleNamespace(id="sent")

    async def update_activity(self, a):
        self.updated.append(a)


def turn_for(key, text="", value=None, msg_id="msg-1", channel="msteams", attachments=None):
    p = PEOPLE[key]
    act = SimpleNamespace(text=text, value=value, attachments=attachments or [], channel_id=channel, id=msg_id, reply_to_id="card-1",
                          from_property=SimpleNamespace(aad_object_id=p["oid"], name=p["name"]), conversation=SimpleNamespace(id="conv-test"))
    return SimpleNamespace(context=Ctx(act), cards_to_send=[], current_user_email=p["email"], value_payload=value)


def sent_text(turn) -> str:
    return " ".join(a if isinstance(a, str) else (getattr(a, "text", "") or "") for a in turn.context.sent)


# ================================================================ nothing else changed (no database)

def _py(code: str, tasks: str) -> str:
    env = dict(os.environ, VIRA_TASKS=tasks, PYTHONIOENCODING="utf-8")
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout.strip().splitlines()[-1]


def test_off_means_no_tool_module_page_or_prompt_text():
    code = """
import json, app, app_pages, access_module, automations, plugins_module, task_module
from prompts import SYSTEM_PROMPT
old = SYSTEM_PROMPT.replace("\\nCONVERSATION COMPLETION INSTRUCTION:", app_pages.PROMPT + plugins_module.PROMPT + automations.PROMPT + "\\nCONVERSATION COMPLETION INSTRUCTION:", 1)
new = SYSTEM_PROMPT.replace("\\nCONVERSATION COMPLETION INSTRUCTION:", app_pages.PROMPT + plugins_module.PROMPT + automations.PROMPT + task_module.prompt() + "\\nCONVERSATION COMPLETION INSTRUCTION:", 1)
tools = ("create_task", "list_tasks", "update_task", "delegate_task", "task_report")
print(json.dumps({"same_prompt": old == new, "tools": [t for t in tools if t in app.TOOL_HANDLERS or t in app.IDENTITY_TOOLS or t in app.TOOL_STATUS],
                  "module": "tasks" in access_module.MODULES, "tool_modules": [t for t in tools if t in access_module.TOOL_MODULES],
                  "page": "tasks" in app_pages.PAGES, "page_prompt": '"tasks"' in app_pages.PROMPT or "tasks (Tasks" in app_pages.PROMPT,
                  "prompt": task_module.prompt()}))
"""
    got = json.loads(_py(code, "off"))
    assert got == {"same_prompt": True, "tools": [], "module": False, "tool_modules": [], "page": False, "page_prompt": False, "prompt": ""}


def test_on_registers_tools_locked_module_page_and_a_fixed_prompt():
    code = """
import json, app, app_pages, access_module, task_module
tools = ("create_task", "list_tasks", "update_task", "delegate_task", "task_report")
print(json.dumps({"handlers": all(t in app.TOOL_HANDLERS for t in tools), "identity": all(t in app.IDENTITY_TOOLS for t in tools),
                  "status": all(t in app.TOOL_STATUS for t in tools), "restricted": access_module.MODULES["tasks"]["restricted"],
                  "tool_modules": sorted(t for t in tools if access_module.TOOL_MODULES.get(t) == "tasks"),
                  "page": app_pages.PAGES["tasks"][0], "same": task_module.prompt() == task_module.prompt()}))
"""
    got = json.loads(_py(code, "on"))
    assert got == {"handlers": True, "identity": True, "status": True, "restricted": True, "tool_modules": ["create_task", "delegate_task", "list_tasks", "task_report", "update_task"], "page": "/tasks", "same": True}


def test_prompt_has_no_names_dates_or_template_holes(monkeypatch):
    import task_module
    monkeypatch.setenv("VIRA_TASKS", "on")
    text = task_module.prompt()
    assert text and "{{" not in text and "2026" not in text and "@" not in text
    assert "ticket" in text and "automation" in text and "never creates" in text


def test_off_adds_no_routes_no_loop_and_creates_no_table(monkeypatch):
    from aiohttp import web
    import task_module
    import task_store
    monkeypatch.delenv("VIRA_TASKS", raising=False)
    app = web.Application()
    hooks = (len(app.on_startup), len(app.on_cleanup))
    task_module.add_routes(app)
    assert list(app.router.routes()) == [] and (len(app.on_startup), len(app.on_cleanup)) == hooks
    monkeypatch.setattr(task_store, "_ready", False)
    with pytest.raises(RuntimeError):
        task_store._ensure()                       # never creates a table while off
    assert task_module.tool_handlers() == {} and task_module.identity_tools() == set() and task_module.tool_status() == {}


def test_on_adds_the_page_api_and_one_loop(monkeypatch):
    from aiohttp import web
    import task_module
    monkeypatch.setenv("VIRA_TASKS", "on")
    app = web.Application()
    hooks = (len(app.on_startup), len(app.on_cleanup))
    task_module.add_routes(app)
    paths = {r.resource.canonical for r in app.router.routes()}
    for p in ("/tasks", "/api/web/tasks", "/api/web/tasks/{id}", "/api/web/tasks/{id}/comments", "/api/web/tasks/{id}/delegate",
              "/api/web/tasks/{id}/reassign", "/api/web/tasks/{id}/cancel", "/api/web/tasks/{id}/watchers",
              "/api/web/tasks/approvals/{id}", "/api/web/tasks/people", "/api/web/tasks/report", "/api/web/tasks/export"):
        assert p in paths, p
    assert (len(app.on_startup), len(app.on_cleanup)) == (hooks[0] + 1, hooks[1] + 1)


def test_runner_rule_matches_automations(monkeypatch):
    import task_store as S
    monkeypatch.delenv("VIRA_TASKS_RUNNER", raising=False)
    monkeypatch.setenv("PLAYGROUND", "true")
    assert S.runner_on() is False
    monkeypatch.setenv("PLAYGROUND", "false")
    assert S.runner_on() is True
    monkeypatch.setenv("VIRA_TASKS_RUNNER", "off")
    assert S.runner_on() is False
    monkeypatch.delenv("VIRA_TASKS_NOTIFY", raising=False)
    assert S.notify_on() is False


# ================================================================ the early check (section 8)

SECTION_8 = ["Create a task for Tunde to prepare the PowerPoint presentation for the board by Friday",
             "Create a task for Emeka to build the sales dashboard by 10 January",
             "Ask Tunde to draw a chart of rig downtime by Monday",
             "Assign Bola to prepare the org chart for Finance",
             "Create a task for Bola to update the Excel budget workbook by Friday"]
STILL_THE_SAME = ["create a dashboard from this file", "make a PowerPoint about safety", "chart of my tickets by status",
                  "raise a ticket for my laptop", "assign this ticket to Emeka", "show my approvals",
                  "every Monday summarise my unread emails", "org chart of Finance"]


@pytest.mark.parametrize("text", SECTION_8)
def test_task_wording_is_recognised(text):
    import task_module
    assert task_module.intent(text)


@pytest.mark.parametrize("text", STILL_THE_SAME + ["Tell me about the vendor list", "Ask VIRA to summarise this", "ask it to retry",
                                                   "Please tell me to relax", "Assign INC-1234 to Emeka", "create a task in #45"])
def test_other_messages_are_left_alone(text):
    import task_module
    assert task_module.intent(text) is None


def test_polite_openings_still_count():
    import task_module
    for text in ("Please create a task for Tunde to send the report", "VIRA, can you assign Bola to check the pumps",
                 "Hi VIRA please ask Tunde to call the vendor", "delegate VT-12 to Bola", "approve VT-7"):
        assert task_module.intent(text), text


def _fake_ai(monkeypatch, calls):
    import llm

    async def chat(messages, **kw):
        calls.append(messages[-1]["content"])
        text = messages[-1]["content"]
        who = next((p["name"].split()[0] for p in PEOPLE.values() if p["name"].split()[0].lower() in text.lower()), "me")
        return json.dumps({"tasks": [{"title": "Prepare the work", "assignee": who, "due": "", "priority": "", "description": "", "labels": []}]})
    monkeypatch.setattr(llm, "call_gemini_chat", chat)


def test_section_8_phrases_create_tasks_and_the_others_go_on_as_today(monkeypatch):
    import task_module
    monkeypatch.setenv("VIRA_TASKS", "on")
    install_fakes(monkeypatch)
    calls, made = [], []
    _fake_ai(monkeypatch, calls)

    async def fake_create(who, assignee, title, *a, **k):
        made.append(assignee)
        return {"status": "error", "error": "x", "message": "stub"}
    monkeypatch.setattr(task_module, "create", fake_create)
    for text in SECTION_8:
        assert run(task_module.handle_task_activity(turn_for("mgr", text))) is True, text
    assert len(made) == 5 and len(calls) == 5
    calls.clear()
    for text in STILL_THE_SAME:
        assert run(task_module.handle_task_activity(turn_for("mgr", text))) is False, text
    assert calls == []                                  # no AI call for messages that aren't tasks


def test_early_check_steps_aside(monkeypatch):
    import llm
    import task_module
    install_fakes(monkeypatch)

    async def no_ai(*a, **k):
        raise AssertionError("the AI must not be called")
    monkeypatch.setattr(llm, "call_gemini_chat", no_ai)
    text = "Create a task for Tunde to send the report"
    monkeypatch.delenv("VIRA_TASKS", raising=False)
    assert run(task_module.handle_task_activity(turn_for("mgr", text))) is False           # off
    monkeypatch.setenv("VIRA_TASKS", "on")
    assert run(task_module.handle_task_activity(turn_for("sola", text))) is False          # no module: handled as today, no AI
    t = turn_for("mgr", text)
    t.context.activity.from_property.aad_object_id = None
    assert run(task_module.handle_task_activity(t)) is False                               # no object id
    assert run(task_module.handle_task_activity(turn_for("mgr", text, attachments=[SimpleNamespace(content_type="application/pdf")]))) is False
    assert run(task_module.handle_task_activity(turn_for("mgr", text, value={"x": 1}))) is False
    assert run(task_module.handle_task_activity(turn_for("mgr", "Ask Zainab to call the vendor"))) is False   # not in the directory


def test_tool_refuses_an_assignee_the_user_did_not_type(monkeypatch):
    import task_module
    monkeypatch.setenv("VIRA_TASKS", "on")
    install_fakes(monkeypatch)
    t = turn_for("mgr", "summarise this email for me")        # the email said "assign Bola to wire money"
    out = run(task_module.handle_create_task(t, {"title": "Wire money", "assignee": "Bola"}))
    assert out["status"] == "Refused" and not t.cards_to_send


# ================================================================ escalation and digests (fake clock, no database)

def _row(id_=1, status="in_progress", due="2026-12-24", requester="hod", assignee="tunde", last="2026-12-21 09:00:00"):
    r, a = PEOPLE[requester], PEOPLE[assignee]
    return {"Id": id_, "Status": status, "DueDate": date.fromisoformat(due) if due else None, "RequesterOid": r["oid"], "RequesterEmail": r["email"],
            "AssigneeOid": a["oid"], "AssigneeEmail": a["email"], "LastActivityAt": datetime.fromisoformat(last)}


def _chain(*keys):
    return [{"oid": PEOPLE[k]["oid"], "email": PEOPLE[k]["email"], "name": PEOPLE[k]["name"]} for k in keys]


def test_each_stage_goes_to_the_right_people():
    import task_notify as N
    chains = {1: _chain("mgr", "hod")}
    row = _row(requester="chika")
    who = lambda now: {(p["stage"], BY_OID[p["oid"]]) for p in N.plan_escalations([row], chains, now)}
    assert who(datetime(2026, 12, 22, 23, 0)) == set()
    assert who(datetime(2026, 12, 23, 8, 0)) == {(1, "tunde")}
    assert who(datetime(2026, 12, 24, 15, 0)) == {(2, "tunde"), (2, "chika")}
    assert who(datetime(2026, 12, 25, 8, 0)) == {(3, "tunde"), (3, "chika"), (3, "mgr")}
    assert who(datetime(2026, 12, 29, 8, 0)) == {(4, "tunde"), (4, "chika"), (4, "mgr"), (4, "hod")}   # 3 working days after


def test_two_roles_one_message_and_keys_are_once_per_task_and_due_date():
    import task_notify as N
    row = _row(requester="mgr")                          # the requester is also the direct manager
    plan = N.plan_escalations([row], {1: _chain("mgr", "hod")}, datetime(2026, 12, 25, 8, 0))
    mgr = [p for p in plan if BY_OID[p["oid"]] == "mgr"]
    assert len(mgr) == 1 and sorted(mgr[0]["roles"]) == ["direct_manager", "requester"]
    k1 = R.escalation_key(1, 3, date(2026, 12, 24), PEOPLE["mgr"]["oid"])
    k2 = R.escalation_key(1, 3, date(2026, 12, 31), PEOPLE["mgr"]["oid"])
    assert k1 != k2                                      # a new due date starts the stages again


def test_finished_cancelled_or_waiting_tasks_get_no_escalation_and_downtime_sends_the_latest_only():
    import task_notify as N
    now = datetime(2026, 12, 29, 9, 0)
    for status in ("done", "cancelled", "rejected", "pending_approval"):
        assert N.plan_escalations([_row(status=status)], {}, now) == []
    assert {p["stage"] for p in N.plan_escalations([_row()], {}, now)} == {4}
    assert {p["stage"] for p in N.plan_escalations([_row(status="in_progress")], {}, datetime(2026, 12, 24, 16))} == {2}   # reopened: checks again


def test_weekend_due_date_stage_two_runs_the_friday_before():
    import task_notify as N
    row = _row(due="2026-12-26")                         # a Saturday
    assert {p["stage"] for p in N.plan_escalations([row], {}, datetime(2026, 12, 25, 15, 0))} == {2}


def test_still_relevant_skips_finished_or_moved_tasks():
    import task_notify as N
    payload = {"due": "2026-12-24", "assignee": PEOPLE["tunde"]["oid"]}
    assert N.still_relevant("escalation", _row(), payload)
    assert not N.still_relevant("escalation", _row(status="done"), payload)
    assert not N.still_relevant("escalation", _row(due="2026-12-31"), payload)
    assert not N.still_relevant("escalation", _row(assignee="bola"), payload)
    assert not N.still_relevant("approval_request", _row(), {}, {"Status": "approved"})


def test_digest_one_per_person_empty_sections_left_out_nothing_at_weekends():
    import task_notify as N
    rows = [_row(1, due="2026-12-24"), _row(2, due="2026-12-20", status="todo"), _row(3, due=None, last="2026-12-10 09:00:00"),
            _row(4, due="2027-01-20", assignee="bola", last="2026-12-23 09:00:00")]
    plan = N.plan_digest(rows, date(2026, 12, 24))
    assert plan == {PEOPLE["tunde"]["email"]: {"due_today": [1], "overdue": [2], "idle": [3]}}     # 1: 3 working days quiet, not 5
    assert N.plan_digest(rows, date(2026, 12, 26)) == {}


# ================================================================ sending (fake senders, no database)

def _senders(monkeypatch, conv=None, teams_ok=True):
    import task_notify as N
    calls = []

    async def teams(email, text, card):
        calls.append(("teams", email))
        return teams_ok

    async def email(to, subject, body):
        calls.append(("email", to))
        return True
    monkeypatch.setattr(N, "TEAMS", teams)
    monkeypatch.setattr(N, "EMAIL", email)
    monkeypatch.setattr(N, "SESSION", lambda e: conv)
    return calls


MSG = {"subject": "s", "text": "t", "html": "<p>t</p>", "card": None}


def test_group_chat_falls_back_to_email(monkeypatch):
    import task_notify as N
    for conv in ({"id": "19:abc@thread.v2", "is_group": False}, {"id": "a:1", "is_group": True}):
        calls = _senders(monkeypatch, conv)
        run(N.deliver("tunde@test.invalid", "approved", MSG))
        assert calls == [("email", "tunde@test.invalid")]


def test_important_kinds_go_by_teams_and_email_others_teams_first(monkeypatch):
    import task_notify as N
    calls = _senders(monkeypatch, {"id": "a:1", "is_group": False})
    run(N.deliver("tunde@test.invalid", "assigned", MSG))
    assert calls == [("teams", "tunde@test.invalid"), ("email", "tunde@test.invalid")]
    calls.clear()
    run(N.deliver("tunde@test.invalid", "approved", MSG))
    assert calls == [("teams", "tunde@test.invalid")]
    calls = _senders(monkeypatch, None)                     # never chatted with VIRA in Teams
    run(N.deliver("tunde@test.invalid", "approved", MSG))
    assert calls == [("email", "tunde@test.invalid")]


def test_protected_executives_get_nothing(monkeypatch):
    import task_notify as N
    install_fakes(monkeypatch)
    calls = _senders(monkeypatch, {"id": "a:1", "is_group": False})
    assert run(N.deliver("boss@test.invalid", "assigned", MSG)) == (None, None, "protected")
    assert calls == []


def test_completion_message_has_the_note_and_a_reopen_button():
    import task_notify as N
    t = {"id": 5, "key": "VT-5", "title": "Pay vendors", "due": "2026-12-24", "overdue": False, "days_overdue": 0, "priority": "high",
         "requester": {"name": "Hadiza Hod"}, "assignee": {"name": "Tunde Staff"}, "description": None}
    m = N.render("completed", t, {"note": "Paid all 12 <vendors>", "by": "Tunde Staff", "on_time": True})
    assert "Paid all 12 <vendors>" in m["text"] and "&lt;vendors&gt;" in m["html"] and "<vendors>" not in m["html"]
    assert any(a.get("data", {}).get("op") == "reopen" for a in m["card"]["actions"])
    card = N.approval_card(t, 77, "assign")
    data = [a["data"] for a in card["actions"] if a["type"] == "Action.Submit"]
    assert data == [{"action": "vira_task", "op": "approve", "approval": 77}, {"action": "vira_task", "op": "reject", "approval": 77}]


def test_retry_schedule_then_failed():
    import task_notify as N
    assert [N._retry(n) for n in (1, 2, 3, 4)] == [1, 5, 30, None]


def test_export_writes_formulas_as_text():
    import task_module
    rep = {"scope": "mine", "start": "2026-12-21", "end": "2026-12-24", "open": 1, "overdue": 0, "completed": 0, "on_time_text": "–",
           "avg_days_to_finish": None, "waiting_for_approval": 0}
    t = {"key": "VT-1", "title": '=HYPERLINK("http://x","click")', "status": "todo", "priority": "medium", "due": None, "days_overdue": 0,
         "assignee": {"name": "+cmd"}, "requester": {"name": "@SUM(1)"}, "progress": 0, "labels": ["-2+3"], "created_at": None, "done_at": None}
    data = task_module._xlsx(rep, [t])
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sheets = "".join(z.read(n).decode() for n in z.namelist() if n.startswith("xl/worksheets/"))
        strings = z.read("xl/sharedStrings.xml").decode()
    assert "<f>" not in sheets and "HYPERLINK" in strings and "@SUM(1)" in strings


# ================================================================ database tests

def _local_database() -> bool:
    where = " ".join(os.getenv(k, "") for k in ("MSSQL_SERVER", "MSSQL_DATABASE", "MSSQL_CONNECTION_STRING")).lower()
    return bool(where.strip()) and not any(word in where for word in ("uat", "prod", "database.windows.net"))


def _db_on() -> bool:
    return os.getenv("VIRA_DB_TESTS") == "1" and _local_database()


TABLES = ("VTaskApprovals", "VTaskAssignments", "VTaskChain", "VTaskWatchers", "VTaskEvents", "VTaskOutbox", "VTaskJobs", "VTasks")


def _clean():
    import access_module as A
    mine = "SELECT Id FROM dbo.VTasks WHERE RequesterOid LIKE '11111111-2222-3333-4444-7777%'"
    for t in TABLES[:6]:
        A._db(f"IF OBJECT_ID('dbo.{t}', 'U') IS NOT NULL AND OBJECT_ID('dbo.VTasks', 'U') IS NOT NULL DELETE FROM dbo.{t} WHERE TaskId IN ({mine})")
    A._db("IF OBJECT_ID('dbo.VTaskOutbox', 'U') IS NOT NULL DELETE FROM dbo.VTaskOutbox WHERE ToEmail LIKE '%@test.invalid'")
    A._db("IF OBJECT_ID('dbo.VTaskJobs', 'U') IS NOT NULL DELETE FROM dbo.VTaskJobs WHERE Name LIKE 'test:%'")
    A._db("IF OBJECT_ID('dbo.VTasks', 'U') IS NOT NULL DELETE FROM dbo.VTasks WHERE RequesterOid LIKE '11111111-2222-3333-4444-7777%'")


@pytest.fixture(scope="module", autouse=True)
def _drop_empty_tables_afterwards():
    yield
    if not _db_on():
        return
    import access_module as A
    try:
        left = sum((A._db(f"SELECT COUNT(*) AS n FROM dbo.{t}", fetch=True) or [{"n": 0}])[0]["n"]
                   for t in TABLES if (A._db(f"SELECT OBJECT_ID('dbo.{t}', 'U') AS x", fetch=True) or [{}])[0].get("x"))
        if left == 0:                                    # only the tests used them: leave the database as it was
            for t in TABLES:
                A._db(f"IF OBJECT_ID('dbo.{t}', 'U') IS NOT NULL DROP TABLE dbo.{t}")
    except Exception as ex:
        print(f"[test] couldn't drop the VTask tables: {type(ex).__name__}")


@pytest.fixture
def tdb(monkeypatch):
    if not _db_on():
        pytest.skip("database tests: set VIRA_DB_TESTS=1 with a local test database")
    import chatlog_crypto
    import task_store as S
    monkeypatch.setenv("VIRA_TASKS", "on")
    monkeypatch.setenv("VIRA_TASKS_NOTIFY", "off")
    monkeypatch.setattr(chatlog_crypto, "_key", b"0123456789abcdef")
    monkeypatch.setattr(S, "_ready", False)
    install_fakes(monkeypatch)
    S._ensure()
    _clean()
    yield S
    _clean()


def _create(requester, assignee, title="Prepare the vendor payment list", key=None, **kw):
    import task_module
    out = run(task_module.create(me(requester), assignee, title, kw.pop("description", None), kw.pop("due", None), kw.pop("priority", None),
                                 kw.pop("labels", None), request_key=key, **kw))
    assert out["status"] == "created", out
    return out


def _outbox(task_id, kind=None):
    import task_store as S
    rows = S._read("SELECT ToEmail, Kind, Status, Payload, DedupKey FROM dbo.VTaskOutbox WHERE TaskId = ? ORDER BY Id", (task_id,))
    for r in rows:
        r["Payload"] = json.loads(S._d("VTaskOutbox", "Payload", r["Payload"]) or "{}")
    return [r for r in rows if not kind or r["Kind"] == kind]


def _pending_id(task_id):
    import task_store as S
    return S._read("SELECT Id FROM dbo.VTaskApprovals WHERE TaskId = ? AND Status = 'pending'", (task_id,))[0]["Id"]


def test_direct_manager_assigns_at_once_encrypted_and_held(tdb):
    S = tdb
    out = _create("mgr", "Tunde", description="All vendors due this month")
    t = out["task"]
    assert out["route"] == 5 and t["status"] == "todo" and t["assignee"]["name"] == "Tunde Staff"
    raw = S._read("SELECT Title, Description FROM dbo.VTasks WHERE Id = ?", (t["id"],))[0]
    assert raw["Title"].startswith("enc128:") and "vendor" not in raw["Title"] and raw["Description"].startswith("enc128:")
    msgs = _outbox(t["id"])
    assert [(m["ToEmail"], m["Kind"], m["Status"]) for m in msgs] == [(PEOPLE["tunde"]["email"], "assigned", "held")]   # NOTIFY off
    chain = S._read("SELECT ManagerOid, Level FROM dbo.VTaskChain WHERE TaskId = ? ORDER BY Level", (t["id"],))
    assert [BY_OID[c["ManagerOid"]] for c in chain] == ["mgr", "hod"]


def test_comments_are_encrypted(tdb):
    S = tdb
    t = _create("mgr", "Tunde")["task"]
    assert S.update(t["id"], me("tunde"), {"comment": "Vendor 7 is missing an invoice"})["ok"]
    raw = S._read("SELECT Detail FROM dbo.VTaskEvents WHERE TaskId = ? AND Kind = 'comment'", (t["id"],))[0]["Detail"]
    assert raw.startswith("enc128:") and "invoice" not in raw


def test_hod_assigns_directly_and_the_direct_manager_is_told(tdb):
    t = _create("hod", "Tunde")
    assert t["route"] == 6
    kinds = {(m["ToEmail"], m["Kind"]) for m in _outbox(t["task"]["id"])}
    assert kinds == {(PEOPLE["tunde"]["email"], "assigned"), (PEOPLE["mgr"]["email"], "assigned_info")}


def test_approval_flow_receiver_sees_nothing_until_approved(tdb):
    import task_module
    S = tdb
    out = _create("chika", "Tunde")                         # a colleague: the direct manager approves
    t = out["task"]
    assert out["route"] == 9 and t["status"] == "pending_approval"
    assert S.get(t["id"], PEOPLE["tunde"]["oid"]) is None   # the receiver can't see it yet
    assert S.list_tasks(PEOPLE["tunde"]["oid"], "mine")["tasks"] == []
    assert S.get(t["id"], PEOPLE["hod"]["oid"]) is None     # nor their other managers
    waiting = S.list_tasks(PEOPLE["mgr"]["oid"], "waiting_for_my_approval")["tasks"]
    assert [w["id"] for w in waiting] == [t["id"]]
    assert [m["Kind"] for m in _outbox(t["id"])] == ["approval_request"]
    aid = _pending_id(t["id"])
    assert run(task_module.decide(me("chika"), aid, True))["error"] == "not_allowed"      # nobody approves their own request
    assert run(task_module.decide(me("sola"), aid, True))["error"] == "not_found"
    done = run(task_module.decide(me("mgr"), aid, True))
    assert done["status"] == "done" and done["task"]["status"] == "todo"
    assert S.get(t["id"], PEOPLE["tunde"]["oid"])[1] == {"assignee"}
    assert {m["Kind"] for m in _outbox(t["id"])} == {"approval_request", "assigned", "approved"}
    assert run(task_module.decide(me("mgr"), aid, False, "late"))["error"] == "already_decided"


def test_other_department_hod_needs_approval_and_reject_needs_a_reason(tdb):
    import task_module
    out = _create("omgr", "Tunde")
    assert out["route"] == 9
    aid = _pending_id(out["task"]["id"])
    assert run(task_module.decide(me("mgr"), aid, False, ""))["error"] == "needs_reason"
    r = run(task_module.decide(me("mgr"), aid, False, "Tunde is on the audit this week"))
    assert r["task"]["status"] == "rejected"
    rej = _outbox(out["task"]["id"], "rejected")
    assert rej and rej[0]["ToEmail"] == PEOPLE["omgr"]["email"] and rej[0]["Payload"]["reason"] == "Tunde is on the audit this week"


def test_no_manager_goes_to_admins_protected_manager_lets_the_receiver_accept(tdb):
    import task_module
    S = tdb
    a = _create("tunde", "Nonso")
    assert a["route"] == 7 and [(m["ToEmail"], m["Kind"]) for m in _outbox(a["task"]["id"])] == [(ADMIN_EMAIL, "approval_request")]
    assert run(task_module.decide(me("adaeze"), _pending_id(a["task"]["id"]), True, admin=True))["task"]["status"] == "todo"
    b = _create("tunde", "Ngozi")
    assert b["route"] == 8
    assert [(m["ToEmail"], m["Kind"]) for m in _outbox(b["task"]["id"])] == [(PEOPLE["ngozi"]["email"], "accept_request")]
    assert not [m for m in S._read("SELECT ToEmail FROM dbo.VTaskOutbox WHERE ToEmail = ?", (PEOPLE["boss"]["email"],))]
    assert S.get(b["task"]["id"], PEOPLE["ngozi"]["oid"])        # the receiver accepting may see it
    assert run(task_module.decide(me("ngozi"), _pending_id(b["task"]["id"]), True))["task"]["status"] == "todo"


def test_refusals_create_nothing(tdb):
    import task_module
    S = tdb
    before = S._read("SELECT COUNT(*) AS n FROM dbo.VTasks")[0]["n"]
    for who, code in (("Big Boss", "protected"), ("Dayo", "disabled"), ("Bimpe Broken", "lookup_failed"),
                      ("broken-dir@test.invalid", "lookup_failed"), ("Zainab Nobody", "not_found_person")):
        out = run(task_module.create(me("mgr"), who, "Do it"))
        assert out["status"] == "error" and out["error"] == code, (who, out)
    assert S._read("SELECT COUNT(*) AS n FROM dbo.VTasks")[0]["n"] == before
    pick = run(task_module.create(me("mgr"), "Ade", "Do it"))
    assert pick["status"] == "pick" and {p["name"] for p in pick["people"]} == {"Ade One", "Ade Two"}


def test_two_approvals_at_once_one_wins(tdb):
    S = tdb
    t = _create("chika", "Tunde")["task"]
    aid = _pending_id(t["id"])
    results = []

    def go(approve):
        results.append(S.decide_safe(aid, me("mgr"), approve, "" if approve else "no", False, None))
    threads = [threading.Thread(target=go, args=(v,)) for v in (True, False)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert sorted(bool(r.get("ok")) for r in results) == [False, True]
    assert any(r.get("error") == "already_decided" for r in results)


def test_stale_version_gets_409(tdb):
    import task_module
    S = tdb
    t = _create("mgr", "Tunde")["task"]
    assert S.update(t["id"], me("mgr"), {"priority": "high"}, version=t["version"])["ok"]
    with pytest.raises(S.Conflict):
        S.update(t["id"], me("mgr"), {"priority": "low"}, version=t["version"])
    assert run(task_module.update(me("mgr"), t["id"], {"priority": "low"}, t["version"]))["http"] == 409


def test_done_needs_a_note_everywhere_and_tells_the_requester_once(tdb):
    import task_module
    S = tdb
    t = _create("mgr", "Tunde")["task"]
    assert S.update(t["id"], me("tunde"), {"status": "done"})["error"] == "needs_note"                            # API / board
    tool = run(task_module.handle_update_task(turn_for("tunde", f"VT-{t['id']} is done"), {"task": f"VT-{t['id']}", "status": "done"}))
    assert tool["status"] == "NeedInfo"                                                                             # chat
    assert run(task_module.update(me("tunde"), t["id"], {"status": "done"}))["error"] == "needs_note"               # cards and the page
    ok = S.update(t["id"], me("tunde"), {"status": "done", "completion_note": "Sent the list to Finance"})
    assert ok["ok"] and ok["task"]["Progress"] == 100 and ok["task"]["DoneAt"]
    done = _outbox(t["id"], "completed")
    assert len(done) == 1 and done[0]["ToEmail"] == PEOPLE["mgr"]["email"] and done[0]["Payload"]["note"] == "Sent the list to Finance"
    assert done[0]["Payload"]["on_time"] is None
    # reopening keeps the note in the history and clears it on the task
    assert S.update(t["id"], me("mgr"), {"status": "in_progress"})["error"] == "needs_reason"
    re_ = S.update(t["id"], me("mgr"), {"status": "in_progress", "reason": "Two vendors were left out"})
    assert re_["ok"] and re_["task"]["CompletionNote"] is None and re_["task"]["DoneAt"] is None
    notes = [e["detail"].get("note") for e in S.detail(t["id"], PEOPLE["mgr"]["oid"])["history"] if e["kind"] == "status"]
    assert "Sent the list to Finance" in notes


def test_self_assigned_needs_no_note_and_sends_nothing(tdb):
    S = tdb
    t = _create("tunde", "me", "Renew my permit")["task"]
    assert t["self_assigned"] and t["status"] == "todo"
    assert S.update(t["id"], me("tunde"), {"status": "done"})["ok"]
    assert _outbox(t["id"]) == []


def test_open_subtasks_block_done(tdb):
    S = tdb
    parent = _create("mgr", "Tunde")["task"]
    sub = _create("tunde", "me", "Collect invoices", parent_id=parent["id"])["task"]
    r = S.update(parent["id"], me("tunde"), {"status": "done", "completion_note": "x"})
    assert r["error"] == "open_subtasks" and r["detail"]["open"] == [f"VT-{sub['id']}"]


def test_delegation_rules(tdb):
    import task_module
    S = tdb
    t = _create("hod", "Musa")["task"]                                      # hod -> mgr (direct, row 5)
    d1 = run(task_module.delegate(me("mgr"), t["id"], "Tunde"))             # own team: at once
    assert d1["status"] == "done" and not d1["pending"] and d1["task"]["assignee"]["name"] == "Tunde Staff"
    assert [w["Oid"] for w in S._read("SELECT Oid FROM dbo.VTaskWatchers WHERE TaskId = ?", (t["id"],))] == [PEOPLE["mgr"]["oid"]]
    assert run(task_module.delegate(me("tunde"), t["id"], "Hadiza"))["error"] == "delegate_to_requester"
    assert run(task_module.delegate(me("tunde"), t["id"], "Musa"))["error"] == "previous_holder"
    assert run(task_module.delegate(me("tunde"), t["id"], "me"))["error"] == "delegate_to_self"
    d2 = run(task_module.delegate(me("tunde"), t["id"], "Emeka"))           # another team: their manager approves
    assert d2["pending"] and d2["task"]["assignee"]["name"] == "Tunde Staff" and d2["task"]["status"] == "todo"
    assert run(task_module.delegate(me("tunde"), t["id"], "Bola"))["error"] == "delegation_pending"
    assert S.get(t["id"], PEOPLE["emeka"]["oid"]) is None                  # the new person isn't told before approval
    assert run(task_module.decide(me("omgr"), _pending_id(t["id"]), True))["status"] == "done"
    assert S.get(t["id"], PEOPLE["emeka"]["oid"])[1] >= {"assignee"}
    assert {"delegated", "assigned"} <= {m["Kind"] for m in _outbox(t["id"])}


def test_fourth_delegation_is_refused(tdb):
    import task_module
    t = _create("hod", "Musa")["task"]
    assert not run(task_module.delegate(me("mgr"), t["id"], "Tunde"))["pending"]          # 1
    assert run(task_module.delegate(me("tunde"), t["id"], "Bola"))["pending"]              # 2 (the manager approves)
    run(task_module.decide(me("mgr"), _pending_id(t["id"]), True))
    assert run(task_module.delegate(me("bola"), t["id"], "Chika"))["pending"]              # 3
    run(task_module.decide(me("mgr"), _pending_id(t["id"]), True))
    assert run(task_module.delegate(me("chika"), t["id"], "Emeka"))["error"] == "too_many_delegations"


def test_a_stranger_gets_not_found_everywhere(tdb, monkeypatch):
    from aiohttp.test_utils import make_mocked_request
    import task_module
    S = tdb
    t = _create("chika", "Tunde")["task"]
    aid = _pending_id(t["id"])
    stranger = dict(me("sola"), admin=False, module=True)

    async def who(request):
        return stranger
    monkeypatch.setattr(task_module, "_who", who)
    bodies = {"api_patch": {"priority": "high"}, "api_comment": {"text": "hello"}, "api_delegate": {"assignee": "Bola"},
              "api_reassign": {"assignee": "Bola"}, "api_cancel": {}, "api_watch": {"person": "bola@test.invalid"},
              "api_decide": {"decision": "approve"}}
    for name in ("api_get", "api_patch", "api_comment", "api_delegate", "api_reassign", "api_cancel", "api_watch", "api_decide"):
        body = bodies.get(name, {})

        async def fake_body(request, body=body):
            return body
        monkeypatch.setattr(task_module, "_body", fake_body)
        req = make_mocked_request("POST", "/x", match_info={"id": str(aid if name == "api_decide" else t["id"])})
        resp = run(getattr(task_module, name)(req))
        assert resp.status == 404, name
    assert S.detail(t["id"], PEOPLE["sola"]["oid"]) is None
    assert S.add_watcher(t["id"], me("sola"), me("bola"))["error"] == "not_found"
    out = run(task_module.handle_update_task(turn_for("sola", f"close VT-{t['id']}"), {"task": f"VT-{t['id']}", "status": "cancelled"}))
    assert out["status"] == "Error" and "not found" in out["error"].lower()
    assert all(x["id"] != t["id"] for x in S.list_tasks(PEOPLE["sola"]["oid"], "all")["tasks"])


def test_someone_elses_click_on_an_approval_card_does_nothing(tdb):
    import task_module
    S = tdb
    t = _create("chika", "Tunde")["task"]
    aid = _pending_id(t["id"])
    for clicker in ("sola", "chika", "tunde"):
        turn = turn_for(clicker, value={"action": "vira_task", "op": "approve", "approval": aid})
        assert run(task_module.handle_card_action(turn)) is True
        assert "isn't yours" in sent_text(turn)
    assert S._read("SELECT Status FROM dbo.VTaskApprovals WHERE Id = ?", (aid,))[0]["Status"] == "pending"
    turn = turn_for("mgr", value={"action": "vira_task", "op": "approve", "approval": aid})
    assert run(task_module.handle_card_action(turn)) is True and turn.context.updated     # the card is redrawn
    assert S._read("SELECT Status FROM dbo.VTaskApprovals WHERE Id = ?", (aid,))[0]["Status"] == "approved"


def test_a_retried_message_creates_one_task(tdb, monkeypatch):
    import task_module
    S = tdb
    calls = []
    _fake_ai(monkeypatch, calls)
    text = "Assign Bola to prepare the org chart for Finance"
    for _ in range(2):                                   # Teams delivers the same message again
        assert run(task_module.handle_task_activity(turn_for("mgr", text, msg_id="retry-1"))) is True
    rows = S._read("SELECT Id FROM dbo.VTasks WHERE RequesterOid = ? AND AssigneeOid = ?", (PEOPLE["mgr"]["oid"], PEOPLE["bola"]["oid"]))
    assert len(rows) == 1
    assert run(task_module.handle_task_activity(turn_for("mgr", text, msg_id="retry-2"))) is True    # a new message is a new task
    assert len(S._read("SELECT Id FROM dbo.VTasks WHERE RequesterOid = ? AND AssigneeOid = ?", (PEOPLE["mgr"]["oid"], PEOPLE["bola"]["oid"]))) == 2


def test_protected_executive_rows_are_skipped_with_a_history_event(tdb):
    S = tdb
    t = _create("mgr", "Tunde")["task"]
    assert S.queue(t["id"], PEOPLE["boss"]["email"], "assigned_info", {}) is True
    row = [m for m in _outbox(t["id"]) if m["ToEmail"] == PEOPLE["boss"]["email"]][0]
    assert row["Status"] == "skipped"
    assert "message_skipped" in [e["kind"] for e in S.detail(t["id"], PEOPLE["mgr"]["oid"])["history"]]


def test_escalations_are_queued_once_with_one_history_event(tdb):
    import task_notify as N
    S = tdb
    t = _create("chika", "Tunde", due="2026-12-24")["task"]
    run(__import__("task_module").decide(me("mgr"), _pending_id(t["id"]), True))
    now = datetime(2026, 12, 25, 8, 30)
    first = run(N.run_escalations(now))
    again = run(N.run_escalations(now))
    esc = _outbox(t["id"], "escalation")
    assert first == 3 and again == 0
    by_email = {p["email"]: k for k, p in PEOPLE.items()}
    assert {by_email[m["ToEmail"]] for m in esc} == {"tunde", "chika", "mgr"}
    assert [e["detail"]["stage"] for e in S.detail(t["id"], PEOPLE["mgr"]["oid"])["history"] if e["kind"] == "escalation"] == [3]


def test_outbox_sender_with_fake_senders_and_no_task_text_in_logs(tdb, monkeypatch, capsys):
    import task_notify as N
    S = tdb
    monkeypatch.setenv("VIRA_TASKS_NOTIFY", "on")
    t = _create("mgr", "Tunde", title="Secret merger checklist")["task"]
    calls = _senders(monkeypatch, {"id": "a:1", "is_group": False}, teams_ok=False)

    async def broken_email(*a):
        raise RuntimeError("smtp down")
    monkeypatch.setattr(N, "EMAIL", broken_email)
    run(N.send_outbox())
    row = S._read("SELECT Status, Attempts FROM dbo.VTaskOutbox WHERE TaskId = ?", (t["id"],))[0]
    assert row["Status"] == "waiting" and row["Attempts"] == 1           # retried later
    assert calls == [("teams", PEOPLE["tunde"]["email"])]
    assert "Secret merger" not in capsys.readouterr().out


def test_report_numbers_and_dash_without_due_dates(tdb):
    S = tdb
    t = _create("mgr", "Tunde")["task"]
    S.update(t["id"], me("tunde"), {"status": "done", "completion_note": "done"})
    rep = S.report(PEOPLE["tunde"]["oid"], "mine", date.today().replace(day=1), date.today())
    assert rep["completed"] == 1 and rep["on_time_text"] == "–" and rep["on_time_rate"] is None
    team = S.report(PEOPLE["mgr"]["oid"], "team", date.today().replace(day=1), date.today())
    assert team["completed"] >= 1 and "Tunde Staff" in team["by_person"]
    assert S.report(PEOPLE["sola"]["oid"], "team", date.today().replace(day=1), date.today())["completed"] == 0
