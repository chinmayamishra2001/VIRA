"""Roles and permissions for VIRA (web app and Teams).

Model
- A *module* is a feature that can be locked (MODULES below: every feature of the web app and Teams bot). A locked
  ("restricted") module is only for people who hold a role that includes it; an open module is for everyone. Admins can
  switch each module between the two. The catalog is kept in dbo.AccessModules (synced from MODULES at start).
- A *role* is a named set of modules (permissions), e.g. "LD calculator users".
- A role is *assigned* to a user (Entra object id), a Microsoft Entra group (any group they're in, also through nested
  groups) or a department (the Department field of their Microsoft profile).
- Administrators: the emails in VIRA_ADMINS (.env), plus anyone holding a role with the "admin" permission.

Checks:  await access.can(object_id, "ld")  -> bool     (used by the bot for Teams and the web app alike)
Access can be permanent or temporary (ExpiresAt): roles given to people, groups or departments, or single modules given
directly. People see their own access on /access ("My access") and can request a module; administrators approve
(permanently or until a date) or reject. Temporary access that ends is logged and the person is told in Teams.

Pages:   /access (My access, everyone), /admin/access (administrators), /forbidden?module=<key> (403 screen)

Where it's checked: every AI action (TOOL_HANDLERS in app.py, through tool_allowed), the LD, flipbook, presentation,
document and Excel-table handlers, and the SharePoint and My documents pages.

Tables (created on first use): AccessModules (the catalog), AccessRoles, AccessRolePermissions, AccessAssignments (roles
given, with ExpiresAt), AccessGrants (single modules given, with ExpiresAt), AccessRequests (requests and decisions),
AccessAudit (every change: roles, access given/removed/expired, requests), AccessLog (every access decision at use time).
"""
import asyncio
import json
import os
import re
import time

import aiohttp
from aiohttp import web

import web_auth
from net_tls import tls_context

# key -> label, description, group, locked by default, the AI actions (TOOL_HANDLERS names) that belong to it.
# New feature: add it here (and its AI actions to "tools"); it appears on the admin page and can be locked.
def _m(label, group, description, tools=(), restricted=False, fixed=False, max_files=None):
    """max_files: the default number of documents a person may send in one request; administrators can change it on the
    Modules tab (dbo.AccessModules.MaxFiles). None = the module has no such limit setting."""
    return {"label": label, "group": group, "description": description, "tools": tuple(tools), "restricted": restricted, "fixed": fixed,
            "max_files": max_files}


MODULES = {
    "tickets": _m("My tickets and ticket status", "IT Services & Asset Management", "See their IT tickets, their status, and reply to or update them.",
                  ["list_tickets", "get_ticket", "reply_to_ticket", "update_ticket"]),
    "raise": _m("Raise a ticket", "IT Services & Asset Management", "Log a new IT request or problem (also lost or stolen devices).", ["create_ticket", "ask_asset_request_type", "show_powerapp_access_form"]),
    # The Access Request page (platform_access.py), plus a check in tickets.handle_create_ticket once a ticket from chat
    # turns out to be one of these access requests (on top of "raise"), so it can't be raised another way.
    "platform_access": _m("Platform access requests", "IT Services & Asset Management", "Request LinkedIn, YouTube, Job Portal, Media Team or HOD "
                          "Access (InfoSec access management), for themselves or on behalf of someone, and see their history."),
    "assets": _m("My assets", "IT Services & Asset Management", "See the devices and equipment assigned to them.", ["list_assets"]),
    "approvals": _m("Approvals", "IT Services & Asset Management", "See and approve or reject requests waiting on them.",
                    ["list_pending_approvals", "list_mail_approvals", "get_ticket_approvals", "update_ticket_approval"]),
    "inbox": _m("Inbox brief", "Teams & Email Self-service", "A summary of the last 24 hours of email.", ["generate_inbox_brief"]),
    "emails": _m("Read and reply to email", "Teams & Email Self-service", "List recent emails and reply to them.", ["list_emails", "reply_to_email"]),
    "send": _m("Send an email", "Teams & Email Self-service", "Write and send new emails.", ["send_email"]),
    "meetings": _m("Calendar", "Teams & Email Self-service", "See meetings on their calendar.", ["list_calendar_events"]),
    "schedule": _m("Schedule meetings", "Teams & Email Self-service", "Create, change and cancel meetings.",
                   ["create_calendar_event", "update_calendar_event", "delete_calendar_event"]),
    "minutes": _m("Meeting minutes", "Teams & Email Self-service", "Minutes and questions from meeting transcripts.", ["generate_meeting_mom", "query_meeting_transcript"]),
    "ooo": _m("Out of office", "Teams & Email Self-service", "See and change automatic replies.", ["get_automatic_replies", "update_automatic_replies"]),
    "details": _m("Employee details", "People Search & Automation", "Look up an employee's details.", ["get_employee_details"]),
    "colleague": _m("Find a colleague", "People Search & Automation", "Search people by name, department or job title.", ["search_users"]),
    "automations": _m("Automations", "People Search & Automation",
                      "Set up work VIRA does on its own in Outlook, Calendar and OneDrive (digests, filing, saving attachments, draft replies).",
                      ["create_automation"]),
    "search": _m("Search company documents", "Enterprise Knowledge Search", "Answers from SharePoint documents.", ["query_sharepoint_knowledge"]),
    "files": _m("List SharePoint files", "Enterprise Knowledge Search", "List files in SharePoint libraries.", ["list_sharepoint_files"]),
    "table": _m("Tables from Excel", "Enterprise Knowledge Search", "Search Excel tables in SharePoint and export the results.", ["query_sharepoint_table"]),
    "sharepoint": _m("SharePoint files", "Enterprise Knowledge Search", "Connect SharePoint libraries on the Connectors page and use their files in the chat (with each person's own permissions)."),
    "docs": _m("Document summary and questions", "Intelligent Document Processing", "Summarise attached documents and answer questions about them.",
               ["ask_chat_file"]),
    "compare": _m("Document comparison", "Intelligent Document Processing", "Compare two or more documents (versions, proposals, policies) and get a "
                  "Word/PDF report, and flipbooks when asked.", max_files=5),
    "extract": _m("VIRA IDP", "Intelligent Document Processing", "Send O&M manuals and logbooks (PDF, Word) to the "
                  "Vira IDP, get maintenance checks, spare parts and troubleshooting back as Excel, and review and sign them off."),
    "validate": _m("Document validation", "Intelligent Document Processing", "Check PowerPoint, Word and Excel files (their own and the ones "
                   "VIRA makes): figures, structure, company format and spelling. VIRA web only."),
    "documents": _m("My documents", "Business Document Services", "The page with files they attached and files VIRA made."),
    "presentation": _m("Presentations", "Business Document Services", "Make slide decks from files or text."),
    "dashboard": _m("Dashboards", "Business Document Services", "Make a downloadable dashboard from their data (Excel, CSV and other files, or their tickets)."),
    "flipbook": _m("Flipbooks", "Business Document Services", "Make page-turning flipbooks from documents.", ["start_flipbook"]),
    "compress": _m("File compressor", "Business Document Services", "Make PDF, Office, picture and other files smaller (in the chat "
                   "or on the File compressor page); email attachments that are too big are compressed automatically."),
    "sign": _m("VIRA Sign", "Business Document Services", "Send documents for electronic signature to colleagues and people outside the "
               "company, follow who has signed, and email the sealed, signed copy to people, groups and departments. (Anyone can sign "
               "a document sent to them, with or without this.)"),
    "memo": _m("Memos", "Business Document Services", "Describe a memo and VIRA drafts it on the company's memo layout (only for "
               "the companies an administrator lets them issue for); approve it to give it its reference number and send it for "
               "signature in VIRA Sign."),
    "ld": _m("LD calculator", "Business Document Services", "Calculate liquidated damages from purchase orders, see saved calculations and export them.",
             ["show_ld_calculator"], restricted=True),
    # PR projection checks (pr_check_app.py): the Finance site's PR_Projection_Fx list checked against a rule book
    "prcheck": _m("Cash flow projection checks", "Business Document Services", "Check the Finance PR projections for inconsistencies, see "
                  "the reports, and schedule checks by email (for themselves and colleagues who also have this).",
                  ["check_pr_projections", "schedule_pr_check", "explain_pr_flag"], restricted=True),
    "prrules": _m("Cash flow check rule book", "Business Document Services", "Add, change and switch off the rules cash flow projection checks "
                  "use, and choose how flags are grouped in the reports.", restricted=True),
    "account": _m("New email account", "IT Services & Asset Management", "Request a new email account.", ["show_account_creation_form"]),
    "performance": _m("Team performance", "IT Services & Asset Management", "Their team's ticket performance.", ["team_service_performance"]),
    "recurring": _m("Recurring incidents", "IT Services & Asset Management", "Recurring incidents for their team.", ["recurring_incidents"]),
    "external": _m("External VIRA", "Enterprise Knowledge Search", "Ask VIRA general questions on the External screen (no company data; "
                   "words an administrator blocks are refused)."),
    # AI models people can pick in the web chat (and the AI router may use for them). Set up in Configuration > AI models.
    "ai_anthropic": _m("Claude", "AI models", "Use Anthropic's Claude models: pick Claude in the web chat, and VIRA may route their requests to it."),
    "ai_openai": _m("OpenAI", "AI models", "Use OpenAI's GPT models: pick OpenAI in the web chat, and VIRA may route their requests to it."),
    "ai_gemini": _m("Gemini", "AI models", "Use Google's Gemini models: pick Gemini in the web chat, and VIRA may route their requests to it."),
    "ai_bedrock": _m("Bedrock", "AI models", "Use models through Amazon Bedrock: pick Bedrock in the web chat, and VIRA may route their requests to it."),
    "feedback": _m("Review app feedback", "Administration", "Administrators only: see everyone's ratings, feedback and recommendations, and reply to them.",
                   restricted=True, fixed=True),          # administrators only: can't be opened to everyone, requested or given
    "admin": _m("Manage roles and permissions", "Administration", "Open this page, create roles and give people access.",
                restricted=True, fixed=True),
}
if os.getenv("VIRA_TASKS", "").strip().lower() in ("on", "true", "1", "yes"):     # VIRA Tasks (task_module.py): only when switched on
    MODULES["tasks"] = _m("Tasks", "People Search & Automation",
                          "Create, assign, approve and follow tasks for named people (with manager approval from the directory).",
                          ["create_task", "list_tasks", "update_task", "delegate_task", "task_report"], restricted=True)
