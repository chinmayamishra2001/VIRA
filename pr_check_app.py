"""PR projection checks in VIRA: the page (/pr-check), its API, the rule book, schedules and the chat tools.

The rule engine is pr_check.py. This module reads the rows, keeps the rule book, reports and schedules in SQL, runs the
AI review, and sends scheduled reports by email.

Where the rows come from
- The PR_Projection_Fx list (the SharePoint test site, sites/testhub, by default; PRCHECK_SITE / PRCHECK_LIST /
  PRCHECK_LIST_URL switch it, e.g. back to sites/finance), read as the person (their own SharePoint connection, web_auth.graph_token),
  so SharePoint decides what they can see. Someone who hasn't connected SharePoint, or has no access to the list, is
  told so and can still check an export they upload. It has over a million items, so it is only ever read by upload
  date (Created), never whole: today, this week, the last 7 or 30 days, a date range, or "since the last run" for a
  schedule. Nothing is written back to the list: flags are reported only.
- Or an export of it (CSV or Excel) uploaded on the page.

Permissions (Roles and permissions)
- "prcheck": open the page, run checks, see reports, schedule checks for themselves (chat tools check_pr_projections
  and schedule_pr_check). People copied on a schedule must have it too, and access to the list.
- "prrules": change the rule book and the report settings. The base rule is the exception: only VIRA administrators
  ("admin") change it directly; anyone else's change waits in dbo.PrCheckBaseRequests until an administrator decides.

Tables: dbo.PrCheckRules, dbo.PrCheckRuleHistory, dbo.PrCheckSettings, dbo.PrCheckReports, dbo.PrCheckRuleHits,
        dbo.PrCheckSchedules, dbo.PrCheckBaseRequests.

Scheduled reports are sent from REPORT_SENDER_EMAIL when it is set, else from the mailbox of the person who scheduled
them, with "Scheduled by <name>" and a link to stop receiving it for everyone copied.
"""
import asyncio
import csv
import hashlib
import html
import io
import json
import os
import re
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from xml.etree import ElementTree

import aiohttp
from aiohttp import web

import access_module
import pr_check as pc
import web_auth
from net_tls import tls_context

MODULE, RULES_MODULE = "prcheck", "prrules"
GRAPH = "https://graph.microsoft.com/v1.0"
SITE = os.getenv("PRCHECK_SITE", "bqubeglobal.sharepoint.com:/sites/testhub:")
LIST_ID = os.getenv("PRCHECK_LIST", "aa0283bd-d9ad-4b29-88a7-9bf16cb0a326")       # sites/finance: c611f8e2-936b-478c-8184-1e5053a9bf37
LIST_URL = os.getenv("PRCHECK_LIST_URL", "https://bqubeglobal.sharepoint.com/sites/testhub/Lists/PR_Projection_Fx")
SITE_NAME = SITE.rstrip(":").rsplit("/", 1)[-1]                                    # e.g. testhub, for messages
MAX_ROWS = 5000                     # rows one check reads from the list
AI_MAX_ROWS = 400                   # rows the AI review reads in one check
AI_BATCH = 40
AI_TRY_ROWS = 80                    # rows an AI rule is tried on before it is saved
AI_MODEL = os.getenv("VIRA_PRCHECK_MODEL") or None
POLL_SECONDS = 120
FREQUENCIES = ("daily", "weekly", "monthly")
PERIODS = ("since_last_run", "today", "this_week", "last_7_days", "last_30_days")


def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


_ready = False


