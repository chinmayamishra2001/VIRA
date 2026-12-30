# full VIRA on 8097 for the VIRA Sign test: LOCAL database, made-up people (@example.com/.org), no email, Teams or directory calls
import os, sys, json, base64, time
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".out", "outbox.jsonl"); os.makedirs(os.path.dirname(OUT), exist_ok=True)
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, REPO); os.chdir(REPO)
os.environ["PLAYGROUND"] = "true"
_where = (os.environ.get("VIRA_TEST_MSSQL_SERVER", "") + " " + os.environ.get("VIRA_TEST_MSSQL_DATABASE", "")).lower()
if not _where.strip() or any(w in _where for w in ("uat", "prod", "database.windows.net")):
    sys.exit("refusing to run: VIRA_TEST_MSSQL_SERVER must be a LOCAL test database (never UAT or production)")
os.environ.update(MSSQL_SERVER=os.environ["VIRA_TEST_MSSQL_SERVER"], MSSQL_DATABASE=os.environ.get("VIRA_TEST_MSSQL_DATABASE", "VIRA_Test"), MSSQL_USER="", MSSQL_PASSWORD="", MSSQL_CONNECTION_STRING="",
                  VIRA_MAIL_FROM="", VIRA_PUBLIC_URL="http://127.0.0.1:8097", VIRA_SIGN_REMINDERS="off")
import dotenv
_load = dotenv.load_dotenv
dotenv.load_dotenv = lambda *a, **k: _load(*a, **{**k, "override": False})
import start_server as ss
real_run = ss.run_app
def run_app(app, host=None, port=None, **kw):
    app.on_startup.clear()                       # no pollers, reminders, greetings or syncs
    print("[test] startup jobs removed", flush=True)
    return real_run(app, host="127.0.0.1", port=8097, **kw)
ss.run_app = run_app
import app
import access_module as A
STAFF2 = "11111111-2222-3333-4444-777700000003"
async def fake_profile(oid):
    return {"email": "x@example.com", "name": "Sam Staff", "department": "QA", "job": None, "groups": set(), "group_names": {}}
A.profile = fake_profile
async def test_can(oid, module): return module != "admin" or (oid or "").lower() == STAFF2
A.can = test_can
import llm
async def fake_chat(messages, *a, **k):
    if k.get("purpose") == "memo_draft":          # a stand-in for VIRA writing a memo: blanks for what it isn't told
        q = messages[-1]["content"].split("Write this memo:\n", 1)[-1]
        if "<<<\n" in q:                          # from an uploaded file: its text, as the memo body
            doc = q.split("<<<\n", 1)[1].rsplit("\n>>>", 1)[0]
            return json.dumps({"company": "", "to": "All managers", "from": "Head of Finance", "cc": "", "date": "", "subject": "Budget deadline TEST",
                               "body": doc.strip()[:2000] + "\n\nSubmit by [[deadline date]].", "questions": ["What's the deadline?"]})
        co = "Acme TEST Ltd" if "acme" in q.lower() else "Nowhere Corp TEST" if "nowhere" in q.lower() else "SEEPCO" if "seepco" in q.lower() else ""
        return json.dumps({"company": co, "to": "All staff", "from": "Head of HR", "cc": "", "date": "", "subject": "New leave policy TEST",
                           "body": "With effect from [[effective date]], leave must be requested two weeks ahead.\n\n- Every employee gets [[number of days]] days of leave.\n- STANDIN point.\n\nPlease speak to HR with any questions.",
                           "questions": ["From what date does the policy apply?", "How many days of leave?"]})
    if k.get("purpose") == "memo_revise":
        txt = messages[-1]["content"]
        cur = json.loads(txt.split("Current memo (JSON):\n", 1)[1].split("\n\nChange it as asked:", 1)[0])
        ask = txt.rsplit("Change it as asked:\n", 1)[1]
        if "1 March" in ask: cur["body"] = cur["body"].replace("[[effective date]]", "1 March 2027")
        if "shorter" in ask: cur["body"] = cur["body"].replace("\n\nPlease speak to HR with any questions.", "")
        return json.dumps({**cur, "questions": []})
    if k.get("purpose") == "sign_message":
        docs = next((l for l in messages[-1]["content"].splitlines() if l.startswith("Documents:")), "")
        return "**Please review and sign** STANDIN message for " + docs[len("Documents: "):]
    return "**Summary.** STANDIN explanation of: " + " ".join(messages[-1]["content"].split())[:120] + "\n- point one\n- point two\nThis isn't legal advice."