if os.getenv("VIRA_REIMBURSEMENT", "").strip().lower() not in ("off", "false", "0", "no"):     # Employee Reimbursement (reimbursement_module.py)
    MODULES["reimburse"] = _m("Reimbursements", "Business Document Services", "Claim expenses back: upload receipts, check what VIRA read, "
                              "submit the claim and follow its approval and payment.")
    # These two steps need a role that names them: being a VIRA administrator isn't enough (reimbursement_module.roles).
    MODULES["reimburse_hr"] = _m("Reimbursements: HR approval", "Business Document Services", "Approve or reject reimbursement claims for HR, "
                                 "and see the reimbursement reports.", restricted=True)
    MODULES["reimburse_finance"] = _m("Reimbursements: Finance approval and payment", "Business Document Services", "Approve or reject "
                                      "reimbursement claims for Finance, record payments, and see the reimbursement reports.", restricted=True)
# Default access: these modules are open to everyone; every other module needs a role. An administrator can change any
# module on the admin page (Modules tab); from then on that module keeps the administrator's choice.
EVERYONE = {"tickets", "raise", "platform_access", "assets", "approvals",                 # Support
            "inbox", "emails", "send", "meetings", "schedule", "minutes", "ooo",          # Mail & calendar
            "documents", "flipbook", "compare", "validate", "details", "colleague",       # My documents, Flipbooks, Document comparison, Document validation, My details, Find a colleague
            "compress", "sign",                                                           # File compressor, VIRA Sign
            "reimburse",                                                                  # Reimbursements (their own claims; HR and Finance need a role)
            "external",                                                                   # External VIRA (general questions)
            "ai_anthropic", "ai_openai", "ai_gemini", "ai_bedrock"}                       # AI models: open until an admin locks one
for _key, _mod in MODULES.items():
    _mod["restricted"] = _key not in EVERYONE
TOOL_MODULES = {tool: key for key, m in MODULES.items() for tool in m["tools"]}
PRINCIPAL_TYPES = ("user", "group", "department")
ADMINS = {e.strip().lower() for e in os.getenv("VIRA_ADMINS", "").replace(";", ",").split(",") if e.strip()}
GRAPH = "https://graph.microsoft.com/v1.0"
GUID = re.compile(r"^[0-9a-fA-F-]{36}$")
PROFILE_SECONDS, PERMISSION_SECONDS = 600, 60

_profiles = {}        # oid -> (expires, {"email", "name", "department", "groups": set, "group_names": dict})
_permissions = {}     # oid -> (expires, set of module keys)
_settings = None      # module key -> restricted (bool); None = not loaded
_approvals = None     # module keys whose requests need the manager's approval attached; None = not loaded
_file_limits = None   # module key -> max documents per request (administrators' choice); None = not loaded
MAX_FILES_RANGE = (2, 50)


# ---------------------------------------------------------------- database

def _connect():
    from config import bot_storage
    return bot_storage._get_connection()


