"""Employee Reimbursement: the tables, queries and transactions.

- Every change is one transaction (_tx): the claim, its receipts, approval, history event and messages are saved
  together or not at all. A claim row carries a Version; a change made on an old version is refused (Conflict).
- Titles, notes, merchants, invoice numbers, item descriptions, OCR text, reasons, payment references and messages are
  encrypted with chatlog_crypto, each bound to its table and column. Amounts, dates, currency and category stay
  plain, because reports add them up in SQL.
- Who may see a claim is decided by reimbursement_rules.can_see on every read. Someone who may not see it gets the
  same "not found" as for a claim that doesn't exist. Receipts and their files follow their claim.
- Every change locks the claim row first, then its receipts, so two changes to one claim wait for each other. A transaction
  SQL Server still ends as a deadlock victim is run again (_again).
- Timestamps are UTC and written by Python. DATE values are sent as YYYY-MM-DD text: the old "SQL Server" ODBC driver,
  which VIRA can fall back to, refuses date parameters.
"""
import functools
import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import access_module as A
import chatlog_crypto
import reimbursement_rules as R

MAX_RECEIPTS, PAGE, SEARCH_CAP, MAX_OPEN_DRAFTS, EXPORT_CAP = 10, 25, 2000, 20, 10_000
OCR_ATTEMPTS, OCR_LEASE_SECONDS = 3, 900
WORKING = ("queued", "reading", "understanding")        # OcrStatus while VIRA is still busy with a receipt


def enabled() -> bool:
    """VIRA_REIMBURSEMENT: on unless it is switched off."""
    return os.getenv("VIRA_REIMBURSEMENT", "").strip().lower() not in ("off", "false", "0", "no")


def settings() -> dict:
    """From config.py (read when used: importing config connects to the database). Tests replace this."""
    import config
    return {"ollama_url": config.OLLAMA_BASE_URL, "ollama_model": config.OLLAMA_MODEL, "ollama_timeout": config.OLLAMA_TIMEOUT_SECONDS,
            "categories": list(config.REIMBURSEMENT_CATEGORIES), "max_mb": config.REIMBURSEMENT_MAX_MB,
            "separate": config.REIMBURSEMENT_SEPARATE_APPROVERS, "notify": config.REIMBURSEMENT_NOTIFY}


class Conflict(Exception):
    """Someone else changed the claim since it was read."""