def _ensure_tables() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.PrCheckRules') IS NULL
    CREATE TABLE dbo.PrCheckRules (
        RuleId INT IDENTITY(1,1) PRIMARY KEY,
        Name NVARCHAR(120) NOT NULL,
        Definition NVARCHAR(MAX) NOT NULL,               -- the rule as JSON (pr_check.clean_rule)
        Enabled BIT NOT NULL CONSTRAINT DF_PrCheckRules_Enabled DEFAULT 1,
        Owner NVARCHAR(200) NULL,
        Deleted BIT NOT NULL CONSTRAINT DF_PrCheckRules_Deleted DEFAULT 0,
        CreatedBy NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckRules_Created DEFAULT GETDATE(),
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckRules_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.PrCheckRuleHistory') IS NULL
    CREATE TABLE dbo.PrCheckRuleHistory (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        RuleId INT NULL,                                 -- NULL: the report settings
        Action NVARCHAR(30) NOT NULL,                    -- added, changed, switched on/off, removed, settings
        Before NVARCHAR(MAX) NULL,
        After NVARCHAR(MAX) NULL,
        ByEmail NVARCHAR(200) NULL,
        At DATETIME NOT NULL CONSTRAINT DF_PrCheckRuleHistory_At DEFAULT GETDATE());
IF OBJECT_ID('dbo.PrCheckSettings') IS NULL
    CREATE TABLE dbo.PrCheckSettings (
        Name NVARCHAR(50) PRIMARY KEY,
        Value NVARCHAR(MAX) NULL,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckSettings_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.PrCheckBaseRequests') IS NULL
    CREATE TABLE dbo.PrCheckBaseRequests (               -- changes to the base rule, waiting for (or decided by) an administrator
        RequestId INT IDENTITY(1,1) PRIMARY KEY,
        ByOid NVARCHAR(64) NOT NULL,
        ByEmail NVARCHAR(200) NULL,
        ByName NVARCHAR(200) NULL,
        Patch NVARCHAR(MAX) NOT NULL,                    -- only the settings to change (pr_check.base_patch)
        Changes NVARCHAR(MAX) NOT NULL,                  -- the same for people (pr_check.base_diff), as asked
        Reason NVARCHAR(500) NOT NULL,
        Status NVARCHAR(12) NOT NULL CONSTRAINT DF_PrCheckBaseRequests_Status DEFAULT 'pending',   -- approved, rejected, withdrawn
        DecidedBy NVARCHAR(200) NULL,
        DecidedDate DATETIME NULL,
        Note NVARCHAR(500) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckBaseRequests_Created DEFAULT GETDATE());
IF OBJECT_ID('dbo.PrCheckReports') IS NULL
    CREATE TABLE dbo.PrCheckReports (
        ReportId INT IDENTITY(1,1) PRIMARY KEY,
        CreatedBy NVARCHAR(200) NULL,
        CreatedByName NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckReports_Created DEFAULT GETDATE(),
        Source NVARCHAR(300) NULL,                       -- 'list' or the uploaded file's name
        Period NVARCHAR(200) NULL,
        ScheduleId INT NULL,
        RowsChecked INT NOT NULL CONSTRAINT DF_PrCheckReports_Rows DEFAULT 0,
        RowsFlagged INT NOT NULL CONSTRAINT DF_PrCheckReports_Flagged DEFAULT 0,
        Flags INT NOT NULL CONSTRAINT DF_PrCheckReports_Flags DEFAULT 0,
        Report NVARCHAR(MAX) NULL);
IF OBJECT_ID('dbo.PrCheckRuleHits') IS NULL
    CREATE TABLE dbo.PrCheckRuleHits (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        ReportId INT NOT NULL,
        RuleKey NVARCHAR(60) NOT NULL,                   -- 'r12' or 'base:desc_amount'
        Flags INT NOT NULL,
        RowsHit INT NOT NULL,
        At DATETIME NOT NULL CONSTRAINT DF_PrCheckRuleHits_At DEFAULT GETDATE());
IF OBJECT_ID('dbo.PrCheckSchedules') IS NULL
    CREATE TABLE dbo.PrCheckSchedules (
        ScheduleId INT IDENTITY(1,1) PRIMARY KEY,
        OwnerEmail NVARCHAR(200) NOT NULL,
        OwnerName NVARCHAR(200) NULL,
        OwnerOid NVARCHAR(64) NULL,
        Frequency NVARCHAR(10) NOT NULL,                 -- daily, weekly, monthly
        TimeLocal NVARCHAR(5) NOT NULL,                  -- HH:MM, Lagos time
        Weekday INT NULL,                                -- 0 = Monday
        Monthday INT NULL,                               -- 1-28, 31 = the last day
        Period NVARCHAR(20) NOT NULL,
        Filters NVARCHAR(1000) NULL,                     -- {"uploader": "...", "company": "..."}
        Copies NVARCHAR(MAX) NULL,                       -- [{"name": "...", "email": "..."}]
        OnlyIfFlagged BIT NOT NULL CONSTRAINT DF_PrCheckSchedules_Only DEFAULT 1,
        UseAi BIT NOT NULL CONSTRAINT DF_PrCheckSchedules_Ai DEFAULT 1,
        Paused BIT NOT NULL CONSTRAINT DF_PrCheckSchedules_Paused DEFAULT 0,
        NextRun DATETIME NULL,                           -- UTC
        LastRun DATETIME NULL,                           -- UTC
        LastReportId INT NULL,
        LastResult NVARCHAR(400) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_PrCheckSchedules_Created DEFAULT GETDATE());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_PrCheckSchedules_Next')
    CREATE INDEX IX_PrCheckSchedules_Next ON dbo.PrCheckSchedules (Paused, NextRun);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_PrCheckRuleHits_Rule')
    CREATE INDEX IX_PrCheckRuleHits_Rule ON dbo.PrCheckRuleHits (RuleKey, At);
""")
    if not _db("SELECT TOP 1 RuleId FROM dbo.PrCheckRules", fetch=True):
        for rule in pc.DEFAULT_RULES:
            clean, _ = pc.clean_rule(rule)
            _db("INSERT INTO dbo.PrCheckRules (Name, Definition, Enabled, Owner, CreatedBy, UpdatedBy) VALUES (?, ?, 1, 'Finance', 'VIRA', 'VIRA')",
                (clean["name"], json.dumps(clean)))
    _db("""UPDATE dbo.PrCheckRules SET Definition = REPLACE(Definition, 'TR_Head holds the Capex/Opex classification.',
           'Entries must use one of the agreed Capex/Opex labels.') WHERE Definition LIKE '%TR_Head holds the Capex/Opex classification.%'""")
    _ready = True


# ---------------------------------------------------------------- the rule book and settings

def rules(include_disabled: bool = True) -> list:
    _ensure_tables()
    out = []
    for r in _db("SELECT RuleId, Definition, Enabled, Owner, UpdatedBy, UpdatedDate FROM dbo.PrCheckRules WHERE Deleted = 0 ORDER BY RuleId", fetch=True):
        rule = json.loads(r["Definition"])
        rule.update(id=f"r{r['RuleId']}", enabled=bool(r["Enabled"]), owner=r["Owner"] or "", updated_by=r["UpdatedBy"] or "",
                    updated=r["UpdatedDate"].isoformat() if r["UpdatedDate"] else "")
        if include_disabled or rule["enabled"]:
            out.append(rule)
    return out


def settings() -> dict:
    _ensure_tables()
    row = _db("SELECT Value FROM dbo.PrCheckSettings WHERE Name = 'report'", fetch=True)
    s = dict(pc.DEFAULT_SETTINGS)
    if row and row[0]["Value"]:
        try:
            s.update(json.loads(row[0]["Value"]))
        except ValueError:
            pass
    return s


_base_seen = ""                     # the base rule last read, so a review made against an older one isn't reused


def base_rule() -> dict:
    """The base rule as it is set now: the built-in settings with the saved changes on top."""
    _ensure_tables()
    row = _db("SELECT Value FROM dbo.PrCheckSettings WHERE Name = 'base'", fetch=True)
    try:
        saved, error = pc.clean_base(json.loads(row[0]["Value"])) if row and row[0]["Value"] else (None, "")
    except ValueError:
        saved, error = None, "not JSON"
    if error:
        print(f"[PR check] The saved base rule can't be used ({error}): using the built-in one")
    global _base_seen
    _base_seen = _base_version(saved or pc.base_defaults())
    return saved or pc.base_defaults()


def _history(rule_id, action, before, after, by):
    _db("INSERT INTO dbo.PrCheckRuleHistory (RuleId, Action, Before, After, ByEmail) VALUES (?, ?, ?, ?, ?)",
        (rule_id, action, json.dumps(before) if before is not None else None, json.dumps(after) if after is not None else None, by))


def _rule_id(text) -> int:
    m = re.fullmatch(r"r?(\d+)", str(text or ""))
    if not m:
        raise web.HTTPNotFound(text=json.dumps({"error": "No such rule."}), content_type="application/json")
    return int(m.group(1))


def rule_stats() -> dict:
    """How often each rule fired in the last 30 days and when it last fired: {rule key: {...}}."""
    _ensure_tables()
    rows = _db("""SELECT RuleKey, SUM(Flags) AS Flags, SUM(RowsHit) AS RowsHit, COUNT(*) AS Reports, MAX(At) AS LastAt
                  FROM dbo.PrCheckRuleHits WHERE At >= DATEADD(day, -30, GETDATE()) GROUP BY RuleKey""", fetch=True)
    last = _db("SELECT RuleKey, MAX(At) AS LastAt FROM dbo.PrCheckRuleHits GROUP BY RuleKey", fetch=True)
    out = {r["RuleKey"]: {"flags": r["Flags"], "rows": r["RowsHit"], "reports": r["Reports"]} for r in rows}
    for r in last:
        out.setdefault(r["RuleKey"], {"flags": 0, "rows": 0, "reports": 0})["last"] = r["LastAt"].isoformat() if r["LastAt"] else ""
    return out


# ---------------------------------------------------------------- reading the rows

async def _graph_token() -> str:
    from clients import get_graph_token
    token = await get_graph_token()
    if not token:
        raise RuntimeError("VIRA couldn't sign in to Microsoft Graph")
    return token


CONNECT_PATH = "/auth/sharepoint?next=%2Fapp%3Fshortcut%3Dprcheck"   # Microsoft sign-in, then back to the app with this page open
NO_ACCESS = (f"You don't have access to the PR_Projection_Fx list on the {SITE_NAME} SharePoint site, so VIRA can't check it for you. "
             "Ask the list's owner for access, then try again. You can still check an export of the list you upload.")
NOT_CONNECTED = ("VIRA couldn't confirm your access to the PR projections list on its own, so it needs to read the list as you. "
                 "Connect SharePoint here, then try again: {url}")


class ListAccessError(Exception):
    """The person can't read the list: code is "not_connected" or "no_access"; str() is what to tell them."""
    def __init__(self, code: str):
        self.code = code
        super().__init__(NO_ACCESS if code == "no_access" else NOT_CONNECTED.format(url=web_auth.public_url() + CONNECT_PATH))


async def _user_token(oid: str) -> str:
    try:
        token = await web_auth.graph_token(oid)
    except aiohttp.ClientError:
        raise RuntimeError("Microsoft sign-in couldn't be reached. Please try again in a moment.")
    if not token:
        raise ListAccessError("not_connected")
    return token


async def _confirmed_by_vira(oid: str) -> bool:
    """Whether VIRA's own SharePoint access may read the list for this person without their Microsoft sign-in: the check the
    Connectors page uses for libraries, on this list's permissions. Only full control counts: a list can limit everyone else
    to some of its items, which VIRA can't see from here and its own access would skip."""
    import sharepoint_library as lib
    try:
        person = await lib._person(oid)
        site, perms = await asyncio.gather(lib._app(f"/sites/{SITE}?$select=id,webUrl"),
                                           lib._app(f"/sites/{SITE}/lists/{LIST_ID}/permissions?$top=200"))
    except lib.Refused:
        return False
    level, _ = lib.rights(perms.get("value", []), person, site["webUrl"])
    return level == lib.FULL


async def _list_token(oid: str) -> tuple:
    """(token, whether it is the person's own): their Microsoft sign-in when they have connected SharePoint, otherwise
    VIRA's own access once their rights are confirmed. Raises ListAccessError("not_connected") when neither will do."""
    try:
        return await _user_token(oid), True
    except ListAccessError:
        if not await _confirmed_by_vira(oid):
            raise
    return await _graph_token(), False


_access_cache = {}
ACCESS_CACHE_SECONDS = 600


async def list_access(oid: str) -> str:
    """Whether this person can read the list: "ok", "not_connected", "no_access" or "unknown" (Microsoft couldn't be reached)."""
    oid = (oid or "").lower()
    hit = _access_cache.get(oid)
    if hit and time.time() - hit[0] < ACCESS_CACHE_SECONDS:
        return hit[1]
    try:
        token, own = await _list_token(oid)
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.get(f"{GRAPH}/sites/{SITE}/lists/{LIST_ID}?$select=id", headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status == 401:
                    if own:
                        web_auth.expire_graph_token(oid)
                    state = "unknown"
                else:
                    state = "ok" if resp.status == 200 else "no_access" if resp.status in (403, 404) else "unknown"
    except ListAccessError as ex:
        state = ex.code
    except Exception as ex:
        print(f"[PR check] Couldn't check list access: {type(ex).__name__}: {ex}")
        state = "unknown"
    if state != "unknown":
        _access_cache[oid] = (time.time(), state)
    return state


_list_cache = {}
LIST_CACHE_SECONDS = 300


async def read_list(oid: str, first: date, last: date) -> tuple:
    """(rows, truncated): the list items uploaded (Created, Lagos time) from `first` to `last`, newest first, read as
    this person, or by VIRA once their full access is confirmed. Raises ListAccessError when neither is possible."""
    oid = (oid or "").lower()
    key = (oid, first, last)
    hit = _list_cache.get(key)
    if hit and time.time() - hit[0] < LIST_CACHE_SECONDS:
        return hit[1], hit[2]
    start = datetime(first.year, first.month, first.day, tzinfo=pc.LAGOS).astimezone(timezone.utc)
    end = datetime(last.year, last.month, last.day, tzinfo=pc.LAGOS).astimezone(timezone.utc) + timedelta(days=1)
    fields = ",".join(k for k, _ in pc.COLUMNS if k != "ID")
    url = (f"{GRAPH}/sites/{SITE}/lists/{LIST_ID}/items?$expand=fields($select={fields})"
           f"&$filter=fields/Created ge '{start:%Y-%m-%dT%H:%M:%SZ}' and fields/Created lt '{end:%Y-%m-%dT%H:%M:%SZ}'"
           f"&$orderby=fields/Created desc&$top=500")
    token, own = await _list_token(oid)
    headers = {"Authorization": f"Bearer {token}", "Prefer": "HonorNonIndexedQueriesWarningMayFailRandomly"}
    rows, truncated = [], False
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=60)) as http:
        while url:
            async with http.get(url, headers=headers) as resp:
                data = await resp.json(content_type=None)
                if resp.status in (403, 404):
                    _access_cache[oid] = (time.time(), "no_access")
                    raise ListAccessError("no_access")
                if resp.status == 401:
                    if own:
                        web_auth.expire_graph_token(oid)
                    raise RuntimeError("the connection to SharePoint needs renewing. Please try again")
                if resp.status != 200:
                    raise RuntimeError(((data or {}).get("error") or {}).get("message") or f"the list answered HTTP {resp.status}")
            for item in data.get("value") or []:
                rows.append({**(item.get("fields") or {}), "ID": item.get("id")})
            url = data.get("@odata.nextLink")
            if len(rows) >= MAX_ROWS:
                truncated, url = bool(url) or len(rows) > MAX_ROWS, None
    rows = rows[:MAX_ROWS]
    if len(_list_cache) > 20:
        _list_cache.clear()
    _list_cache[key] = (time.time(), rows, truncated)
    return rows, truncated


def _xlsx_rows(data: bytes) -> list:
    """The first sheet of an Excel file as dicts (first row = headers). Values only; no styles or formulas."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ElementTree.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
        book = ElementTree.fromstring(z.read("xl/workbook.xml"))
        first = book.find("m:sheets/m:sheet", ns)
        rid = first.get("{%s}id" % ns["r"])
        rels = ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        target = next(r.get("Target") for r in rels if r.get("Id") == rid)
        sheet = ElementTree.fromstring(z.read("xl/" + target.lstrip("/").removeprefix("xl/")))
    table = []
    for row in sheet.iter("{%s}row" % ns["m"]):
        cells = {}
        for c in row.findall("m:c", ns):
            col = re.match(r"[A-Z]+", c.get("r") or "A").group(0)
            idx = 0
            for ch in col:
                idx = idx * 26 + ord(ch) - 64
            t, v = c.get("t"), c.find("m:v", ns)
            if t == "s" and v is not None:
                value = shared[int(v.text)]
            elif t == "inlineStr":
                value = "".join(x.text or "" for x in c.iter("{%s}t" % ns["m"]))
            else:
                value = v.text if v is not None else ""
            cells[idx - 1] = value
        if cells:
            table.append([cells.get(i, "") for i in range(max(cells) + 1)])
    if not table:
        return []
    head = [str(h).strip() for h in table[0]]
    return [dict(zip(head, r + [""] * (len(head) - len(r)))) for r in table[1:] if any(str(x).strip() for x in r)]


def read_file(name: str, data: bytes) -> list:
    if name.lower().endswith((".xlsx", ".xlsm")):
        raw = _xlsx_rows(data)
    elif name.lower().endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
        raw = list(csv.DictReader(io.StringIO(text)))
    else:
        raise ValueError("Upload the export as CSV or Excel (.xlsx).")
    headers = {k for r in raw[:5] for k in r}
    known = {pc.field_key(h) for h in headers} - {None}
    if raw and len(known) < 5:
        raise ValueError(f"{name} doesn't look like a PR projection export: it has {len(known)} of the list's columns "
                         "(Power App ID, vendor, PO number, payment amount, currency, ...). Export PR_Projection_Fx from SharePoint and try again.")
    for i, r in enumerate(raw):
        if not any(str(k).strip().lower() == "id" and str(v).strip() for k, v in r.items()):
            r["ID"] = f"row {i + 2}"
    return raw



def choices(raw: list) -> dict:
    """The uploaders and companies in these rows, for the filters: each once, with how many entries they have. No AI."""
    who, companies = {}, {}
    for r in (pc.clean_row(x) for x in raw):
        name, email = (r.get("Uploaded_By") or "").strip(), (r.get("Uploader_Email") or "").strip()
        key = (email or name).lower()
        if key:
            e = who.setdefault(key, {"value": email or name, "name": name or email, "email": email, "count": 0})
            e["count"] += 1
        company = (r.get("Service_Company") or "").strip()
        if company:
            c = companies.setdefault(company.lower(), {"value": company, "name": company, "count": 0})
            c["count"] += 1
    order = lambda d: sorted(d.values(), key=lambda x: x["name"].lower())
    return {"uploaders": order(who), "companies": order(companies), "rows": len(raw)}


# ---------------------------------------------------------------- running a check

async def _ai_review(rule: dict, rows: list) -> tuple:
    """(flags, batches that failed). Never raises: a check still reports the rules when Claude can't be reached."""
    import claude_ai
    rows = [r for r in rows if pc._applies(rule, r)]      # its companies and conditions, as for every other rule
    parts = [rows[i:i + AI_BATCH] for i in range(0, min(len(rows), AI_MAX_ROWS), AI_BATCH)]
    if not claude_ai.available():
        return [], len(parts)
    sem = asyncio.Semaphore(3)

    async def once(part):
        async with sem:
            answer = await claude_ai.ask([pc.ai_prompt(rule, part)], json_out=True, model=AI_MODEL, max_tokens=4000)
        m = re.search(r"\{.*\}", answer or "", re.S)
        if not m:
            raise ValueError("the answer had no JSON in it")
        return pc.ai_findings(rule, part, json.loads(m.group(0)))

    async def batch(part):
        # A reply that isn't valid JSON (a stray quote in a long answer) happens now and then: ask again, then in two halves
        # (shorter answers), before the batch counts as not reviewed.
        for attempt in (part, None):
            try:
                return await once(part)
            except Exception as ex:
                print(f"[PR check] AI review of {len(part)} rows failed{' again' if attempt is None else ''}: {type(ex).__name__}: {ex}")
        if len(part) < 2:
            return None
        halves = await asyncio.gather(*(once(h) for h in (part[:len(part) // 2], part[len(part) // 2:])), return_exceptions=True)
        if any(isinstance(h, Exception) for h in halves):
            print(f"[PR check] AI review of {len(part)} rows still failed in halves; those rows were checked by the rules only")
            return None
        return halves[0] + halves[1]
    found, failed = [], 0
    for f in await asyncio.gather(*(batch(p) for p in parts)):
        if f is None:
            failed += 1
        else:
            found += f
    return found, failed


def _matches(row: dict, uploader: str, company: str) -> bool:
    """Plain text matching on each row's own columns (no AI): the uploader's name or email, the company."""
    if uploader and uploader.lower() not in f"{row.get('Uploaded_By') or ''} {row.get('Uploader_Email') or ''}".lower():
        return False
    if company and company.lower() not in f"{row.get('Service_Company') or ''} {row.get('OriginalCompany') or ''}".lower():
        return False
    return True


async def run_check(user: dict, *, period: str = "last_7_days", start: str = "", end: str = "", uploader: str = "",
                    company: str = "", since: date = None, file_name: str = "", file_data: bytes = None,
                    schedule_id: int = None) -> dict:
    """Read the rows, check them, save and return the report (with its "id")."""
    today = datetime.now(pc.LAGOS).date()
    truncated = False
    if file_data is not None:
        raw = await asyncio.to_thread(read_file, file_name, file_data)
        words, source = f"the file {file_name}", file_name
    else:
        first, last, words = pc.period_range(period, today, since, start, end)
        if (last - first).days > 92:
            raise ValueError("Check at most three months of uploads at a time.")
        raw, truncated = await read_list(user.get("oid"), first, last)
        source = "list"
    rows = [pc.clean_row(r) for r in raw]
    rows = [r for r in rows if _matches(r, uploader.strip(), company.strip())]
    book = await asyncio.to_thread(rules, False)
    found, batches, failed = [], 0, 0                    # the AI review always runs, with every enabled AI rule
    if rows:
        for rule in (r for r in book if r["check"]["type"] == "ai"):
            flags, bad = await _ai_review(rule, rows)
            found += flags
            failed += bad
            batches += len(range(0, min(sum(pc._applies(rule, r) for r in rows), AI_MAX_ROWS), AI_BATCH))
    base = await asyncio.to_thread(base_rule)
    findings, used = pc.evaluate(rows, book, found, base)
    ai_status = "none" if not batches else "unavailable" if failed == batches else "partial" if failed else "done"
    filters = [x for x in (f"uploaded by {uploader}" if uploader else "", f"company {company}" if company else "") if x]
    meta = {"source": source, "period": words + (" · " + ", ".join(filters) if filters else ""), "truncated": truncated,
            "ai_used": ai_status in ("done", "partial"), "ai_status": ai_status, "ai_max_rows": AI_MAX_ROWS,
            "created_by": user.get("name") or user.get("email") or "", "created_at": datetime.now(pc.LAGOS).strftime("%d/%m/%Y %H:%M"),
            "list_url": LIST_URL}
    report = pc.build_report(rows, used, findings, await asyncio.to_thread(settings), meta, base)
    report["id"] = await asyncio.to_thread(_save_report, user, report, schedule_id)
    return report


def _save_report(user, report, schedule_id) -> int:
    _ensure_tables()
    row = _db("""INSERT INTO dbo.PrCheckReports (CreatedBy, CreatedByName, Source, Period, ScheduleId, RowsChecked, RowsFlagged, Flags, Report)
                 OUTPUT inserted.ReportId VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
              (user.get("email"), user.get("name"), report["source"][:300], report["period"][:200], schedule_id, report["rows_checked"],
               report["rows_flagged"], report["flags"], json.dumps(report, default=str)), fetch=True)
    rid = row[0]["ReportId"]
    for r in report["by_rule"]:
        key = r["rule"] if r["rule"] != pc.BASE_ID else f"base:{r['check']}"
        _db("INSERT INTO dbo.PrCheckRuleHits (ReportId, RuleKey, Flags, RowsHit) VALUES (?, ?, ?, ?)", (rid, key, r["flags"], r["rows"]))
    return rid


def load_report(report_id: int) -> dict:
    _ensure_tables()
    row = _db("SELECT Report FROM dbo.PrCheckReports WHERE ReportId = ?", (report_id,), fetch=True)
    if not row:
        return None
    report = json.loads(row[0]["Report"])
    report["id"] = report_id
    return report


# ---------------------------------------------------------------- Excel

def _amount(text):
    """An amount as a number, so Excel can sort and add it up; anything else stays as it was typed."""
    try:
        return float(str(text).replace(",", "")) if str(text).strip() else ""
    except ValueError:
        return text


def excel(report: dict) -> bytes:
    """The report as a workbook: a summary with pivot tables and click-to-filter buttons, every flagged entry, and the rules."""
    import xlsxwriter
    import excel_pivot
    out = io.BytesIO()
    wb = xlsxwriter.Workbook(out, {"in_memory": True})
    head = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#3E3EA8", "border": 1, "text_wrap": True, "valign": "top"})
    wrap = wb.add_format({"text_wrap": True, "valign": "top"})
    money = wb.add_format({"num_format": "#,##0.00", "valign": "top"})
    title = wb.add_format({"bold": True, "font_size": 16, "font_color": "#1F1F5C"})
    soft = wb.add_format({"font_color": "#475467"})
    label = wb.add_format({"font_color": "#475467", "align": "left"})
    right = wb.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#3E3EA8", "align": "right"})
    bold = wb.add_format({"bold": True, "font_size": 12, "font_color": "#1F1F5C"})
    colours = {"High": "#B42318", "Medium": "#B54708", "Low": "#175CD3"}
    sev = {s: wb.add_format({"bold": True, "font_color": c, "valign": "top"}) for s, c in colours.items()}
    s = wb.add_worksheet("Summary")
    s.hide_gridlines(2)
    f = wb.add_worksheet("Flagged entries")
    cols = [("Power App ID", "ID", 12), ("Uploaded by", "Uploaded_By", 22), ("Uploader email", "Uploader_Email", 28),
            ("Company", "Service_Company", 16), ("Vendor", "VendorName", 26), ("PO number", "PONumber", 16), ("Currency", "Currency", 10),
            ("Payment amount", "Payment_Plan_Amount", 18), ("PO amount", "POAmount", 18), ("Due date", "Duedate", 11), ("Uploaded on", "Created", 11)]
    extra = [("Severity", 9), ("Rule", 34), ("Problem", 50), ("Evidence", 50), ("Suggested fix", 34)]
    headers = [c[0] for c in cols] + [e[0] for e in extra]
    for c, (name, w) in enumerate([(c[0], c[2]) for c in cols] + extra):
        f.write(0, c, name, head)
        f.set_column(c, c, w)
    data = []
    for row in report["rows"].values():
        for flag in row["flags"]:
            line = [row.get(key, "") or "" for _, key, _ in cols]
            for c in (1, 3, 6):                              # what the summary groups and filters by is never empty
                line[c] = str(line[c]).strip() or "(not given)"
            line[7], line[8] = _amount(line[7]), _amount(line[8])
            line += [flag["severity"], flag["title"] + (" (AI)" if flag["check"] == "ai" and "AI review" not in flag["title"] else ""), flag["problem"], flag["evidence"], flag["fix"]]
            data.append([excel_pivot.clean(v if v is not None else "") for v in line])
    for r, line in enumerate(data, start=1):
        for c, v in enumerate(line):
            if isinstance(v, float):
                f.write_number(r, c, v, money)
            elif v == "":
                f.write_blank(r, c, None, wrap)
            else:
                f.write_string(r, c, str(v), sev.get(v, wrap) if c == len(cols) else wrap)
    f.freeze_panes(1, 1)
    f.autofilter(0, 0, max(len(data), 1), len(headers) - 1)

    s.write(0, 0, "Cash flow projection check", title)
    s.write(1, 0, f"Report #{report.get('id', '')} · {report.get('period', '')} · run by {report.get('created_by', '')} at {report.get('created_at', '')}", soft)
    s.set_column(0, 0, 46)
    s.set_column(1, 4, 11)
    s.set_column(5, 5, 4)
    s.set_column(6, 6, 46)
    s.set_column(7, 10, 11)
    facts = [("Rows checked", report["rows_checked"], "#1F1F5C"), ("Rows flagged", report["rows_flagged"], "#1F1F5C"), ("Flags", report["flags"], "#1F1F5C")]
    s.write_rich_string(2, 0, *[x for name, n, c in facts + [(k, report["by_severity"].get(k, 0), c) for k, c in colours.items()]
                                for x in (wb.add_format({"bold": True, "font_color": c}), f"{n:,}", label, f" {name.lower() if name not in colours else name}     ")])
    pivots, top = [], 14
    if data:
        s.write(3, 0, "Click a button below to filter. Click + to open a line. Double-click any number to see its entries.", soft)
        for name, caption, inner, left in (("By rule", "Rule", "Uploaded by", 0), ("By person", "Uploaded by", "Rule", 6)):
            s.write(top - 1, left, name, bold)
            names, lines, totals = excel_pivot.grid(data, headers, caption, "Severity", ["High", "Medium", "Low"])
            s.write(top, left, "Flags", head)                # Excel draws these again when the file is opened for editing
            for c, v in enumerate(["Severity"] + [""] * len(names), start=left + 1):
                s.write(top, c, v, head)
            for c, v in enumerate([caption] + names + ["Grand Total"], start=left):
                s.write(top + 1, c, v, head if c == left else right)
            for i, (who, counts, total) in enumerate(lines, start=top + 2):
                s.write_string(i, left, str(who))
                for c, v in enumerate(counts + [total], start=left + 1):
                    if v:
                        s.write_number(i, c, v)
            for c, v in enumerate(["Grand Total"] + totals, start=left):
                s.write(top + 2 + len(lines), c, v, bold)
            pivots.append({"name": name, "caption": caption, "rows": [caption, inner], "count": "Power App ID", "value": "Flags", "at": (top, left)})
    else:
        s.write(4, 0, "Nothing was flagged.")
    k = wb.add_worksheet("Rules applied")
    for c, name in enumerate(("Rule", "Severity", "What it checks", "Flags", "Rows flagged")):
        k.write(0, c, name, head)
    hits, i = {(r["rule"], r["check"]): r for r in report["by_rule"]}, 1

    def found(rule, check=None):
        mine = [h for (a, b), h in hits.items() if a == rule and check in (None, b)]
        k.write(i, 3, sum(h["flags"] for h in mine), wrap)
        k.write(i, 4, sum(h["rows"] for h in mine), wrap)

    for rule in report["rules"]:
        k.write(i, 0, rule["name"], wrap)
        k.write(i, 1, rule["severity"], sev.get(rule["severity"]))
        k.write(i, 2, rule["summary"], wrap)
        if not rule.get("checks"):
            found(rule["id"])
        i += 1
        for chk in rule.get("checks") or []:
            k.write(i, 0, "   › " + chk["name"], wrap)
            k.write(i, 1, chk["severity"], sev.get(chk["severity"]))
            k.write(i, 2, chk["summary"], wrap)
            found(rule["id"], chk.get("id", ""))
            i += 1
    k.set_column(0, 0, 40)
    k.set_column(1, 1, 10)
    k.set_column(2, 2, 90)
    k.set_column(3, 4, 12)
    wb.close()
    if not pivots:
        return out.getvalue()
    return excel_pivot.add_pivots(out.getvalue(), sheet=1, source=2, source_name="Flagged entries", headers=headers, rows=data, pivots=pivots,
                                  col_field="Severity", col_order=["High", "Medium", "Low"], slicers=[
                                      {"field": "Severity", "box": (4, 92, 150, 160)}, {"field": "Currency", "box": (162, 92, 230, 160), "columns": 2},
                                      {"field": "Company", "box": (400, 92, 940, 160), "columns": 4}])


# ---------------------------------------------------------------- email

def _e(text) -> str:
    return html.escape(str(text if text is not None else ""))


def email_html(report: dict, scheduled_by: str, schedule_text: str, unsubscribe: str = "") -> str:
    base = web_auth.public_url()
    link = f"{base}/pr-check?report={report['id']}"
    colours = {"High": ("#B42318", "#FEF3F2"), "Medium": ("#B54708", "#FFFAEB"), "Low": ("#175CD3", "#EFF8FF")}
    tiles = "".join(f'<td style="padding:0 6px 0 0"><div style="background:{bg};border-radius:10px;padding:10px 14px;min-width:84px">'
                    f'<div style="font-size:22px;font-weight:700;color:{fg}">{report["by_severity"].get(s, 0)}</div>'
                    f'<div style="font-size:12px;color:{fg}">{s}</div></div></td>' for s, (fg, bg) in colours.items())
    groups = []
    for g in report["groups"][:12]:
        fg, bg = colours.get(g["severity"], ("#344054", "#F2F4F7"))
        who = f"{_e(g['uploader'])} · " if g.get("uploader") else (f"{_e(g['company'])} · " if g.get("company") else "")
        ids = ", ".join(g["rows"][:12]) + (f" and {len(g['rows']) - 12} more" if len(g["rows"]) > 12 else "")
        groups.append(f'<tr><td style="padding:10px 0;border-top:1px solid #EAECF0">'
                      f'<span style="background:{bg};color:{fg};font-size:11px;font-weight:700;border-radius:99px;padding:2px 8px">{g["severity"]}</span> '
                      f'<b style="color:#101828">{_e(g["title"])}</b><br><span style="color:#475467;font-size:13px">{who}{g["count"]} '
                      f'entr{"ies" if g["count"] != 1 else "y"}: {_e(ids)}</span><br>'
                      f'<span style="color:#667085;font-size:12.5px">{_e(g["items"][0]["problem"])}</span></td></tr>')
    more = len(report["groups"]) - 12
    body = "".join(groups) or '<tr><td style="padding:12px 0;color:#027A48">Nothing was flagged.</td></tr>'
    stop = (f' · <a href="{_e(unsubscribe)}" style="color:#667085">Stop receiving this report</a>' if unsubscribe else "")
    return f"""<!doctype html><html><body style="margin:0;background:#F4F4FB;font-family:Segoe UI,Arial,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="640" cellpadding="0" cellspacing="0" style="background:#FFFFFF;border-radius:16px;overflow:hidden;max-width:640px">
<tr><td style="background:linear-gradient(135deg,#3E3EA8,#5B5BD6);padding:22px 28px;color:#FFFFFF">
<div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;opacity:.85">VIRA · Cash flow projection check</div>
<div style="font-size:22px;font-weight:700;margin-top:4px">{report['rows_flagged']} of {report['rows_checked']} entries flagged</div>
<div style="font-size:13px;opacity:.9;margin-top:2px">{_e(report['period'])}</div></td></tr>
<tr><td style="padding:20px 28px 4px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>{tiles}</tr></table></td></tr>
<tr><td style="padding:12px 28px"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">{body}</table>
{f'<div style="color:#667085;font-size:13px;padding-top:8px">and {more} more group{"s" if more != 1 else ""} in the report.</div>' if more > 0 else ''}</td></tr>
<tr><td style="padding:8px 28px 24px"><a href="{_e(link)}" style="display:inline-block;background:#5B5BD6;color:#FFFFFF;text-decoration:none;font-weight:600;border-radius:10px;padding:10px 18px">Open the full report</a>
<a href="{_e(link)}&amp;excel=1" style="display:inline-block;color:#3E3EA8;text-decoration:none;font-weight:600;padding:10px 14px">Excel</a></td></tr>
<tr><td style="padding:14px 28px 22px;border-top:1px solid #EAECF0;font-size:12px;color:#667085;line-height:1.6">
Scheduled by {_e(scheduled_by)} · {_e(schedule_text)}{stop}<br>Flags are for review only: nothing was changed in the list.</td></tr>
</table></td></tr></table></body></html>"""


async def send_mail(sender: str, to: list, subject: str, body: str) -> None:
    token = await _graph_token()
    message = {"subject": subject, "body": {"contentType": "HTML", "content": body},
               "toRecipients": [{"emailAddress": {"address": a}} for a in to]}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=30)) as http:
        async with http.post(f"{GRAPH}/users/{sender}/sendMail", json={"message": message, "saveToSentItems": True},
                             headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status not in (200, 202):
                data = await resp.json(content_type=None)
                raise RuntimeError(((data or {}).get("error") or {}).get("message") or f"HTTP {resp.status}")


def _unsubscribe_link(schedule_id: int, email: str) -> str:
    token = web_auth.sign({"pc_unsub": schedule_id, "email": email.lower(), "exp": time.time() + 400 * 86400})
    return f"{web_auth.public_url()}/pr-check/unsubscribe?t={token}"


# ---------------------------------------------------------------- schedules

async def oid_of(email: str) -> str:
    token = await _graph_token()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=15)) as http:
        async with http.get(f"{GRAPH}/users/{email}?$select=id", headers={"Authorization": f"Bearer {token}"}) as resp:
            if resp.status != 200:
                return ""
            return ((await resp.json()) or {}).get("id", "").lower()


async def check_copies(copies: list) -> tuple:
    """(copies kept, problems): each person copied must be in the directory and have the PR checks permission."""
    kept, problems = [], []
    for c in copies[:20]:
        email = (c.get("email") or "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            problems.append(f"'{c.get('name') or email}' has no valid email address")
            continue
        oid = await oid_of(email)
        if not oid:
            problems.append(f"{email} isn't in the company directory")
        elif not await access_module.can(oid, MODULE):
            problems.append(f"{c.get('name') or email} doesn't have the cash flow projection checks permission, so they can't be copied")
        elif (state := await list_access(oid)) != "ok":
            who = c.get("name") or email
            problems.append({"not_connected": f"{who} hasn't connected SharePoint to VIRA, so VIRA can't confirm they can see the PR projections list",
                             "no_access": f"{who} doesn't have access to the PR projections list"}.get(state, f"VIRA couldn't check {who}'s access to the list right now"))
        else:
            kept.append({"name": (c.get("name") or "").strip()[:120], "email": email})
    return list({c["email"]: c for c in kept}.values()), problems


def clean_schedule(body: dict) -> tuple:
    freq = body.get("frequency") if body.get("frequency") in FREQUENCIES else None
    if not freq:
        return None, "Choose daily, weekly or monthly."
    at = str(body.get("time") or "08:00").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", at):
        return None, "Give the time as HH:MM (24-hour, Lagos time)."
    weekday = int(body.get("weekday") or 0) % 7
    monthday = int(body.get("monthday") or 1)
    if not 1 <= monthday <= 28 and monthday != 31:
        return None, "Choose a day of the month from 1 to 28, or the last day."
    period = body.get("period") if body.get("period") in PERIODS else "since_last_run"
    filters = {k: re.sub(r"\s+", " ", str(body.get(k) or "")).strip()[:120] for k in ("uploader", "company")}
    return {"frequency": freq, "time": at, "weekday": weekday, "monthday": monthday, "period": period, "filters": filters,
            "only_if_flagged": body.get("only_if_flagged", True) is not False, "use_ai": True}, ""


def _schedule_out(r: dict) -> dict:
    s = {"id": r["ScheduleId"], "owner": r["OwnerEmail"], "owner_name": r["OwnerName"], "frequency": r["Frequency"], "time": r["TimeLocal"],
         "weekday": r["Weekday"], "monthday": r["Monthday"], "period": r["Period"], "filters": json.loads(r["Filters"] or "{}"),
         "copies": json.loads(r["Copies"] or "[]"), "only_if_flagged": bool(r["OnlyIfFlagged"]), "use_ai": bool(r["UseAi"]),
         "paused": bool(r["Paused"]), "last_report": r["LastReportId"], "last_result": r["LastResult"] or ""}
    for k, col in (("next_run", "NextRun"), ("last_run", "LastRun")):
        s[k] = r[col].replace(tzinfo=timezone.utc).astimezone(pc.LAGOS).strftime("%d/%m/%Y %H:%M") if r[col] else ""
    s["text"] = pc.schedule_text(s)
    return s


def schedules_of(email: str) -> list:
    _ensure_tables()
    return [_schedule_out(r) for r in _db("SELECT * FROM dbo.PrCheckSchedules WHERE OwnerEmail = ? ORDER BY ScheduleId", (email,), fetch=True)]


def save_schedule(user: dict, s: dict, copies: list, schedule_id: int = None) -> dict:
    _ensure_tables()
    nxt = pc.next_run(s["frequency"], s["time"], s["weekday"], s["monthday"], datetime.now(timezone.utc)).replace(tzinfo=None)
    values = (s["frequency"], s["time"], s["weekday"], s["monthday"], s["period"], json.dumps(s["filters"]), json.dumps(copies),
              s["only_if_flagged"], s["use_ai"], nxt)
    if schedule_id:
        _db("""UPDATE dbo.PrCheckSchedules SET Frequency = ?, TimeLocal = ?, Weekday = ?, Monthday = ?, Period = ?, Filters = ?,
               Copies = ?, OnlyIfFlagged = ?, UseAi = ?, NextRun = ? WHERE ScheduleId = ? AND OwnerEmail = ?""",
            values + (schedule_id, user["email"]))
    else:
        row = _db("""INSERT INTO dbo.PrCheckSchedules (Frequency, TimeLocal, Weekday, Monthday, Period, Filters, Copies, OnlyIfFlagged,
                     UseAi, NextRun, OwnerEmail, OwnerName, OwnerOid) OUTPUT inserted.ScheduleId VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                  values + (user["email"], user.get("name"), user.get("oid")), fetch=True)
        schedule_id = row[0]["ScheduleId"]
    row = _db("SELECT * FROM dbo.PrCheckSchedules WHERE ScheduleId = ?", (schedule_id,), fetch=True)
    return _schedule_out(row[0]) if row else None


async def run_schedule(row: dict) -> str:
    """Run one due schedule: check, then email the owner and the people copied. Returns what happened."""
    s = _schedule_out(row)
    owner = {"email": row["OwnerEmail"], "name": row["OwnerName"] or row["OwnerEmail"], "oid": row["OwnerOid"]}
    if row["OwnerOid"] and not await access_module.can(row["OwnerOid"], MODULE):
        return "Not run: the owner no longer has the cash flow projection checks permission."
    state = await list_access(row["OwnerOid"])
    if state in ("not_connected", "no_access"):
        return ("Not run: you have no access to the PR projections list." if state == "no_access" else
                "Not run: VIRA couldn't confirm your access to the PR projections list. Connect SharePoint on this page.")
    since = row["LastRun"].replace(tzinfo=timezone.utc).astimezone(pc.LAGOS).date() if row["LastRun"] else None
    period = s["period"]
    if period == "since_last_run" and not since:
        period = {"daily": "today", "weekly": "last_7_days", "monthly": "last_30_days"}[s["frequency"]]
    report = await run_check(owner, period=period, since=since, uploader=s["filters"].get("uploader", ""),
                             company=s["filters"].get("company", ""), schedule_id=row["ScheduleId"])
    if s["only_if_flagged"] and not report["rows_flagged"]:
        return f"Nothing flagged in {report['rows_checked']} entries, so no email (report #{report['id']})."
    sender = os.getenv("REPORT_SENDER_EMAIL") or owner["email"]
    subject = f"Cash flow projection check: {report['rows_flagged']} of {report['rows_checked']} entries flagged ({report['period']})"
    await send_mail(sender, [owner["email"]], subject, email_html(report, owner["name"], s["text"]))
    sent = 1
    for c in s["copies"]:
        oid = await oid_of(c["email"])
        if not oid or not await access_module.can(oid, MODULE) or await list_access(oid) != "ok":
            continue                                      # lost the permission or their access to the list since being copied
        await send_mail(sender, [c["email"]], subject, email_html(report, owner["name"], s["text"], _unsubscribe_link(row["ScheduleId"], c["email"])))
        sent += 1
    return f"Report #{report['id']} sent to {sent} {'person' if sent == 1 else 'people'}."


async def scheduler_loop():
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(_ensure_tables)
            due = await asyncio.to_thread(_db, """SELECT TOP 10 * FROM dbo.PrCheckSchedules
                                                  WHERE Paused = 0 AND NextRun IS NOT NULL AND NextRun <= GETUTCDATE() ORDER BY NextRun""", (), True)
            for row in due:
                nxt = pc.next_run(row["Frequency"], row["TimeLocal"], row["Weekday"] or 0, row["Monthday"] or 1,
                                  datetime.now(timezone.utc)).replace(tzinfo=None)
                claimed = await asyncio.to_thread(_db, """UPDATE dbo.PrCheckSchedules SET NextRun = ? OUTPUT inserted.ScheduleId
                                                          WHERE ScheduleId = ? AND NextRun = ?""", (nxt, row["ScheduleId"], row["NextRun"]), True)
                if not claimed:                         # another VIRA server took it
                    continue
                started = datetime.now(timezone.utc).replace(tzinfo=None)
                try:
                    result = await run_schedule(row)
                except Exception as ex:
                    result = f"Failed: {type(ex).__name__}: {ex}"[:400]
                print(f"[PR check] Schedule {row['ScheduleId']} ({row['OwnerEmail']}): {result}")
                report = re.search(r"#(\d+)", result)
                await asyncio.to_thread(_db, """UPDATE dbo.PrCheckSchedules SET LastRun = ?, LastResult = ?,
                                                LastReportId = COALESCE(?, LastReportId) WHERE ScheduleId = ?""",
                                        (started, result[:400], int(report.group(1)) if report else None, row["ScheduleId"]))
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            print(f"[PR check] Scheduler: {type(ex).__name__}: {ex}")
        await asyncio.sleep(POLL_SECONDS)


# ---------------------------------------------------------------- web: helpers

def _json_error(status, text, **extra):
    return web.json_response({"error": text, **extra}, status=status)


async def _user(request, module: str = MODULE) -> dict:
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    oid = user["oid"].lower()
    if not await access_module.can(oid, module):
        what = "change the cash flow check rules" if module == RULES_MODULE else "use cash flow projection checks"
        raise web.HTTPForbidden(text=json.dumps({"error": f"You don't have permission to {what}."}), content_type="application/json")
    if request.method != "GET":
        import webchat_module
        if not webchat_module._same_origin(request):
            raise web.HTTPForbidden()
    email = (user.get("email") or "").lower()
    try:
        email = ((await access_module.profile(oid)).get("email") or email).lower()
    except Exception:
        pass
    return {**user, "oid": oid, "email": email}


async def _audit(user: dict, action: str, detail: str) -> None:
    try:
        await asyncio.to_thread(access_module._audit, user.get("email") or user.get("oid"), action, detail)
    except Exception as ex:
        print(f"[PR check] Could not audit {action}: {ex}")


async def _body(request) -> dict:
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Send JSON."}), content_type="application/json")
    return body


# ---------------------------------------------------------------- web: pages and API

async def page(request):
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await access_module.check((user.get("oid") or "").lower(), MODULE, "web page", "/pr-check", user.get("name")):
        return access_module.forbidden_response(MODULE)
    if request.query.get("excel") and request.query.get("report", "").isdigit():
        return await _excel_response(int(request.query["report"]))
    return web.Response(text=access_module._template("pr_check.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


def _fields() -> list:
    kinds = {k: ("number" if k in pc.NUMBER_FIELDS else "date" if k in pc.DATE_FIELDS else "text") for k, _ in pc.COLUMNS}
    return [{"key": k, "label": label, "kind": kinds[k]} for k, label in pc.COLUMNS if k != "ID"]


async def api_state(request):
    user = await _user(request)
    can_edit = await access_module.can(user["oid"], RULES_MODULE)
    admin = await access_module.can(user["oid"], "admin")
    book, stats, conf, now = await asyncio.gather(asyncio.to_thread(rules), asyncio.to_thread(rule_stats), asyncio.to_thread(settings),
                                                  asyncio.to_thread(base_rule))

    def reports():
        return [{"id": r["ReportId"], "by": r["CreatedByName"] or r["CreatedBy"], "at": r["CreatedDate"].strftime("%d/%m/%Y %H:%M"),
                 "source": r["Source"], "period": r["Period"], "rows": r["RowsChecked"], "flagged": r["RowsFlagged"], "flags": r["Flags"],
                 "scheduled": bool(r["ScheduleId"])}
                for r in _db("""SELECT TOP 60 ReportId, CreatedBy, CreatedByName, CreatedDate, Source, Period, ScheduleId, RowsChecked,
                                RowsFlagged, Flags FROM dbo.PrCheckReports ORDER BY ReportId DESC""", fetch=True)]
    base = {"id": pc.BASE_ID, "name": pc.BASE_NAME, "description": pc.BASE_DESCRIPTION, "locked": True, "enabled": True, "severity": "High",
            "checks": [{**c, "stats": stats.get(f"base:{c['id']}", {})} for c in pc.base_checks(now)],
            "tolerance": now["tolerance"], **{k: now[k] for k in pc.BASE_WORDS}, "version": _base_version(now),
            "edit": "save" if admin else "request" if can_edit else "",
            "requests": await asyncio.to_thread(base_requests, user["oid"], admin, now)}
    return web.json_response({
        "me": {"name": user.get("name"), "email": user["email"]}, "can_edit": can_edit, "list_url": LIST_URL,
        "base": base, "rules": [{**r, "summary": pc.summary(r), "stats": stats.get(r["id"], {})} for r in book],
        "settings": conf, "groupings": pc.GROUPINGS, "fields": _fields(), "check_types": pc.CHECK_TYPES, "ops": pc.OPS,
        "when_ops": pc.WHEN_OPS, "severities": pc.SEVERITIES, "reports": await asyncio.to_thread(reports),
        "schedules": await asyncio.to_thread(schedules_of, user["email"]), "sender": os.getenv("REPORT_SENDER_EMAIL") or "",
        "ai": __import__("claude_ai").available(), "list_access": await list_access(user["oid"]),
        "connect_url": CONNECT_PATH, "no_access_text": NO_ACCESS})


async def api_run(request):
    user = await _user(request)
    body = await _body(request)
    try:
        report = await run_check(user, period=str(body.get("period") or "last_7_days"), start=str(body.get("start") or ""),
                                 end=str(body.get("end") or ""), uploader=str(body.get("uploader") or "")[:120],
                                 company=str(body.get("company") or "")[:120])
    except ValueError as ex:
        return _json_error(400, str(ex))
    except ListAccessError as ex:
        return _json_error(403, str(ex), list_access=ex.code, connect_url=CONNECT_PATH)
    except Exception as ex:
        print(f"[PR check] Check failed: {type(ex).__name__}: {ex}")
        return _json_error(502, f"The check couldn't read the list: {ex}")
    await _audit(user, "prcheck.run", f"report {report['id']}: {report['period']}")
    return web.json_response(report)


async def api_choices(request):
    """Uploaders and companies for the filters: from the list (the dates chosen) or, posted, from an export file."""
    user = await _user(request)
    try:
        if request.method == "POST":
            name, data, opts = await _read_upload(request)
            if data is None:
                return _json_error(400, "Choose a file.")
            data = await _unlocked(user, name, data, opts.get("password"))
            if isinstance(data, web.Response):
                return data
            raw = await asyncio.to_thread(read_file, name, data)
        else:
            today = datetime.now(pc.LAGOS).date()
            q = request.query
            first, last, _ = pc.period_range(q.get("period") or "last_7_days", today, None, q.get("start") or "", q.get("end") or "")
            if (last - first).days > 92:
                return _json_error(400, "Choose at most three months.")
            raw, _ = await read_list(user["oid"], first, last)
    except ListAccessError as ex:
        return _json_error(403, str(ex), list_access=ex.code, connect_url=CONNECT_PATH)
    except (ValueError, zipfile.BadZipFile, KeyError, ElementTree.ParseError) as ex:
        return _json_error(400, str(ex) if isinstance(ex, ValueError) else "VIRA couldn't read that file. Upload the export as CSV or Excel.")
    except Exception as ex:
        return _json_error(502, f"Couldn't read the list: {ex}")
    return web.json_response(await asyncio.to_thread(choices, raw))


async def _read_upload(request) -> tuple:
    """(name, bytes or None, other fields) from the page's form. Raises 400 for a file over 25 MB."""
    reader = await request.multipart()
    name, data, opts = "", None, {}
    async for part in reader:
        if part.name == "file":
            name = (part.filename or "export.csv")[:200]
            data = await part.read(decode=False)
            if len(data) > 25 * 1024 * 1024:
                raise web.HTTPBadRequest(text=json.dumps({"error": "The file is over 25 MB."}), content_type="application/json")
        else:
            opts[part.name] = (await part.text())[:256 if part.name == "password" else 120]
    return name, (bytes(data) if data is not None else None), opts


async def _unlocked(user, name, data, password):
    """A password-protected Excel export, opened with the password from the page (never kept): its bytes, or the
    answer for the page (asking for the password)."""
    import file_unlock
    try:
        opened, _ = await asyncio.to_thread(file_unlock.check_upload, user["oid"], name, data, password)
        return opened
    except file_unlock.NeedsPassword as ex:
        return web.json_response(ex.as_json(), status=429 if ex.blocked else 200)
    except file_unlock.CantUnlock as ex:
        return _json_error(400, str(ex))


async def api_upload(request):
    user = await _user(request)
    name, data, opts = await _read_upload(request)
    if data is None:
        return _json_error(400, "Choose a file.")
    data = await _unlocked(user, name, data, opts.get("password"))
    if isinstance(data, web.Response):
        return data
    try:
        report = await run_check(user, file_name=name, file_data=data, uploader=opts.get("uploader", ""),
                                 company=opts.get("company", ""))
    except (ValueError, zipfile.BadZipFile, KeyError, ElementTree.ParseError) as ex:
        return _json_error(400, str(ex) if isinstance(ex, ValueError) else "VIRA couldn't read that file. Upload the export as CSV or Excel.")
    await _audit(user, "prcheck.run", f"report {report['id']}: {name}")
    return web.json_response(report)


async def api_report(request):
    await _user(request)
    report = await asyncio.to_thread(load_report, int(request.match_info["id"]))
    return web.json_response(report) if report else _json_error(404, "No such report.")


async def _excel_response(report_id: int):
    report = await asyncio.to_thread(load_report, report_id)
    if not report:
        return _json_error(404, "No such report.")
    data = await asyncio.to_thread(excel, report)
    return web.Response(body=data, headers={
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "Content-Disposition": f'attachment; filename="Cash flow projection check {report_id}.xlsx"', "Cache-Control": "no-store"})


async def api_excel(request):
    await _user(request)
    return await _excel_response(int(request.match_info["id"]))


# -- the rule book

async def _validated(body: dict, rule_id: int = None) -> tuple:
    rule, error = pc.clean_rule(body.get("rule") or {})
    if error:
        return None, error, [], []
    rule["id"] = f"r{rule_id}" if rule_id else "new"
    others = await asyncio.to_thread(rules)
    if any(o["name"].lower() == rule["name"].lower() and o["id"] != rule["id"] for o in others) or rule["name"].lower() == pc.BASE_NAME.lower():
        return None, "Another rule already has that name.", [], []
    bad, warn = pc.conflicts(rule, others, await asyncio.to_thread(base_rule))
    return rule, "", bad, warn


_reviews = {}                       # what the AI said about a rule, so asking again about the same text costs nothing
_passed = {}                        # rules reviewed with nothing left to ask, whatever they are named: these can be saved
ASK_ROUNDS = 2                      # times the review may come back with questions about one rule, so it always ends
UNCHECKED = {"rule": "", "name": "AI check", "text": "VIRA couldn't compare the meaning of this rule with the others just now, only its fields. Save anyway, or try again in a moment."}


def _review_key(rule: dict, others: list, answers: list) -> str:
    book = sorted(pc.summary(o) for o in others if o.get("enabled") and o["id"] != rule["id"]) + [_base_seen]
    mine = [rule["id"], rule["name"], rule.get("description"), rule["check"], rule.get("when"), rule.get("scope")]
    return json.dumps([mine, answers, book], sort_keys=True, default=str)


def _drafted(body: dict) -> dict:
    """A rule still being written has no name yet: the review gives it one."""
    rule = body.get("rule") if isinstance(body.get("rule"), dict) else {}
    return {**body, "rule": {**rule, "name": str(rule.get("name") or "").strip() or pc.UNNAMED}}


def _pass_key(rule: dict, others: list) -> str:
    return _review_key({**rule, "name": ""}, others, [])


async def _review(rule: dict, others: list, answers: list = (), rounds: int = 0) -> dict:
    """The AI's look at a rule before it is saved: wording, questions when it is vague, conflicts in meaning. None when Claude
    can't be reached."""
    import claude_ai
    answers = list(answers)
    may_ask = rounds < ASK_ROUNDS
    key = _review_key(rule, others, [answers, may_ask])
    if key in _reviews:
        return _reviews[key]
    if not claude_ai.available():
        return None
    for _ in range(2):
        try:
            reply = await claude_ai.ask([pc.review_prompt(rule, others, answers, may_ask, await asyncio.to_thread(base_rule))], json_out=True, model=AI_MODEL, max_tokens=2000)
            out = pc.review_result(rule, others, json.loads(re.search(r"\{.*\}", reply or "", re.S).group(0)))
            if not may_ask:
                out["questions"] = []
            break
        except Exception as ex:
            print(f"[PR check] Rule review failed: {type(ex).__name__}: {ex}")
    else:
        return None
    if len(_reviews) > 200:
        _reviews.clear()
        _passed.clear()
    _reviews[key] = out
    if not out["questions"]:                              # the tidied text can be saved, and the person's own unless it took answers to clear up
        for r in [out["rule"]] + ([] if answers or not may_ask else [rule]):
            _passed[_pass_key(r, others)] = out
    return out


async def api_rule_review(request):
    """Before saving: {"rule" named and with its wording tidied, "changed", "questions", "conflicts", "warnings", "flags", "ignores"}."""
    await _user(request, RULES_MODULE)
    body = _drafted(await _body(request))
    rule_id = int(body["id"][1:]) if re.fullmatch(r"r\d+", str(body.get("id") or "")) else None
    rule, error, bad, warn = await _validated(body, rule_id)
    if error:
        return _json_error(400, error)
    out = {"rule": rule, "questions": [], "conflicts": bad, "warnings": warn}
    if not bad:
        answers = [{"question": str(a.get("question") or "")[:300], "answer": str(a.get("answer") or "").strip()[:300]}
                   for a in (body.get("answers") or [])[:3 * ASK_ROUNDS] if isinstance(a, dict) and str(a.get("answer") or "").strip()]
        book = await asyncio.to_thread(rules)
        rounds = int(body["round"]) if str(body.get("round") or "").isdigit() else 0
        seen = await _review(rule, book, answers, rounds)
        if seen is None:
            out["warnings"] = warn + [UNCHECKED]
        else:
            tidy, problem = pc.clean_rule(seen["rule"])
            out = {**seen, "rule": rule if problem else {**tidy, "id": rule["id"]}, "warnings": warn + seen["warnings"]}
        named = out["rule"]["name"] if out["rule"]["name"] != pc.UNNAMED else pc.summary(rule).removeprefix("AI review: ")[:80].strip()
        taken = {o["name"].lower() for o in book if o["id"] != rule["id"]} | {pc.BASE_NAME.lower()}
        name, n = named, 2
        while name.lower() in taken:
            name, n = f"{named[:112]} ({n})", n + 1
        out["rule"] = {**out["rule"], "name": name}
    new = out["rule"]
    out["changed"] = [k for k, a, b in (("name", rule["name"], new["name"]), ("description", rule.get("description"), new.get("description")),
                                        ("instruction", rule["check"].get("instruction"), new["check"].get("instruction"))) if (a or "") != (b or "")]
    out["summary"] = pc.summary(new)
    return web.json_response(out)


async def api_rule_check(request):
    await _user(request, RULES_MODULE)
    body = _drafted(await _body(request))
    rule, error, bad, warn = await _validated(body, int(body["id"][1:]) if str(body.get("id") or "").startswith("r") else None)
    if error:
        return _json_error(400, error)
    return web.json_response({"rule": rule, "summary": pc.summary(rule), "conflicts": bad, "warnings": warn})


def _last_ai(rule_id: str, book: list) -> bool:
    """Whether this is the only AI rule switched on: the AI review always runs, so it has to stay."""
    on = [r["id"] for r in book if r["check"]["type"] == "ai" and r.get("enabled")]
    return on == [rule_id]


ALWAYS_AI = "The AI review is always part of every check, so at least one AI rule must stay switched on. Change its instruction instead."


async def _save_rule(request, rule_id: int = None):
    user = await _user(request, RULES_MODULE)
    body = await _body(request)
    rule, error, bad, warn = await _validated(body, rule_id)
    if error:
        return _json_error(400, error)
    if bad:
        return _json_error(409, "This rule conflicts with the rule book. Fix it before saving.", conflicts=bad, warnings=warn)
    book = await asyncio.to_thread(rules)
    seen = _passed.get(_pass_key(rule, book)) or await _review(rule, book)       # no rule gets in without its review
    if seen and seen["questions"]:
        return _json_error(409, "Answer VIRA's questions before saving this rule.", conflicts=[], warnings=[], questions=seen["questions"])
    if seen and seen["conflicts"]:
        return _json_error(409, "This rule conflicts with the rule book. Fix it before saving.", conflicts=seen["conflicts"], warnings=warn)
    warn = warn + (seen["warnings"] if seen else [UNCHECKED])
    if rule_id and rule["check"]["type"] != "ai" and _last_ai(f"r{rule_id}", await asyncio.to_thread(rules)):
        return _json_error(400, ALWAYS_AI)
    if warn and not body.get("confirm"):
        return _json_error(409, "Check the warnings, then save anyway.", conflicts=[], warnings=warn, confirm=True)
    owner = str(body.get("owner") or "").strip()[:200] or user.get("name") or user["email"]
    stored = {k: rule[k] for k in ("name", "description", "severity", "scope", "when", "check")}

    def save():
        _ensure_tables()
        if rule_id:
            old = _db("SELECT Definition, Enabled FROM dbo.PrCheckRules WHERE RuleId = ? AND Deleted = 0", (rule_id,), fetch=True)
            if not old:
                return None
            _db("""UPDATE dbo.PrCheckRules SET Name = ?, Definition = ?, Enabled = ?, Owner = ?, UpdatedBy = ?, UpdatedDate = GETDATE()
                   WHERE RuleId = ?""", (rule["name"], json.dumps(stored), rule["enabled"], owner, user["email"], rule_id))
            _history(rule_id, "changed", json.loads(old[0]["Definition"]), stored, user["email"])
            return rule_id
        row = _db("""INSERT INTO dbo.PrCheckRules (Name, Definition, Enabled, Owner, CreatedBy, UpdatedBy) OUTPUT inserted.RuleId
                     VALUES (?, ?, ?, ?, ?, ?)""", (rule["name"], json.dumps(stored), rule["enabled"], owner, user["email"], user["email"]), fetch=True)
        _history(row[0]["RuleId"], "added", None, stored, user["email"])
        return row[0]["RuleId"]
    saved = await asyncio.to_thread(save)
    if not saved:
        return _json_error(404, "No such rule.")
    await _audit(user, "prcheck.rule." + ("changed" if rule_id else "added"), rule["name"])
    return await api_state(request)


async def api_rule_add(request):
    return await _save_rule(request)


async def api_rule_update(request):
    return await _save_rule(request, _rule_id(request.match_info["id"]))


async def api_rule_toggle(request):
    user = await _user(request, RULES_MODULE)
    rule_id = _rule_id(request.match_info["id"])
    body = await _body(request)
    on = body.get("enabled") is True
    current = next((r for r in await asyncio.to_thread(rules) if r["id"] == f"r{rule_id}"), None)
    if not current:
        return _json_error(404, "No such rule.")
    if not on and _last_ai(current["id"], await asyncio.to_thread(rules)):
        return _json_error(400, ALWAYS_AI)
    if on:                                       # switching a rule back on can conflict with rules added since
        book = await asyncio.to_thread(rules)
        bad, warn = pc.conflicts({**current, "enabled": True}, book, await asyncio.to_thread(base_rule))
        if not bad and (seen := await _review(current, book)):
            bad = seen["conflicts"]
        if bad:
            return _json_error(409, "Switching this rule on would conflict with the rule book.", conflicts=bad, warnings=warn)

    def save():
        _db("UPDATE dbo.PrCheckRules SET Enabled = ?, UpdatedBy = ?, UpdatedDate = GETDATE() WHERE RuleId = ?", (on, user["email"], rule_id))
        _history(rule_id, "switched on" if on else "switched off", None, None, user["email"])
    await asyncio.to_thread(save)
    await _audit(user, "prcheck.rule." + ("on" if on else "off"), current["name"])
    return await api_state(request)


async def api_rule_delete(request):
    user = await _user(request, RULES_MODULE)
    rule_id = _rule_id(request.match_info["id"])
    current = next((r for r in await asyncio.to_thread(rules) if r["id"] == f"r{rule_id}"), None)
    if not current:
        return _json_error(404, "No such rule.")
    if _last_ai(current["id"], await asyncio.to_thread(rules)):
        return _json_error(400, ALWAYS_AI)

    def save():
        _db("UPDATE dbo.PrCheckRules SET Deleted = 1, Enabled = 0, UpdatedBy = ?, UpdatedDate = GETDATE() WHERE RuleId = ?", (user["email"], rule_id))
        _history(rule_id, "removed", {k: current[k] for k in ("name", "check")}, None, user["email"])
    await asyncio.to_thread(save)
    await _audit(user, "prcheck.rule.removed", current["name"])
    return await api_state(request)


async def api_rule_history(request):
    await _user(request)
    key = request.match_info["id"]

    def load():
        _ensure_tables()
        if key == "all":
            rows = _db("""SELECT TOP 200 h.*, r.Name FROM dbo.PrCheckRuleHistory h LEFT JOIN dbo.PrCheckRules r ON r.RuleId = h.RuleId
                          ORDER BY h.Id DESC""", fetch=True)
        else:
            rows = _db("""SELECT TOP 100 h.*, r.Name FROM dbo.PrCheckRuleHistory h LEFT JOIN dbo.PrCheckRules r ON r.RuleId = h.RuleId
                          WHERE h.RuleId = ? ORDER BY h.Id DESC""", (_rule_id(key),), fetch=True)
        out = []
        for r in rows:
            def text(v):
                if not v:
                    return ""
                d = json.loads(v)
                return pc.summary({**d, "scope": d.get("scope") or {"companies": []}}) if "check" in d and "name" in d and "severity" in d else \
                    ", ".join(f"{k}: {v}" for k, v in d.items())
            out.append({"rule": f"r{r['RuleId']}" if r["RuleId"] else "", "name": r["Name"] or ("" if r["RuleId"] else "Base rule" if r["Action"].startswith("base rule") else "Report settings"),
                        "action": r["Action"], "before": text(r["Before"]), "after": text(r["After"]), "by": r["ByEmail"],
                        "at": r["At"].strftime("%d/%m/%Y %H:%M")})
        return out
    return web.json_response({"history": await asyncio.to_thread(load)})


async def api_rule_test(request):
    """Try a rule on the last 7 days of uploads before saving it."""
    user = await _user(request, RULES_MODULE)
    body = _drafted(await _body(request))
    rule, error = pc.clean_rule(body.get("rule") or {})
    if error:
        return _json_error(400, error)
    rule.update(id="test", enabled=True)
    today = datetime.now(pc.LAGOS).date()
    try:
        raw, _ = await read_list(user["oid"], today - timedelta(days=6), today)
    except ListAccessError as ex:
        return _json_error(403, str(ex), list_access=ex.code, connect_url=CONNECT_PATH)
    except Exception as ex:
        return _json_error(502, f"Couldn't read the list: {ex}")
    rows = [pc.clean_row(r) for r in raw]
    hits = []
    if rule["check"]["type"] == "ai":                     # the newest entries it applies to: enough to see how it behaves
        rows = [r for r in rows if pc._applies(rule, r)][:AI_TRY_ROWS]
        hits, failed = await _ai_review(rule, rows)
        if failed:
            return _json_error(502, "The AI couldn't be reached to try this rule. Please try again in a moment.")
    for row in rows if rule["check"]["type"] != "ai" else []:
        if pc._applies(rule, row):
            hits += pc._check(rule, row)
    return web.json_response({"rows": len(rows), "flagged": len({h["row"] for h in hits}), "newest": rule["check"]["type"] == "ai",
                              "examples": [{"row": h["row"], "problem": h["problem"]} for h in hits[:8]]})


# -- the base rule: administrators change it, anyone else who may edit rules asks for the change

def _base_version(base: dict) -> str:
    return hashlib.sha1(json.dumps(base, sort_keys=True).encode()).hexdigest()[:12]


def base_requests(oid: str, admin: bool, now: dict) -> list:
    """Changes to the base rule still waiting (all of them for an administrator, else the person's own), and the person's own
    ones decided in the last 7 days."""
    _ensure_tables()
    rows = _db("""SELECT * FROM dbo.PrCheckBaseRequests WHERE (Status = 'pending' AND (? = 1 OR ByOid = ?))
                  OR (ByOid = ? AND Status IN ('approved', 'rejected') AND DecidedDate >= DATEADD(day, -7, GETDATE())) ORDER BY RequestId DESC""",
               (1 if admin else 0, oid, oid), fetch=True)
    out = []
    for r in rows:
        changes = json.loads(r["Changes"])
        if r["Status"] == "pending":                       # against the base rule as it is now, which may have changed since
            new, error = pc.clean_base(json.loads(r["Patch"]), now)
            changes = pc.base_diff(now, new) if not error else changes
        out.append({"id": r["RequestId"], "by": r["ByName"] or r["ByEmail"] or "", "mine": r["ByOid"] == oid, "status": r["Status"],
                    "at": r["CreatedDate"].strftime("%d/%m/%Y %H:%M"), "reason": r["Reason"], "changes": changes,
                    "decided_by": r["DecidedBy"] or "", "note": r["Note"] or ""})
    return out


def _store_base(old: dict, new: dict, action: str, by: str, asked_by: str = "") -> None:
    value = json.dumps(new)
    _db("""MERGE dbo.PrCheckSettings AS t USING (SELECT 'base' AS Name) AS s ON t.Name = s.Name
           WHEN MATCHED THEN UPDATE SET Value = ?, UpdatedBy = ?, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (Name, Value, UpdatedBy) VALUES ('base', ?, ?);""", (value, by, value, by))
    changes = pc.base_diff(old, new)
    _history(None, action, {c["what"]: c["from"] for c in changes},
             {**{c["what"]: c["to"] for c in changes}, **({"asked by": asked_by} if asked_by else {})}, by)


def _words_of(changes: list) -> str:
    return "\n".join(f"- {c['what']}: {c['from']} → {c['to']}" for c in changes)


BASE_MOVED = "The base rule was changed by someone else in the meantime. The page now shows it as it is: look again before you go on."


async def api_base_save(request):
    """An administrator's change is saved; anyone else's becomes a request that an administrator decides."""
    user = await _user(request, RULES_MODULE)
    body = await _body(request)
    admin = await access_module.can(user["oid"], "admin")
    old = await asyncio.to_thread(base_rule)
    if body.get("version") != _base_version(old):
        return _json_error(409, BASE_MOVED, moved=True)
    new, error = pc.clean_base(body.get("base"), old)
    if error:
        return _json_error(400, error)
    changes = pc.base_diff(old, new)
    if not changes:
        return _json_error(400, "Nothing has changed.")
    clash = pc.base_change_conflicts(old, new, await asyncio.to_thread(rules))
    if clash:
        return _json_error(409, "This change would contradict rules that are switched on. Change or switch off those rules first.", conflicts=clash)
    if admin:
        await asyncio.to_thread(_store_base, old, new, "base rule changed", user["email"])
        await _audit(user, "prcheck.base.changed", _words_of(changes))
        return await api_state(request)
    reason = str(body.get("reason") or "").strip()[:500]
    if len(reason) < 5:
        return _json_error(400, "Tell the administrator briefly why the base rule should change.")

    def ask():                                             # a new request takes the place of the person's one still waiting
        _db("UPDATE dbo.PrCheckBaseRequests SET Status = 'withdrawn', DecidedDate = GETDATE() WHERE ByOid = ? AND Status = 'pending'", (user["oid"],))
        _db("INSERT INTO dbo.PrCheckBaseRequests (ByOid, ByEmail, ByName, Patch, Changes, Reason) VALUES (?, ?, ?, ?, ?, ?)",
            (user["oid"], user["email"], user.get("name"), json.dumps(pc.base_patch(old, new)), json.dumps(changes), reason))
        return access_module._admin_emails()
    admins = await asyncio.to_thread(ask)
    await _audit(user, "prcheck.base.requested", f"{_words_of(changes)}\nReason: {reason}")
    for email in admins:
        access_module._notify(email, f"{user.get('name') or user['email']} asked to change the base rule of the cash flow projection checks.\n\n"
                              f"{_words_of(changes)}\n\nReason: {reason}\n\nApprove or reject it in the rule book: {web_auth.public_url()}/pr-check#rules")
    return await api_state(request)


async def api_base_decide(request):
    """An administrator approves or rejects a change; the person who asked can withdraw it."""
    user = await _user(request)
    rid, decision = int(request.match_info["id"]), request.match_info["decision"]
    body = await _body(request)
    note = str(body.get("note") or "").strip()[:500]
    if decision != "withdraw" and not await access_module.can(user["oid"], "admin"):
        return _json_error(403, "Only a VIRA administrator can decide changes to the base rule.")
    row = await asyncio.to_thread(lambda: (_ensure_tables(), _db("SELECT * FROM dbo.PrCheckBaseRequests WHERE RequestId = ?", (rid,), fetch=True))[1])
    if not row or decision == "withdraw" and row[0]["ByOid"] != user["oid"]:
        return _json_error(404, "No such request.")
    r = row[0]
    old = new = None
    if decision == "reject" and len(note) < 3:
        return _json_error(400, "Say briefly why, so they know what to change.")
    if decision == "approve":
        old = await asyncio.to_thread(base_rule)
        if body.get("version") != _base_version(old):
            return _json_error(409, BASE_MOVED, moved=True)
        new, error = pc.clean_base(json.loads(r["Patch"]), old)
        if error:
            return _json_error(409, f"This change can't be made any more: {error}")
        clash = pc.base_change_conflicts(old, new, await asyncio.to_thread(rules))
        if clash:
            return _json_error(409, "This change would contradict rules that are switched on. Change or switch off those rules first.", conflicts=clash)
    status = {"approve": "approved", "reject": "rejected", "withdraw": "withdrawn"}[decision]

    def decide():
        if not _db("""UPDATE dbo.PrCheckBaseRequests SET Status = ?, DecidedBy = ?, DecidedDate = GETDATE(), Note = ? OUTPUT inserted.RequestId
                      WHERE RequestId = ? AND Status = 'pending'""", (status, user["email"], note or None, rid), fetch=True):
            return False
        if decision == "approve":
            try:
                _store_base(old, new, "base rule change approved", user["email"], r["ByName"] or r["ByEmail"])
            except Exception:
                _db("UPDATE dbo.PrCheckBaseRequests SET Status = 'pending', DecidedBy = NULL, DecidedDate = NULL WHERE RequestId = ?", (rid,))
                raise
        return True
    if not await asyncio.to_thread(decide):
        return _json_error(409, "This request has already been decided or withdrawn.", moved=True)
    changes = pc.base_diff(old, new) if decision == "approve" else json.loads(r["Changes"])
    await _audit(user, f"prcheck.base.{status}", f"asked by {r['ByEmail']}\n{_words_of(changes)}" + (f"\nNote: {note}" if note else ""))
    if decision != "withdraw" and r["ByEmail"]:
        access_module._notify(r["ByEmail"], ("✅ Your change to the base rule of the cash flow projection checks was approved and is in use from the next check."
                              if decision == "approve" else "Your change to the base rule of the cash flow projection checks wasn't approved.")
                              + f"\n\n{_words_of(changes)}" + (f"\n\nNote: {note}" if note else ""))
    return await api_state(request)


async def api_settings(request):
    user = await _user(request, RULES_MODULE)
    body = await _body(request)
    grouping = body.get("grouping")
    if grouping not in pc.GROUPINGS:
        return _json_error(400, "Choose how flags are grouped.")
    try:
        min_group = int(body.get("min_group") or 2)
    except ValueError:
        return _json_error(400, "The smallest group must be a number.")
    if not 1 <= min_group <= 50:
        return _json_error(400, "The smallest group must be between 1 and 50.")
    if grouping == "none" and min_group != 1:
        return _json_error(400, "With no grouping, the smallest group has no meaning: set it to 1.")
    warn = []
    if grouping == "rule":
        warn.append("Grouping by rule alone puts different uploaders' entries in one card, so it is harder to send each person their fixes.")
    if grouping == "none":
        warn.append("With no grouping, every flagged entry is its own card: large checks make long reports and emails.")
    if warn and not body.get("confirm"):
        return _json_error(409, "Check the warning, then save anyway.", warnings=[{"text": w} for w in warn], confirm=True)
    new = {"grouping": grouping, "min_group": min_group}

    def save():
        old = settings()
        _db("""MERGE dbo.PrCheckSettings AS t USING (SELECT 'report' AS Name) AS s ON t.Name = s.Name
               WHEN MATCHED THEN UPDATE SET Value = ?, UpdatedBy = ?, UpdatedDate = GETDATE()
               WHEN NOT MATCHED THEN INSERT (Name, Value, UpdatedBy) VALUES ('report', ?, ?);""",
            (json.dumps(new), user["email"], json.dumps(new), user["email"]))
        _history(None, "settings", {"grouping": pc.GROUPINGS[old["grouping"]], "smallest group": old["min_group"]},
                 {"grouping": pc.GROUPINGS[grouping], "smallest group": min_group}, user["email"])
    await asyncio.to_thread(save)
    await _audit(user, "prcheck.settings", json.dumps(new))
    return await api_state(request)


# -- schedules

async def _schedule_save(request, schedule_id: int = None):
    user = await _user(request)
    body = await _body(request)
    s, error = clean_schedule(body)
    if error:
        return _json_error(400, error)
    state = await list_access(user["oid"])
    if state in ("not_connected", "no_access"):
        return _json_error(403, str(ListAccessError(state)), list_access=state, connect_url=CONNECT_PATH)
    copies, problems = await check_copies(body.get("copies") or [])
    if problems:
        return _json_error(400, "Fix who is copied: " + "; ".join(problems) + ".")
    saved = await asyncio.to_thread(save_schedule, user, s, copies, schedule_id)
    if not saved:
        return _json_error(404, "No such schedule.")
    await _audit(user, "prcheck.schedule." + ("changed" if schedule_id else "added"), saved["text"])
    return web.json_response({"schedules": await asyncio.to_thread(schedules_of, user["email"])})


async def api_schedule_add(request):
    return await _schedule_save(request)


async def api_schedule_update(request):
    return await _schedule_save(request, int(request.match_info["id"]))


async def api_schedule_pause(request):
    user = await _user(request)
    body = await _body(request)
    paused = body.get("paused") is True
    sid = int(request.match_info["id"])

    def save():
        row = _db("SELECT * FROM dbo.PrCheckSchedules WHERE ScheduleId = ? AND OwnerEmail = ?", (sid, user["email"]), fetch=True)
        if row and not paused:               # resuming: the next run is from now, not the missed ones
            r = row[0]
            nxt = pc.next_run(r["Frequency"], r["TimeLocal"], r["Weekday"] or 0, r["Monthday"] or 1, datetime.now(timezone.utc)).replace(tzinfo=None)
            _db("UPDATE dbo.PrCheckSchedules SET Paused = 0, NextRun = ? WHERE ScheduleId = ?", (nxt, sid))
        elif row:
            _db("UPDATE dbo.PrCheckSchedules SET Paused = 1 WHERE ScheduleId = ?", (sid,))
    await asyncio.to_thread(save)
    return web.json_response({"schedules": await asyncio.to_thread(schedules_of, user["email"])})


async def api_schedule_delete(request):
    user = await _user(request)
    sid = int(request.match_info["id"])
    await asyncio.to_thread(_db, "DELETE FROM dbo.PrCheckSchedules WHERE ScheduleId = ? AND OwnerEmail = ?", (sid, user["email"]))
    await _audit(user, "prcheck.schedule.removed", str(sid))
    return web.json_response({"schedules": await asyncio.to_thread(schedules_of, user["email"])})


async def api_people(request):
    await _user(request)
    q = (request.query.get("q") or "").strip()[:80]
    if len(q) < 2:
        return web.json_response({"people": []})
    from clients import find_people_by_name
    from executive_protection import is_protected
    found = await find_people_by_name(q, 8) or []
    return web.json_response({"people": [{k: p.get(k) or "" for k in ("name", "email", "job_title", "department")}
                                         for p in found if p.get("email") and not is_protected(p.get("email"))]})


async def unsubscribe(request):
    data = web_auth.unsign(request.query.get("t") or "")
    if not data or "pc_unsub" not in data:
        return web.Response(text="This link has expired.", status=400)
    email = data["email"]

    def save():
        row = _db("SELECT Copies FROM dbo.PrCheckSchedules WHERE ScheduleId = ?", (int(data["pc_unsub"]),), fetch=True)
        if row:
            copies = [c for c in json.loads(row[0]["Copies"] or "[]") if c.get("email", "").lower() != email]
            _db("UPDATE dbo.PrCheckSchedules SET Copies = ? WHERE ScheduleId = ?", (json.dumps(copies), int(data["pc_unsub"])))
    await asyncio.to_thread(save)
    page_html = (f'<!doctype html><meta name="viewport" content="width=device-width"><title>Unsubscribed</title>'
                 f'<body style="font-family:Segoe UI,Arial,sans-serif;background:#F4F4FB;display:grid;place-items:center;height:90vh">'
                 f'<div style="background:#fff;border-radius:16px;padding:28px 32px;max-width:420px;text-align:center">'
                 f'<h2 style="margin:0 0 8px;color:#1F1F5C">You won\'t get this report any more</h2>'
                 f'<p style="color:#475467">{_e(email)} was removed from this scheduled cash flow projection check.</p></div>')
    return web.Response(text=page_html, content_type="text/html")


# ---------------------------------------------------------------- chat tools

SHOWN, MORE = 5, 10          # the chat card: issues shown, and how many more "Show more" opens (the rest are in the full report)


def _issue(g: dict, n: int, base: str, colour) -> dict:
    """One issue on the chat card: a single line that opens (click) to its entries and what's wrong."""
    title = g["title"][len(base):] if g["title"].startswith(base) else g["title"]
    who = g.get("uploader") or g.get("company") or ""
    count = f"{g['count']} entr{'ies' if g['count'] != 1 else 'y'}"
    ids = g["rows"][:6]
    entries = ", ".join(ids) + (f" and {g['count'] - len(ids)} more" if g["count"] > len(ids) else "")
    if len({x["problem"] for x in g["items"]}) > 1:       # each entry has its own values: never one entry's words for them all
        lines = [f"**{x['row']}**: {x['problem']}" for x in g["items"][:4]]
        if len(g["items"]) > 4:
            lines.append(f"…and {len(g['items']) - 4} more in the full report")
        details = [{"type": "TextBlock", "text": t, "size": "Small", "wrap": True, "spacing": "None" if i == 0 else "Small"} for i, t in enumerate(lines)]
    else:
        details = [{"type": "TextBlock", "text": g["items"][0]["problem"], "size": "Small", "wrap": True, "spacing": "None"},
                   {"type": "TextBlock", "text": f"Entries: {entries}", "size": "Small", "isSubtle": True, "wrap": True, "spacing": "Small"}]
    d, a, b = f"issue{n}", f"issue{n}open", f"issue{n}shut"
    return {"type": "Container", "separator": n > 0, "spacing": "Small" if n == 0 else "Medium", "items": [
        {"type": "ColumnSet", "selectAction": {"type": "Action.ToggleVisibility", "targetElements": [d, a, b], "title": "Show details"}, "columns": [
            {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                {"type": "TextBlock", "id": a, "text": "▸", "isSubtle": True, "spacing": "None"},
                {"type": "TextBlock", "id": b, "text": "▾", "isSubtle": True, "spacing": "None", "isVisible": False}]},
            {"type": "Column", "width": "stretch", "items": [
                {"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True, "spacing": "None"},
                {"type": "TextBlock", "text": " · ".join(x for x in (who, count) if x), "size": "Small", "isSubtle": True, "wrap": True, "spacing": "None"}]},
            {"type": "Column", "width": "auto", "items": [
                {"type": "TextBlock", "text": f"● {g['severity']}", "size": "Small", "weight": "Bolder", "spacing": "None", "color": colour(g["severity"])}]}]},
        {"type": "Container", "id": d, "isVisible": False, "spacing": "Small", "style": "emphasis", "items": details}]}


def _report_card(report: dict) -> dict:
    """The chat's summary of a report: the totals, the main issues (one line each) and the way into the full report."""
    link = f"{web_auth.public_url()}/pr-check?report={report['id']}"
    tone = {"High": "attention", "Medium": "warning", "Low": "accent"}
    base = pc.BASE_NAME + " › "
    flagged, checked = report["rows_flagged"], report["rows_checked"]
    source = report.get("period") or ""
    source = source[:1].upper() + source[1:]
    when = report.get("created_at") or ""
    body = [
        {"type": "ColumnSet", "columns": [
            {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center", "items": [
                {"type": "TextBlock", "text": "CASH FLOW PROJECTION CHECK", "size": "Small", "weight": "Bolder", "color": "Accent", "spacing": "None"}]},
            {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                {"type": "TextBlock", "text": f"Report #{report['id']}", "size": "Small", "isSubtle": True, "spacing": "None"}]}]},
        {"type": "TextBlock", "text": f"{flagged:,} of {checked:,} entries flagged" if flagged else f"All {checked:,} entries look fine",
         "size": "Large", "weight": "Bolder", "wrap": True, "spacing": "Small"},
        {"type": "TextBlock", "text": " · ".join(x for x in (source, when) if x), "size": "Small", "isSubtle": True, "wrap": True, "spacing": "None"},
    ]
    if flagged:
        body.append({"type": "ColumnSet", "spacing": "Medium", "columns": [
            {"type": "Column", "width": "stretch", "style": tone[s], "items": [
                {"type": "TextBlock", "text": f"{report['by_severity'].get(s, 0):,}", "size": "ExtraLarge", "weight": "Bolder",
                 "color": {"attention": "Attention", "warning": "Warning", "accent": "Accent"}[tone[s]], "spacing": "None"},
                {"type": "TextBlock", "text": f"{s} flags", "size": "Small", "isSubtle": True, "spacing": "None"}]}
            for s in pc.SEVERITIES]})
        body.append({"type": "TextBlock", "text": "Main issues", "weight": "Bolder", "spacing": "Large"})
        body.append({"type": "TextBlock", "text": "Click an issue to see the entries and what's wrong.", "size": "Small",
                     "isSubtle": True, "spacing": "None", "wrap": True})
        colour = lambda sev: {"attention": "Attention", "warning": "Warning", "accent": "Accent"}.get(tone.get(sev), "Default")
        shown, more = report["groups"][:SHOWN], report["groups"][SHOWN:SHOWN + MORE]
        rows = lambda groups, start: [_issue(g, start + n, base, colour) for n, g in enumerate(groups)]
        body += rows(shown, 0)
        if more:
            body.append({"type": "Container", "id": "moreIssues", "isVisible": False, "spacing": "None", "items": rows(more, SHOWN)})
            toggle = {"type": "Action.ToggleVisibility", "targetElements": ["moreIssues", "showMore", "showLess"]}
            body.append({"type": "ActionSet", "id": "showMore", "spacing": "Medium",
                         "actions": [{**toggle, "title": f"Show {len(more)} more issue{'s' if len(more) != 1 else ''}"}]})
            body.append({"type": "ActionSet", "id": "showLess", "isVisible": False, "spacing": "Medium", "actions": [{**toggle, "title": "Show fewer"}]})
        rest = len(report["groups"]) - SHOWN - len(more)
        if rest > 0:
            body.append({"type": "TextBlock", "text": f"…and {rest} more in the full report", "size": "Small", "isSubtle": True, "spacing": "Small"})
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "msteams": {"width": "Full"}, "body": body, "actions": [
                {"type": "Action.OpenUrl", "title": "Open the full report", "url": link, "style": "positive"},
                {"type": "Action.OpenUrl", "title": "Download Excel", "url": link + "&excel=1"}]}


async def _turn_user(turn) -> dict:
    activity = turn.context.activity
    oid = (getattr(activity.from_property, "aad_object_id", None) or "").lower()
    return {"email": (turn.current_user_email or "").lower(), "name": getattr(activity.from_property, "name", None) or turn.current_user_email,
            "oid": oid}


async def _run_in_chat(context, user: dict, args: dict):
    """Runs the check after the turn (it can take a minute) and posts the report card, with VIRA working on the page."""
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment
    import validation_module as vm
    from_file = args.get("file_data") is not None

    async def work(chat):
        try:
            report = await run_check(user, **args)
        except (ValueError, ListAccessError) as ex:
            await chat.send_activity(str(ex))
            return
        except Exception as ex:
            print(f"[PR check] Chat check failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("I couldn't check that file. Please attach it again." if from_file
                                     else "I couldn't read the PR projection list just now. Please try again in a moment.")
            return
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[
            Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_report_card(report))]))
    await vm._run_visibly(context, work, "Cash flow projection check")


# A PR projection export sent with a request to check it: answered here, before VIRA's other file features
# (spreadsheet questions, document validation) take the file.
PR_TEXT_RE = re.compile(r"\bpr\b[\s_-]*projections?|\bprojections?\b.*\b(export|list|fx)\b|cash[\s_-]*flow[\s_-]*projection", re.I)
PR_NAME_RE = re.compile(r"\bpr[\s_-]*projection|cash[\s_-]*flow[\s_-]*projection", re.I)
CHECK_RE = re.compile(r"\b(check|validat\w*|verify|review|audit|inconsisten\w*|flag\w*|issues?|errors?|mistakes?|wrong)\b", re.I)
SHEETS = (".csv", ".xlsx", ".xlsm")


async def handle_pr_activity(context, get_user_email) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    import ppt_module as pm
    files = [f for f in pm._attachments(activity) if str(getattr(f, "name", "") or "").lower().endswith(SHEETS)]
    if not files or not text or not CHECK_RE.search(text):
        return False
    named = [f for f in files if PR_NAME_RE.search(str(f.name))]
    if not (PR_TEXT_RE.search(text) or named):
        return False                                   # "check this spreadsheet": VIRA's other features
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "Cash flow projection check"):
        return True
    from ld_module import _download
    target = (named or files)[0]
    try:
        name, data = await _download(target, 30 * 1024 * 1024)
    except Exception as ex:
        print(f"[PR check] Downloading {target.name} failed: {type(ex).__name__}: {ex}")
        await context.send_activity(f"I couldn't open {target.name}. Please attach it again.")
        return True
    sender = getattr(activity, "from_property", None)
    user = {"email": (await get_user_email(context, []) or "").lower(), "name": getattr(sender, "name", None) or "",
            "oid": (getattr(sender, "aad_object_id", None) or "").lower()}
    await _run_in_chat(context, user, {"file_name": name, "file_data": data})
    return True