def _db(sql: str, params: tuple = (), fetch: bool = False):
    with _connect() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        if fetch:
            columns = [c[0] for c in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        return None


_ready = False


def _ensure_tables() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.AccessRoles') IS NULL
    CREATE TABLE dbo.AccessRoles (
        RoleId INT IDENTITY(1,1) PRIMARY KEY,
        Name NVARCHAR(100) NOT NULL CONSTRAINT UQ_AccessRoles_Name UNIQUE,
        Description NVARCHAR(400) NULL,
        CreatedBy NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AccessRoles_Created DEFAULT GETDATE());
IF OBJECT_ID('dbo.AccessRolePermissions') IS NULL
    CREATE TABLE dbo.AccessRolePermissions (
        RoleId INT NOT NULL REFERENCES dbo.AccessRoles(RoleId) ON DELETE CASCADE,
        Permission NVARCHAR(60) NOT NULL,
        CONSTRAINT PK_AccessRolePermissions PRIMARY KEY (RoleId, Permission));
IF OBJECT_ID('dbo.AccessAssignments') IS NULL
BEGIN
    CREATE TABLE dbo.AccessAssignments (                -- a role given to a person, group or department
        AssignmentId INT IDENTITY(1,1) PRIMARY KEY,
        RoleId INT NOT NULL REFERENCES dbo.AccessRoles(RoleId) ON DELETE CASCADE,
        PrincipalType NVARCHAR(12) NOT NULL,          -- user | group | department
        PrincipalKey NVARCHAR(200) NOT NULL,          -- user object id | group id | department name (lower case)
        DisplayName NVARCHAR(300) NULL,
        Detail NVARCHAR(300) NULL,                    -- email, group description...
        CreatedBy NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AccessAssignments_Created DEFAULT GETDATE(),
        CONSTRAINT UQ_AccessAssignments UNIQUE (RoleId, PrincipalType, PrincipalKey));
    CREATE INDEX IX_AccessAssignments_Principal ON dbo.AccessAssignments (PrincipalType, PrincipalKey);
END
IF COL_LENGTH('dbo.AccessAssignments', 'ExpiresAt') IS NULL
    ALTER TABLE dbo.AccessAssignments ADD ExpiresAt DATETIME NULL,          -- NULL = permanent
        ExpiryLogged BIT NOT NULL CONSTRAINT DF_AccessAssignments_ExpiryLogged DEFAULT 0, Note NVARCHAR(400) NULL;
IF OBJECT_ID('dbo.AccessGrants') IS NULL
BEGIN
    CREATE TABLE dbo.AccessGrants (                     -- one module given directly (e.g. an approved request)
        GrantId INT IDENTITY(1,1) PRIMARY KEY,
        ModuleKey NVARCHAR(60) NOT NULL,
        PrincipalType NVARCHAR(12) NOT NULL,
        PrincipalKey NVARCHAR(200) NOT NULL,
        DisplayName NVARCHAR(300) NULL,
        Detail NVARCHAR(300) NULL,
        ExpiresAt DATETIME NULL,                      -- NULL = permanent
        ExpiryLogged BIT NOT NULL CONSTRAINT DF_AccessGrants_ExpiryLogged DEFAULT 0,
        RequestId INT NULL,                           -- the access request it came from
        Note NVARCHAR(400) NULL,
        CreatedBy NVARCHAR(200) NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AccessGrants_Created DEFAULT GETDATE());
    CREATE INDEX IX_AccessGrants_Principal ON dbo.AccessGrants (PrincipalType, PrincipalKey);
END
IF OBJECT_ID('dbo.AccessRequests') IS NULL
BEGIN
    CREATE TABLE dbo.AccessRequests (                   -- "I need access to X": from the person, decided by an administrator
        RequestId INT IDENTITY(1,1) PRIMARY KEY,
        UserObjectId NVARCHAR(100) NOT NULL,
        UserName NVARCHAR(200) NULL,
        UserEmail NVARCHAR(200) NULL,
        Department NVARCHAR(200) NULL,
        ModuleKey NVARCHAR(60) NOT NULL,
        Reason NVARCHAR(1000) NULL,
        RequestedUntil DATETIME NULL,                 -- NULL = permanent
        Status NVARCHAR(12) NOT NULL,                 -- pending | approved | rejected | cancelled
        DecidedBy NVARCHAR(200) NULL,
        DecidedDate DATETIME NULL,
        DecisionNote NVARCHAR(400) NULL,
        GrantedUntil DATETIME NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_AccessRequests_Created DEFAULT GETDATE());
    CREATE INDEX IX_AccessRequests_Status ON dbo.AccessRequests (Status, CreatedDate DESC);
    CREATE INDEX IX_AccessRequests_User ON dbo.AccessRequests (UserObjectId, CreatedDate DESC);
END
IF OBJECT_ID('dbo.AccessAudit') IS NULL
    CREATE TABLE dbo.AccessAudit (
        AuditId BIGINT IDENTITY(1,1) PRIMARY KEY,
        At DATETIME NOT NULL CONSTRAINT DF_AccessAudit_At DEFAULT GETDATE(),
        Actor NVARCHAR(200) NULL,
        Action NVARCHAR(60) NOT NULL,
        Detail NVARCHAR(1000) NULL);
IF OBJECT_ID('dbo.AccessModules') IS NULL
    CREATE TABLE dbo.AccessModules (
        ModuleKey NVARCHAR(60) NOT NULL PRIMARY KEY,
        Label NVARCHAR(150) NOT NULL,
        GroupName NVARCHAR(100) NULL,
        Description NVARCHAR(400) NULL,
        AiActions NVARCHAR(1000) NULL,                -- the AI actions (tools) that belong to the module
        Restricted BIT NOT NULL,                      -- 1 = only people with access; 0 = everyone
        IsFixed BIT NOT NULL CONSTRAINT DF_AccessModules_Fixed DEFAULT 0,
        SortOrder INT NOT NULL CONSTRAINT DF_AccessModules_Sort DEFAULT 0,
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_AccessModules_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.AccessLog') IS NULL
BEGIN
    CREATE TABLE dbo.AccessLog (
        LogId BIGINT IDENTITY(1,1) PRIMARY KEY,
        At DATETIME NOT NULL CONSTRAINT DF_AccessLog_At DEFAULT GETDATE(),
        UserObjectId NVARCHAR(100) NULL,
        UserName NVARCHAR(200) NULL,
        UserEmail NVARCHAR(200) NULL,
        ModuleKey NVARCHAR(60) NOT NULL,
        Allowed BIT NOT NULL,
        Channel NVARCHAR(30) NULL,                    -- webchat | msteams | web page
        Via NVARCHAR(120) NULL);                      -- the AI action, page or handler that was used
    CREATE INDEX IX_AccessLog_At ON dbo.AccessLog (At DESC);
    CREATE INDEX IX_AccessLog_User ON dbo.AccessLog (UserObjectId, At DESC);
END""")
    # per module: does a request need the manager's approval attached? (set by administrators on the Modules tab)
    _db("""IF COL_LENGTH('dbo.AccessModules', 'NeedsApproval') IS NULL
           ALTER TABLE dbo.AccessModules ADD NeedsApproval BIT NOT NULL CONSTRAINT DF_AccessModules_NeedsApproval DEFAULT 0""")
    # per module: most documents in one request (NULL = the module's default in MODULES)
    _db("""IF COL_LENGTH('dbo.AccessModules', 'MaxFiles') IS NULL
           ALTER TABLE dbo.AccessModules ADD MaxFiles INT NULL""")
    # the module catalog: every module in MODULES is in the table; names and actions follow the code, "locked" is the admins'
    have = {r["ModuleKey"] for r in _db("SELECT ModuleKey FROM dbo.AccessModules", fetch=True)}
    for order, (key, m) in enumerate(MODULES.items()):
        values = (m["label"], m["group"], m["description"], ", ".join(m["tools"]), bool(m["fixed"]), order)
        if key in have:
            _db("""UPDATE dbo.AccessModules SET Label = ?, GroupName = ?, Description = ?, AiActions = ?, IsFixed = ?, SortOrder = ?
                   WHERE ModuleKey = ?""", values + (key,))
            if m["fixed"]:
                _db("UPDATE dbo.AccessModules SET Restricted = 1 WHERE ModuleKey = ?", (key,))
            else:                                  # default access, for modules no administrator has changed yet
                _db("UPDATE dbo.AccessModules SET Restricted = ? WHERE ModuleKey = ? AND UpdatedBy = 'VIRA'", (m["restricted"], key))
        else:
            # another request may be adding it at the same moment (the page loads several at once): add it only if still missing
            _db("""IF NOT EXISTS (SELECT 1 FROM dbo.AccessModules WITH (UPDLOCK, HOLDLOCK) WHERE ModuleKey = ?)
                   INSERT INTO dbo.AccessModules (Label, GroupName, Description, AiActions, IsFixed, SortOrder, ModuleKey, Restricted, UpdatedBy)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'VIRA')""", (key,) + values + (key, True if m["fixed"] else m["restricted"]))
    # starter roles, only when there are none yet
    if not _db("SELECT TOP 1 RoleId FROM dbo.AccessRoles", fetch=True):
        for name, description, perms in (("VIRA administrators", "Manage roles and permissions, and use every module.", list(MODULES)),
                                         ("LD calculator users", "Use the LD calculator.", ["ld"])):
            _db("INSERT INTO dbo.AccessRoles (Name, Description, CreatedBy) VALUES (?, ?, 'VIRA')", (name, description))
            role_id = _db("SELECT RoleId FROM dbo.AccessRoles WHERE Name = ?", (name,), fetch=True)[0]["RoleId"]
            for p in perms:
                _db("INSERT INTO dbo.AccessRolePermissions (RoleId, Permission) VALUES (?, ?)", (role_id, p))
    _ready = True


def _audit(actor: str, action: str, detail: str) -> None:
    _db("INSERT INTO dbo.AccessAudit (Actor, Action, Detail) VALUES (?, ?, ?)", (actor, action, detail[:1000]))


def _forget() -> None:
    """After any change: everyone's permissions are worked out again on their next request."""
    global _settings, _approvals, _file_limits
    _permissions.clear()
    _settings = None
    _approvals = None
    _file_limits = None


def needs_approval() -> set:
    """Modules whose access requests must come with the manager's approval attached."""
    global _approvals
    if _approvals is None:
        _ensure_tables()
        _approvals = {r["ModuleKey"] for r in _db("SELECT ModuleKey FROM dbo.AccessModules WHERE NeedsApproval = 1", fetch=True)}
    return _approvals


def _load_file_limits() -> dict:
    global _file_limits
    if _file_limits is None:
        _ensure_tables()
        saved = {r["ModuleKey"]: r["MaxFiles"] for r in _db("SELECT ModuleKey, MaxFiles FROM dbo.AccessModules WHERE MaxFiles IS NOT NULL",
                                                           fetch=True)}
        _file_limits = {k: int(saved.get(k) or m["max_files"]) for k, m in MODULES.items() if m.get("max_files")}
    return _file_limits


def max_files(module: str) -> int:
    """Most documents a person may send to the module in one request (set by administrators on the Modules tab).
    Falls back to the module's default if the database can't be reached."""
    try:
        return _load_file_limits().get(module) or MODULES[module]["max_files"]
    except Exception as ex:
        print(f"[Access] Couldn't read the document limit for {module}: {type(ex).__name__}: {ex}")
        return MODULES[module]["max_files"]


def _iso(value):
    return value.isoformat() if value else None


def _until(value):
    """'2026-12-31' (or an ISO date-time) -> the end of that day; '' / None / 'permanent' -> None (permanent)."""
    if not value or value == "permanent":
        return None
    from datetime import datetime, timedelta
    text = str(value)[:10]
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise web.HTTPBadRequest(text=json.dumps({"error": "That date isn't valid."}), content_type="application/json")
    end = day.replace(hour=23, minute=59, second=59)
    if end <= datetime.now():
        raise web.HTTPBadRequest(text=json.dumps({"error": "Pick a date in the future for temporary access."}), content_type="application/json")
    if end > datetime.now() + timedelta(days=3660):
        raise web.HTTPBadRequest(text=json.dumps({"error": "Temporary access can last up to 10 years. Choose permanent instead."}),
                                 content_type="application/json")
    return end


def _until_text(value) -> str:
    return "permanently" if not value else "until " + value.strftime("%d %b %Y")


# ---------------------------------------------------------------- who someone is (Microsoft profile, groups)

async def _graph(path: str):
    from clients import get_graph_token
    token = await get_graph_token()
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=20)) as http:
        async with http.get(GRAPH + path, headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"}) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 400:
                raise RuntimeError(((data or {}).get("error") or {}).get("message") or f"HTTP {resp.status}")
            return data


async def profile(oid: str) -> dict:
    oid = (oid or "").lower()
    cached = _profiles.get(oid)
    if cached and cached[0] > time.time():
        return cached[1]
    me, groups = await asyncio.gather(
        _graph(f"/users/{oid}?$select=id,displayName,mail,userPrincipalName,department,jobTitle"),
        _all(f"/users/{oid}/transitiveMemberOf/microsoft.graph.group?$select=id,displayName&$top=999"))
    info = {"email": (me.get("mail") or me.get("userPrincipalName") or "").lower(), "name": me.get("displayName"),
            "department": (me.get("department") or "").strip(), "job": me.get("jobTitle"),
            "groups": {g["id"].lower() for g in groups}, "group_names": {g["id"].lower(): g.get("displayName") for g in groups}}
    _profiles[oid] = (time.time() + PROFILE_SECONDS, info)
    return info


async def _all(path: str) -> list:
    items, data = [], await _graph(path)
    items += data.get("value", [])
    while data.get("@odata.nextLink") and len(items) < 5000:
        data = await _graph(data["@odata.nextLink"].replace(GRAPH, ""))
        items += data.get("value", [])
    return items


# ---------------------------------------------------------------- the check

def _restricted() -> dict:
    global _settings
    if _settings is None:
        _ensure_tables()
        saved = {r["ModuleKey"]: bool(r["Restricted"]) for r in _db("SELECT ModuleKey, Restricted FROM dbo.AccessModules", fetch=True)}
        _settings = {k: (True if m.get("fixed") else saved.get(k, m["restricted"])) for k, m in MODULES.items()}
    return _settings


# ---------------------------------------------------------------- the access log (dbo.AccessLog)

def _log_row(oid, name, email, module, allowed, channel, via) -> None:
    try:
        _ensure_tables()
        _db("""INSERT INTO dbo.AccessLog (UserObjectId, UserName, UserEmail, ModuleKey, Allowed, Channel, Via)
               VALUES (?, ?, ?, ?, ?, ?, ?)""", (oid, (name or "")[:200], (email or "")[:200], module, bool(allowed), (channel or "")[:30], (via or "")[:120]))
    except Exception as ex:
        print(f"[Access] Couldn't write the access log: {type(ex).__name__}: {ex}")


def log(oid: str, module: str, allowed: bool, channel: str, via: str, name: str = None) -> None:
    """Records an access decision in dbo.AccessLog without slowing the reply down."""
    email = ((_profiles.get((oid or "").lower()) or (0, {}))[1] or {}).get("email")
    try:
        asyncio.get_running_loop().run_in_executor(None, _log_row, (oid or "").lower() or None, name, email, module, allowed, channel, via)
    except RuntimeError:
        _log_row((oid or "").lower() or None, name, email, module, allowed, channel, via)


async def check(oid: str, module: str, channel: str, via: str, name: str = None) -> bool:
    """can() + a line in the access log. Use this where someone actually uses a module."""
    allowed = await can(oid, module)
    log(oid, module, allowed, channel, via, name)
    return allowed


ACTIVE = "(x.ExpiresAt IS NULL OR x.ExpiresAt > GETDATE())"


def _keys_for(oid: str, info: dict) -> list:
    keys = [("user", oid)] + [("group", g) for g in info["groups"]]
    if info["department"]:
        keys.append(("department", info["department"].lower()))
    return keys


def _sources_for(oid: str, info: dict) -> list:
    """Everything that gives this person access right now: roles and direct module grants, to them, their groups or department."""
    keys, rows = _keys_for(oid, info), []
    for i in range(0, len(keys), 200):                     # SQL Server allows about 2,100 parameters
        part = keys[i:i + 200]
        where = " OR ".join("(x.PrincipalType = ? AND x.PrincipalKey = ?)" for _ in part)
        params = tuple(v for pair in part for v in pair)
        rows += [dict(r, Kind="role") for r in _db(f"""
            SELECT x.AssignmentId AS Id, x.PrincipalType, x.PrincipalKey, x.DisplayName, x.ExpiresAt, r.RoleId, r.Name AS RoleName,
                   (SELECT STRING_AGG(Permission, ',') FROM dbo.AccessRolePermissions p WHERE p.RoleId = r.RoleId) AS Permissions
            FROM dbo.AccessAssignments x JOIN dbo.AccessRoles r ON r.RoleId = x.RoleId WHERE ({where}) AND {ACTIVE}""", params, fetch=True)]
        rows += [dict(r, Kind="module", RoleName=None) for r in _db(f"""
            SELECT x.GrantId AS Id, x.PrincipalType, x.PrincipalKey, x.DisplayName, x.ExpiresAt, x.ModuleKey AS Permissions
            FROM dbo.AccessGrants x WHERE ({where}) AND {ACTIVE}""", params, fetch=True)]
    return rows


_last_sweep = 0.0


def _sweep() -> list:
    """Temporary access that has just run out: logged once in AccessAudit. Returns who to tell (email, text)."""
    global _last_sweep
    if time.time() - _last_sweep < 120:
        return []
    _last_sweep = time.time()
    told = []
    for table, key, what in (("AccessAssignments", "AssignmentId", "role"), ("AccessGrants", "GrantId", "module")):
        name_sql = "(SELECT Name FROM dbo.AccessRoles r WHERE r.RoleId = x.RoleId)" if what == "role" else "x.ModuleKey"
        rows = _db(f"""SELECT x.{key} AS Id, x.PrincipalType, x.DisplayName, x.Detail, {name_sql} AS What FROM dbo.{table} x
                       WHERE x.ExpiresAt IS NOT NULL AND x.ExpiresAt <= GETDATE() AND x.ExpiryLogged = 0""", fetch=True)
        for r in rows:
            thing = r["What"] if what == "role" else label(r["What"])
            _audit("VIRA", "access.expired", f"{thing} -> {r['PrincipalType']} {r['DisplayName']} (temporary access ended)")
            _db(f"UPDATE dbo.{table} SET ExpiryLogged = 1 WHERE {key} = ?", (r["Id"],))
            email = (r["Detail"] or "").split(" · ")[0]
            if r["PrincipalType"] == "user" and "@" in email:
                told.append((email, f"Your temporary access to {thing} in VIRA has ended. You can request it again from My access."))
    return told


async def permissions(oid: str) -> set:
    """The restricted modules this person may use (open modules are for everyone and aren't listed)."""
    oid = (oid or "").lower()
    cached = _permissions.get(oid)
    if cached and cached[0] > time.time():
        return cached[1]
    try:
        info = await profile(oid)
        rows, told = await asyncio.to_thread(lambda: (_ensure_tables(), _sources_for(oid, info), _sweep())[1:])
    except Exception as ex:
        print(f"[Access] Couldn't work out permissions for {oid}: {type(ex).__name__}: {ex}")
        return set()                                       # fail closed; not cached, so the next request tries again
    for email, text in told:
        _notify(email, text)
    granted = {p for r in rows for p in (r["Permissions"] or "").split(",") if p}
    if info["email"] in ADMINS or "admin" in granted:
        granted = set(MODULES)                             # administrators can use everything
    else:
        granted = {p for p in granted if not MODULES.get(p, {}).get("fixed")}   # administrator-only modules (e.g. app feedback) never come from a role
    _permissions[oid] = (time.time() + PERMISSION_SECONDS, granted)
    return granted


async def can(oid: str, module: str) -> bool:
    restricted = await asyncio.to_thread(_restricted)
    if not restricted.get(module):
        return True
    return bool(oid) and module in await permissions(oid)


async def summary(oid: str) -> dict:
    """For the web app: which modules this person can't use (hidden everywhere), administrator or not, open requests."""
    restricted = await asyncio.to_thread(_restricted)
    mine = await permissions(oid)
    admin = "admin" in mine
    pending = 0
    if admin:
        pending = (await asyncio.to_thread(lambda: _db("SELECT COUNT(*) AS n FROM dbo.AccessRequests WHERE Status = 'pending'", fetch=True)))[0]["n"]
    try:
        import access_manager
        to_approve = await asyncio.to_thread(access_manager.waiting_count, oid)
    except Exception as ex:
        print(f"[Access] {ex}")
        to_approve = 0
    return {"locked": sorted(k for k, r in restricted.items() if r and k not in mine and k != "admin"), "admin": admin, "pending": pending,
            "to_approve": to_approve}


def label(module: str) -> str:
    return MODULES.get(module, {}).get("label", module)


def _notify(email: str, text: str) -> None:
    """A Teams message from VIRA (best effort: only reaches people who have chatted with VIRA in Teams)."""
    async def send():
        try:
            from notifications import send_proactive_notification
            await send_proactive_notification(email, text)
        except Exception as ex:
            print(f"[Access] Couldn't notify {email}: {type(ex).__name__}: {ex}")
    try:
        asyncio.get_running_loop().create_task(send())
    except RuntimeError:
        pass


def _admin_emails() -> set:
    """VIRA_ADMINS plus people given an administrator role directly."""
    rows = _db("""SELECT DISTINCT x.Detail FROM dbo.AccessAssignments x JOIN dbo.AccessRolePermissions p ON p.RoleId = x.RoleId
                  WHERE p.Permission = 'admin' AND x.PrincipalType = 'user' AND """ + ACTIVE, fetch=True)
    return set(ADMINS) | {(r["Detail"] or "").split(" · ")[0].lower() for r in rows if "@" in (r["Detail"] or "")}


def denied_card(module: str) -> dict:
    """What the bot shows (in Teams and the web app) when someone uses a module they don't have access to."""
    import webchat_module as wc
    url = f"{web_auth.public_url()}/access?request={module}"
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
            "body": [{"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "auto", "items": [{"type": "TextBlock", "text": "🔒", "size": "ExtraLarge"}]},
                {"type": "Column", "width": "stretch", "items": [
                    {"type": "TextBlock", "text": "403 · No access", "size": "Small", "weight": "Bolder", "color": "Attention", "spacing": "None"},
                    {"type": "TextBlock", "text": f"You don't have access to {label(module)}", "weight": "Bolder", "size": "Medium", "wrap": True,
                     "spacing": "Small"},
                    {"type": "TextBlock", "text": "Access is given by your VIRA administrator. You can ask for it: permanently, or for a while.",
                     "wrap": True, "isSubtle": True}]}]}],
            "actions": [{"type": "Action.OpenUrl", "title": "Request access", "url": url}]}