class Refused(Exception):
    """The change isn't allowed; code says why (reimbursement_module.ERRORS has the wording)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------- tables

_TABLES = [
    ("ReimbClaims", """CREATE TABLE dbo.ReimbClaims (
        Id INT IDENTITY(1,1) PRIMARY KEY,
        OwnerOid NVARCHAR(64) NOT NULL, OwnerEmail NVARCHAR(320) NULL, OwnerName NVARCHAR(200) NULL, Department NVARCHAR(200) NULL,
        Title NVARCHAR(MAX) NULL, Notes NVARCHAR(MAX) NULL, Currency NVARCHAR(3) NULL, Total DECIMAL(18,2) NOT NULL DEFAULT 0,
        Status NVARCHAR(12) NOT NULL, Reached INT NOT NULL DEFAULT 0, Round INT NOT NULL DEFAULT 0, Version INT NOT NULL DEFAULT 1,
        NoManager INT NOT NULL DEFAULT 0,
        ManagerOid NVARCHAR(64) NULL, ManagerEmail NVARCHAR(320) NULL, ManagerName NVARCHAR(200) NULL,
        SubmittedAt DATETIME2 NULL, StageAt DATETIME2 NULL, CompletedAt DATETIME2 NULL,
        PaidOn DATE NULL, PaidMethod NVARCHAR(40) NULL, PaidReference NVARCHAR(MAX) NULL,
        CreatedAt DATETIME2 NOT NULL, UpdatedAt DATETIME2 NOT NULL)""",
     ("CREATE INDEX IX_ReimbClaims_Owner ON dbo.ReimbClaims (OwnerOid, Status)",
      "CREATE INDEX IX_ReimbClaims_Manager ON dbo.ReimbClaims (ManagerOid, Status)",
      "CREATE INDEX IX_ReimbClaims_Status ON dbo.ReimbClaims (Status, SubmittedAt)")),
    ("ReimbReceipts", """CREATE TABLE dbo.ReimbReceipts (
        Id INT IDENTITY(1,1) PRIMARY KEY, ClaimId INT NOT NULL,
        FileName NVARCHAR(MAX) NOT NULL, ContentType NVARCHAR(60) NOT NULL, SizeBytes INT NOT NULL, Sha256 NVARCHAR(64) NOT NULL,
        Data VARBINARY(MAX) NOT NULL,
        OcrStatus NVARCHAR(14) NOT NULL, OcrError NVARCHAR(400) NULL, OcrText NVARCHAR(MAX) NULL, OcrConfidence INT NULL,
        AiJson NVARCHAR(MAX) NULL, Attempts INT NOT NULL DEFAULT 0, ClaimToken NVARCHAR(32) NULL, ClaimedUntil DATETIME2 NULL,
        Merchant NVARCHAR(MAX) NULL, TxDate DATE NULL, InvoiceNo NVARCHAR(MAX) NULL, Currency NVARCHAR(3) NULL,
        Subtotal DECIMAL(18,2) NULL, Tax DECIMAL(18,2) NULL, Total DECIMAL(18,2) NULL, Category NVARCHAR(60) NULL,
        Reviewed INT NOT NULL DEFAULT 0, DupKey NVARCHAR(64) NULL,
        CreatedAt DATETIME2 NOT NULL, UpdatedAt DATETIME2 NOT NULL)""",
     ("CREATE INDEX IX_ReimbReceipts_Claim ON dbo.ReimbReceipts (ClaimId)",
      "CREATE INDEX IX_ReimbReceipts_Ocr ON dbo.ReimbReceipts (OcrStatus, Id)",
      "CREATE INDEX IX_ReimbReceipts_Sha ON dbo.ReimbReceipts (Sha256)",
      "CREATE INDEX IX_ReimbReceipts_Dup ON dbo.ReimbReceipts (DupKey)")),
    ("ReimbItems", """CREATE TABLE dbo.ReimbItems (
        Id INT IDENTITY(1,1) PRIMARY KEY, ReceiptId INT NOT NULL, Position INT NOT NULL,
        Description NVARCHAR(MAX) NULL, Quantity DECIMAL(18,2) NULL, UnitPrice DECIMAL(18,2) NULL, Amount DECIMAL(18,2) NULL)""",
     ("CREATE INDEX IX_ReimbItems_Receipt ON dbo.ReimbItems (ReceiptId, Position)",)),
    ("ReimbApprovals", """CREATE TABLE dbo.ReimbApprovals (
        Id INT IDENTITY(1,1) PRIMARY KEY, ClaimId INT NOT NULL, Round INT NOT NULL, Stage NVARCHAR(12) NOT NULL,
        Decision NVARCHAR(10) NOT NULL, ByOid NVARCHAR(64) NOT NULL, ByEmail NVARCHAR(320) NULL, ByName NVARCHAR(200) NULL,
        Reason NVARCHAR(MAX) NULL, At DATETIME2 NOT NULL)""",
     ("CREATE INDEX IX_ReimbApprovals_Claim ON dbo.ReimbApprovals (ClaimId, Round)",
      "CREATE INDEX IX_ReimbApprovals_By ON dbo.ReimbApprovals (ByOid)",
      "CREATE UNIQUE INDEX UX_ReimbApprovals_Stage ON dbo.ReimbApprovals (ClaimId, Round, Stage)")),
    ("ReimbEvents", """CREATE TABLE dbo.ReimbEvents (
        Id INT IDENTITY(1,1) PRIMARY KEY, ClaimId INT NOT NULL, At DATETIME2 NOT NULL,
        ActorOid NVARCHAR(64) NULL, ActorName NVARCHAR(200) NULL, Kind NVARCHAR(30) NOT NULL, Detail NVARCHAR(MAX) NULL)""",
     ("CREATE INDEX IX_ReimbEvents_Claim ON dbo.ReimbEvents (ClaimId, Id)",)),
    ("ReimbMessages", """CREATE TABLE dbo.ReimbMessages (
        Id INT IDENTITY(1,1) PRIMARY KEY, ClaimId INT NOT NULL, ToEmail NVARCHAR(320) NOT NULL, Kind NVARCHAR(30) NOT NULL,
        Payload NVARCHAR(MAX) NULL, Status NVARCHAR(10) NOT NULL, Attempts INT NOT NULL DEFAULT 0, NextTryAt DATETIME2 NULL,
        ClaimToken NVARCHAR(32) NULL, ClaimedUntil DATETIME2 NULL, Error NVARCHAR(300) NULL, ReadAt DATETIME2 NULL,
        CreatedAt DATETIME2 NOT NULL)""",
     ("CREATE INDEX IX_ReimbMessages_To ON dbo.ReimbMessages (ToEmail, Id)",
      "CREATE INDEX IX_ReimbMessages_Status ON dbo.ReimbMessages (Status, NextTryAt)")),
]
_ready, _making = False, threading.Lock()


def _ensure() -> None:
    """Creates the tables the first time the feature is used: one transaction, one server at a time, so a table never
    exists without its indexes."""
    global _ready
    if _ready:
        return
    if not enabled():
        raise RuntimeError("Reimbursements are off")
    with _making:
        if _ready:
            return
        with _transaction() as cur:
            lock = _one(cur, "SET NOCOUNT ON; DECLARE @r INT; EXEC @r = sp_getapplock @Resource = 'vira.reimbursement.tables', "
                             "@LockMode = 'Exclusive', @LockTimeout = 60000; SELECT @r AS r")
            if lock["r"] < 0:
                raise RuntimeError("Another server is still creating the reimbursement tables")
            for name, table, indexes in _TABLES:
                if _one(cur, f"SELECT OBJECT_ID('dbo.{name}', 'U') AS id")["id"] is None:
                    for statement in (table, *indexes):
                        cur.execute(statement)
        _ready = True


# ---------------------------------------------------------------- helpers

@contextmanager
def _transaction():
    """One transaction on one connection: committed at the end, rolled back on any error."""
    conn = A._connect()
    try:
        conn.autocommit = False
        yield conn.cursor()
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            conn.close()
        raise
    finally:
        try:                                               # connections are pooled: the next user expects autocommit
            conn.autocommit = True
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def _tx():
    _ensure()
    return _transaction()


def _again(f):
    """Runs f, one whole transaction, again when SQL Server chose it as a deadlock victim: nothing of it was saved."""
    @functools.wraps(f)
    def run(*args, **kwargs):
        for tried in range(3):
            try:
                return f(*args, **kwargs)
            except Exception as ex:
                if tried == 2 or not ex.args or ex.args[0] != "40001":
                    raise
                time.sleep(0.1 * (tried + 1))
    return run


def _all(cur, sql: str, params=()) -> list:
    cur.execute(sql, tuple(params))
    if not cur.description:
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _one(cur, sql: str, params=()):
    rows = _all(cur, sql, params)
    return rows[0] if rows else None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _e(table: str, column: str, value):
    return None if value is None else chatlog_crypto.encrypt(value, column, table)


def _d(table: str, column: str, value):
    return None if value is None else chatlog_crypto.decrypt(value, column, table)


def _j(value, default):
    try:
        return json.loads(value) if value else default
    except ValueError:
        return default


def _dec(value):
    return None if value is None else Decimal(str(value)).quantize(Decimal("0.01"))


def _date(value):
    if value is None or type(value) is date:
        return value
    return value.date() if isinstance(value, datetime) else date.fromisoformat(str(value)[:10])


def _time(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _iso(value):
    return None if value is None else _time(value).isoformat(timespec="seconds") + "Z"


def money(value):
    return None if value is None else str(_dec(value))


def _marks(items) -> str:
    return ",".join("?" * len(items))


def key(claim_id) -> str:
    return f"RC-{claim_id}"


COLS = ("Id, OwnerOid, OwnerEmail, OwnerName, Department, Title, Notes, Currency, Total, Status, Reached, Round, Version, NoManager, "
        "ManagerOid, ManagerEmail, ManagerName, SubmittedAt, StageAt, CompletedAt, PaidOn, PaidMethod, PaidReference, CreatedAt, UpdatedAt")
CCOLS = ", ".join("c." + c.strip() for c in COLS.split(","))
RCOLS = ("Id, ClaimId, FileName, ContentType, SizeBytes, Sha256, OcrStatus, OcrError, OcrText, OcrConfidence, AiJson, Merchant, TxDate, "
         "InvoiceNo, Currency, Subtotal, Tax, Total, Category, Reviewed, DupKey, CreatedAt")


def _claim(cur, claim_id):
    try:
        claim_id = int(claim_id)
    except (TypeError, ValueError):
        return None
    return _one(cur, f"SELECT {COLS} FROM dbo.ReimbClaims WHERE Id = ?", (claim_id,))


def _facts(row: dict) -> dict:
    return {"owner_oid": row["OwnerOid"], "manager_oid": row["ManagerOid"], "status": row["Status"], "reached": row["Reached"]}


def _visible(cur, claim_id, actor: dict):
    """The claim row if this person may see it, else None."""
    row = _claim(cur, claim_id)
    if not row:
        return None
    before = _one(cur, "SELECT COUNT(*) AS n FROM dbo.ReimbApprovals WHERE ClaimId = ? AND ByOid = ?", (row["Id"], actor["oid"]))["n"]
    return row if R.can_see(_facts(row), actor, bool(before)) else None


def _need(cur, claim_id, actor: dict) -> dict:
    row = _visible(cur, claim_id, actor)
    if not row:
        raise Refused("not_found")
    return row


def _event(cur, claim_id: int, actor: dict | None, kind: str, detail: dict | None = None) -> None:
    cur.execute("INSERT INTO dbo.ReimbEvents (ClaimId, At, ActorOid, ActorName, Kind, Detail) VALUES (?, ?, ?, ?, ?, ?)",
                (claim_id, _now(), (actor or {}).get("oid"), ((actor or {}).get("name") or "")[:200] or (None if actor else "VIRA"), kind,
                 _e("ReimbEvents", "Detail", json.dumps(detail or {}, default=str))))


def _message(cur, claim_id: int, email: str, kind: str, payload: dict) -> None:
    """One message: shown on the page at once, and sent by reimbursement_notify unless messages are off ('held'). It keeps
    the claim's title and amount as they are now: whoever gets it may not be allowed to see later changes."""
    email = str(email or "").strip().lower()
    if email:
        now = claim_dict(_claim(cur, claim_id))
        payload = {**payload, "claim": {"title": now["title"], "currency": now["currency"], "total": now["total"], "owner": now["owner"]["name"]}}
        cur.execute("INSERT INTO dbo.ReimbMessages (ClaimId, ToEmail, Kind, Payload, Status, CreatedAt) VALUES (?, ?, ?, ?, ?, ?)",
                    (claim_id, email[:320], kind, _e("ReimbMessages", "Payload", json.dumps(payload, default=str)),
                     "waiting" if settings()["notify"] else "held", _now()))