async def _chat_export(turn, wanted: str):
    """The export the person sent in this chat (the one named, else the newest spreadsheet): (name, bytes), or None."""
    import chat_files
    activity = turn.context.activity
    await chat_files._settled(activity)
    sheets = [f for f in chat_files.files(activity) if f["Name"].lower().endswith((".csv", ".xlsx", ".xlsm"))]
    if not sheets:
        return None
    f = chat_files._pick(sheets, wanted) or sheets[0]
    return f["Name"], await asyncio.to_thread(f["path"].read_bytes)


async def handle_check(turn, tool_call):
    """Chat: check the PR projections now (the list, or an export sent in the chat) and show the report card."""
    user = await _turn_user(turn)
    period = tool_call.get("period") if tool_call.get("period") in ("today", "this_week", "last_7_days", "last_30_days", "custom") else "last_7_days"
    args = {"period": period, "start": str(tool_call.get("start_date") or ""), "end": str(tool_call.get("end_date") or ""),
            "uploader": str(tool_call.get("uploader") or "")[:120], "company": str(tool_call.get("company") or "")[:120]}
    if str(tool_call.get("source") or "").lower() == "file" or tool_call.get("file"):
        found = await _chat_export(turn, str(tool_call.get("file") or ""))
        if not found:
            return {"error": "No CSV or Excel file has been sent in this chat.", "instruction": "Ask the user to attach the PR "
                    "projection export (CSV or Excel) here, or offer to check the list itself instead."}
        args.update(file_name=found[0], file_data=found[1])
    else:
        state = await list_access(user["oid"])
        if state in ("not_connected", "no_access"):
            return {"error": str(ListAccessError(state)), "instruction": "Tell the user exactly this, with the link if there is one. "
                    "If they have an export of the list, they can also attach it here and ask VIRA to check it."}
    await _run_in_chat(turn.context, user, args)
    return {"status": "Started", "instruction": "The check is running and its report card appears in the chat by itself. Reply with "
            "one short sentence saying so; don't describe or guess any results."}