llm.call_gemini_chat = fake_chat
import onedrive_store
onedrive_store.schedule = lambda folder: None
def record(kind, **x):
    with open(OUT, "a", encoding="utf-8") as f: f.write(json.dumps({"kind": kind, "at": time.time(), **x}) + "\n")
import sign_module as SM
async def fake_send_mail(sender, to, subject, body, reply_to=None, attachments=None, cc=None):
    record("mail", sender=sender, to=to, cc=cc, subject=subject, body=body, attachments=[[n, base64.b64encode(d).decode()] for n, d in (attachments or [])])
SM._send_mail = fake_send_mail
async def fake_teams(email, text, url, button):
    record("teams", to=email, text=text, url=url); return True
SM._teams = fake_teams
async def fake_dir_user(email):
    return {"colleague@example.com": STAFF2, "dana@example.com": "11111111-2222-3333-4444-777700000004"}.get(email.lower())
SM._directory_user = fake_dir_user
async def fake_search(q, kind):
    items = [{"type": "user", "key": STAFF2, "name": "Cole Colleague", "email": "colleague@example.com", "detail": "colleague@example.com · QA"},
             {"type": "group", "key": "aaaaaaaa-bbbb-cccc-dddd-000000000001", "name": "Test Group", "detail": "Made-up group"},
             {"type": "department", "key": "Test Dept", "name": "Test Dept", "detail": "2 people"}]
    return [i for i in items if i["name"].lower().startswith(q.lower()[:2]) or q.lower() in i["name"].lower()]
SM._directory_search = fake_search
import clients
async def fake_people(q, limit=10):
    staff = [{"name": "Cole Colleague", "email": "colleague@example.com", "job_title": "Tester", "department": "QA", "office": ""},
             {"name": "Dana Delegate", "email": "dana@example.com", "job_title": "Deputy", "department": "QA", "office": ""}]
    return [p for p in staff if q.lower() in p["name"].lower()]
clients.find_people_by_name = fake_people
async def fake_token(*a, **k): return "fake-token"
clients.get_graph_token = fake_token
import automation_assign as AA
async def fake_members(targets):
    out = {}
    for t in targets:
        if t["type"] == "user": out[t["key"]] = {"oid": t["key"], "email": "colleague@example.com", "name": "Cole Colleague"}
        elif t["type"] == "group":
            for i in range(3): out[f"g{i}"] = {"oid": f"g{i}", "email": f"group{i}@example.com", "name": f"Group Person{i}"}
        else:
            for i in range(2): out[f"d{i}"] = {"oid": f"d{i}", "email": f"dept{i}@example.com", "name": f"Dept Person{i}"}
    return out
AA.members = fake_members
import mail_attachments as MA
async def fake_ma_send(token, mailbox, message, files):
    record("share", mailbox=mailbox, subject=message["subject"], to=[r["emailAddress"]["address"] for r in message.get("toRecipients", [])],
           bcc=[r["emailAddress"]["address"] for r in message.get("bccRecipients", [])], body=message["body"]["content"], files=[[f["name"], len(f["data"])] for f in files])
MA.send = fake_ma_send
import webchat_module as wc
wc.INTERNAL = "http://127.0.0.1:8097"
wc.SERVICE_URL = f"{wc.INTERNAL}/api/web/connector/{wc.CONNECTOR_KEY}/"
wc.FILES_PREFIX, wc.SAVE_PREFIX = f"{wc.INTERNAL}/api/web/files/", f"{wc.INTERNAL}/api/web/save/"
from microsoft_agents.hosting.core import AgentAuthConfiguration
app.start_server(app.AGENT_APP, AgentAuthConfiguration(anonymous_allowed=True))