def _change(cur, row: dict, version, **values) -> None:
    """Updates the claim if it is still as it was read (and as the person saw it, when version is given)."""
    if version is not None and str(version) != str(row["Version"]):
        raise Conflict()
    values["UpdatedAt"] = _now()
    cur.execute(f"UPDATE dbo.ReimbClaims SET {', '.join(k + ' = ?' for k in values)}, Version = Version + 1 "
                "WHERE Id = ? AND Version = ? AND Status = ?", tuple(values.values()) + (row["Id"], row["Version"], row["Status"]))
    if cur.rowcount != 1:
        raise Conflict()


def _own_editable(cur, claim_id, me: dict) -> dict:
    """The person's own claim, locked for a change to its receipts. Locked before it is read, so another change waits its turn."""
    cur.execute("UPDATE dbo.ReimbClaims SET Version = Version WHERE Id = ? AND OwnerOid = ?", (int(claim_id), me["oid"]))
    row = _claim(cur, claim_id)
    if not row or row["OwnerOid"] != me["oid"]:
        raise Refused("not_found")
    if row["Status"] not in R.EDITABLE:
        raise Refused("not_editable")
    _change(cur, row, None)
    return row


def _retotal(cur, claim_id: int) -> None:
    """The claim's total and currency from its receipts (the currency only when they agree)."""
    rows = _all(cur, "SELECT Currency, Total FROM dbo.ReimbReceipts WHERE ClaimId = ?", (claim_id,))
    currencies = {r["Currency"] for r in rows if r["Currency"]}
    total = sum((_dec(r["Total"]) for r in rows if r["Total"] is not None), Decimal(0)) if len(currencies) <= 1 else Decimal(0)
    cur.execute("UPDATE dbo.ReimbClaims SET Total = ?, Currency = ? WHERE Id = ?",
                (total, next(iter(currencies)) if len(currencies) == 1 else None, claim_id))


# ---------------------------------------------------------------- claims as dicts

def claim_dict(row: dict) -> dict:
    return {"id": row["Id"], "key": key(row["Id"]), "title": _d("ReimbClaims", "Title", row["Title"]) or "", "status": row["Status"],
            "owner": {"oid": row["OwnerOid"], "name": row["OwnerName"], "email": row["OwnerEmail"]}, "department": row["Department"] or "",
            "manager": {"oid": row["ManagerOid"], "name": row["ManagerName"]} if row["ManagerOid"] else None, "no_manager": bool(row["NoManager"]),
            "currency": row["Currency"], "total": money(row["Total"]), "round": row["Round"], "version": row["Version"],
            "submitted_at": _iso(row["SubmittedAt"]), "stage_at": _iso(row["StageAt"]), "completed_at": _iso(row["CompletedAt"]),
            "created_at": _iso(row["CreatedAt"]), "updated_at": _iso(row["UpdatedAt"])}


FIELDS = ("merchant", "date", "invoice_no", "currency", "subtotal", "tax", "total", "category")


def _receipt_values(r: dict) -> dict:
    return {"merchant": _d("ReimbReceipts", "Merchant", r["Merchant"]), "date": _date(r["TxDate"]),
            "invoice_no": _d("ReimbReceipts", "InvoiceNo", r["InvoiceNo"]), "currency": r["Currency"], "subtotal": _dec(r["Subtotal"]),
            "tax": _dec(r["Tax"]), "total": _dec(r["Total"]), "category": r["Category"]}


def _plain(values: dict) -> dict:
    return {k: None if v is None else v.isoformat() if isinstance(v, date) else str(v) for k, v in values.items()}


def receipt_dict(r: dict, items: list) -> dict:
    values = _receipt_values(r)
    ai = _j(_d("ReimbReceipts", "AiJson", r["AiJson"]), {})
    read = ai.get("fields") or {}
    shown = _plain(values)
    changed = [{"field": f, "read": read.get(f), "now": shown[f]} for f in FIELDS
               if r["Reviewed"] and (read.get(f) or None) != shown[f]] if read else []
    return {"id": r["Id"], "name": _d("ReimbReceipts", "FileName", r["FileName"]), "type": r["ContentType"], "size": r["SizeBytes"],
            "status": r["OcrStatus"], "error": r["OcrError"], "text": _d("ReimbReceipts", "OcrText", r["OcrText"]) or "",
            "confidence": r["OcrConfidence"], "fields": shown, "items": items, "reviewed": bool(r["Reviewed"]),
            "notes": ai.get("notes") or [], "changed": changed, "by_hand": bool(r["Reviewed"] and not read),
            "warnings": R.receipt_warnings({**values, "items": [{"amount": _dec(i["amount"])} for i in items]}),
            "missing": R.missing(values), "url": f"/api/web/reimbursements/receipts/{r['Id']}/file"}


def _receipts(cur, claim_id: int) -> list:
    rows = _all(cur, f"SELECT {RCOLS} FROM dbo.ReimbReceipts WHERE ClaimId = ? ORDER BY Id", (claim_id,))
    items = {}
    if rows:
        ids = [r["Id"] for r in rows]
        for i in _all(cur, f"SELECT ReceiptId, Description, Quantity, UnitPrice, Amount FROM dbo.ReimbItems WHERE ReceiptId IN ({_marks(ids)}) "
                           "ORDER BY ReceiptId, Position", ids):
            items.setdefault(i["ReceiptId"], []).append({"description": _d("ReimbItems", "Description", i["Description"]) or "",
                                                         "quantity": money(i["Quantity"]), "unit_price": money(i["UnitPrice"]),
                                                         "amount": money(i["Amount"])})
    return [(r, receipt_dict(r, items.get(r["Id"], []))) for r in rows]


def _duplicates(cur, claim: dict, r: dict, own_only: bool) -> list:
    """Other claims with the same file, or the same merchant, date, total and currency. Its owner only hears about
    their own claims; approvers hear about everyone's (claim numbers only)."""
    sql = """SELECT DISTINCT c.Id FROM dbo.ReimbReceipts r JOIN dbo.ReimbClaims c ON c.Id = r.ClaimId
             WHERE r.Id <> ? AND c.Id <> ? AND (r.Sha256 = ? OR r.DupKey = ?) AND c.Status NOT IN ('cancelled', 'rejected')"""
    params = [r["Id"], claim["Id"], r["Sha256"], r["DupKey"] or "-"]
    if own_only:
        sql, params = sql + " AND c.OwnerOid = ?", params + [claim["OwnerOid"]]
    else:
        sql += " AND c.Status <> 'draft'"
    return [key(x["Id"]) for x in _all(cur, sql, params)][:5]