async def deny_activity(context, module: str) -> None:
    from microsoft_agents.activity import Activity, ActivityTypes
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[{
        "contentType": "application/vnd.microsoft.card.adaptive", "content": denied_card(module)}],
        channel_data={"viraForbidden": module}))


async def allowed_in_turn(context, module: str, via: str = None) -> bool:
    """For the bot: True if the sender may use the module; otherwise shows the 403 card and returns False."""
    sender = getattr(context.activity, "from_property", None)
    if await check(getattr(sender, "aad_object_id", None), module, getattr(context.activity, "channel_id", None), via or module,
                   getattr(sender, "name", None)):
        return True
    print(f"[Access] {getattr(sender, 'name', '?')} was refused '{module}'")
    await deny_activity(context, module)
    return False


async def tool_allowed(turn, tool_name: str):
    """For app.py's AI actions: None if allowed (or not part of any module); otherwise the tool result to give the AI."""
    module = TOOL_MODULES.get(tool_name)
    if not module:
        return None
    return await module_allowed(turn, module, tool_name)


async def module_allowed(turn, module: str, via: str):
    """Like tool_allowed, for a module checked inside an AI action (e.g. platform_access inside create_ticket):
    None if the sender may use it; otherwise shows the 403 card and returns the tool result to give the AI."""
    activity = turn.context.activity
    sender = getattr(activity, "from_property", None)
    if await check(getattr(sender, "aad_object_id", None), module, getattr(activity, "channel_id", None), via, getattr(sender, "name", None)):
        return None
    turn.cards_to_send.append(("custom_adaptive_card", denied_card(module)))
    return {"status": "Denied", "error": f"403: the user does not have access to '{label(module)}'. A card saying so, with a Request access "
            "button, was shown. Tell them in one short sentence that they can request access. Do not do the task another way."}


