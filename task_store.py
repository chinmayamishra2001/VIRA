"""VIRA Tasks: the tables, queries and transactions. Used only when VIRA_TASKS=on (task_module checks before calling).

- Every change is one transaction on one connection (_tx): the task, its approval, assignment, chain, history event and
  outbox rows are saved together or not at all.
- Title, Description, CompletionNote, approval Reason, event Detail and outbox Payload are encrypted with chatlog_crypto,
  each bound to its own table and column. SQL can't search them, so text search filters in SQL first and matches the
  decrypted text in Python, at most SEARCH_CAP tasks.
- Who may see a task is decided by roles_for(), on every read. Someone with no role gets the same "not found" as for a
  task that doesn't exist.
- Timestamps are UTC (SYSUTCDATETIME()); DueDate is a plain DATE judged by the server's local date.
- VTaskChain (the assignee's managers) is for views, reports and escalation messages only: routes are never read from it.
"""
import json
import os
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timezone

import access_module as A
import chatlog_crypto
import task_rules as R

# ---------------------------------------------------------------- settings and limits

_ON, _OFF = ("on", "true", "1", "yes"), ("off", "false", "0", "no")


def _flag(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    return True if value in _ON else False if value in _OFF else default


def enabled() -> bool:
    """VIRA_TASKS: the whole feature (off by default)."""
    return _flag("VIRA_TASKS", False)


def notify_on() -> bool:
    """VIRA_TASKS_NOTIFY: off means every message is saved as 'held' and never sent, even if this is switched on later."""
    return _flag("VIRA_TASKS_NOTIFY", False)


def runner_on() -> bool:
    """VIRA_TASKS_RUNNER: on by default, except on PLAYGROUND (developer) servers (the automations rule)."""
    value = os.getenv("VIRA_TASKS_RUNNER", "").strip().lower()
    if value in _ON:
        return True
    if value in _OFF:
        return False
    return os.getenv("PLAYGROUND", "").strip().lower() not in _ON


MAX_TITLE, MAX_DESCRIPTION, MAX_COMMENT, MAX_REASON = 200, 5000, 2000, 2000
MAX_PER_DAY, PAGE, SEARCH_CAP, MAX_LABELS, MAX_LABEL = 50, 50, 2000, 10, 40
OPEN_SQL = "('todo','in_progress','blocked')"
LIVE_SQL = "('pending_approval','todo','in_progress','blocked')"

ENCRYPTED = {"VTasks": ("Title", "Description", "CompletionNote"), "VTaskApprovals": ("Reason",),
             "VTaskEvents": ("Detail",), "VTaskOutbox": ("Payload",)}


def _e(table: str, column: str, text):
    return None if text is None else chatlog_crypto.encrypt(text, column, table)


def _d(table: str, column: str, value):
    return None if value is None else chatlog_crypto.decrypt(value, column, table)


# ---------------------------------------------------------------- tables

_TABLES = [
    ("VTasks", """CREATE TABLE dbo.VTasks (
        Id INT IDENTITY(1,1) PRIMARY KEY, ParentId INT NULL,
        Title NVARCHAR(MAX) NOT NULL, Description NVARCHAR(MAX) NULL,
        Status NVARCHAR(20) NOT NULL, Priority NVARCHAR(10) NOT NULL DEFAULT 'medium',
        DueDate DATE NULL, Progress INT NOT NULL DEFAULT 0, Labels NVARCHAR(1000) NULL, CompletionNote NVARCHAR(MAX) NULL,
        RequesterOid NVARCHAR(64) NOT NULL, RequesterEmail NVARCHAR(320) NULL, RequesterName NVARCHAR(200) NULL,
        AssigneeOid NVARCHAR(64) NOT NULL, AssigneeEmail NVARCHAR(320) NULL, AssigneeName NVARCHAR(200) NULL,
        Source NVARCHAR(10) NULL, RequestKey NVARCHAR(400) NULL, Version INT NOT NULL DEFAULT 1,
        CreatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(), UpdatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
        AssignedAt DATETIME2 NULL, StartedAt DATETIME2 NULL, DoneAt DATETIME2 NULL,
        LastActivityAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME());
     CREATE UNIQUE INDEX UX_VTasks_RequestKey ON dbo.VTasks (RequestKey) WHERE RequestKey IS NOT NULL;
     CREATE INDEX IX_VTasks_Assignee ON dbo.VTasks (AssigneeOid, Status);
     CREATE INDEX IX_VTasks_Requester ON dbo.VTasks (RequesterOid, Status);
     CREATE INDEX IX_VTasks_Due ON dbo.VTasks (Status, DueDate);
     CREATE INDEX IX_VTasks_Parent ON dbo.VTasks (ParentId);"""),
    ("VTaskApprovals", """CREATE TABLE dbo.VTaskApprovals (
        Id INT IDENTITY(1,1) PRIMARY KEY, TaskId INT NOT NULL, Kind NVARCHAR(10) NOT NULL, FromOid NVARCHAR(64) NOT NULL,
        ToOid NVARCHAR(64) NOT NULL, ToEmail NVARCHAR(320) NULL, ToName NVARCHAR(200) NULL,
        ApproverKind NVARCHAR(10) NOT NULL, ApproverOid NVARCHAR(64) NULL, ApproverEmail NVARCHAR(320) NULL, ApproverName NVARCHAR(200) NULL,
        EscalatedOid NVARCHAR(64) NULL, EscalatedEmail NVARCHAR(320) NULL,
        Status NVARCHAR(10) NOT NULL DEFAULT 'pending', Reason NVARCHAR(MAX) NULL,
        DecidedByOid NVARCHAR(64) NULL, DecidedAt DATETIME2 NULL,
        CreatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(), RemindedAt DATETIME2 NULL);
     CREATE UNIQUE INDEX UX_VTaskApprovals_Pending ON dbo.VTaskApprovals (TaskId) WHERE Status = 'pending';
     CREATE INDEX IX_VTaskApprovals_Approver ON dbo.VTaskApprovals (ApproverOid, Status);"""),
    ("VTaskAssignments", """CREATE TABLE dbo.VTaskAssignments (
        Id INT IDENTITY(1,1) PRIMARY KEY, TaskId INT NOT NULL, Oid NVARCHAR(64) NOT NULL, Email NVARCHAR(320) NULL,
        Name NVARCHAR(200) NULL, ByOid NVARCHAR(64) NULL, Kind NVARCHAR(10) NOT NULL,
        FromAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(), ToAt DATETIME2 NULL);
     CREATE INDEX IX_VTaskAssignments_Task ON dbo.VTaskAssignments (TaskId);
     CREATE INDEX IX_VTaskAssignments_Oid ON dbo.VTaskAssignments (Oid);"""),
    ("VTaskChain", """CREATE TABLE dbo.VTaskChain (
        TaskId INT NOT NULL, ManagerOid NVARCHAR(64) NOT NULL, Level INT NOT NULL,
        ManagerEmail NVARCHAR(320) NULL, ManagerName NVARCHAR(200) NULL,
        CONSTRAINT PK_VTaskChain PRIMARY KEY (TaskId, ManagerOid));
     CREATE INDEX IX_VTaskChain_Manager ON dbo.VTaskChain (ManagerOid);"""),
    ("VTaskWatchers", """CREATE TABLE dbo.VTaskWatchers (
        TaskId INT NOT NULL, Oid NVARCHAR(64) NOT NULL, Email NVARCHAR(320) NULL, Name NVARCHAR(200) NULL,
        CONSTRAINT PK_VTaskWatchers PRIMARY KEY (TaskId, Oid));
     CREATE INDEX IX_VTaskWatchers_Oid ON dbo.VTaskWatchers (Oid);"""),
    ("VTaskEvents", """CREATE TABLE dbo.VTaskEvents (
        Id INT IDENTITY(1,1) PRIMARY KEY, TaskId INT NOT NULL, At DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
        ActorOid NVARCHAR(64) NULL, ActorName NVARCHAR(200) NULL, Kind NVARCHAR(30) NOT NULL, Detail NVARCHAR(MAX) NULL);
     CREATE INDEX IX_VTaskEvents_Task ON dbo.VTaskEvents (TaskId, Id);"""),
    ("VTaskOutbox", """CREATE TABLE dbo.VTaskOutbox (
        Id INT IDENTITY(1,1) PRIMARY KEY, TaskId INT NULL, ToEmail NVARCHAR(320) NOT NULL, Kind NVARCHAR(30) NOT NULL,
        Payload NVARCHAR(MAX) NULL, DedupKey NVARCHAR(300) NOT NULL, Status NVARCHAR(10) NOT NULL,
        Attempts INT NOT NULL DEFAULT 0, NextTryAt DATETIME2 NULL, ClaimedUntil DATETIME2 NULL,
        TeamsOk BIT NULL, EmailOk BIT NULL, Error NVARCHAR(500) NULL,
        CreatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME());
     CREATE UNIQUE INDEX UX_VTaskOutbox_Dedup ON dbo.VTaskOutbox (DedupKey);
     CREATE INDEX IX_VTaskOutbox_Status ON dbo.VTaskOutbox (Status, NextTryAt);"""),
    ("VTaskJobs", """CREATE TABLE dbo.VTaskJobs (
        Name NVARCHAR(100) NOT NULL PRIMARY KEY, At DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME());"""),
]

_ready = False


def _ensure() -> None:
    """Create the tables (only when the feature is on; never called otherwise)."""
    global _ready
    if _ready:
        return
    if not enabled():
        raise RuntimeError("VIRA Tasks is off")
    for name, ddl in _TABLES:
        A._db(f"IF OBJECT_ID('dbo.{name}', 'U') IS NULL BEGIN {ddl} END")
    _ready = True


# ---------------------------------------------------------------- database helpers

@contextmanager
def _tx():
    """One transaction on one connection: committed at the end, rolled back on any error."""
    _ensure()
    conn = A._connect()
    try:
        conn.autocommit = False
        cur = conn.cursor()
        yield cur
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _all(cur, sql: str, params=()) -> list:
    cur.execute(sql, tuple(params))
    if not cur.description:
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _one(cur, sql: str, params=()):
    rows = _all(cur, sql, params)
    return rows[0] if rows else None


def _read(sql: str, params=()) -> list:
    with _tx() as cur:
        return _all(cur, sql, params)


def _integrity(ex: Exception) -> bool:
    return type(ex).__name__ == "IntegrityError" or "2627" in str(ex) or "2601" in str(ex)


def _chunks(items, size=500):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _local_date(value):
    """A UTC timestamp from the database -> the server's local date."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc).astimezone().date()


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _day_start_utc(today: date | None = None) -> datetime:
    local = datetime.combine(today or date.today(), time.min).astimezone()
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _person(p) -> dict:
    p = p or {}
    return {"oid": str(p.get("oid") or "").lower(), "email": str(p.get("email") or "").lower(), "name": p.get("name") or ""}


# ---------------------------------------------------------------- values

class Invalid(ValueError):
    """A field that can't be saved (too long, unknown priority, ...): the message is safe to show."""


def clean_title(text) -> str:
    title = " ".join(str(text or "").split())
    if not title:
        raise Invalid("A task needs a title.")
    if len(title) > MAX_TITLE:
        raise Invalid(f"The title is longer than {MAX_TITLE} characters.")
    return title


def clean_description(text):
    text = str(text or "").strip()
    if len(text) > MAX_DESCRIPTION:
        raise Invalid(f"The description is longer than {MAX_DESCRIPTION} characters.")
    return text or None


def clean_priority(value) -> str:
    value = str(value or "medium").strip().lower()
    if value not in R.PRIORITIES:
        raise Invalid("Priority must be low, medium, high or urgent.")
    return value


def clean_labels(value) -> list:
    if isinstance(value, str):
        value = [v for v in value.replace(";", ",").split(",")]
    out = []
    for v in value or []:
        v = " ".join(str(v or "").split())[:MAX_LABEL]
        if v and v.lower() not in {o.lower() for o in out}:
            out.append(v)
    if len(out) > MAX_LABELS:
        raise Invalid(f"A task can have at most {MAX_LABELS} labels.")
    return out


def clean_due(value):
    if value in (None, ""):
        return None
    due = R.parse_due(value)
    if not due:
        raise Invalid("The due date must be a date (YYYY-MM-DD).")
    return due


def _labels(raw) -> list:
    try:
        value = json.loads(raw or "[]")
        return [str(v) for v in value] if isinstance(value, list) else []
    except ValueError:
        return []


# ---------------------------------------------------------------- tasks as dicts

COLS = ("Id, ParentId, Title, Description, Status, Priority, DueDate, Progress, Labels, CompletionNote, RequesterOid, "
        "RequesterEmail, RequesterName, AssigneeOid, AssigneeEmail, AssigneeName, Source, Version, CreatedAt, UpdatedAt, "
        "AssignedAt, StartedAt, DoneAt, LastActivityAt")
TCOLS = ", ".join("t." + c.strip() for c in COLS.split(","))


def _rule(row: dict) -> dict:
    """What task_rules needs."""
    return {"status": row["Status"], "requester_oid": (row["RequesterOid"] or "").lower(),
            "assignee_oid": (row["AssigneeOid"] or "").lower(), "due": R.parse_due(row.get("DueDate"))}


def task_dict(row: dict, today: date | None = None, text: bool = True) -> dict:
    """Plain JSON (dates as text) for tools, cards and the page."""
    today = today or date.today()
    due = R.parse_due(row.get("DueDate"))
    status = row["Status"]
    overdue = R.is_overdue(due, status, today)
    out = {"id": row["Id"], "key": f"VT-{row['Id']}", "parent_id": row.get("ParentId"), "status": status,
           "priority": row["Priority"], "due": due.isoformat() if due else None, "progress": row.get("Progress") or 0,
           "labels": _labels(row.get("Labels")),
           "requester": {"oid": (row["RequesterOid"] or "").lower(), "email": row.get("RequesterEmail"), "name": row.get("RequesterName")},
           "assignee": {"oid": (row["AssigneeOid"] or "").lower(), "email": row.get("AssigneeEmail"), "name": row.get("AssigneeName")},
           "source": row.get("Source"), "version": row["Version"], "created_at": _iso(row.get("CreatedAt")),
           "updated_at": _iso(row.get("UpdatedAt")), "assigned_at": _iso(row.get("AssignedAt")),
           "started_at": _iso(row.get("StartedAt")), "done_at": _iso(row.get("DoneAt")),
           "last_activity_at": _iso(row.get("LastActivityAt")), "overdue": overdue,
           "days_overdue": R.days_overdue(due, today) if overdue else 0,
           "self_assigned": R.self_assigned(_rule(row))}
    if text:
        out.update(title=_d("VTasks", "Title", row["Title"]), description=_d("VTasks", "Description", row.get("Description")),
                   completion_note=_d("VTasks", "CompletionNote", row.get("CompletionNote")))
    return out


# ---------------------------------------------------------------- who may see a task (the one function)

def roles_for(row: dict, oid: str, facts: dict, is_admin: bool = False) -> set:
    """The person's roles on this task; an empty set means they can't see it (and are told "not found").

    requester, assignee (once the task reached them), previous (held it before), approver (asked to decide, escalated
    to, decided it, the receiver accepting under row 8, or an administrator for approvals routed to administrators),
    watcher, manager (in the assignee's chain, once the task reached the assignee).
    While a task waits for approval it hasn't reached anyone, so the receiver and their managers can't see it."""
    me = str(oid or "").lower()
    if not me:
        return set()
    roles = set()
    if (row["RequesterOid"] or "").lower() == me:
        roles.add("requester")
    reached = row.get("AssignedAt") is not None
    if reached and (row["AssigneeOid"] or "").lower() == me:
        roles.add("assignee")
    for a in facts.get("approvals", ()):
        if me in {(a.get("ApproverOid") or "").lower(), (a.get("EscalatedOid") or "").lower(), (a.get("DecidedByOid") or "").lower()}:
            roles.add("approver")
        elif a.get("ApproverKind") == "receiver" and (a.get("ToOid") or "").lower() == me and a.get("Status") in ("pending", "approved"):
            roles.add("approver")
        elif a.get("ApproverKind") == "admin" and is_admin and a.get("Status") == "pending":
            roles.add("approver")
    if facts.get("previous"):
        roles.add("previous")
    if facts.get("watcher"):
        roles.add("watcher")
    if reached and facts.get("manager"):
        roles.add("manager")
    return roles


def _visible_sql(is_admin: bool) -> str:
    """The same rule as roles_for, as SQL, to narrow lists before roles_for checks each row. Seven ? = the oid."""
    admin = " OR (p.ApproverKind = 'admin' AND p.Status = 'pending')" if is_admin else ""
    return f"""(t.RequesterOid = ? OR (t.AssigneeOid = ? AND t.AssignedAt IS NOT NULL)
        OR EXISTS (SELECT 1 FROM dbo.VTaskWatchers w WHERE w.TaskId = t.Id AND w.Oid = ?)
        OR EXISTS (SELECT 1 FROM dbo.VTaskAssignments h WHERE h.TaskId = t.Id AND h.Oid = ? AND h.ToAt IS NOT NULL)
        OR (t.AssignedAt IS NOT NULL AND EXISTS (SELECT 1 FROM dbo.VTaskChain c WHERE c.TaskId = t.Id AND c.ManagerOid = ?))
        OR EXISTS (SELECT 1 FROM dbo.VTaskApprovals p WHERE p.TaskId = t.Id AND (p.ApproverOid = ? OR p.EscalatedOid = ? OR p.DecidedByOid = ?
                   OR (p.ApproverKind = 'receiver' AND p.ToOid = ? AND p.Status IN ('pending','approved')){admin})))"""


def _visible_params(oid: str) -> tuple:
    return (oid,) * 9


APPROVAL_COLS = ("Id, TaskId, Kind, FromOid, ToOid, ToEmail, ToName, ApproverKind, ApproverOid, ApproverEmail, ApproverName, "
                 "EscalatedOid, EscalatedEmail, Status, DecidedByOid, DecidedAt, CreatedAt, RemindedAt")


def _facts(cur, ids, oid: str) -> dict:
    ids = [int(i) for i in ids]
    out = {i: {"approvals": [], "watcher": False, "previous": False, "manager": False} for i in ids}
    for part in _chunks(ids):
        marks = ",".join("?" * len(part))
        for a in _all(cur, f"SELECT {APPROVAL_COLS} FROM dbo.VTaskApprovals WHERE TaskId IN ({marks}) ORDER BY Id", part):
            out[a["TaskId"]]["approvals"].append(a)
        for r in _all(cur, f"SELECT TaskId FROM dbo.VTaskWatchers WHERE Oid = ? AND TaskId IN ({marks})", [oid] + part):
            out[r["TaskId"]]["watcher"] = True
        for r in _all(cur, f"SELECT DISTINCT TaskId FROM dbo.VTaskAssignments WHERE Oid = ? AND ToAt IS NOT NULL AND TaskId IN ({marks})", [oid] + part):
            out[r["TaskId"]]["previous"] = True
        for r in _all(cur, f"SELECT TaskId FROM dbo.VTaskChain WHERE ManagerOid = ? AND TaskId IN ({marks})", [oid] + part):
            out[r["TaskId"]]["manager"] = True
    return out


def _row(cur, task_id: int):
    return _one(cur, f"SELECT {COLS} FROM dbo.VTasks WHERE Id = ?", (int(task_id),))


def _visible(cur, task_id, oid: str, is_admin: bool):
    """(row, roles, facts) when the person can see the task, else None."""
    try:
        task_id = int(task_id)
    except (TypeError, ValueError):
        return None
    row = _row(cur, task_id)
    if not row:
        return None
    facts = _facts(cur, [task_id], oid)[task_id]
    roles = roles_for(row, oid, facts, is_admin)
    return (row, roles, facts) if roles else None


def _pending(facts: dict):
    return next((a for a in facts.get("approvals", ()) if a["Status"] == "pending"), None)


def _approval_view(a: dict) -> dict:
    return {"status": a["Status"], "approver_kind": a["ApproverKind"], "approver_oid": a.get("ApproverOid"),
            "escalated_oid": a.get("EscalatedOid"), "receiver_oid": a.get("ToOid"), "created": _local_date(a.get("CreatedAt"))}


def may_decide(a: dict, oid: str, is_admin: bool, today: date | None = None) -> bool:
    return R.may_decide(oid, a["FromOid"], _approval_view(a), is_admin, today or date.today())


# ---------------------------------------------------------------- writing helpers (inside a transaction)

def _event(cur, task_id: int, actor: dict | None, kind: str, detail: dict | None = None) -> None:
    actor = actor or {}
    cur.execute("INSERT INTO dbo.VTaskEvents (TaskId, ActorOid, ActorName, Kind, Detail) VALUES (?, ?, ?, ?, ?)",
                (task_id, actor.get("oid") or None, actor.get("name") or ("VIRA" if not actor else None), kind,
                 _e("VTaskEvents", "Detail", json.dumps(detail or {}, default=str))))


def _queue(cur, task_id, email: str, kind: str, payload: dict | None = None, dedup: str | None = None) -> bool:
    """A message for the background sender. Protected executives are never messaged: the row is 'skipped' and the
    history says so. With VIRA_TASKS_NOTIFY off the row is 'held' and never sent."""
    import executive_protection
    email = str(email or "").strip().lower()
    if not email:
        return False
    protected = executive_protection.is_protected(email)
    status = "skipped" if protected else ("waiting" if notify_on() else "held")
    dedup = (dedup or f"VT-{task_id}:{kind}:{uuid.uuid4().hex[:16]}:{email}")[:300]
    try:
        cur.execute("""IF NOT EXISTS (SELECT 1 FROM dbo.VTaskOutbox WHERE DedupKey = ?)
                       INSERT INTO dbo.VTaskOutbox (TaskId, ToEmail, Kind, Payload, DedupKey, Status, Attempts, NextTryAt)
                       VALUES (?, ?, ?, ?, ?, ?, 0, SYSUTCDATETIME())""",
                    (dedup, task_id, email, kind, _e("VTaskOutbox", "Payload", json.dumps(payload or {}, default=str)), dedup, status))
        inserted = cur.rowcount == 1
    except Exception as ex:
        if not _integrity(ex):                      # another server queued the same message a moment ago: fine
            raise
        return False
    if inserted and protected and task_id:
        _event(cur, task_id, None, "message_skipped", {"kind": kind, "why": "protected executive"})
    return inserted


def _write_chain(cur, task_id: int, chain) -> None:
    if chain is None:
        return                                         # the directory failed: keep what is there
    cur.execute("DELETE FROM dbo.VTaskChain WHERE TaskId = ?", (task_id,))
    seen = set()
    for level, m in enumerate(chain, start=1):
        moid = str((m or {}).get("oid") or "").lower()
        if moid and moid not in seen:
            seen.add(moid)
            cur.execute("INSERT INTO dbo.VTaskChain (TaskId, ManagerOid, Level, ManagerEmail, ManagerName) VALUES (?, ?, ?, ?, ?)",
                        (task_id, moid, level, (m.get("email") or "").lower() or None, m.get("name")))


def _assign_row(cur, task_id: int, to: dict, by_oid: str, kind: str) -> None:
    cur.execute("UPDATE dbo.VTaskAssignments SET ToAt = SYSUTCDATETIME() WHERE TaskId = ? AND ToAt IS NULL", (task_id,))
    cur.execute("INSERT INTO dbo.VTaskAssignments (TaskId, Oid, Email, Name, ByOid, Kind) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, to["oid"], to["email"] or None, to["name"] or None, by_oid, kind))


def _switch_assignee(cur, row: dict, to: dict, by_oid: str, kind: str, chain) -> None:
    """The task reaches `to` now (direct route, or an approval just given)."""
    _assign_row(cur, row["Id"], to, by_oid, kind)
    cur.execute("""UPDATE dbo.VTasks SET AssigneeOid = ?, AssigneeEmail = ?, AssigneeName = ?, AssignedAt = SYSUTCDATETIME(),
                   Status = CASE WHEN Status IN ('pending_approval','rejected') THEN 'todo' ELSE Status END,
                   Version = Version + 1, UpdatedAt = SYSUTCDATETIME(), LastActivityAt = SYSUTCDATETIME() WHERE Id = ?""",
                (to["oid"], to["email"] or None, to["name"] or None, row["Id"]))
    cur.execute("DELETE FROM dbo.VTaskChain WHERE TaskId = ?", (row["Id"],))
    _write_chain(cur, row["Id"], chain)


def _add_watcher(cur, task_id: int, p: dict) -> None:
    cur.execute("""IF NOT EXISTS (SELECT 1 FROM dbo.VTaskWatchers WHERE TaskId = ? AND Oid = ?)
                   INSERT INTO dbo.VTaskWatchers (TaskId, Oid, Email, Name) VALUES (?, ?, ?, ?)""",
                (task_id, p["oid"], task_id, p["oid"], p["email"] or None, p["name"] or None))


def _approval(cur, task_id: int, kind: str, frm: str, to: dict, route) -> int:
    approver = _person(route.approver) if route.approver else {"oid": None, "email": None, "name": None}
    row = _one(cur, """INSERT INTO dbo.VTaskApprovals (TaskId, Kind, FromOid, ToOid, ToEmail, ToName, ApproverKind, ApproverOid,
                       ApproverEmail, ApproverName) OUTPUT inserted.Id VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (task_id, kind, frm, to["oid"], to["email"] or None, to["name"] or None, route.approver_kind,
                approver["oid"] or None, approver["email"] or None, approver["name"] or None))
    return row["Id"]


def _route_messages(cur, task_id: int, route, receiver: dict, admins, approval_id=None, kind: str = "assigned") -> None:
    """Who is told now, from the route: the receiver (direct), the direct manager for information (row 6), the approver,
    administrators (row 7) or the receiver accepting (row 8)."""
    key = f"VT-{task_id}:{kind}:{approval_id or uuid.uuid4().hex[:12]}"
    if route.outcome == R.DIRECT:
        if "receiver" in route.notify:
            _queue(cur, task_id, receiver["email"], kind, {"route": route.row}, f"{key}:{receiver['email']}")
        if route.info_manager:
            info = _person(route.info_manager)
            _queue(cur, task_id, info["email"], "assigned_info", {"route": route.row}, f"{key}:info:{info['email']}")
        return
    payload = {"approval_id": approval_id, "kind": kind}
    if route.approver_kind == "manager":
        approver = _person(route.approver)
        _queue(cur, task_id, approver["email"], "approval_request", payload, f"VT-{task_id}:approval:{approval_id}:{approver['email']}")
    elif route.approver_kind == "receiver":
        _queue(cur, task_id, receiver["email"], "accept_request", payload, f"VT-{task_id}:accept:{approval_id}:{receiver['email']}")
    else:
        for email in sorted({(e or "").lower() for e in admins if e}):
            _queue(cur, task_id, email, "approval_request", payload, f"VT-{task_id}:approval:{approval_id}:{email}")


# ---------------------------------------------------------------- create

def find_by_key(request_key: str):
    rows = _read(f"SELECT {COLS} FROM dbo.VTasks WHERE RequestKey = ?", (request_key,))
    return rows[0] if rows else None


def created_today(oid: str, today: date | None = None) -> int:
    rows = _read("SELECT COUNT(*) AS n FROM dbo.VTasks WHERE RequesterOid = ? AND CreatedAt >= ?", (oid, _day_start_utc(today)))
    return rows[0]["n"] if rows else 0


def create_task(requester: dict, receiver: dict, route, fields: dict, source: str, request_key: str | None = None,
                parent_id: int | None = None, chain=None, admins=()) -> dict:
    """Save a task whose route was already decided (task_module.create runs the rules). One transaction."""
    requester, receiver = _person(requester), _person(receiver)
    if route.outcome == R.REFUSE:
        raise Invalid("refused")
    direct = route.outcome == R.DIRECT
    with _tx() as cur:
        if request_key:
            old = _one(cur, f"SELECT {COLS} FROM dbo.VTasks WHERE RequestKey = ?", (request_key,))
            if old:
                return {"task": old, "existing": True, "route": None, "approval_id": None}
        try:
            row = _one(cur, """INSERT INTO dbo.VTasks (ParentId, Title, Description, Status, Priority, DueDate, Progress, Labels,
                       RequesterOid, RequesterEmail, RequesterName, AssigneeOid, AssigneeEmail, AssigneeName, Source, RequestKey, AssignedAt)
                       OUTPUT inserted.Id VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, """
                       + ("SYSUTCDATETIME())" if direct else "NULL)"),
                       (parent_id, _e("VTasks", "Title", fields["title"]), _e("VTasks", "Description", fields.get("description")),
                        "todo" if direct else "pending_approval", fields.get("priority") or "medium", fields.get("due"),
                        json.dumps(fields.get("labels") or []), requester["oid"], requester["email"] or None,
                        requester["name"] or None, receiver["oid"], receiver["email"] or None, receiver["name"] or None,
                        source, request_key))
        except Exception as ex:
            if request_key and _integrity(ex):
                raise _Retry() from ex
            raise
        tid = row["Id"]
        _event(cur, tid, requester, "created", {"route": route.row, "reason": route.reason, "assignee": receiver["name"]})
        approval_id = None
        if direct:
            _assign_row(cur, tid, receiver, requester["oid"], "assign")
            _write_chain(cur, tid, chain)
        else:
            approval_id = _approval(cur, tid, "assign", requester["oid"], receiver, route)
            _event(cur, tid, requester, "approval_requested", {"route": route.row, "approver_kind": route.approver_kind})
        _route_messages(cur, tid, route, receiver, admins, approval_id, "assigned")
        return {"task": _row(cur, tid), "existing": False, "route": route.row, "approval_id": approval_id}


class _Retry(Exception):
    """The same RequestKey was saved by a parallel attempt: read that task instead."""


def create_or_existing(requester, receiver, route, fields, source, **kwargs) -> dict:
    try:
        return create_task(requester, receiver, route, fields, source, **kwargs)
    except _Retry:
        row = find_by_key(kwargs["request_key"])
        return {"task": row, "existing": True, "route": None, "approval_id": None}


# ---------------------------------------------------------------- read

def get(task_id, oid: str, is_admin: bool = False):
    """(row, roles, facts) when the person can see it; None = not found (also when they may not see it)."""
    with _tx() as cur:
        return _visible(cur, task_id, oid, is_admin)


def detail(task_id, oid: str, is_admin: bool = False, today: date | None = None):
    """Everything the task panel shows, with only the actions this person may take. None = not found."""
    today = today or date.today()
    with _tx() as cur:
        seen = _visible(cur, task_id, oid, is_admin)
        if not seen:
            return None
        row, roles, facts = seen
        events = _all(cur, "SELECT Id, At, ActorOid, ActorName, Kind, Detail FROM dbo.VTaskEvents WHERE TaskId = ? ORDER BY Id",
                      (row["Id"],))
        watchers = _all(cur, "SELECT Oid, Email, Name FROM dbo.VTaskWatchers WHERE TaskId = ? ORDER BY Name", (row["Id"],))
        subs = _all(cur, f"SELECT {COLS} FROM dbo.VTasks WHERE ParentId = ? ORDER BY Id", (row["Id"],))
        sub_facts = _facts(cur, [s["Id"] for s in subs], oid) if subs else {}
        parent = None
        if row.get("ParentId"):
            p = _visible(cur, row["ParentId"], oid, is_admin)
            parent = {"id": p[0]["Id"], "key": f"VT-{p[0]['Id']}", "title": _d("VTasks", "Title", p[0]["Title"])} if p else None
    task = task_dict(row, today)
    import executive_protection
    history, comments = [], []
    for e in events:
        try:
            d = json.loads(_d("VTaskEvents", "Detail", e["Detail"]) or "{}")
        except ValueError:
            d = {}
        item = {"id": e["Id"], "at": _iso(e["At"]), "by": e.get("ActorName") or "VIRA", "kind": e["Kind"], "detail": d}
        (comments if e["Kind"] == "comment" else history).append(item)
    pending = _pending(facts)
    approval = None
    if pending:
        approval = {"id": pending["Id"], "kind": pending["Kind"], "approver_kind": pending["ApproverKind"],
                    "to": pending.get("ToName"), "created_at": _iso(pending["CreatedAt"]),
                    "approver": None if executive_protection.is_protected(pending.get("ApproverEmail") or "") else pending.get("ApproverName"),
                    "can_decide": may_decide(pending, oid, is_admin, today)}
    subtasks = []
    for s in subs:
        if roles_for(s, oid, sub_facts.get(s["Id"], {}), is_admin):
            d = task_dict(s, today)
            subtasks.append({k: d[k] for k in ("id", "key", "title", "status", "due", "overdue", "assignee")})
        else:
            subtasks.append({"id": None, "key": f"VT-{s['Id']}", "title": None, "status": s["Status"], "due": None,
                             "overdue": False, "assignee": None})
    task.update(roles=sorted(roles), parent=parent, subtasks=subtasks, comments=comments, history=history,
                watchers=[{"oid": w["Oid"], "email": w["Email"], "name": w["Name"]} for w in watchers],
                approval=approval, actions=actions(row, roles, facts), stage=R.escalation_stage(R.parse_due(row["DueDate"]), row["Status"], datetime.now()))
    return task


def actions(row: dict, roles: set, facts: dict) -> dict:
    """The buttons this person can use (the page shows only these)."""
    rule = _rule(row)
    moves = sorted({to for (frm, to) in R.TRANSITIONS if frm == row["Status"]
                    and R.change(rule, roles, to, reason="x", note="x", today=date.today(), new_due=date.max).ok})
    pending = _pending(facts) is not None
    assignee = "assignee" in roles or (R.self_assigned(rule) and "requester" in roles)
    return {"status": moves, "edit": sorted(f for f in R.EDITABLE if R.may_edit(rule, roles, f)),
            "comment": bool(roles), "watch": bool(roles),
            "delegate": assignee and row["Status"] in R.OPEN and not pending,
            "reassign": "requester" in roles and row["Status"] in R.OPEN + ("pending_approval", "rejected"),
            "subtask": bool(roles & {"assignee", "requester"}) and not row.get("ParentId") and row["Status"] in R.OPEN}


# ---------------------------------------------------------------- lists and search

VIEWS = ("mine", "assigned_by_me", "team", "waiting_for_my_approval", "overdue", "all")


def list_tasks(oid: str, view: str = "mine", *, status=None, priority=None, label=None, person=None, due_from=None,
               due_to=None, text=None, page: int = 0, limit: int = PAGE, is_admin: bool = False, today: date | None = None) -> dict:
    """Filters and permissions in SQL, then roles_for on each row; text is matched on the decrypted title and
    description in Python, over at most SEARCH_CAP tasks ("capped" says when that limit was reached)."""
    today = today or date.today()
    oid = str(oid or "").lower()
    if view not in VIEWS:
        view = "mine"
    where, params = [_visible_sql(is_admin)], list(_visible_params(oid))
    if view == "mine":
        where.append("t.AssigneeOid = ? AND t.AssignedAt IS NOT NULL")
        params.append(oid)
    elif view == "assigned_by_me":
        where.append("t.RequesterOid = ?")
        params.append(oid)
    elif view == "team":
        where.append("t.AssignedAt IS NOT NULL AND EXISTS (SELECT 1 FROM dbo.VTaskChain c2 WHERE c2.TaskId = t.Id AND c2.ManagerOid = ?)")
        params.append(oid)
    elif view == "waiting_for_my_approval":
        admin = " OR q.ApproverKind = 'admin'" if is_admin else ""
        where.append(f"""EXISTS (SELECT 1 FROM dbo.VTaskApprovals q WHERE q.TaskId = t.Id AND q.Status = 'pending' AND q.FromOid <> ?
                         AND (q.ApproverOid = ? OR q.EscalatedOid = ? OR (q.ApproverKind = 'receiver' AND q.ToOid = ?){admin}))""")
        params += [oid] * 4
    elif view == "overdue":
        where.append(f"((t.AssigneeOid = ? AND t.AssignedAt IS NOT NULL) OR t.RequesterOid = ?) AND t.Status IN {OPEN_SQL} AND t.DueDate < ?")
        params += [oid, oid, today]
    if status in R.STATUSES:
        where.append("t.Status = ?")
        params.append(status)
    elif status == "open":
        where.append(f"t.Status IN {OPEN_SQL}")
    if priority in R.PRIORITIES:
        where.append("t.Priority = ?")
        params.append(priority)
    if label:
        where.append("t.Labels LIKE ? ESCAPE '\\'")
        params.append("%" + json.dumps(str(label))[1:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if person:
        like = "%" + str(person).replace("%", "").replace("_", "")[:100] + "%"
        where.append("(t.AssigneeName LIKE ? OR t.AssigneeEmail LIKE ? OR t.RequesterName LIKE ? OR t.RequesterEmail LIKE ?)")
        params += [like] * 4
    for value, op in ((due_from, ">="), (due_to, "<=")):
        d = R.parse_due(value)
        if d:
            where.append(f"t.DueDate {op} ?")
            params.append(d)
    sql_where = " AND ".join(f"({w})" for w in where)
    order = "ORDER BY CASE WHEN t.DueDate IS NULL THEN 1 ELSE 0 END, t.DueDate, t.Id DESC"
    page = max(0, int(page or 0))
    needle = " ".join(str(text or "").split()).lower()
    with _tx() as cur:
        if needle:
            rows = _all(cur, f"SELECT TOP {SEARCH_CAP + 1} {TCOLS} FROM dbo.VTasks t WHERE {sql_where} ORDER BY t.Id DESC", params)
            capped = len(rows) > SEARCH_CAP
            rows = rows[:SEARCH_CAP]
            key = needle.replace(" ", "").upper()
            rows = [r for r in rows if key == f"VT-{r['Id']}" or key == f"VT{r['Id']}"
                    or needle in (_d("VTasks", "Title", r["Title"]) or "").lower()
                    or needle in (_d("VTasks", "Description", r.get("Description")) or "").lower()]
            total = len(rows)
            rows = rows[page * limit:(page + 1) * limit]
        else:
            capped = False
            total = _one(cur, f"SELECT COUNT(*) AS n FROM dbo.VTasks t WHERE {sql_where}", params)["n"]
            rows = _all(cur, f"SELECT {TCOLS} FROM dbo.VTasks t WHERE {sql_where} {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY",
                        params + [page * limit, limit])
        facts = _facts(cur, [r["Id"] for r in rows], oid) if rows else {}
    out = []
    for r in rows:
        roles = roles_for(r, oid, facts[r["Id"]], is_admin)
        if not roles:
            continue
        pending = _pending(facts[r["Id"]])
        if view == "waiting_for_my_approval" and not (pending and may_decide(pending, oid, is_admin, today)):
            continue
        d = task_dict(r, today)
        d["roles"] = sorted(roles)
        d["stage"] = R.escalation_stage(R.parse_due(r["DueDate"]), r["Status"], datetime.now())
        if pending:
            d["approval"] = {"id": pending["Id"], "kind": pending["Kind"], "to": pending.get("ToName"),
                             "can_decide": may_decide(pending, oid, is_admin, today)}
        out.append(d)
    return {"tasks": out, "total": total, "page": page, "page_size": limit, "capped": capped}


def counts(oid: str, is_admin: bool = False, today: date | None = None) -> dict:
    """For the page's tabs: approvals waiting on me, and whether I manage anyone with tasks."""
    oid = str(oid or "").lower()
    admin = " OR ApproverKind = 'admin'" if is_admin else ""
    with _tx() as cur:
        waiting = _all(cur, f"""SELECT {APPROVAL_COLS} FROM dbo.VTaskApprovals WHERE Status = 'pending' AND FromOid <> ?
                       AND (ApproverOid = ? OR EscalatedOid = ? OR (ApproverKind = 'receiver' AND ToOid = ?){admin})""", (oid,) * 4)
        team = _one(cur, "SELECT TOP 1 1 AS x FROM dbo.VTaskChain WHERE ManagerOid = ?", (oid,))
    return {"to_approve": sum(1 for a in waiting if may_decide(a, oid, is_admin, today)), "manager": bool(team)}


def involved(oid: str, is_admin: bool = False) -> bool:
    """Has this person any task they can see (assignee, approver, watcher, ...)? Opens the page during the pilot."""
    oid = str(oid or "").lower()
    if not oid:
        return False
    with _tx() as cur:
        return bool(_one(cur, f"SELECT TOP 1 t.Id FROM dbo.VTasks t WHERE {_visible_sql(is_admin)}", _visible_params(oid)))


# ---------------------------------------------------------------- approvals

def approval(approval_id: int):
    rows = _read(f"SELECT {APPROVAL_COLS} FROM dbo.VTaskApprovals WHERE Id = ?", (int(approval_id),))
    return rows[0] if rows else None


def decide(approval_id, clicker: dict, approve: bool, reason: str = "", is_admin: bool = False, chain=None,
           today: date | None = None) -> dict:
    """Approve or reject. Only the first decision counts (conditional update); the clicker's identity comes from the
    signed-in session or the Teams activity, never from the card."""
    clicker = _person(clicker)
    reason = (reason or "").strip()
    if len(reason) > MAX_REASON:
        return {"error": "reason_too_long"}
    try:
        approval_id = int(approval_id)
    except (TypeError, ValueError):
        return {"error": "not_found"}
    with _tx() as cur:
        ap = _one(cur, f"SELECT {APPROVAL_COLS} FROM dbo.VTaskApprovals WHERE Id = ?", (approval_id,))
        if not ap:
            return {"error": "not_found"}
        seen = _visible(cur, ap["TaskId"], clicker["oid"], is_admin)
        if not seen:
            return {"error": "not_found"}
        row = seen[0]
        if ap["Status"] != "pending":
            return {"error": "already_decided", "status": ap["Status"]}
        if not may_decide(ap, clicker["oid"], is_admin, today):
            return {"error": "not_allowed"}
        if not approve and not reason:
            return {"error": "needs_reason"}
        hit = _all(cur, """UPDATE dbo.VTaskApprovals SET Status = ?, Reason = ?, DecidedByOid = ?, DecidedAt = SYSUTCDATETIME()
                          OUTPUT inserted.Id WHERE Id = ? AND Status = 'pending'""",
                   ("approved" if approve else "rejected", _e("VTaskApprovals", "Reason", reason or None), clicker["oid"], approval_id))
        if not hit:
            return {"error": "already_decided"}
        tid = row["Id"]
        to = {"oid": (ap["ToOid"] or "").lower(), "email": (ap.get("ToEmail") or "").lower(), "name": ap.get("ToName") or ""}
        first = ap["Kind"] == "assign" and row["Status"] == "pending_approval"
        requester_email = row.get("RequesterEmail")
        if ap["Kind"] == "delegate":
            delegator = {"oid": (ap["FromOid"] or "").lower(), "email": (row.get("AssigneeEmail") or "").lower(),
                         "name": row.get("AssigneeName") or ""}
            if approve:
                if (row["AssigneeOid"] or "").lower() != delegator["oid"] or row["Status"] not in R.OPEN:
                    raise _Stale()
                _switch_assignee(cur, row, to, delegator["oid"], "delegate", chain)
                _add_watcher(cur, tid, delegator)
                _event(cur, tid, clicker, "delegation_approved", {"to": to["name"], "from": delegator["name"]})
                _queue(cur, tid, requester_email, "delegated", {"to": to["name"], "from": delegator["name"]}, f"VT-{tid}:delegated:{approval_id}:{requester_email}")
                _queue(cur, tid, to["email"], "assigned", {"delegated_by": delegator["name"]}, f"VT-{tid}:assigned:{approval_id}:{to['email']}")
                _queue(cur, tid, delegator["email"], "delegation_approved", {"to": to["name"]}, f"VT-{tid}:dapproved:{approval_id}:{delegator['email']}")
            else:
                _event(cur, tid, clicker, "delegation_rejected", {"to": to["name"], "reason": reason})
                _queue(cur, tid, delegator["email"], "delegation_rejected", {"to": to["name"], "reason": reason},
                       f"VT-{tid}:drejected:{approval_id}:{delegator['email']}")
        elif first:
            if approve:
                cur.execute("""UPDATE dbo.VTasks SET Status = 'todo', AssignedAt = SYSUTCDATETIME(), Version = Version + 1,
                               UpdatedAt = SYSUTCDATETIME(), LastActivityAt = SYSUTCDATETIME() WHERE Id = ?""", (tid,))
                _assign_row(cur, tid, to, (row["RequesterOid"] or "").lower(), "assign")
                _write_chain(cur, tid, chain)
                _event(cur, tid, clicker, "approved", {"kind": ap["ApproverKind"]})
                if ap["ApproverKind"] != "receiver":
                    _queue(cur, tid, to["email"], "assigned", {}, f"VT-{tid}:assigned:{approval_id}:{to['email']}")
                _queue(cur, tid, requester_email, "approved", {"by": clicker["name"]}, f"VT-{tid}:approved:{approval_id}:{requester_email}")
            else:
                cur.execute("""UPDATE dbo.VTasks SET Status = 'rejected', Version = Version + 1, UpdatedAt = SYSUTCDATETIME(),
                               LastActivityAt = SYSUTCDATETIME() WHERE Id = ?""", (tid,))
                _event(cur, tid, clicker, "rejected", {"reason": reason})
                _queue(cur, tid, requester_email, "rejected", {"reason": reason, "by": clicker["name"]},
                       f"VT-{tid}:rejected:{approval_id}:{requester_email}")
        else:                                              # reassigning a task already in progress
            if approve:
                old = {"email": (row.get("AssigneeEmail") or "").lower(), "oid": (row["AssigneeOid"] or "").lower()}
                _switch_assignee(cur, row, to, (row["RequesterOid"] or "").lower(), "reassign", chain)
                _event(cur, tid, clicker, "approved", {"kind": ap["ApproverKind"], "reassigned_to": to["name"]})
                if ap["ApproverKind"] != "receiver":
                    _queue(cur, tid, to["email"], "assigned", {}, f"VT-{tid}:assigned:{approval_id}:{to['email']}")
                _queue(cur, tid, requester_email, "approved", {"by": clicker["name"]}, f"VT-{tid}:approved:{approval_id}:{requester_email}")
                if old["oid"] and old["oid"] != to["oid"]:
                    _queue(cur, tid, old["email"], "unassigned", {"to": to["name"]}, f"VT-{tid}:unassigned:{approval_id}:{old['email']}")
            else:
                _event(cur, tid, clicker, "rejected", {"reason": reason, "reassign_to": to["name"]})
                _queue(cur, tid, requester_email, "rejected", {"reason": reason, "by": clicker["name"], "reassign": True},
                       f"VT-{tid}:rejected:{approval_id}:{requester_email}")
        return {"ok": True, "task": _row(cur, tid), "decision": "approved" if approve else "rejected", "kind": ap["Kind"]}


class _Stale(Exception):
    """The task changed under a pending delegation (finished, cancelled, reassigned): the approval can't take effect."""


def decide_safe(*args, **kwargs) -> dict:
    try:
        return decide(*args, **kwargs)
    except _Stale:
        return {"error": "stale"}


def set_escalated(approval_id: int, manager: dict | None) -> None:
    """After 3 working days: the next manager up may also decide (None: nobody to escalate to; only marks it done)."""
    m = _person(manager) if manager else {"oid": None, "email": None}
    with _tx() as cur:
        cur.execute("UPDATE dbo.VTaskApprovals SET EscalatedOid = ?, EscalatedEmail = ? WHERE Id = ? AND Status = 'pending'",
                    (m["oid"] or None, m["email"] or None, int(approval_id)))


def mark_reminded(approval_id: int) -> None:
    with _tx() as cur:
        cur.execute("UPDATE dbo.VTaskApprovals SET RemindedAt = SYSUTCDATETIME() WHERE Id = ?", (int(approval_id),))


def pending_approvals() -> list:
    return _read(f"SELECT {APPROVAL_COLS} FROM dbo.VTaskApprovals WHERE Status = 'pending' ORDER BY Id")


# ---------------------------------------------------------------- update (status, fields, comments)

class Conflict(Exception):
    """The task changed since the person loaded it (stale Version): HTTP 409, reload."""


def update(task_id, actor: dict, changes: dict, version=None, is_admin: bool = False, today: date | None = None) -> dict:
    """Every change to a task's status or fields, and comments. Returns {"ok", "task"} or {"error", ...};
    raises Conflict when `version` is stale (or someone saved in between)."""
    actor = _person(actor)
    today = today or date.today()
    changes = {k: v for k, v in (changes or {}).items() if v is not None}
    with _tx() as cur:
        seen = _visible(cur, task_id, actor["oid"], is_admin)
        if not seen:
            return {"error": "not_found"}
        row, roles, facts = seen
        tid = row["Id"]
        if version not in (None, "") and int(version) != row["Version"]:
            raise Conflict()
        rule = _rule(row)
        sets, events, messages = {}, [], []
        reason = str(changes.get("reason") or "").strip()
        if len(reason) > MAX_REASON:
            return {"error": "reason_too_long"}
        status = changes.get("status")
        if status:
            status = str(status).strip().lower()
            subs = _all(cur, f"SELECT Id FROM dbo.VTasks WHERE ParentId = ? AND Status IN {LIVE_SQL}", (tid,))
            new_due = None
            if "due" in changes:
                try:
                    new_due = clean_due(changes["due"])
                except Invalid as ex:
                    return {"error": "invalid", "message": str(ex)}
            chk = R.change(rule, roles, status, reason=reason, note=str(changes.get("completion_note") or ""),
                           open_subtasks=[f"VT-{s['Id']}" for s in subs], new_due=new_due, today=today)
            if not chk.ok:
                return {"error": chk.error, "detail": chk.detail}
            sets["Status"] = status
            for k, col in (("progress", "Progress"), ("completion_note", "CompletionNote"), ("due", "DueDate")):
                if k in chk.sets:
                    sets[col] = chk.sets[k]
            if status == "in_progress" and not row.get("StartedAt"):
                sets["StartedAt"] = _now_utc()
            if status == "done":
                sets["DoneAt"] = _now_utc()
            if row["Status"] == "done":
                sets["DoneAt"] = None
            detail = {"from": row["Status"], "to": status}
            if reason:
                detail["reason"] = reason
            if status == "done" and chk.sets.get("completion_note"):
                detail["note"] = chk.sets["completion_note"]          # the history keeps every note, also after a reopen
            if "DueDate" in sets:
                detail["due"] = sets["DueDate"].isoformat()
            events.append(("status", detail))
            if status == "cancelled":
                cur.execute("UPDATE dbo.VTaskApprovals SET Status = 'withdrawn' WHERE TaskId = ? AND Status = 'pending'", (tid,))
            self_task = R.self_assigned(rule)
            assignee_email = (row.get("AssigneeEmail") or "").lower()
            if status == "done" and not self_task:
                due = rule["due"]
                messages.append((row.get("RequesterEmail"), "completed",
                                 {"note": chk.sets.get("completion_note"), "by": actor["name"],
                                  "on_time": None if not due else today <= due}))
            elif row["Status"] == "done" and status == "in_progress" and not self_task:
                messages.append((assignee_email, "reopened", {"reason": reason, "by": actor["name"]}))
            elif status == "cancelled" and row.get("AssignedAt") and not self_task and actor["oid"] != rule["assignee_oid"]:
                messages.append((assignee_email, "cancelled", {"by": actor["name"]}))
            elif status == "blocked" and not self_task:
                messages.append((row.get("RequesterEmail"), "blocked", {"reason": reason, "by": actor["name"]}))
        for fld, col in (("progress", "Progress"), ("due", "DueDate"), ("priority", "Priority"), ("labels", "Labels"),
                         ("title", "Title"), ("description", "Description")):
            if fld not in changes or col in sets:
                continue
            if not R.may_edit(rule, roles, fld):
                return {"error": "not_allowed", "detail": {"field": fld}}
            try:
                value = {"progress": lambda v: max(0, min(100, int(v))), "due": clean_due, "priority": clean_priority,
                         "labels": clean_labels, "title": clean_title, "description": clean_description}[fld](changes[fld])
            except (Invalid, TypeError, ValueError) as ex:
                return {"error": "invalid", "message": str(ex) if isinstance(ex, Invalid) else f"{fld} is not valid"}
            old = {"Progress": row.get("Progress"), "DueDate": R.parse_due(row.get("DueDate")), "Priority": row["Priority"],
                   "Labels": _labels(row.get("Labels")), "Title": _d("VTasks", "Title", row["Title"]),
                   "Description": _d("VTasks", "Description", row.get("Description"))}[col]
            if value == old:
                continue
            sets[col] = json.dumps(value) if col == "Labels" else _e("VTasks", col, value) if col in ("Title", "Description") else value
            events.append(("edit", {"field": fld, "old": old.isoformat() if isinstance(old, date) else old,
                                    "new": value.isoformat() if isinstance(value, date) else value}))
            if fld in ("due", "priority") and actor["oid"] != rule["assignee_oid"] and row.get("AssignedAt"):
                messages.append(((row.get("AssigneeEmail") or "").lower(), f"{fld}_changed",
                                 {"old": old.isoformat() if isinstance(old, date) else old,
                                  "new": value.isoformat() if isinstance(value, date) else value, "by": actor["name"]}))
        comment = str(changes.get("comment") or "").strip()
        if comment:
            if len(comment) > MAX_COMMENT:
                return {"error": "comment_too_long", "detail": {"max": MAX_COMMENT}}
            events.append(("comment", {"text": comment}))
        if not sets and not events:
            return {"error": "nothing_to_change"}
        if sets:
            cols = ", ".join(f"{c} = ?" for c in sets)
            hit = _all(cur, f"""UPDATE dbo.VTasks SET {cols}, Version = Version + 1, UpdatedAt = SYSUTCDATETIME(),
                               LastActivityAt = SYSUTCDATETIME() OUTPUT inserted.Version WHERE Id = ? AND Version = ?""",
                       list(sets.values()) + [tid, row["Version"]])
            if not hit:
                raise Conflict()
            version_now = hit[0]["Version"]
        else:
            cur.execute("UPDATE dbo.VTasks SET LastActivityAt = SYSUTCDATETIME() WHERE Id = ?", (tid,))
            version_now = row["Version"]
        for kind, detail in events:
            _event(cur, tid, actor, kind, detail)
        for email, kind, payload in messages:
            _queue(cur, tid, email, kind, payload, f"VT-{tid}:{kind}:v{version_now}:{(email or '').lower()}")
        return {"ok": True, "task": _row(cur, tid), "roles": roles}


# ---------------------------------------------------------------- delegate, reassign, watchers

def delegation_context(task_id, oid: str, is_admin: bool = False):
    """What task_rules.delegation needs, or None when the person can't see the task."""
    with _tx() as cur:
        seen = _visible(cur, task_id, oid, is_admin)
        if not seen:
            return None
        row, roles, facts = seen
        holders = _all(cur, "SELECT Oid, Kind FROM dbo.VTaskAssignments WHERE TaskId = ?", (row["Id"],))
    return {"row": row, "roles": roles, "previous": [h["Oid"] for h in holders],
            "delegations": sum(1 for h in holders if h["Kind"] == "delegate"), "pending": _pending(facts) is not None}


def apply_delegation(task_id: int, actor: dict, receiver: dict, route, chain, note: str = "", version=None, admins=()) -> dict:
    actor, receiver = _person(actor), _person(receiver)
    note = str(note or "").strip()[:MAX_COMMENT]
    with _tx() as cur:
        row = _row(cur, task_id)
        if not row:
            return {"error": "not_found"}
        if version is not None and int(version) != row["Version"]:
            raise Conflict()
        if (row["AssigneeOid"] or "").lower() != actor["oid"] or row["Status"] not in R.OPEN or not row.get("AssignedAt"):
            return {"error": "not_allowed"}
        if _one(cur, "SELECT Id FROM dbo.VTaskApprovals WHERE TaskId = ? AND Status = 'pending'", (task_id,)):
            return {"error": "delegation_pending"}
        if route.outcome == R.DIRECT:
            _switch_assignee(cur, row, receiver, actor["oid"], "delegate", chain)
            _add_watcher(cur, task_id, actor)
            _event(cur, task_id, actor, "delegated", {"to": receiver["name"], "note": note, "route": route.row})
            requester_email = (row.get("RequesterEmail") or "").lower()
            if requester_email != actor["email"]:
                _queue(cur, task_id, requester_email, "delegated", {"to": receiver["name"], "from": actor["name"]})
            _queue(cur, task_id, receiver["email"], "assigned", {"delegated_by": actor["name"], "note": note})
            if route.info_manager:
                info = _person(route.info_manager)
                _queue(cur, task_id, info["email"], "assigned_info", {"route": route.row})
            return {"ok": True, "task": _row(cur, task_id), "pending": False}
        aid = _approval(cur, task_id, "delegate", actor["oid"], receiver, route)
        cur.execute("UPDATE dbo.VTasks SET Version = Version + 1, UpdatedAt = SYSUTCDATETIME(), LastActivityAt = SYSUTCDATETIME() WHERE Id = ?",
                    (task_id,))
        _event(cur, task_id, actor, "delegation_requested", {"to": receiver["name"], "note": note, "route": route.row,
                                                             "approver_kind": route.approver_kind})
        _route_messages(cur, task_id, route, receiver, admins, aid, "delegate")
        return {"ok": True, "task": _row(cur, task_id), "pending": True, "approval_id": aid}


def apply_reassign(task_id: int, actor: dict, receiver: dict, route, chain, version=None, admins=()) -> dict:
    """The requester gives the task to someone else: the rules ran again (task_module). Waiting approvals are withdrawn."""
    actor, receiver = _person(actor), _person(receiver)
    with _tx() as cur:
        row = _row(cur, task_id)
        if not row:
            return {"error": "not_found"}
        if version is not None and int(version) != row["Version"]:
            raise Conflict()
        if (row["RequesterOid"] or "").lower() != actor["oid"]:
            return {"error": "not_allowed"}
        if row["Status"] not in R.OPEN + ("pending_approval", "rejected"):
            return {"error": "not_allowed"}
        if (row["AssigneeOid"] or "").lower() == receiver["oid"] and row.get("AssignedAt"):
            return {"error": "same_assignee"}
        cur.execute("UPDATE dbo.VTaskApprovals SET Status = 'withdrawn' WHERE TaskId = ? AND Status = 'pending'", (task_id,))
        old = {"oid": (row["AssigneeOid"] or "").lower(), "email": (row.get("AssigneeEmail") or "").lower()}
        reached = bool(row.get("AssignedAt"))
        if route.outcome == R.DIRECT:
            _switch_assignee(cur, row, receiver, actor["oid"], "reassign", chain)
            _event(cur, task_id, actor, "reassigned", {"to": receiver["name"], "route": route.row})
            if receiver["oid"] != actor["oid"]:
                _queue(cur, task_id, receiver["email"], "assigned", {})
            if route.info_manager:
                info = _person(route.info_manager)
                _queue(cur, task_id, info["email"], "assigned_info", {"route": route.row})
            if reached and old["oid"] not in (receiver["oid"], actor["oid"]):
                _queue(cur, task_id, old["email"], "unassigned", {"to": receiver["name"]})
            return {"ok": True, "task": _row(cur, task_id), "pending": False}
        if not reached:                                     # never reached anyone: the new receiver waits for approval instead
            cur.execute("""UPDATE dbo.VTasks SET AssigneeOid = ?, AssigneeEmail = ?, AssigneeName = ?, Status = 'pending_approval',
                           Version = Version + 1, UpdatedAt = SYSUTCDATETIME(), LastActivityAt = SYSUTCDATETIME() WHERE Id = ?""",
                        (receiver["oid"], receiver["email"] or None, receiver["name"] or None, task_id))
        else:
            cur.execute("UPDATE dbo.VTasks SET Version = Version + 1, UpdatedAt = SYSUTCDATETIME(), LastActivityAt = SYSUTCDATETIME() WHERE Id = ?",
                        (task_id,))
        aid = _approval(cur, task_id, "assign", actor["oid"], receiver, route)
        _event(cur, task_id, actor, "approval_requested", {"to": receiver["name"], "route": route.row, "approver_kind": route.approver_kind})
        _route_messages(cur, task_id, route, receiver, admins, aid, "assigned")
        return {"ok": True, "task": _row(cur, task_id), "pending": True, "approval_id": aid}


def add_watcher(task_id, actor: dict, person: dict, is_admin: bool = False) -> dict:
    """Only someone who can already see the task may add a watcher."""
    actor, person = _person(actor), _person(person)
    with _tx() as cur:
        seen = _visible(cur, task_id, actor["oid"], is_admin)
        if not seen:
            return {"error": "not_found"}
        tid = seen[0]["Id"]
        _add_watcher(cur, tid, person)
        _event(cur, tid, actor, "watcher_added", {"name": person["name"]})
        return {"ok": True}


# ---------------------------------------------------------------- reports (numbers from SQL and Python only)

def report(oid: str, scope: str, start: date, end: date, today: date | None = None) -> dict:
    """mine: tasks assigned to the person. team: tasks whose assignee's chain includes the person (an HOD sees the
    department, a team lead their team); nobody can ask for another manager's team."""
    today = today or date.today()
    oid = str(oid or "").lower()
    scope = "team" if scope == "team" else "mine"
    cond = ("t.AssigneeOid = ? AND t.AssignedAt IS NOT NULL" if scope == "mine" else
            "t.AssignedAt IS NOT NULL AND EXISTS (SELECT 1 FROM dbo.VTaskChain c WHERE c.TaskId = t.Id AND c.ManagerOid = ?)")
    with _tx() as cur:
        rows = _all(cur, f"""SELECT t.Id, t.Title, t.Status, t.Priority, t.DueDate, t.AssigneeOid, t.AssigneeName, t.AssignedAt,
                           t.DoneAt FROM dbo.VTasks t WHERE {cond}""", (oid,))
        if scope == "mine":
            waiting = _all(cur, "SELECT a.Id, a.TaskId, a.CreatedAt FROM dbo.VTaskApprovals a WHERE a.Status = 'pending' AND a.FromOid = ? ORDER BY a.CreatedAt", (oid,))
        else:
            waiting = _all(cur, """SELECT a.Id, a.TaskId, a.CreatedAt FROM dbo.VTaskApprovals a WHERE a.Status = 'pending'
                                   AND (a.ApproverOid = ? OR a.EscalatedOid = ?) ORDER BY a.CreatedAt""", (oid, oid))
    open_, overdue, completed, on_time, with_due, days = 0, [], 0, 0, 0, []
    by_status, by_priority, by_person = {}, {}, {}
    for r in rows:
        status, due = r["Status"], R.parse_due(r["DueDate"])
        by_status[status] = by_status.get(status, 0) + 1
        by_priority[r["Priority"]] = by_priority.get(r["Priority"], 0) + 1
        who = by_person.setdefault(r["AssigneeName"] or r["AssigneeOid"], {"open": 0, "overdue": 0, "completed": 0})
        if status in R.OPEN:
            open_ += 1
            who["open"] += 1
        if R.is_overdue(due, status, today):
            who["overdue"] += 1
            overdue.append({"key": f"VT-{r['Id']}", "id": r["Id"], "title": _d("VTasks", "Title", r["Title"]),
                            "assignee": r["AssigneeName"], "due": due.isoformat(), "days_overdue": R.days_overdue(due, today),
                            "status": status})
        done_day = _local_date(r["DoneAt"])
        if status == "done" and done_day and start <= done_day <= end:
            completed += 1
            who["completed"] += 1
            if due:
                with_due += 1
                on_time += done_day <= due
            if r["AssignedAt"]:
                days.append((r["DoneAt"] - r["AssignedAt"]).total_seconds() / 86400)
    overdue.sort(key=lambda o: (o["due"], o["id"]))
    rate = round(100 * on_time / with_due) if with_due else None
    return {"scope": scope, "start": start.isoformat(), "end": end.isoformat(), "open": open_, "overdue": len(overdue),
            "completed": completed, "on_time_rate": rate, "on_time_text": "–" if rate is None else f"{rate}%",
            "completed_with_due": with_due, "avg_days_to_finish": round(sum(days) / len(days), 1) if days else None,
            "waiting_for_approval": len(waiting),
            "oldest_waiting": ({"key": f"VT-{waiting[0]['TaskId']}", "since": _iso(waiting[0]["CreatedAt"])} if waiting else None),
            "by_status": by_status, "by_priority": by_priority,
            "by_person": by_person if scope == "team" else {}, "overdue_tasks": overdue}


# ---------------------------------------------------------------- the background loop's queries

def claim_job(name: str) -> bool:
    """A daily or weekly job runs once even with two servers: the first to insert its name wins."""
    try:
        with _tx() as cur:
            cur.execute("INSERT INTO dbo.VTaskJobs (Name) VALUES (?)", (name[:100],))
        return True
    except Exception as ex:
        if _integrity(ex):
            return False
        raise


def queue(task_id, email: str, kind: str, payload: dict | None = None, dedup: str | None = None, event: tuple | None = None) -> bool:
    """One message from the background loop, in its own transaction; the history event is written only the first time
    (when the DedupKey was new). True when the message was new."""
    with _tx() as cur:
        inserted = _queue(cur, task_id, email, kind, payload, dedup)
        if inserted and event and task_id:
            _event(cur, task_id, None, event[0], event[1])
        return inserted


def workload(oid: str, today: date | None = None) -> tuple:
    """(open, overdue) tasks the person already has, for the approver's card."""
    today = today or date.today()
    rows = _read(f"""SELECT COUNT(*) AS n, SUM(CASE WHEN DueDate < ? THEN 1 ELSE 0 END) AS late FROM dbo.VTasks
                     WHERE AssigneeOid = ? AND AssignedAt IS NOT NULL AND Status IN {OPEN_SQL}""", (today, str(oid or "").lower()))
    return (rows[0]["n"] or 0, rows[0]["late"] or 0) if rows else (0, 0)


def open_tasks() -> list:
    """Every open task (todo, in progress, blocked) with what the loop needs (no text)."""
    return _read(f"SELECT {COLS} FROM dbo.VTasks WHERE Status IN {OPEN_SQL} AND AssignedAt IS NOT NULL")


def rows_by_id(ids) -> dict:
    out = {}
    for part in _chunks(ids):
        for r in _read(f"SELECT {COLS} FROM dbo.VTasks WHERE Id IN ({','.join('?' * len(part))})", part):
            out[r["Id"]] = r
    return out


def chains(task_ids) -> dict:
    """task id -> its assignee's managers (level order) from VTaskChain."""
    out = {}
    for part in _chunks(task_ids):
        for r in _read(f"""SELECT TaskId, ManagerOid, Level, ManagerEmail, ManagerName FROM dbo.VTaskChain
                           WHERE TaskId IN ({','.join('?' * len(part))}) ORDER BY TaskId, Level""", part):
            out.setdefault(r["TaskId"], []).append({"oid": r["ManagerOid"], "email": r["ManagerEmail"], "name": r["ManagerName"],
                                                    "level": r["Level"]})
    return out


def team_managers() -> list:
    return _read("""SELECT DISTINCT c.ManagerOid, c.ManagerEmail, c.ManagerName FROM dbo.VTaskChain c
                     JOIN dbo.VTasks t ON t.Id = c.TaskId WHERE t.AssignedAt IS NOT NULL AND c.ManagerEmail IS NOT NULL""")


def refresh_chain(assignee_oid: str, chain) -> int:
    """Overnight: write the assignee's current managers on all their open tasks. chain None (directory failed): keep."""
    if chain is None:
        return 0
    with _tx() as cur:
        ids = [r["Id"] for r in _all(cur, f"SELECT Id FROM dbo.VTasks WHERE AssigneeOid = ? AND Status IN {LIVE_SQL} AND AssignedAt IS NOT NULL",
                                     (assignee_oid,))]
        for tid in ids:
            _write_chain(cur, tid, chain)
    return len(ids)


def last_reason(task_id: int):
    """Why the task is blocked (the reason of the last move to blocked), for reminder messages."""
    rows = _read("""SELECT TOP 1 Detail FROM dbo.VTaskEvents WHERE TaskId = ? AND Kind = 'status' ORDER BY Id DESC""", (task_id,))
    if not rows:
        return None
    try:
        d = json.loads(_d("VTaskEvents", "Detail", rows[0]["Detail"]) or "{}")
    except ValueError:
        return None
    return d.get("reason") if d.get("to") == "blocked" else None


OUTBOX_COLS = "Id, TaskId, ToEmail, Kind, Payload, DedupKey, Status, Attempts, NextTryAt, TeamsOk, EmailOk"


def claim_outbox(limit: int = 30, seconds: int = 300) -> list:
    """Take waiting messages (and ones a stopped server left in 'sending') for this server."""
    with _tx() as cur:
        rows = _all(cur, f"""UPDATE TOP ({int(limit)}) dbo.VTaskOutbox SET Status = 'sending',
                            ClaimedUntil = DATEADD(second, ?, SYSUTCDATETIME())
                            OUTPUT inserted.Id, inserted.TaskId, inserted.ToEmail, inserted.Kind, inserted.Payload, inserted.DedupKey,
                                   inserted.Attempts, inserted.TeamsOk, inserted.EmailOk, inserted.CreatedAt
                            WHERE (Status = 'waiting' AND (NextTryAt IS NULL OR NextTryAt <= SYSUTCDATETIME()))
                               OR (Status = 'sending' AND ClaimedUntil < SYSUTCDATETIME())""", (seconds,))
    for r in rows:
        try:
            r["Payload"] = json.loads(_d("VTaskOutbox", "Payload", r["Payload"]) or "{}")
        except ValueError:
            r["Payload"] = {}
    return rows


def finish_outbox(outbox_id: int, status: str, attempts: int, teams_ok=None, email_ok=None, error: str = None,
                  retry_minutes: int | None = None, task_id=None, event: tuple | None = None) -> None:
    with _tx() as cur:
        cur.execute("""UPDATE dbo.VTaskOutbox SET Status = ?, Attempts = ?, TeamsOk = ?, EmailOk = ?, Error = ?, ClaimedUntil = NULL,
                       NextTryAt = CASE WHEN ? IS NULL THEN NextTryAt ELSE DATEADD(minute, ?, SYSUTCDATETIME()) END WHERE Id = ?""",
                    (status, attempts, teams_ok, email_ok, (error or None) and str(error)[:500], retry_minutes, retry_minutes or 0, outbox_id))
        if event and task_id:
            _event(cur, task_id, None, event[0], event[1])