@_again
def detail(claim_id, actor: dict):
    """Everything the claim page shows, or None when this person may not see it."""
    with _tx() as cur:
        row = _visible(cur, claim_id, actor)
        if not row:
            return None
        out = claim_dict(row)
        owner = row["OwnerOid"] == actor["oid"]
        out["notes"] = _d("ReimbClaims", "Notes", row["Notes"]) or ""
        out["receipts"], keys = [], []
        for raw, rec in _receipts(cur, row["Id"]):
            rec["duplicates"] = _duplicates(cur, row, raw, owner)
            out["receipts"].append(rec)
            keys.append(raw["DupKey"])
        for rec, dup in zip(out["receipts"], keys):        # the same receipt photographed twice in this claim
            rec["twice"] = bool(dup) and keys.count(dup) > 1
        out["approvals"] = [{"round": a["Round"], "stage": a["Stage"], "decision": a["Decision"], "by": a["ByName"], "at": _iso(a["At"]),
                             "reason": _d("ReimbApprovals", "Reason", a["Reason"]) or ""}
                            for a in _all(cur, "SELECT * FROM dbo.ReimbApprovals WHERE ClaimId = ? ORDER BY Id", (row["Id"],))]
        out["history"] = [{"kind": e["Kind"], "by": e["ActorName"], "at": _iso(e["At"]),
                           "detail": _j(_d("ReimbEvents", "Detail", e["Detail"]), {})}
                          for e in _all(cur, "SELECT * FROM dbo.ReimbEvents WHERE ClaimId = ? ORDER BY Id", (row["Id"],))]
        out["payment"] = {"on": str(_date(row["PaidOn"])), "method": row["PaidMethod"],
                          "reference": _d("ReimbClaims", "PaidReference", row["PaidReference"]) or ""} if row["PaidOn"] else None
        out["mine"] = owner
        out["can"] = {a: not R.act(row["Status"], a, actor, _facts(row), _approved_by(cur, row), settings()["separate"])[1] for a in R.ACTIONS}
        blocked = R.act(row["Status"], "approve", actor, _facts(row), _approved_by(cur, row), settings()["separate"])[1]
        out["blocked"] = blocked if blocked in ("same_approver", "own_claim") and R.holds_stage(row["Status"], actor, _facts(row)) else None
        return out


def _approved_by(cur, row: dict) -> list:
    return [a["ByOid"] for a in _all(cur, "SELECT ByOid FROM dbo.ReimbApprovals WHERE ClaimId = ? AND Round = ? AND Decision = 'approved'",
                                     (row["Id"], row["Round"]))]


# ---------------------------------------------------------------- the owner: claims and receipts

@_again
def create_claim(me: dict, title=None, department: str = "") -> int:
    title = R.text(title, "title", R.MAX_TITLE)
    with _tx() as cur:
        n = _one(cur, "SELECT COUNT(*) AS n FROM dbo.ReimbClaims WHERE OwnerOid = ? AND Status = 'draft'", (me["oid"],))["n"]
        if n >= MAX_OPEN_DRAFTS:
            raise Refused("too_many_drafts")
        now = _now()
        cur.execute("""INSERT INTO dbo.ReimbClaims (OwnerOid, OwnerEmail, OwnerName, Department, Title, Status, CreatedAt, UpdatedAt)
                       OUTPUT inserted.Id VALUES (?, ?, ?, ?, ?, 'draft', ?, ?)""",
                    (me["oid"], me["email"], (me["name"] or "")[:200], (department or "")[:200] or None, _e("ReimbClaims", "Title", title), now, now))
        claim_id = int(cur.fetchone()[0])
        _event(cur, claim_id, me, "created")
        return claim_id


@_again
def update_claim(claim_id, me: dict, title=None, notes=None) -> None:
    title, notes = R.text(title, "title", R.MAX_TITLE), R.long_text(notes, "note", R.MAX_NOTES)
    with _tx() as cur:
        row = _own_editable(cur, claim_id, me)
        cur.execute("UPDATE dbo.ReimbClaims SET Title = ?, Notes = ? WHERE Id = ?",
                    (_e("ReimbClaims", "Title", title), _e("ReimbClaims", "Notes", notes), row["Id"]))


@_again
def delete_claim(claim_id, me: dict) -> None:
    """A draft that was never sent is deleted with its receipts. Anything sent once stays (cancel it instead)."""
    with _tx() as cur:
        row = _own_editable(cur, claim_id, me)
        if row["Status"] != R.DRAFT or row["Round"]:
            raise Refused("was_submitted")
        cid = row["Id"]
        cur.execute("DELETE FROM dbo.ReimbItems WHERE ReceiptId IN (SELECT Id FROM dbo.ReimbReceipts WHERE ClaimId = ?)", (cid,))
        for table in ("ReimbReceipts", "ReimbEvents", "ReimbMessages"):
            cur.execute(f"DELETE FROM dbo.{table} WHERE ClaimId = ?", (cid,))
        cur.execute("DELETE FROM dbo.ReimbClaims WHERE Id = ?", (cid,))