def _find_entry(entry: str, email: str, report_id: int = None):
    """The newest report that flagged this entry: the person's own reports first, then anyone's (reports are shared
    with everyone who has PR projection checks, as on the page). (report, row) or (None, None)."""
    if report_id:
        rep = load_report(report_id)
        return (rep, rep["rows"].get(entry)) if rep and entry in rep.get("rows", {}) else (None, None)
    _ensure_tables()
    recent = _db("""SELECT TOP 40 ReportId, CASE WHEN CreatedBy = ? THEN 0 ELSE 1 END AS Mine FROM dbo.PrCheckReports
                    WHERE RowsFlagged > 0 ORDER BY Mine, ReportId DESC""", (email,), fetch=True)
    for r in recent:
        rep = load_report(r["ReportId"])
        if rep and entry in rep.get("rows", {}):
            return rep, rep["rows"][entry]
    return None, None


async def handle_explain(turn, tool_call):
    """Chat: why an entry was flagged in a PR projection check report: its flags with the evidence, and its values."""
    user = await _turn_user(turn)
    entry = re.sub(r"\D", "", str(tool_call.get("entry") or "")) or str(tool_call.get("entry") or "").strip()
    if not entry:
        return {"error": "Which entry? Give its Power App ID, e.g. 1171031."}
    rid = int(tool_call["report"]) if str(tool_call.get("report") or "").isdigit() else None
    rep, row = await asyncio.to_thread(_find_entry, entry, user["email"], rid)
    if not row:
        return {"status": "Not found", "entry": entry, "instruction": "Say that entry isn't flagged in any recent cash flow projection check "
                "report (it passed every rule, or hasn't been checked yet), and offer to run a check. Don't guess reasons."}
    fields = {pc.label(k): v for k, v in row.items() if k != "flags" and v not in (None, "")}
    flags = [{"rule": f.get("title"), "severity": f.get("severity"), "problem": f.get("problem"), "evidence": f.get("evidence"),
              "fix": f.get("fix"), "by_ai": f.get("check") == "ai"} for f in row["flags"]]
    return {"status": "Success", "entry": entry, "report": {"id": rep["id"], "checked": rep.get("period"), "run_at": rep.get("created_at"),
            "link": f"{web_auth.public_url()}/pr-check?report={rep['id']}"}, "flags": flags, "entry_values": fields,
            "instruction": "Explain, for each flag: the rule (severity), what was found, quoting its evidence and the entry's values, "
                           "and how to fix it. Flags marked by_ai come from the AI review: say so. Use only these flags; don't add "
                           "other problems. End with the report link."}