async def page_allowed(request: web.Request, module: str) -> bool:
    """For web pages and their APIs: may the signed-in user use this module? (logged)"""
    user = web_auth.session(request) or {}
    return await check(user.get("oid"), module, "web page", request.path[:120], user.get("name"))


# ---------------------------------------------------------------- pages

def _template(name: str) -> str:
    import webchat_module as wc
    return (wc.TEMPLATES / name).read_text(encoding="utf-8").replace(
        "__ICONS__", (wc.STATIC / "vendor" / "lucide-icons.svg").read_text(encoding="utf-8"))


def forbidden_response(module: str) -> web.Response:
    key = module if module in MODULES and module != "admin" else ""
    html = _template("forbidden.html").replace("__MODULE__", json.dumps(label(module)).replace("<", "\\u003c")) \
        .replace("__KEY__", json.dumps(key))
    return web.Response(text=html, content_type="text/html", status=403, headers={"Cache-Control": "no-store"})


async def forbidden_page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    module = request.query.get("module", "")
    return forbidden_response(module if module in MODULES else "this page")


def _admin_user(request: web.Request) -> dict:
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text="Please sign in again.")
    user["oid"] = user["oid"].lower()
    return user


async def _require_admin(request: web.Request, api: bool = True) -> dict:
    user = _admin_user(request)
    if not await can(user["oid"], "admin"):
        if api:
            raise web.HTTPForbidden(text=json.dumps({"error": "You don't have access to roles and permissions."}), content_type="application/json")
        raise web.HTTPForbidden(text=forbidden_response("admin").text, content_type="text/html")
    if api and request.method != "GET":
        import webchat_module as wc
        if not wc._same_origin(request):
            raise web.HTTPForbidden()
    return user