@_again
def add_receipt(claim_id, me: dict, name: str, kind: str, data: bytes) -> int:
    sha = hashlib.sha256(data).hexdigest()
    with _tx() as cur:
        row = _own_editable(cur, claim_id, me)
        have = _all(cur, "SELECT Sha256 FROM dbo.ReimbReceipts WHERE ClaimId = ?", (row["Id"],))
        if len(have) >= MAX_RECEIPTS:
            raise Refused("too_many_receipts")
        if sha in {h["Sha256"] for h in have}:
            raise Refused("same_file")
        now = _now()
        cur.execute("""INSERT INTO dbo.ReimbReceipts (ClaimId, FileName, ContentType, SizeBytes, Sha256, Data, OcrStatus, CreatedAt, UpdatedAt)
                       OUTPUT inserted.Id VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                    (row["Id"], _e("ReimbReceipts", "FileName", name[:200] or "receipt"), kind, len(data), sha, data, now, now))
        rid = int(cur.fetchone()[0])
        _event(cur, row["Id"], me, "receipt_added", {"name": name[:200]})
        return rid


def _own_receipt(cur, receipt_id, me: dict) -> tuple:
    found = _one(cur, "SELECT ClaimId FROM dbo.ReimbReceipts WHERE Id = ?", (int(receipt_id),))
    if not found:
        raise Refused("not_found")
    row = _own_editable(cur, found["ClaimId"], me)
    r = _one(cur, f"SELECT {RCOLS} FROM dbo.ReimbReceipts WHERE Id = ?", (int(receipt_id),))
    if not r:                                              # removed while waiting for the lock
        raise Refused("not_found")
    return row, r


@_again
def delete_receipt(receipt_id, me: dict) -> None:
    with _tx() as cur:
        row, r = _own_receipt(cur, receipt_id, me)
        cur.execute("DELETE FROM dbo.ReimbItems WHERE ReceiptId = ?", (r["Id"],))
        cur.execute("DELETE FROM dbo.ReimbReceipts WHERE Id = ?", (r["Id"],))
        _retotal(cur, row["Id"])
        _event(cur, row["Id"], me, "receipt_removed", {"name": _d("ReimbReceipts", "FileName", r["FileName"])})


def clean_fields(body: dict, categories, today: date) -> tuple:
    """(values, items) typed or confirmed by the person. Raises R.Invalid with a message for them."""
    category = R.text(body.get("category"), "category", 60)
    if category and category not in categories:
        raise R.Invalid("Choose a category from the list.")
    values = {"merchant": R.text(body.get("merchant"), "merchant"), "date": R.day(body.get("date"), "date", today),
              "invoice_no": R.text(body.get("invoice_no"), "invoice number", 80), "currency": R.currency_code(body.get("currency")),
              "subtotal": R.amount(body.get("subtotal"), "subtotal"), "tax": R.amount(body.get("tax"), "tax"),
              "total": R.amount(body.get("total"), "total"), "category": category}
    raw = body.get("items") or []
    if not isinstance(raw, list) or len(raw) > R.MAX_ITEMS:
        raise R.Invalid(f"A receipt can have at most {R.MAX_ITEMS} items.")
    items = []
    for i in raw:
        i = i if isinstance(i, dict) else {}
        item = {"description": R.text(i.get("description"), "item description"), "quantity": R.amount(i.get("quantity"), "item quantity"),
                "unit_price": R.amount(i.get("unit_price"), "item price"), "amount": R.amount(i.get("amount"), "item amount")}
        if any(v is not None for v in item.values()):
            items.append(item)
    return values, items


def _dup_key(v: dict):
    if not (v["merchant"] and v["date"] and v["total"] is not None):
        return None
    merchant = "".join(ch for ch in v["merchant"].lower() if ch.isalnum())
    return hashlib.sha256(f"{merchant}|{v['date'].isoformat()}|{v['total']}|{v['currency'] or ''}".encode()).hexdigest()


def _write_values(cur, receipt_id: int, v: dict, items: list) -> None:
    cur.execute("""UPDATE dbo.ReimbReceipts SET Merchant = ?, TxDate = ?, InvoiceNo = ?, Currency = ?, Subtotal = ?, Tax = ?, Total = ?,
                   Category = ?, DupKey = ?, UpdatedAt = ? WHERE Id = ?""",
                (_e("ReimbReceipts", "Merchant", v["merchant"]), v["date"] and v["date"].isoformat(), _e("ReimbReceipts", "InvoiceNo", v["invoice_no"]), v["currency"],
                 v["subtotal"], v["tax"], v["total"], v["category"], _dup_key(v), _now(), receipt_id))
    cur.execute("DELETE FROM dbo.ReimbItems WHERE ReceiptId = ?", (receipt_id,))
    for n, i in enumerate(items):
        cur.execute("INSERT INTO dbo.ReimbItems (ReceiptId, Position, Description, Quantity, UnitPrice, Amount) VALUES (?, ?, ?, ?, ?, ?)",
                    (receipt_id, n, _e("ReimbItems", "Description", i["description"]), i["quantity"], i["unit_price"], i["amount"]))


@_again
def save_receipt(receipt_id, me: dict, values: dict, items: list) -> int:
    """The person's own reading of the receipt. It ends any work VIRA is still doing on it."""
    with _tx() as cur:
        row, r = _own_receipt(cur, receipt_id, me)
        _write_values(cur, r["Id"], values, items)
        cur.execute("UPDATE dbo.ReimbReceipts SET Reviewed = 1, OcrStatus = CASE WHEN OcrStatus = 'failed' THEN 'failed' ELSE 'ready' END, "
                    "ClaimToken = NULL, ClaimedUntil = NULL WHERE Id = ?", (r["Id"],))
        _retotal(cur, row["Id"])
        return row["Id"]


@_again
def retry_receipt(receipt_id, me: dict) -> int:
    with _tx() as cur:
        row, r = _own_receipt(cur, receipt_id, me)
        if r["OcrStatus"] in WORKING:
            raise Refused("still_reading")
        cur.execute("""UPDATE dbo.ReimbReceipts SET OcrStatus = 'queued', OcrError = NULL, Attempts = 0, Reviewed = 0, ClaimToken = NULL,
                       ClaimedUntil = NULL WHERE Id = ?""", (r["Id"],))
        return row["Id"]


@_again
def receipt_file(receipt_id, actor: dict):
    """(name, type, bytes) when this person may see the claim it belongs to, else None."""
    with _tx() as cur:
        r = _one(cur, "SELECT ClaimId, FileName, ContentType, Data FROM dbo.ReimbReceipts WHERE Id = ?", (int(receipt_id),))
        if not r or not _visible(cur, r["ClaimId"], actor):
            return None
        return _d("ReimbReceipts", "FileName", r["FileName"]), r["ContentType"], bytes(r["Data"])


# ---------------------------------------------------------------- the reader (reimbursement_module.worker)

@_again
def next_receipt():
    """Takes one waiting receipt (or one a stopped server left behind) for this server: {"id", "name", "type", "data",
    "token"} or None. After OCR_ATTEMPTS tries it is marked failed instead."""
    with _tx() as cur:
        now = _now()
        r = _one(cur, f"""SELECT Id, OcrStatus, Attempts, ClaimToken FROM dbo.ReimbReceipts
                          WHERE OcrStatus = 'queued' OR (OcrStatus IN ('reading', 'understanding') AND ClaimedUntil < ?)
                          ORDER BY Id OFFSET 0 ROWS FETCH NEXT 1 ROWS ONLY""", (now,))
        if not r:
            return None
        token = uuid.uuid4().hex
        lease = max(OCR_LEASE_SECONDS, 2 * settings()["ollama_timeout"] + 300) if OCR_LEASE_SECONDS > 0 else OCR_LEASE_SECONDS
        dead = r["Attempts"] >= OCR_ATTEMPTS
        cur.execute("""UPDATE dbo.ReimbReceipts SET OcrStatus = ?, OcrError = ?, Attempts = Attempts + 1, ClaimToken = ?, ClaimedUntil = ?
                       WHERE Id = ? AND OcrStatus = ? AND Attempts = ?""",
                    ("failed" if dead else "reading", "VIRA couldn't finish reading this file. Fill in the details yourself." if dead else None,
                     None if dead else token, None if dead else now + timedelta(seconds=lease), r["Id"], r["OcrStatus"], r["Attempts"]))
        if cur.rowcount != 1 or dead:
            return {"id": None}                      # another server took it, or it was given up: look again
        f = _one(cur, "SELECT FileName, ContentType, Data FROM dbo.ReimbReceipts WHERE Id = ?", (r["Id"],))
        return {"id": r["Id"], "name": _d("ReimbReceipts", "FileName", f["FileName"]), "type": f["ContentType"], "data": bytes(f["Data"]),
                "token": token}


@_again
def reading_done(receipt_id: int, token: str, text: str, confidence) -> bool:
    """The OCR text is in: next, Ollama. False when the person took over (or removed it) in the meantime."""
    with _tx() as cur:
        cur.execute("UPDATE dbo.ReimbReceipts SET OcrStatus = 'understanding', OcrText = ?, OcrConfidence = ? WHERE Id = ? AND ClaimToken = ?",
                    (_e("ReimbReceipts", "OcrText", text), confidence, receipt_id, token))
        return cur.rowcount == 1


@_again
def release_receipt(receipt_id: int, token: str) -> None:
    """This server is stopping: the receipt goes back in the queue at once, instead of after the lease."""
    with _tx() as cur:
        cur.execute("UPDATE dbo.ReimbReceipts SET OcrStatus = 'queued', ClaimToken = NULL, ClaimedUntil = NULL WHERE Id = ? AND ClaimToken = ?",
                    (receipt_id, token))


@_again
def finish_receipt(receipt_id: int, token: str, error: str | None = None, values: dict | None = None, items=(), notes=()) -> bool:
    """The end of the work: ready with values, or failed with a message (what was already read is kept)."""
    with _tx() as cur:
        r = _one(cur, "SELECT ClaimId FROM dbo.ReimbReceipts WHERE Id = ?", (receipt_id,))
        if not r:
            return False
        cur.execute("UPDATE dbo.ReimbClaims SET Version = Version WHERE Id = ?", (r["ClaimId"],))          # the claim first, as everywhere
        cur.execute("UPDATE dbo.ReimbReceipts SET OcrStatus = ?, OcrError = ?, ClaimToken = NULL, ClaimedUntil = NULL WHERE Id = ? AND ClaimToken = ?",
                    ("failed" if error else "ready", (error or None) and error[:400], receipt_id, token))
        if cur.rowcount != 1:
            return False
        if values is not None:
            ai = {"fields": _plain(values), "notes": list(notes)}
            cur.execute("UPDATE dbo.ReimbReceipts SET AiJson = ? WHERE Id = ?", (_e("ReimbReceipts", "AiJson", json.dumps(ai)), receipt_id))
            _write_values(cur, receipt_id, values, list(items))
            _retotal(cur, r["ClaimId"])
        return True


# ---------------------------------------------------------------- the workflow

@_again
def check_ready(claim_id, me: dict) -> None:
    """Before the directory is asked: can this claim be sent at all? Raises Refused or R.Invalid."""
    with _tx() as cur:
        _ready_to_send(cur, claim_id, me)


def _ready_to_send(cur, claim_id, me: dict) -> dict:
    row = _claim(cur, claim_id)
    if not row or row["OwnerOid"] != me["oid"]:
        raise Refused("not_found")
    code = R.act(row["Status"], "submit", me, _facts(row))[1]
    if code:
        raise Refused(code)
    if not row["Title"]:
        raise R.Invalid("Give the claim a title.")
    receipts = _receipts(cur, row["Id"])
    if not receipts:
        raise R.Invalid("Add at least one receipt.")
    for raw, r in receipts:
        if raw["OcrStatus"] in WORKING:
            raise R.Invalid(f"VIRA is still reading {r['name']}.")
        if r["missing"]:
            raise R.Invalid(f"{r['name']}: fill in the {', '.join(r['missing'])}.")
        if not r["reviewed"]:
            raise R.Invalid(f"{r['name']}: check the details and confirm them first.")
    if len({raw["Currency"] for raw, _ in receipts}) > 1:
        raise R.Invalid("A claim can have only one currency. Put receipts in another currency in a separate claim.")
    return row


@_again
def submit(claim_id, me: dict, manager: dict | None, skipped: int, version, hr_emails=(), department: str = "") -> dict:
    """Sends the claim to its manager, or to HR when there is none who can be asked."""
    with _tx() as cur:
        row = _ready_to_send(cur, claim_id, me)
        _retotal(cur, row["Id"])
        status, now = (R.MANAGER if manager else R.HR), _now()
        m = manager or {}
        _change(cur, row, version, Status=status, Reached=R.REACH[status], Round=row["Round"] + 1, NoManager=0 if manager else 1,
                ManagerOid=str(m.get("oid") or "").lower() or None, ManagerEmail=str(m.get("email") or "").lower() or None,
                ManagerName=(m.get("name") or "")[:200] or None, SubmittedAt=now, StageAt=now,
                Department=(department or row["Department"] or "")[:200] or None)
        _event(cur, row["Id"], me, "submitted", {"round": row["Round"] + 1, "to": m.get("name") or "HR", "skipped": skipped})
        if not manager:
            _event(cur, row["Id"], None, "no_manager", {"skipped": skipped})
        for email in ([m["email"]] if manager and m.get("email") else [] if manager else hr_emails):
            _message(cur, row["Id"], email, "to_approve", {"stage": status})
        return claim_dict(_claim(cur, row["Id"]))


@_again
def decide(claim_id, actor: dict, approve: bool, reason, version, next_emails=()) -> dict:
    """Approve or reject the step the claim is waiting at."""
    reason = R.long_text(reason, "reason", R.MAX_REASON, required=not approve)
    with _tx() as cur:
        row = _need(cur, claim_id, actor)
        new, code = R.act(row["Status"], "approve" if approve else "reject", actor, _facts(row), _approved_by(cur, row), settings()["separate"])
        if code:
            raise Refused(code)
        stage, now = row["Status"], _now()
        values = {"Status": new, "StageAt": now}
        if approve:
            values["Reached"] = max(row["Reached"], R.REACH[new])
        _change(cur, row, version, **values)
        cur.execute("INSERT INTO dbo.ReimbApprovals (ClaimId, Round, Stage, Decision, ByOid, ByEmail, ByName, Reason, At) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (row["Id"], row["Round"], stage, "approved" if approve else "rejected", actor["oid"], actor["email"], (actor["name"] or "")[:200],
                     _e("ReimbApprovals", "Reason", reason), now))
        _event(cur, row["Id"], actor, "approved" if approve else "rejected", {"stage": stage, "reason": reason})
        _message(cur, row["Id"], row["OwnerEmail"], "approved" if approve else "rejected", {"stage": stage, "by": actor["name"], "reason": reason})
        if approve:
            kind = "to_pay" if new == R.PAYMENT else "to_approve"
            for email in next_emails:
                if email != row["OwnerEmail"]:
                    _message(cur, row["Id"], email, kind, {"stage": new})
        return claim_dict(_claim(cur, row["Id"]))