async def handle_schedule(turn, tool_call):
    """Chat: schedule a check for the user (optionally copying people), or list their schedules."""
    user = await _turn_user(turn)
    if tool_call.get("action") == "list":
        mine = await asyncio.to_thread(schedules_of, user["email"])
        return {"status": "Success", "schedules": [{k: s[k] for k in ("text", "period", "filters", "copies", "paused", "next_run", "last_result")}
                                                   for s in mine], "manage_link": f"{web_auth.public_url()}/pr-check#schedules"}
    s, error = clean_schedule({"frequency": tool_call.get("frequency"), "time": tool_call.get("time") or "08:00",
                               "weekday": ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"].index(
                                   str(tool_call.get("weekday") or "monday").lower()) if str(tool_call.get("weekday") or "monday").lower() in
                               ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"] else 0,
                               "monthday": tool_call.get("monthday") or 1, "period": "since_last_run",
                               "uploader": tool_call.get("uploader"), "company": tool_call.get("company"),
                               "only_if_flagged": tool_call.get("only_if_flagged", True), "use_ai": True})
    if error:
        return {"error": error}
    state = await list_access(user["oid"])
    if state in ("not_connected", "no_access"):
        return {"error": "The schedule was NOT saved. " + str(ListAccessError(state))}
    copies = []
    names = tool_call.get("copy") or []
    if isinstance(names, str):
        names = [n for n in re.split(r"[;,]| and ", names) if n.strip()]
    if names:
        import mail_calendar
        unclear = {}
        found, problems = await mail_calendar.resolve_recipients(", ".join(names), unclear)
        if unclear:
            turn.cards_to_send.append(("custom_adaptive_card", mail_calendar._pick_person_card(unclear, "Copy {name} ({email}) on the cash flow projection check")))
            return {"status": "ChooseRecipient", "instruction": "Several people match a name. VIRA showed the user a list to choose from: "
                    "don't list or pick anyone yourself. When they choose, call schedule_pr_check again with that email in copy."}
        if problems:
            return {"error": "The schedule was NOT saved: " + "; ".join(problems)}
        copies, problems = await check_copies([{"name": "", "email": e} for e in found])
        if problems:
            return {"error": "The schedule was NOT saved: " + "; ".join(problems)}
    saved = await asyncio.to_thread(save_schedule, user, s, copies)
    sender = os.getenv("REPORT_SENDER_EMAIL") or user["email"]
    return {"status": "Success", "schedule": saved["text"], "next_run": saved["next_run"] + " (Lagos time)",
            "covers": "uploads since the previous run", "copied": [c["email"] for c in copies], "sent_from": sender,
            "only_if_flagged": saved["only_if_flagged"], "manage_link": f"{web_auth.public_url()}/pr-check#schedules"}