async def admin_page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    user = _admin_user(request)
    if not await check(user["oid"], "admin", "web page", "/admin/access", user.get("name")):
        return forbidden_response("admin")
    return web.Response(text=_template("access.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


async def my_access_page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    return web.Response(text=_template("myaccess.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- "My access" (every signed-in person)

HOW = {"user": "Given to you", "group": "Through your group", "department": "Through your department"}


def _module_rows(restricted: dict, admin: bool) -> list:
    return [(k, m) for k, m in MODULES.items() if not m.get("fixed") or admin]   # administrator-only modules: not listed for others


async def api_my_access(request):
    user = _admin_user(request)
    oid = user["oid"]
    try:
        info = await profile(oid)
    except Exception:
        info = {"email": user.get("email"), "name": user.get("name"), "department": "", "job": None, "groups": set(), "group_names": {}}
    restricted = await asyncio.to_thread(_restricted)
    approvals = await asyncio.to_thread(needs_approval)
    granted = await permissions(oid)

    def load():
        _ensure_tables()
        return (_sources_for(oid, info),
                _db("""SELECT TOP 50 * FROM dbo.AccessRequests WHERE UserObjectId = ? ORDER BY RequestId DESC""", (oid,), fetch=True))

    def load_all():
        import access_evidence, access_manager
        access_evidence._ensure()
        sources, requests = load()
        return sources, requests, access_evidence.details([r["RequestId"] for r in requests]), access_manager.waiting_count(oid)
    sources, requests, extra, to_approve = await asyncio.to_thread(load_all)
    is_admin = "admin" in granted
    modules = []
    for key, m in _module_rows(restricted, is_admin):
        via = []
        for s in sources:
            if key in (s["Permissions"] or "").split(","):
                name = info["group_names"].get(s["PrincipalKey"], s["DisplayName"]) if s["PrincipalType"] == "group" else s["DisplayName"]
                via.append({"kind": s["Kind"], "role": s["RoleName"], "how": HOW[s["PrincipalType"]], "name": name, "expires": _iso(s["ExpiresAt"])})
        if not restricted[key]:
            status = "everyone"
        elif key in granted:
            status = "granted"
        else:
            status = "none"
        if status == "granted" and not via:
            via.append({"kind": "admin", "role": None, "how": "You are a VIRA administrator", "name": None, "expires": None})
        pending = next((r["RequestId"] for r in requests if r["ModuleKey"] == key and r["Status"] in ("pending", "needs_info", "manager")), None)
        resend = None if pending else next((r["RequestId"] for r in requests if r["ModuleKey"] == key and r["Status"] in ("rejected", "needs_info")), None)
        temporary = [v["expires"] for v in via if v["expires"]]
        modules.append({"key": key, "label": m["label"], "group": m["group"], "description": m["description"], "status": status, "via": via,
                        "expires": max(temporary) if status == "granted" and temporary and len(temporary) == len(via) else None,
                        "pending": pending, "resend": resend if status == "none" else None, "approval": key in approvals})
    return web.json_response({
        "me": {"name": info.get("name") or user.get("name"), "email": info.get("email") or user.get("email"), "department": info.get("department"),
               "job": info.get("job"), "admin": is_admin, "to_approve": to_approve},
        "modules": modules,
        "requests": [{"id": r["RequestId"], "module": r["ModuleKey"], "label": label(r["ModuleKey"]), "reason": r["Reason"], "until": _iso(r["RequestedUntil"]),
                      "status": r["Status"], "by": r["DecidedBy"], "decided": _iso(r["DecidedDate"]), "note": r["DecisionNote"],
                      "granted": _iso(r["GrantedUntil"]), "at": _iso(r["CreatedDate"]), "round": r.get("Round") or 1,
                      "manager": {"name": r.get("ManagerName"), "email": r.get("ManagerEmail")} if r.get("ManagerOid") else None,
                      "files": extra[r["RequestId"]]["files"], "events": extra[r["RequestId"]]["events"]} for r in requests]})


async def api_request_access(request):
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = _admin_user(request)
    import access_evidence
    files = []
    if request.content_type.startswith("multipart/"):              # the request with its attachments in one go
        body, files = await access_evidence._read_files(request)
    else:
        body = await request.json()
    module = str(body.get("module") or "")
    if module not in MODULES or MODULES[module].get("fixed"):    # administrator-only modules can't be requested
        raise web.HTTPBadRequest()
    reason = str(body.get("reason") or "").strip()[:1000]
    if len(reason) < 5:
        return web.json_response({"error": "Tell your administrator briefly why you need it."}, status=400)
    until = _until(body.get("until"))
    if await can(user["oid"], module):
        return web.json_response({"error": "You already have access to this."}, status=409)
    try:
        info = await profile(user["oid"])
    except Exception:
        info = {"email": user.get("email"), "name": user.get("name"), "department": ""}
    import access_manager
    approval = module in await asyncio.to_thread(needs_approval)
    manager = await access_manager.find_manager(user["oid"]) if approval else None   # the manager decides; none in Microsoft 365 -> administrators

    def save():
        _ensure_tables()
        access_manager._ensure()
        if _db("SELECT 1 AS x FROM dbo.AccessRequests WHERE UserObjectId = ? AND ModuleKey = ? AND Status IN ('pending', 'needs_info', 'manager')",
               (user["oid"], module), fetch=True):
            return None
        _db("""INSERT INTO dbo.AccessRequests (UserObjectId, UserName, UserEmail, Department, ModuleKey, Reason, RequestedUntil, Status,
                                               ManagerOid, ManagerEmail, ManagerName)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (user["oid"], info.get("name") or user.get("name"), info.get("email") or user.get("email"), info.get("department"), module, reason, until,
             "manager" if manager else "pending", *((manager["oid"], manager["email"], manager["name"]) if manager else (None, None, None))))
        rid = _db("SELECT MAX(RequestId) AS id FROM dbo.AccessRequests WHERE UserObjectId = ?", (user["oid"],), fetch=True)[0]["id"]
        _audit(info.get("email") or user.get("email"), "request.created", f"{label(module)} ({_until_text(until)}): {reason}")
        access_evidence.event(rid, "submitted", info.get("email") or user.get("email"), info.get("name") or user.get("name"), reason)
        if files:
            access_evidence._ensure()
            access_evidence._save_files(rid, 1, files, info.get("email") or user.get("email"))
            access_evidence.event(rid, "files", info.get("email") or user.get("email"), info.get("name") or user.get("name"), ", ".join(f[0] for f in files))
        if approval and not manager:
            access_evidence.event(rid, "no_manager", "VIRA", "VIRA", "No manager is set for you in Microsoft 365, so a VIRA administrator decides.")
        return rid, _admin_emails()
    saved = await asyncio.to_thread(save)
    if not saved:
        return web.json_response({"error": "You've already asked for this. It's waiting for a decision."}, status=409)
    rid, admins = saved
    if manager:                                                    # email (you copied) + Teams to the manager; administrators aren't bothered
        emailed = await access_manager.hand_over(rid, manager)
        return web.json_response({"id": rid, "manager": manager["name"], "email": emailed})
    who = info.get("name") or user.get("name") or "Someone"
    for email in admins:
        _notify(email, f"🔑 {who} asked for access to {label(module)} in VIRA ({_until_text(until)}). Reason: {reason}"
                       + (f" [{len(files)} attachment{'s' if len(files) != 1 else ''}]" if files else "")
                       + (" (this module needs manager approval, but no manager is set for them in Microsoft 365)" if approval else "") + "\n\n"
                       f"Approve or reject it in Roles and permissions: {web_auth.public_url()}/admin/access#requests")
    return web.json_response({"id": rid, "manager": None})


async def api_cancel_request(request):
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = _admin_user(request)
    rid = int(request.match_info["id"])

    def cancel():
        row = _db("SELECT ModuleKey, UserEmail FROM dbo.AccessRequests WHERE RequestId = ? AND UserObjectId = ? AND Status IN ('pending', 'needs_info', 'manager')",
                  (rid, user["oid"]), fetch=True)
        if row:
            _db("UPDATE dbo.AccessRequests SET Status = 'cancelled', DecidedDate = GETDATE() WHERE RequestId = ?", (rid,))
            _audit(row[0]["UserEmail"], "request.cancelled", label(row[0]["ModuleKey"]))
            import access_evidence
            access_evidence.event(rid, "cancelled", row[0]["UserEmail"], user.get("name"))
    await asyncio.to_thread(cancel)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- admin API

def _state() -> dict:
    _ensure_tables()
    import access_mail, access_evidence
    access_mail._ensure_columns()                                  # EmailedAt / EmailStatus on requests
    access_evidence._ensure()                                      # attachments, the timeline, Round
    import access_manager
    access_manager._ensure()                                       # ManagerOid / ManagerEmail / ManagerName
    roles = _db("""SELECT r.RoleId, r.Name, r.Description, r.CreatedDate,
                          (SELECT STRING_AGG(Permission, ',') FROM dbo.AccessRolePermissions p WHERE p.RoleId = r.RoleId) AS Permissions
                   FROM dbo.AccessRoles r ORDER BY r.Name""", fetch=True)
    assignments = _db("""SELECT AssignmentId, RoleId, PrincipalType, PrincipalKey, DisplayName, Detail, CreatedBy, CreatedDate, ExpiresAt, Note
                         FROM dbo.AccessAssignments ORDER BY PrincipalType, DisplayName""", fetch=True)
    grants = _db("""SELECT GrantId, ModuleKey, PrincipalType, PrincipalKey, DisplayName, Detail, CreatedBy, CreatedDate, ExpiresAt, Note, RequestId
                    FROM dbo.AccessGrants ORDER BY PrincipalType, DisplayName""", fetch=True)
    requests = _db("""SELECT TOP 200 * FROM dbo.AccessRequests
                      ORDER BY CASE Status WHEN 'pending' THEN 0 WHEN 'manager' THEN 1 WHEN 'needs_info' THEN 2 ELSE 3 END, RequestId DESC""", fetch=True)
    extra = access_evidence.details([r["RequestId"] for r in requests])
    from datetime import datetime
    now = datetime.now()
    restricted = _restricted()
    approvals = needs_approval()
    limits = _load_file_limits()

    def entry(a, **extra):
        return {"type": a["PrincipalType"], "key": a["PrincipalKey"], "name": a["DisplayName"] or a["PrincipalKey"], "detail": a["Detail"] or "",
                "by": a["CreatedBy"], "at": _iso(a["CreatedDate"]), "expires": _iso(a["ExpiresAt"]),
                "expired": bool(a["ExpiresAt"] and a["ExpiresAt"] <= now), "note": a["Note"], **extra}
    return {
        "modules": [{"key": k, "label": m["label"], "description": m["description"], "group": m["group"], "restricted": restricted[k],
                     "fixed": bool(m.get("fixed")), "tools": list(m["tools"]), "approval": k in approvals,
                     "max_files": limits.get(k), "max_files_default": m.get("max_files")} for k, m in MODULES.items()],
        "roles": [{"id": r["RoleId"], "name": r["Name"], "description": r["Description"] or "",
                   "permissions": sorted(p for p in (r["Permissions"] or "").split(",") if p)} for r in roles],
        "assignments": [entry(a, id=a["AssignmentId"], role=a["RoleId"]) for a in assignments],
        "grants": [entry(g, id=g["GrantId"], module=g["ModuleKey"], request=g["RequestId"]) for g in grants],
        "requests": [{"id": r["RequestId"], "user": r["UserObjectId"], "name": r["UserName"], "email": r["UserEmail"], "department": r["Department"],
                      "module": r["ModuleKey"], "reason": r["Reason"], "until": _iso(r["RequestedUntil"]), "status": r["Status"],
                      "by": r["DecidedBy"], "decided": _iso(r["DecidedDate"]), "note": r["DecisionNote"], "granted": _iso(r["GrantedUntil"]),
                      "at": _iso(r["CreatedDate"]), "emailed": r.get("EmailStatus"), "round": r.get("Round") or 1,
                      "manager": {"name": r.get("ManagerName"), "email": r.get("ManagerEmail")} if r.get("ManagerOid") else None,
                      "files": extra[r["RequestId"]]["files"], "events": extra[r["RequestId"]]["events"]} for r in requests],
        "admins": sorted(ADMINS), "everyone": sorted(EVERYONE)}


async def api_state(request):
    await _require_admin(request)
    return web.json_response(await asyncio.to_thread(_state))


def _clean_role(body: dict) -> tuple:
    name = str(body.get("name") or "").strip()[:100]
    if not name:
        raise web.HTTPBadRequest(text=json.dumps({"error": "Give the role a name."}), content_type="application/json")
    perms = sorted({p for p in body.get("permissions") or [] if p in MODULES})
    return name, str(body.get("description") or "").strip()[:400], perms


async def api_save_role(request):
    user = await _require_admin(request)
    body = await request.json()
    name, description, perms = _clean_role(body)
    role_id = request.match_info.get("id")

    def save():
        _ensure_tables()
        clash = _db("SELECT RoleId FROM dbo.AccessRoles WHERE Name = ?", (name,), fetch=True)
        if clash and str(clash[0]["RoleId"]) != str(role_id):
            return None
        if role_id:
            if not _db("SELECT RoleId FROM dbo.AccessRoles WHERE RoleId = ?", (int(role_id),), fetch=True):
                raise web.HTTPNotFound()
            _db("UPDATE dbo.AccessRoles SET Name = ?, Description = ? WHERE RoleId = ?", (name, description, int(role_id)))
            rid = int(role_id)
            _db("DELETE FROM dbo.AccessRolePermissions WHERE RoleId = ?", (rid,))
        else:
            _db("INSERT INTO dbo.AccessRoles (Name, Description, CreatedBy) VALUES (?, ?, ?)", (name, description, user.get("email")))
            rid = _db("SELECT RoleId FROM dbo.AccessRoles WHERE Name = ?", (name,), fetch=True)[0]["RoleId"]
        for p in perms:
            _db("INSERT INTO dbo.AccessRolePermissions (RoleId, Permission) VALUES (?, ?)", (rid, p))
        _audit(user.get("email"), "role.updated" if role_id else "role.created", f"{name}: {', '.join(perms) or 'no modules'}")
        return rid
    rid = await asyncio.to_thread(save)
    if rid is None:
        return web.json_response({"error": "There is already a role with that name."}, status=409)
    _forget()
    return web.json_response({"id": rid})


async def api_delete_role(request):
    user = await _require_admin(request)
    rid = int(request.match_info["id"])

    def delete():
        row = _db("SELECT Name FROM dbo.AccessRoles WHERE RoleId = ?", (rid,), fetch=True)
        if row:
            _db("DELETE FROM dbo.AccessRoles WHERE RoleId = ?", (rid,))
            _audit(user.get("email"), "role.deleted", row[0]["Name"])
    await asyncio.to_thread(delete)
    _forget()
    return web.json_response({"ok": True})


def _principal(body: dict) -> tuple:
    kind, key = str(body.get("type") or ""), str(body.get("key") or "").strip()
    if kind not in PRINCIPAL_TYPES or not key:
        raise web.HTTPBadRequest()
    if kind in ("user", "group") and not GUID.match(key):
        raise web.HTTPBadRequest()
    return kind, key.lower()[:200], str(body.get("name") or key)[:300], str(body.get("detail") or "")[:300]


def _grant_module(actor, kind, key, name, detail, module, until, note=None, request_id=None) -> bool:
    """A module given directly. An existing grant for the same person and module is replaced (e.g. made longer)."""
    _db("DELETE FROM dbo.AccessGrants WHERE PrincipalType = ? AND PrincipalKey = ? AND ModuleKey = ?", (kind, key, module))
    _db("""INSERT INTO dbo.AccessGrants (ModuleKey, PrincipalType, PrincipalKey, DisplayName, Detail, ExpiresAt, RequestId, Note, CreatedBy)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (module, kind, key, name, detail, until, request_id, note, actor))
    _audit(actor, "access.granted", f"{label(module)} -> {kind} {name} ({_until_text(until)})")
    return True


async def api_assign(request):
    """Give roles and/or single modules to a person, group or department, permanently or until a date."""
    user = await _require_admin(request)
    body = await request.json()
    kind, key, name, detail = _principal(body)
    roles = [int(r) for r in (body.get("roles") or []) if str(r).isdigit()]
    modules = [m for m in (body.get("modules") or []) if m in MODULES]
    if not roles and not modules:
        return web.json_response({"error": "Choose at least one role or module."}, status=400)
    until = _until(body.get("until"))
    note = str(body.get("note") or "").strip()[:400] or None
    actor = user.get("email")

    def save():
        _ensure_tables()
        added, names = 0, []
        for rid in roles:
            role = _db("SELECT Name FROM dbo.AccessRoles WHERE RoleId = ?", (rid,), fetch=True)
            if not role:
                continue
            names.append(role[0]["Name"])
            _db("DELETE FROM dbo.AccessAssignments WHERE RoleId = ? AND PrincipalType = ? AND PrincipalKey = ?", (rid, kind, key))
            _db("""INSERT INTO dbo.AccessAssignments (RoleId, PrincipalType, PrincipalKey, DisplayName, Detail, ExpiresAt, Note, CreatedBy)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", (rid, kind, key, name, detail, until, note, actor))
            _audit(actor, "access.granted", f"{role[0]['Name']} -> {kind} {name} ({_until_text(until)})")
            added += 1
        for module in modules:
            added += _grant_module(actor, kind, key, name, detail, module, until, note)
            names.append(label(module))
        return added, names
    added, names = await asyncio.to_thread(save)
    _forget()
    email = detail.split(" · ")[0]
    if kind == "user" and "@" in email and names:
        _notify(email, f"✅ You now have access to {', '.join(names)} in VIRA ({_until_text(until)}).")
    return web.json_response({"added": added})


async def _change(request, table, key_col, what_sql):
    """Remove (DELETE) or change the end date (PUT {until}) of a role assignment or module grant."""
    user = await _require_admin(request)
    item = int(request.match_info["id"])
    until = _until((await request.json()).get("until")) if request.method == "PUT" else None

    def run():
        row = _db(f"SELECT x.PrincipalType, x.DisplayName, {what_sql} AS What FROM dbo.{table} x WHERE x.{key_col} = ?", (item,), fetch=True)
        if not row:
            return
        r = row[0]
        thing = r["What"] if table == "AccessAssignments" else label(r["What"])
        if request.method == "DELETE":
            _db(f"DELETE FROM dbo.{table} WHERE {key_col} = ?", (item,))
            _audit(user.get("email"), "access.removed", f"{thing} -> {r['PrincipalType']} {r['DisplayName']}")
        else:
            _db(f"UPDATE dbo.{table} SET ExpiresAt = ?, ExpiryLogged = 0 WHERE {key_col} = ?", (until, item))
            _audit(user.get("email"), "access.changed", f"{thing} -> {r['PrincipalType']} {r['DisplayName']}: now {_until_text(until)}")
    await asyncio.to_thread(run)
    _forget()
    return web.json_response({"ok": True})


async def api_assignment(request):
    return await _change(request, "AccessAssignments", "AssignmentId", "(SELECT Name FROM dbo.AccessRoles r WHERE r.RoleId = x.RoleId)")


async def api_grant(request):
    return await _change(request, "AccessGrants", "GrantId", "x.ModuleKey")


async def api_decide(request):
    """Approve (with permanent or temporary access) or reject an access request."""
    user = await _require_admin(request)
    rid, decision = int(request.match_info["id"]), request.match_info["decision"]
    body = await request.json()
    note = str(body.get("note") or "").strip()[:400] or None
    until = _until(body.get("until")) if decision == "approve" else None
    actor = user.get("email")

    def run():
        _ensure_tables()
        row = _db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ? AND Status IN ('pending', 'needs_info', 'manager')", (rid,), fetch=True)
        if not row:
            return None
        r = row[0]
        if decision == "approve":
            _grant_module(actor, "user", r["UserObjectId"], r["UserName"], " · ".join(x for x in (r["UserEmail"], r["Department"]) if x),
                          r["ModuleKey"], until, note, rid)
        _db("""UPDATE dbo.AccessRequests SET Status = ?, DecidedBy = ?, DecidedDate = GETDATE(), DecisionNote = ?, GrantedUntil = ?
               WHERE RequestId = ?""", ("approved" if decision == "approve" else "rejected", actor, note, until, rid))
        import access_evidence
        access_evidence.event(rid, "approved" if decision == "approve" else "rejected", actor, user.get("name"),
                              ((f"{_until_text(until).capitalize()}. " if decision == "approve" else "") + (note or "")).strip() or None)
        _audit(actor, f"request.{'approved' if decision == 'approve' else 'rejected'}",
               f"{label(r['ModuleKey'])} for {r['UserName']}" + (f" ({_until_text(until)})" if decision == "approve" else "") + (f": {note}" if note else ""))
        return r
    r = await asyncio.to_thread(run)
    if not r:
        return web.json_response({"error": "This request has already been decided."}, status=409)
    _forget()
    if r["UserEmail"]:
        if decision == "approve":
            _notify(r["UserEmail"], f"✅ Your request for {label(r['ModuleKey'])} in VIRA was approved ({_until_text(until)})." + (f" Note: {note}" if note else ""))
        else:
            _notify(r["UserEmail"], f"Your request for {label(r['ModuleKey'])} in VIRA wasn't approved." + (f" Note: {note}" if note else ""))
    emailed = None
    if body.get("email", True):                                   # the personal email with every detail of the decision
        import access_mail
        emailed = await access_mail.send_decision(r, decision == "approve", until, note, user.get("name"), actor)
    return web.json_response({"ok": True, "email": emailed})


async def api_preview_email(request):
    """The decision email exactly as the person would get it, before the administrator decides."""
    user = await _require_admin(request)
    rid, decision = int(request.match_info["id"]), request.match_info["decision"]
    body = await request.json()
    rows = await asyncio.to_thread(lambda: _db("SELECT * FROM dbo.AccessRequests WHERE RequestId = ?", (rid,), fetch=True))
    if not rows:
        raise web.HTTPNotFound()
    import access_mail
    until = _until(body.get("until")) if decision == "approve" else None
    subject, html = access_mail.render(rows[0], "info" if decision == "info" else decision == "approve", until, str(body.get("note") or "").strip()[:400], user.get("name"), user.get("email"))
    return web.json_response({"subject": subject, "html": html, "to": rows[0]["UserEmail"], "from": access_mail.MAIL_FROM or user.get("email")})


async def api_module(request):
    user = await _require_admin(request)
    key = request.match_info["key"]
    body = await request.json()
    if key not in MODULES or MODULES[key].get("fixed"):          # administrator-only modules: nothing to change
        raise web.HTTPBadRequest()

    def save():
        _ensure_tables()
        if "restricted" in body:
            restricted = bool(body.get("restricted"))
            _db("UPDATE dbo.AccessModules SET Restricted = ?, UpdatedBy = ?, UpdatedDate = GETDATE() WHERE ModuleKey = ?",
                (restricted, user.get("email"), key))
            _audit(user.get("email"), "module.locked" if restricted else "module.opened", MODULES[key]["label"])
        if "needs_approval" in body:                               # requests must come with the manager's approval attached
            on = bool(body.get("needs_approval"))
            _db("UPDATE dbo.AccessModules SET NeedsApproval = ?, UpdatedDate = GETDATE() WHERE ModuleKey = ?", (on, key))
            _audit(user.get("email"), "module.approval_on" if on else "module.approval_off", MODULES[key]["label"])
        if "max_files" in body and MODULES[key].get("max_files"):  # most documents in one request
            limit = int(body["max_files"])
            _db("UPDATE dbo.AccessModules SET MaxFiles = ?, UpdatedDate = GETDATE() WHERE ModuleKey = ?", (limit, key))
            _audit(user.get("email"), "module.max_files", f"{MODULES[key]['label']}: {limit} documents")

    if "max_files" in body:
        try:
            limit = int(body["max_files"])
        except (TypeError, ValueError):
            limit = 0
        if not MAX_FILES_RANGE[0] <= limit <= MAX_FILES_RANGE[1]:
            raise web.HTTPBadRequest(text=json.dumps({"error": f"Choose a number from {MAX_FILES_RANGE[0]} to {MAX_FILES_RANGE[1]}."}),
                                     content_type="application/json")
    await asyncio.to_thread(save)
    _forget()
    return web.json_response({"ok": True})


def _odata(text: str) -> str:
    return text.replace("'", "''")


async def api_directory(request):
    """Find people, groups or departments to give access to."""
    await _require_admin(request)
    kind, q = request.query.get("type"), (request.query.get("q") or "").strip()[:80]
    if len(q) < 2:
        return web.json_response([])
    from urllib.parse import quote
    try:
        if kind == "user":
            f = quote(f"startswith(displayName,'{_odata(q)}') or startswith(mail,'{_odata(q)}') or startswith(userPrincipalName,'{_odata(q)}')")
            data = await _graph(f"/users?$filter={f}&$select=id,displayName,mail,userPrincipalName,department,jobTitle&$top=15")
            out = [{"key": u["id"], "name": u.get("displayName"), "email": u.get("mail") or u.get("userPrincipalName"), "detail": " · ".join(x for x in (u.get("mail") or u.get("userPrincipalName"),
                    u.get("department")) if x)} for u in data.get("value", [])]
        elif kind == "group":
            f = quote(f"startswith(displayName,'{_odata(q)}')")
            data = await _graph(f"/groups?$filter={f}&$select=id,displayName,description,mail&$top=15")
            out = [{"key": g["id"], "name": g.get("displayName"), "detail": g.get("description") or g.get("mail") or "Microsoft Entra group"}
                   for g in data.get("value", [])]
        elif kind == "department":
            f = quote(f"startswith(department,'{_odata(q)}')")
            users = await _all(f"/users?$filter={f}&$select=department&$top=999&$count=true")
            counts = {}
            for u in users:
                d = (u.get("department") or "").strip()
                if d:
                    counts[d] = counts.get(d, 0) + 1
            out = [{"key": d, "name": d, "detail": f"{n} people"} for d, n in sorted(counts.items(), key=lambda x: -x[1])[:15]]
        else:
            raise web.HTTPBadRequest()
    except web.HTTPException:
        raise
    except Exception as ex:
        print(f"[Access] Directory search failed: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "Couldn't search the directory. Please try again."}, status=502)
    return web.json_response(out)


async def api_check(request):
    """Why does (or doesn't) this person have access? Effective permissions with where they come from."""
    await _require_admin(request)
    oid = (request.query.get("user") or "").lower()
    if not GUID.match(oid):
        raise web.HTTPBadRequest()
    _profiles.pop(oid, None)
    _permissions.pop(oid, None)
    try:
        info = await profile(oid)
    except Exception:
        return web.json_response({"error": "Couldn't find that person in Microsoft Entra."}, status=404)
    rows = await asyncio.to_thread(_sources_for, oid, info)
    granted = await permissions(oid)
    restricted = await asyncio.to_thread(_restricted)
    via = {"user": "Given to them directly", "group": "Through the group", "department": "Through the department"}
    return web.json_response({
        "name": info["name"], "email": info["email"], "department": info["department"], "job": info["job"],
        "groups": len(info["groups"]), "admin": info["email"] in ADMINS,
        "modules": [{"key": k, "label": m["label"], "group": m["group"], "restricted": restricted[k], "allowed": (not restricted[k]) or k in granted}
                    for k, m in MODULES.items()],
        "sources": [{"role": r["RoleName"] or label(r["Permissions"]), "kind": r["Kind"],
                     "permissions": [p for p in (r["Permissions"] or "").split(",") if p], "how": via[r["PrincipalType"]],
                     "expires": _iso(r["ExpiresAt"]),
                     "name": r["DisplayName"] if r["PrincipalType"] != "group" else info["group_names"].get(r["PrincipalKey"], r["DisplayName"])}
                    for r in rows]})


async def api_audit(request):
    await _require_admin(request)
    rows = await asyncio.to_thread(lambda: (_ensure_tables(), _db(
        "SELECT TOP 300 At, Actor, Action, Detail FROM dbo.AccessAudit ORDER BY AuditId DESC", fetch=True))[1])
    return web.json_response([{"at": r["At"].isoformat(), "actor": r["Actor"], "action": r["Action"], "detail": r["Detail"]} for r in rows])


async def api_log(request):
    """The access log: latest decisions, optionally only refusals, one module or one person."""
    await _require_admin(request)
    where, params = [], []
    if request.query.get("result") in ("allowed", "denied"):
        where.append("Allowed = ?"); params.append(request.query["result"] == "allowed")
    if request.query.get("module") in MODULES:
        where.append("ModuleKey = ?"); params.append(request.query["module"])
    q = (request.query.get("q") or "").strip()[:100]
    if q:
        where.append("(UserName LIKE ? OR UserEmail LIKE ?)"); params += [f"%{q}%", f"%{q}%"]
    sql = "SELECT TOP 300 At, UserName, UserEmail, ModuleKey, Allowed, Channel, Via FROM dbo.AccessLog" + \
          (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY LogId DESC"
    rows = await asyncio.to_thread(lambda: (_ensure_tables(), _db(sql, tuple(params), fetch=True))[1])
    return web.json_response([{"at": r["At"].isoformat(), "name": r["UserName"], "email": r["UserEmail"], "module": r["ModuleKey"],
                               "allowed": bool(r["Allowed"]), "channel": r["Channel"], "via": r["Via"]} for r in rows])


async def api_mine(request):
    user = _admin_user(request)
    return web.json_response(await summary(user["oid"]))


def add_routes(app: web.Application) -> None:
    app.router.add_get("/forbidden", forbidden_page)
    app.router.add_get("/access", my_access_page)
    app.router.add_get("/admin/access", admin_page)
    app.router.add_get("/api/web/access", api_mine)
    app.router.add_get("/api/web/access/me", api_my_access)
    app.router.add_post("/api/web/access/requests", api_request_access)
    app.router.add_delete(r"/api/web/access/requests/{id:\d+}", api_cancel_request)
    app.router.add_get("/api/admin/access", api_state)
    app.router.add_post("/api/admin/roles", api_save_role)
    app.router.add_put(r"/api/admin/roles/{id:\d+}", api_save_role)
    app.router.add_delete(r"/api/admin/roles/{id:\d+}", api_delete_role)
    app.router.add_post("/api/admin/assignments", api_assign)
    app.router.add_route("PUT", r"/api/admin/assignments/{id:\d+}", api_assignment)
    app.router.add_route("DELETE", r"/api/admin/assignments/{id:\d+}", api_assignment)
    app.router.add_route("PUT", r"/api/admin/grants/{id:\d+}", api_grant)
    app.router.add_route("DELETE", r"/api/admin/grants/{id:\d+}", api_grant)
    app.router.add_post(r"/api/admin/requests/{id:\d+}/{decision:approve|reject}", api_decide)
    app.router.add_post(r"/api/admin/requests/{id:\d+}/{decision:approve|reject|info}/preview", api_preview_email)
    import access_evidence                                     # attachments, "ask for approval", "send again"
    access_evidence.add_routes(app)
    import access_manager
    access_manager.add_routes(app)
    app.router.add_put(r"/api/admin/modules/{key}", api_module)
    app.router.add_get("/api/admin/directory", api_directory)
    app.router.add_get("/api/admin/check", api_check)
    app.router.add_get("/api/admin/audit", api_audit)
    app.router.add_get("/api/admin/log", api_log)