@_again
def pay(claim_id, actor: dict, paid_on, method, reference, version, today: date) -> dict:
    """Finance records a payment they made outside VIRA."""
    paid_on = R.day(paid_on, "payment date", today)
    if not paid_on:
        raise R.Invalid("The payment date is missing.")
    if method not in R.PAYMENT_METHODS:
        raise R.Invalid("Choose how it was paid.")
    reference = R.text(reference, "payment reference", R.MAX_REFERENCE, required=True)
    with _tx() as cur:
        row = _need(cur, claim_id, actor)
        new, code = R.act(row["Status"], "pay", actor, _facts(row))
        if code:
            raise Refused(code)
        now = _now()
        _change(cur, row, version, Status=new, Reached=R.REACH[new], StageAt=now, CompletedAt=now, PaidOn=paid_on.isoformat(), PaidMethod=method,
                PaidReference=_e("ReimbClaims", "PaidReference", reference))
        _event(cur, row["Id"], actor, "paid", {"on": paid_on.isoformat(), "method": method, "reference": reference})
        _message(cur, row["Id"], row["OwnerEmail"], "paid", {"on": paid_on.isoformat(), "method": method, "reference": reference})
        return claim_dict(_claim(cur, row["Id"]))


@_again
def take_back(claim_id, me: dict, action: str, version) -> dict:
    """withdraw (back to draft, to correct it) or cancel."""
    with _tx() as cur:
        row = _need(cur, claim_id, me)
        new, code = R.act(row["Status"], action, me, _facts(row))
        if code:
            raise Refused(code)
        # a draft is nobody else's business, so one cancelled after it was taken back stays out of the approvers' lists
        private = {"Reached": 0, "ManagerOid": None} if row["Status"] == R.DRAFT else {}
        _change(cur, row, version, Status=new, StageAt=_now(), **private)
        _event(cur, row["Id"], me, "withdrawn" if action == "withdraw" else "cancelled", {"from": row["Status"]})
        if row["Status"] == R.MANAGER:
            _message(cur, row["Id"], row["ManagerEmail"], "taken_back", {"action": action})
        return claim_dict(_claim(cur, row["Id"]))