# ---------------------------------------------------------------- routes

def add_routes(app: web.Application) -> None:
    app.router.add_get("/pr-check", page)
    app.router.add_get("/pr-check/unsubscribe", unsubscribe)
    app.router.add_get("/api/web/pr-check", api_state)
    app.router.add_post("/api/web/pr-check/run", api_run)
    app.router.add_post("/api/web/pr-check/upload", api_upload)
    app.router.add_get("/api/web/pr-check/choices", api_choices)
    app.router.add_post("/api/web/pr-check/choices", api_choices)
    app.router.add_get(r"/api/web/pr-check/reports/{id:\d+}", api_report)
    app.router.add_get(r"/api/web/pr-check/reports/{id:\d+}/excel", api_excel)
    app.router.add_post("/api/web/pr-check/rules/check", api_rule_check)
    app.router.add_post("/api/web/pr-check/rules/review", api_rule_review)
    app.router.add_post("/api/web/pr-check/rules/test", api_rule_test)
    app.router.add_post("/api/web/pr-check/rules", api_rule_add)
    app.router.add_put(r"/api/web/pr-check/rules/{id:r\d+}", api_rule_update)
    app.router.add_post(r"/api/web/pr-check/rules/{id:r\d+}/enabled", api_rule_toggle)
    app.router.add_delete(r"/api/web/pr-check/rules/{id:r\d+}", api_rule_delete)
    app.router.add_get(r"/api/web/pr-check/rules/{id:(r\d+|all)}/history", api_rule_history)
    app.router.add_put("/api/web/pr-check/base", api_base_save)
    app.router.add_post(r"/api/web/pr-check/base/requests/{id:\d+}/{decision:(approve|reject|withdraw)}", api_base_decide)
    app.router.add_put("/api/web/pr-check/settings", api_settings)
    app.router.add_post("/api/web/pr-check/schedules", api_schedule_add)
    app.router.add_put(r"/api/web/pr-check/schedules/{id:\d+}", api_schedule_update)
    app.router.add_post(r"/api/web/pr-check/schedules/{id:\d+}/paused", api_schedule_pause)
    app.router.add_delete(r"/api/web/pr-check/schedules/{id:\d+}", api_schedule_delete)
    app.router.add_get("/api/web/pr-check/people", api_people)

    async def start(app_):
        app_["prcheck_scheduler"] = asyncio.create_task(scheduler_loop())

    async def stop(app_):
        app_["prcheck_scheduler"].cancel()
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