# ---------------------------------------------------------------- lists, counts and reports

VIEWS = ("mine", "manager", "hr", "finance", "payment", "all")


def _scope(actor: dict, view: str) -> tuple:
    """(SQL condition, parameters) for a view; None when the person has no part in it. The same rule as R.can_see."""
    me = actor["oid"]
    if view == "mine":
        return "c.OwnerOid = ?", [me]
    if view == "manager":
        return "c.Status = 'manager' AND c.ManagerOid = ? AND c.OwnerOid <> ?", [me, me]
    if view == "hr":
        return ("c.Status = 'hr' AND c.OwnerOid <> ?", [me]) if actor.get("hr") else None
    if view == "finance":
        return ("c.Status = 'finance' AND c.OwnerOid <> ?", [me]) if actor.get("finance") else None
    if view == "payment":
        return ("c.Status = 'payment' AND c.OwnerOid <> ?", [me]) if actor.get("finance") else None
    if view == "all":                                  # every claim of other people they may see
        parts, params = ["c.ManagerOid = ?", "EXISTS (SELECT 1 FROM dbo.ReimbApprovals a WHERE a.ClaimId = c.Id AND a.ByOid = ?)"], [me, me]
        if actor.get("hr"):
            parts.append(f"c.Reached >= {R.REACH[R.HR]}")
        if actor.get("finance"):
            parts.append(f"c.Reached >= {R.REACH[R.FINANCE]}")
        return f"c.OwnerOid <> ? AND c.Status <> 'draft' AND ({' OR '.join(parts)})", [me] + params
    return None


@_again
def list_claims(actor: dict, view: str, status=None, text=None, page: int = 0) -> dict:
    scope = _scope(actor, view)
    if not scope:
        return {"claims": [], "total": 0, "page": 0, "pages": 1}
    where, params = scope
    if status in R.STATUSES:
        where, params = where + " AND c.Status = ?", params + [status]
    order = "c.StageAt, c.Id" if view in ("manager", "hr", "finance", "payment") else "c.Id DESC"      # queues: longest waiting first
    base = f"""SELECT {CCOLS}, (SELECT COUNT(*) FROM dbo.ReimbReceipts r WHERE r.ClaimId = c.Id) AS Receipts
               FROM dbo.ReimbClaims c WHERE {where} ORDER BY {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY"""
    words, page = " ".join(str(text or "").lower().split()), max(0, page)
    with _tx() as cur:
        if words:                                     # titles are encrypted: matched here, on the newest SEARCH_CAP claims
            rows = [r for r in _all(cur, base, params + [0, SEARCH_CAP])
                    if words in " ".join([key(r["Id"]).lower(), (_d("ReimbClaims", "Title", r["Title"]) or "").lower(),
                                          (r["OwnerName"] or "").lower(), (r["Department"] or "").lower()])]
            total, rows = len(rows), rows[page * PAGE:(page + 1) * PAGE]
        else:
            total = _one(cur, f"SELECT COUNT(*) AS n FROM dbo.ReimbClaims c WHERE {where}", params)["n"]
            rows = _all(cur, base, params + [page * PAGE, PAGE])
    return {"claims": [{**claim_dict(r), "receipts": r["Receipts"]} for r in rows], "total": total, "page": page,
            "pages": max(1, -(-total // PAGE))}


@_again
def counts(actor: dict) -> dict:
    """How many claims wait for this person in each queue, and whether they ever had a part in someone else's."""
    out = {}
    with _tx() as cur:
        for view in ("manager", "hr", "finance", "payment", "all"):
            scope = _scope(actor, view)
            out[view] = _one(cur, f"SELECT COUNT(*) AS n FROM dbo.ReimbClaims c WHERE {scope[0]}", scope[1])["n"] if scope else 0
    return out


@_again
def dashboard(actor: dict) -> dict:
    """The person's own claims by status and currency, and their latest ones."""
    with _tx() as cur:
        rows = _all(cur, """SELECT Status, Currency, COUNT(*) AS n, SUM(Total) AS s FROM dbo.ReimbClaims
                            WHERE OwnerOid = ? GROUP BY Status, Currency""", (actor["oid"],))
    status, waiting, paid = {}, {}, {}
    for r in rows:
        status[r["Status"]] = status.get(r["Status"], 0) + r["n"]
        box = waiting if r["Status"] in R.STAGES + (R.PAYMENT,) else paid if r["Status"] == R.COMPLETED else None
        if box is not None and r["Currency"]:
            box[r["Currency"]] = box.get(r["Currency"], Decimal(0)) + _dec(r["s"])
    return {"status": status, "waiting": {k: money(v) for k, v in waiting.items()}, "paid": {k: money(v) for k, v in paid.items()},
            "recent": list_claims(actor, "mine")["claims"][:5]}


@_again
def report(actor: dict, scope: str, start: date, end: date) -> dict:
    """Submitted claims between two dates (by submission date, UTC): per currency, so amounts are never mixed."""
    found = _scope(actor, "mine" if scope == "mine" else "all")
    where = f"{found[0]} AND c.Round > 0 AND c.SubmittedAt >= ? AND c.SubmittedAt < ?"
    params = found[1] + [datetime(start.year, start.month, start.day), datetime(end.year, end.month, end.day) + timedelta(days=1)]
    live = " AND c.Status NOT IN ('rejected', 'cancelled', 'draft')"

    def group(cur, column, table="dbo.ReimbClaims c", total="c.Total", extra=""):
        rows = _all(cur, f"SELECT {column} AS k, c.Currency AS cur, COUNT(DISTINCT c.Id) AS n, SUM({total}) AS s FROM {table} "
                         f"WHERE {where}{extra} GROUP BY {column}, c.Currency", params)
        return [{"key": r["k"], "currency": r["cur"], "claims": r["n"], "total": money(r["s"] or 0)} for r in rows]
    with _tx() as cur:
        by_status = group(cur, "c.Status")
        months = _all(cur, f"""SELECT YEAR(c.SubmittedAt) AS y, MONTH(c.SubmittedAt) AS m, c.Currency AS cur, COUNT(*) AS n, SUM(c.Total) AS s
                               FROM dbo.ReimbClaims c WHERE {where}{live} GROUP BY YEAR(c.SubmittedAt), MONTH(c.SubmittedAt), c.Currency""", params)
        by_category = group(cur, "r.Category", "dbo.ReimbReceipts r JOIN dbo.ReimbClaims c ON c.Id = r.ClaimId", "r.Total", live)
        by_department = group(cur, "c.Department", extra=live)
        done = _all(cur, f"SELECT c.SubmittedAt AS a, c.CompletedAt AS b FROM dbo.ReimbClaims c WHERE {where} AND c.Status = 'completed'", params)
    days = [(_time(r["b"]) - _time(r["a"])).total_seconds() / 86400 for r in done]
    decided = {s: sum(r["claims"] for r in by_status if r["key"] == s) for s in R.STATUSES}
    biggest = lambda rows: sorted(rows, key=lambda r: (r["currency"] or "", -Decimal(r["total"])))
    return {"scope": "mine" if scope == "mine" else "all", "start": start.isoformat(), "end": end.isoformat(),
            "claims": sum(r["claims"] for r in by_status), "counts": decided,
            "average_days": round(sum(days) / len(days), 1) if days else None, "by_status": by_status,
            "by_month": sorted(({"key": f"{r['y']:04d}-{r['m']:02d}", "currency": r["cur"], "claims": r["n"], "total": money(r["s"])} for r in months),
                               key=lambda r: (r["currency"] or "", r["key"])),
            "by_category": biggest(by_category), "by_department": biggest(by_department)}


@_again
def export_rows(actor: dict, scope: str, start: date, end: date) -> list:
    """One row per receipt for the Excel export. More than EXPORT_CAP is refused: a silently shortened list would mislead."""
    found = _scope(actor, "mine" if scope == "mine" else "all")
    with _tx() as cur:
        rows = _all(cur, f"""SELECT {CCOLS}, r.Merchant AS RMerchant, r.TxDate AS RDate, r.InvoiceNo AS RInvoice, r.Category AS RCategory,
                                    r.Tax AS RTax, r.Total AS RTotal
                             FROM dbo.ReimbReceipts r JOIN dbo.ReimbClaims c ON c.Id = r.ClaimId
                             WHERE {found[0]} AND c.Round > 0 AND c.SubmittedAt >= ? AND c.SubmittedAt < ?
                             ORDER BY c.Id, r.Id OFFSET 0 ROWS FETCH NEXT {EXPORT_CAP + 1} ROWS ONLY""",
                    found[1] + [datetime(start.year, start.month, start.day), datetime(end.year, end.month, end.day) + timedelta(days=1)])
    if len(rows) > EXPORT_CAP:
        raise R.Invalid(f"There are more than {EXPORT_CAP:,} receipts in this period. Choose a shorter one.")
    return [{**claim_dict(r), "merchant": _d("ReimbReceipts", "Merchant", r["RMerchant"]) or "", "date": str(_date(r["RDate"]) or ""),
             "invoice_no": _d("ReimbReceipts", "InvoiceNo", r["RInvoice"]) or "", "category": r["RCategory"] or "",
             "receipt_tax": _dec(r["RTax"]), "receipt_total": _dec(r["RTotal"]), "paid_on": str(_date(r["PaidOn"]) or ""),
             "paid_reference": _d("ReimbClaims", "PaidReference", r["PaidReference"]) or ""} for r in rows]


# ---------------------------------------------------------------- messages

@_again
def notifications(email: str, limit: int = 30) -> dict:
    """What the page's bell shows: the person's latest messages, sent or not."""
    with _tx() as cur:
        rows = _all(cur, """SELECT Id, ClaimId, Kind, Payload, ReadAt, CreatedAt FROM dbo.ReimbMessages WHERE ToEmail = ? ORDER BY Id DESC
                            OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY""", (email, limit))
        unread = _one(cur, "SELECT COUNT(*) AS n FROM dbo.ReimbMessages WHERE ToEmail = ? AND ReadAt IS NULL", (email,))["n"]
    items = []
    for r in rows:
        payload = _j(_d("ReimbMessages", "Payload", r["Payload"]), {})
        claim = payload.pop("claim", None) or {}
        items.append({"id": r["Id"], "claim_id": r["ClaimId"], "key": key(r["ClaimId"]), "kind": r["Kind"], "title": claim.get("title") or "",
                      "owner": claim.get("owner"), "payload": payload, "read": bool(r["ReadAt"]), "at": _iso(r["CreatedAt"])})
    return {"unread": unread, "items": items}


@_again
def mark_read(email: str) -> None:
    with _tx() as cur:
        cur.execute("UPDATE dbo.ReimbMessages SET ReadAt = ? WHERE ToEmail = ? AND ReadAt IS NULL", (_now(), email))


@_again
def claim_messages(limit: int = 20) -> list:
    """Takes waiting messages for this server to send: [(message row, claim dict)]."""
    token, now, out = uuid.uuid4().hex, _now(), []
    with _tx() as cur:
        rows = _all(cur, """SELECT Id, Status, Attempts FROM dbo.ReimbMessages WHERE (Status = 'waiting' AND (NextTryAt IS NULL OR NextTryAt <= ?))
                            OR (Status = 'sending' AND ClaimedUntil < ?) ORDER BY Id OFFSET 0 ROWS FETCH NEXT ? ROWS ONLY""", (now, now, limit))
        for r in rows:
            cur.execute("""UPDATE dbo.ReimbMessages SET Status = 'sending', ClaimToken = ?, ClaimedUntil = ?
                           WHERE Id = ? AND Status = ? AND (ClaimedUntil IS NULL OR ClaimedUntil < ?)""",
                        (token, now + timedelta(minutes=2 * limit), r["Id"], r["Status"], now))
        for m in _all(cur, "SELECT Id, ClaimId, ToEmail, Kind, Payload, Attempts FROM dbo.ReimbMessages WHERE ClaimToken = ? AND Status = 'sending'", (token,)):
            m["Payload"], m["token"] = _j(_d("ReimbMessages", "Payload", m["Payload"]), {}), token
            then = m["Payload"].pop("claim", None) or {}
            claim = claim_dict(_claim(cur, m["ClaimId"]))
            out.append((m, {**claim, **{k: then[k] for k in ("title", "currency", "total") if k in then}}))
    return out


@_again
def finish_message(message_id: int, token: str, status: str, attempts: int, error=None, retry_minutes=None) -> None:
    with _tx() as cur:
        cur.execute("""UPDATE dbo.ReimbMessages SET Status = ?, Attempts = ?, Error = ?, NextTryAt = ?, ClaimToken = NULL, ClaimedUntil = NULL
                       WHERE Id = ? AND ClaimToken = ?""",
                    (status, attempts, (error or None) and str(error)[:300], _now() + timedelta(minutes=retry_minutes) if retry_minutes else None,
                     message_id, token))
