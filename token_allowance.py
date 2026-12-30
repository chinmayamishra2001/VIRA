"""Token allowances: how much AI each person may use in Internal VIRA (Teams and the web chat) and in VIRA External,
and requests for more. Managed by administrators on AI models > Allowances.

- Each scope ("internal", "external") has its own settings (dbo.TokenAllowanceSettings):
  - a DEFAULT for everyone: a number of tokens, or NULL = unlimited (how it starts, so nothing changes until it's set);
  - WHEN it refreshes: every N hours (1-23, counted from midnight), every day, every week on a chosen weekday, every
    month on a chosen day, or every N days from a date (server time);
  - the MESSAGES people see once their allowance is used up, or when they're blocked ({name}, {renews}, {limit}).
- An administrator can give one person (by their Microsoft account id) their own allowance per scope
  (dbo.TokenAllowances): the default, a number of tokens, unlimited or blocked. "Reset" starts their count again from now.
- REQUESTS (dbo.TokenRequests): someone who has run out asks for more (an amount and a reason) from the limit card in
  Teams or the web chat, or on the External screen. Administrators see them on AI models > Allowances (and get a Teams
  message with Approve / Decline). Approving gives either a one-off TOP-UP until the next refresh (Extra / ExtraUntil)
  or RAISES the person's own allowance by that amount from then on. The person is told either way.
- What counts: the tokens in and out of every AI call made for that person (dbo.AIRouterCalls). External = features
  "external" and "external_translate"; Internal = everything else. VIRA's own background work (no person) never counts.
"""
import asyncio
import datetime as dt
import json

import access_module

SCOPES = ("internal", "external")
SCOPE_NAMES = {"internal": "VIRA", "external": "External VIRA"}
PERIODS = ("hours", "day", "week", "month", "days")
MODES = ("default", "custom", "unlimited", "blocked")
GRANTS = ("topup", "raise")
EXTERNAL_FEATURES = ("external", "external_translate")
MAX_TOKENS = 1_000_000_000
MAX_MESSAGE = 600
MAX_REASON = 500
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DEFAULT_MESSAGES = {
    "internal": ("Hi {name}, you've used your VIRA allowance for now. It renews {renews}. "
                 "You can ask for more below.",
                 "VIRA isn't available to you at the moment. Please contact your administrator if you need access."),
    "external": ("Hi {name}, you've used your External VIRA allowance for now. It renews {renews}. "
                 "You can ask for more below.",
                 "External VIRA isn't available to you at the moment. Please contact your administrator if you need access."),
}
SEND_ACTION, DECIDE_ACTION = "token_request_send", "token_request_decide"
_ready = False


def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


def ensure() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.TokenAllowanceSettings') IS NULL
    CREATE TABLE dbo.TokenAllowanceSettings (
        Scope VARCHAR(10) NOT NULL PRIMARY KEY,           -- internal | external
        Tokens BIGINT NULL,                               -- default per person; NULL = unlimited
        Period VARCHAR(10) NOT NULL,                      -- hours | day | week | month | days
        Anchor INT NULL,                                  -- hours: how many; week: 0 = Monday; month: day 1-28; days: how many
        StartDate DATE NULL,                              -- days: the first period starts here
        ResetAt DATETIME NULL,                            -- "Reset everyone now"
        Message NVARCHAR(1000) NULL,                      -- allowance used up (NULL = VIRA's wording)
        BlockedMessage NVARCHAR(1000) NULL,               -- blocked (NULL = VIRA's wording)
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_TokenAllowanceSettings_Updated DEFAULT GETDATE());
IF OBJECT_ID('dbo.TokenAllowances') IS NULL
    CREATE TABLE dbo.TokenAllowances (
        Scope VARCHAR(10) NOT NULL,
        UserOid NVARCHAR(64) NOT NULL,                    -- lower case Microsoft account id
        Email NVARCHAR(256) NULL,
        Name NVARCHAR(200) NULL,
        Mode VARCHAR(10) NOT NULL,                        -- default | custom | unlimited | blocked
        Tokens BIGINT NULL,                               -- custom only
        ResetAt DATETIME NULL,                            -- "Reset" for this person
        UpdatedBy NVARCHAR(200) NULL,
        UpdatedDate DATETIME NOT NULL CONSTRAINT DF_TokenAllowances_Updated DEFAULT GETDATE(),
        CONSTRAINT PK_TokenAllowances PRIMARY KEY (Scope, UserOid));
IF COL_LENGTH('dbo.TokenAllowances', 'Extra') IS NULL
    ALTER TABLE dbo.TokenAllowances ADD Extra BIGINT NULL, ExtraUntil DATETIME NULL;   -- approved top-up, until the next refresh
IF OBJECT_ID('dbo.TokenRequests') IS NULL
    CREATE TABLE dbo.TokenRequests (
        RequestId INT IDENTITY(1,1) PRIMARY KEY,
        Scope VARCHAR(10) NOT NULL,
        UserOid NVARCHAR(64) NOT NULL,
        Email NVARCHAR(256) NULL,
        Name NVARCHAR(200) NULL,
        Tokens BIGINT NOT NULL,                           -- asked for
        Reason NVARCHAR(500) NULL,
        Channel VARCHAR(20) NULL,                         -- msteams | webchat | external
        Status VARCHAR(10) NOT NULL,                      -- pending | approved | declined
        GrantType VARCHAR(10) NULL,                       -- topup | raise
        Granted BIGINT NULL,
        Note NVARCHAR(500) NULL,
        DecidedBy NVARCHAR(200) NULL,
        DecidedDate DATETIME NULL,
        CreatedDate DATETIME NOT NULL CONSTRAINT DF_TokenRequests_Created DEFAULT GETDATE());
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = 'IX_TokenRequests_Status' AND object_id = OBJECT_ID('dbo.TokenRequests'))
    CREATE INDEX IX_TokenRequests_Status ON dbo.TokenRequests (Scope, Status, CreatedDate);
""")
    _migrate_external()
    from ai_router import service                       # AIRouterCalls and its user columns
    service._ensure()
    _ready = True


def _migrate_external() -> None:
    """The External default set on the old External admin page (if any) becomes External's settings, once."""
    try:
        if _db("SELECT 1 AS x FROM dbo.TokenAllowanceSettings WHERE Scope = 'external'", (), True):
            return
        if not _db("SELECT OBJECT_ID('dbo.ExternalChatSettings') AS o", (), True)[0]["o"]:
            return
        rows = _db("SELECT SettingValue FROM dbo.ExternalChatSettings WHERE SettingKey = 'allowance'", (), True)
        if rows:
            old = json.loads(rows[0]["SettingValue"] or "{}")
            period = old.get("period") if old.get("period") in ("day", "week", "month") else "month"
            _db("INSERT INTO dbo.TokenAllowanceSettings (Scope, Tokens, Period, Anchor, UpdatedBy) VALUES ('external', ?, ?, ?, 'VIRA')",
                (old.get("tokens"), period, {"week": 0, "month": 1}.get(period)))
    except Exception as ex:                              # never stops VIRA starting
        print(f"[Allowance] Couldn't copy the old External allowance: {ex}")


# ---------------------------------------------------------------- settings and periods

def _blank(scope: str) -> dict:
    return {"scope": scope, "tokens": None, "period": "month", "anchor": 1, "start": None, "reset_at": None,
            "message": None, "blocked_message": None, "by": None, "changed": None}


def settings(scope: str) -> dict:
    ensure()
    rows = _db("""SELECT Tokens, Period, Anchor, StartDate, ResetAt, Message, BlockedMessage, UpdatedBy, UpdatedDate
                  FROM dbo.TokenAllowanceSettings WHERE Scope = ?""", (scope,), True)
    s = _blank(scope)
    if rows:
        r = rows[0]
        s.update(tokens=None if r["Tokens"] is None else int(r["Tokens"]), period=r["Period"], anchor=r["Anchor"],
                 start=r["StartDate"].isoformat() if r["StartDate"] else None, reset_at=r["ResetAt"],
                 message=r["Message"], blocked_message=r["BlockedMessage"], by=r["UpdatedBy"],
                 changed=r["UpdatedDate"].isoformat() if r["UpdatedDate"] else None)
    return s


def clean_settings(body: dict) -> dict:
    """What an administrator sent, checked. Raises ValueError with a message for them."""
    body = body if isinstance(body, dict) else {}
    tokens = body.get("tokens")
    if tokens in (None, ""):
        tokens = None
    else:
        try:
            tokens = int(tokens)
        except (TypeError, ValueError):
            raise ValueError("Enter the number of tokens, or choose Unlimited.")
        if tokens < 0 or tokens > MAX_TOKENS:
            raise ValueError("Enter a number of tokens between 0 and 1,000,000,000.")
    period = body.get("period")
    if period not in PERIODS:
        raise ValueError("Choose when allowances refresh.")
    anchor, start = body.get("anchor"), None
    try:
        anchor = int(anchor) if anchor not in (None, "") else None
    except (TypeError, ValueError):
        anchor = None
    if period == "day":
        anchor = None
    elif period == "hours":
        if anchor is None or not 1 <= anchor <= 23:
            raise ValueError("Choose every 1 to 23 hours.")
    elif period == "week":
        anchor = anchor if anchor in range(7) else 0
    elif period == "month":
        if anchor is None or not 1 <= anchor <= 28:
            raise ValueError("Choose a day of the month from 1 to 28.")
    else:
        if anchor is None or not 1 <= anchor <= 365:
            raise ValueError("Choose how many days, from 1 to 365.")
        try:
            start = dt.date.fromisoformat(str(body.get("start") or ""))
        except ValueError:
            raise ValueError("Choose the date the first period starts.")
    out = {"tokens": tokens, "period": period, "anchor": anchor, "start": start}
    for key in ("message", "blocked_message"):
        text = body.get(key)
        text = text.strip() if isinstance(text, str) else ""
        if len(text) > MAX_MESSAGE:
            raise ValueError(f"Keep each message to {MAX_MESSAGE} characters or fewer.")
        out[key] = text or None
    return out


def save_settings(scope: str, value: dict, by: str) -> None:
    ensure()
    _db("""MERGE dbo.TokenAllowanceSettings AS t
           USING (SELECT ? AS Scope, ? AS Tokens, ? AS Period, ? AS Anchor, ? AS StartDate, ? AS Message, ? AS BlockedMessage, ? AS UpdatedBy) AS s
           ON t.Scope = s.Scope
           WHEN MATCHED THEN UPDATE SET Tokens = s.Tokens, Period = s.Period, Anchor = s.Anchor, StartDate = s.StartDate,
                Message = s.Message, BlockedMessage = s.BlockedMessage, UpdatedBy = s.UpdatedBy, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (Scope, Tokens, Period, Anchor, StartDate, Message, BlockedMessage, UpdatedBy)
                VALUES (s.Scope, s.Tokens, s.Period, s.Anchor, s.StartDate, s.Message, s.BlockedMessage, s.UpdatedBy);""",
        (scope, value["tokens"], value["period"], value["anchor"], value["start"], value["message"], value["blocked_message"], by))


def window(s: dict, now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    """The current period for these settings: [start, renews). Server time."""
    now = now or dt.datetime.now()
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    period, anchor = s["period"], s.get("anchor")
    if period == "hours":                                  # slots counted from midnight: every 4 h = 00, 04, 08 ...
        n = max(1, min(23, int(anchor or 1)))
        start = day + dt.timedelta(hours=(now.hour // n) * n)
        return start, min(start + dt.timedelta(hours=n), day + dt.timedelta(days=1))
    if period == "day":
        return day, day + dt.timedelta(days=1)
    if period == "week":
        start = day - dt.timedelta(days=(day.weekday() - (anchor or 0)) % 7)
        return start, start + dt.timedelta(days=7)
    if period == "days":
        n = max(1, int(anchor or 1))
        first = dt.datetime.combine(dt.date.fromisoformat(s["start"]) if s.get("start") else day.date(), dt.time())
        k = (day - first).days // n
        start = first + dt.timedelta(days=k * n)
        return start, start + dt.timedelta(days=n)
    d = max(1, min(28, int(anchor or 1)))                 # month, on day d
    start = day.replace(day=d)
    if day.day < d:
        start = (start.replace(day=1) - dt.timedelta(days=1)).replace(day=d)
    return start, (start.replace(day=1) + dt.timedelta(days=32)).replace(day=d)


def describe(s: dict) -> str:
    """'every 4 hours', 'every month on the 1st' and so on."""
    p, a = s["period"], s.get("anchor")
    if p == "hours":
        return "every hour" if a == 1 else f"every {a} hours"
    if p == "day":
        return "every day at midnight"
    if p == "week":
        return f"every {WEEKDAYS[a or 0]}"
    if p == "days":
        return f"every {a} days"
    a = a or 1
    suffix = "th" if 11 <= a <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(a % 10, "th")
    return f"every month on the {a}{suffix}"


def when_text(renews: dt.datetime, now: dt.datetime | None = None) -> str:
    """'today at 16:00', 'tomorrow', 'on Friday 18 December'."""
    now = now or dt.datetime.now()
    days = (renews.date() - now.date()).days
    at = f" at {renews:%H:%M}" if renews.time() != dt.time() else ""
    if days == 0:
        return "today" + at
    if days == 1:
        return "tomorrow" + at
    return f"on {renews:%A} {renews.day} {renews:%B}" + at


# ---------------------------------------------------------------- usage

def _scope_sql(scope: str) -> tuple[str, tuple]:
    marks = ", ".join("?" for _ in EXTERNAL_FEATURES)
    if scope == "external":
        return f"Feature IN ({marks})", EXTERNAL_FEATURES
    return f"(Feature IS NULL OR Feature NOT IN ({marks}))", EXTERNAL_FEATURES


def used(scope: str, oid: str, start, end) -> int:
    where, extra = _scope_sql(scope)
    row = _db(f"""SELECT SUM(ISNULL(InputTokens, 0) + ISNULL(OutputTokens, 0)) AS Tokens FROM dbo.AIRouterCalls
                  WHERE UserOid = ? AND At >= ? AND At < ? AND {where}""", (oid.lower(), start, end, *extra), True)
    return int((row[0]["Tokens"] if row else 0) or 0)


def own(scope: str, oid: str):
    rows = _db("SELECT Mode, Tokens, ResetAt, Name, Email, Extra, ExtraUntil FROM dbo.TokenAllowances WHERE Scope = ? AND UserOid = ?",
               (scope, (oid or "").lower()), True)
    return rows[0] if rows else None


def _extra(row, now=None) -> int:
    now = now or dt.datetime.now()
    return int(row["Extra"] or 0) if row and row.get("ExtraUntil") and row["ExtraUntil"] > now else 0


def _base(s: dict, row) -> int | None:
    mode = row["Mode"] if row else "default"
    if mode == "unlimited":
        return None
    if mode == "blocked":
        return 0
    if mode == "custom":
        return int(row["Tokens"] or 0)
    return s["tokens"]


def _limit(s: dict, row) -> int | None:
    base = _base(s, row)
    if base is None or (row and row["Mode"] == "blocked"):
        return base
    return base + _extra(row)


def _from(start, *resets):
    return max([start] + [r for r in resets if r and r > start])


def status(scope: str, user: dict) -> dict:
    """What this person may still use: {limit (None = unlimited, 0 = blocked), used, left, renews, mode, extra, request}."""
    ensure()
    s = settings(scope)
    oid = (user.get("oid") or "").lower()
    row = own(scope, oid) if oid else None
    limit = _limit(s, row)
    start, end = window(s)
    spent = 0 if limit is None or not oid else used(scope, oid, _from(start, s["reset_at"], row and row["ResetAt"]), end)
    return {"limit": limit, "used": spent, "left": None if limit is None else max(0, limit - spent),
            "period": s["period"], "renews": end.isoformat(), "renews_text": when_text(end),
            "mode": row["Mode"] if row else "default", "custom": bool(row and row["Mode"] != "default"),
            "extra": _extra(row), "blocked": bool(row and row["Mode"] == "blocked") or limit == 0,
            "request": latest_request(scope, oid) if oid and limit is not None else None}


def used_up(state) -> bool:
    return bool(state) and state["limit"] is not None and state["used"] >= state["limit"]


def message(scope: str, state: dict, name: str | None = None) -> str:
    """What the person sees instead of an answer: the administrator's wording, or VIRA's."""
    s = settings(scope)
    blocked = state.get("blocked") or state["limit"] == 0
    text = (s["blocked_message"] if blocked else s["message"]) or DEFAULT_MESSAGES[scope][1 if blocked else 0]
    first = (name or "").split(",")[-1].strip().split(" ")[0] or "there"
    values = {"name": first, "renews": state.get("renews_text") or when_text(dt.datetime.fromisoformat(state["renews"])),
              "limit": f"{state['limit'] or 0:,} tokens"}
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def avg_answer(scope: str) -> int | None:
    where, extra = _scope_sql(scope)
    row = _db(f"""SELECT AVG(CAST(ISNULL(InputTokens, 0) + ISNULL(OutputTokens, 0) AS FLOAT)) AS A FROM dbo.AIRouterCalls
                  WHERE UserOid IS NOT NULL AND Model IS NOT NULL AND At >= DATEADD(day, -30, GETDATE()) AND {where}""", extra, True)
    return int(row[0]["A"]) if row and row[0]["A"] else None


def _nice(n: float) -> int:
    """Round to a friendly number: 12,345 -> 12,000; 234,567 -> 230,000."""
    n = max(1000, int(n))
    step = 10 ** max(3, len(str(n)) - 2)
    return max(step, round(n / step) * step)


def presets(scope: str) -> list[tuple[str, int]]:
    """The amounts offered on the request form: about 10, 25 and 50 more answers."""
    avg = avg_answer(scope) or (20000 if scope == "internal" else 3000)
    return [(f"A little: about {n} more answers", _nice(avg * n)) for n in (10,)] + \
           [(f"Some: about {n} more answers", _nice(avg * n)) for n in (25,)] + \
           [(f"A lot: about {n} more answers", _nice(avg * n)) for n in (50,)]


def fmt(n) -> str:
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if n >= 10_000:
        return f"{round(n / 1000)}k"
    return f"{n:,}"


# ---------------------------------------------------------------- requests

def _req(r) -> dict:
    return {"id": r["RequestId"], "scope": r["Scope"], "oid": r["UserOid"], "email": r["Email"], "name": r["Name"],
            "tokens": int(r["Tokens"]), "reason": r["Reason"], "channel": r["Channel"], "status": r["Status"],
            "grant": r["GrantType"], "granted": int(r["Granted"]) if r["Granted"] is not None else None, "note": r["Note"],
            "by": r["DecidedBy"], "decided": r["DecidedDate"].isoformat() if r["DecidedDate"] else None,
            "created": r["CreatedDate"].isoformat()}


_REQ_COLS = "RequestId, Scope, UserOid, Email, Name, Tokens, Reason, Channel, Status, GrantType, Granted, Note, DecidedBy, DecidedDate, CreatedDate"


def latest_request(scope: str, oid: str) -> dict | None:
    """The person's pending request, or their last decided one in the last 3 days (to tell them the outcome)."""
    rows = _db(f"""SELECT TOP 1 {_REQ_COLS} FROM dbo.TokenRequests WHERE Scope = ? AND UserOid = ?
                   AND (Status = 'pending' OR DecidedDate >= DATEADD(day, -3, GETDATE()))
                   ORDER BY CASE WHEN Status = 'pending' THEN 0 ELSE 1 END, RequestId DESC""", (scope, oid.lower()), True)
    return _req(rows[0]) if rows else None


def create_request(scope: str, user: dict, tokens: int, reason: str | None, channel: str) -> tuple[dict, bool]:
    """Ask for more. One pending request per person and scope: asking again updates it. Returns (request, is_new)."""
    ensure()
    if scope not in SCOPES:
        raise ValueError("Unknown allowance.")
    try:
        tokens = int(tokens)
    except (TypeError, ValueError):
        raise ValueError("Choose how many tokens you need.")
    if not 1000 <= tokens <= MAX_TOKENS:
        raise ValueError("Ask for at least 1,000 tokens.")
    reason = (reason or "").strip()[:MAX_REASON] or None
    oid = (user.get("oid") or "").lower()
    if not oid:
        raise ValueError("Sign in again, then try once more.")
    state = status(scope, user)
    if state["blocked"]:
        raise ValueError(message(scope, state, user.get("name")))
    if state["limit"] is None:
        raise ValueError("You don't have a limit, so there's nothing to ask for.")
    if not user.get("email"):                             # Teams didn't say: the address VIRA last saw for this account
        seen = _db("SELECT TOP 1 UserEmail FROM dbo.AIRouterCalls WHERE UserOid = ? AND UserEmail IS NOT NULL ORDER BY At DESC", (oid,), True)
        user = {**user, "email": seen[0]["UserEmail"] if seen else None}
    pending = _db("SELECT RequestId FROM dbo.TokenRequests WHERE Scope = ? AND UserOid = ? AND Status = 'pending'", (scope, oid), True)
    if pending:
        _db("UPDATE dbo.TokenRequests SET Tokens = ?, Reason = ?, Channel = ?, CreatedDate = GETDATE() WHERE RequestId = ?",
            (tokens, reason, channel, pending[0]["RequestId"]))
        rid, new = pending[0]["RequestId"], False
    else:
        rid = _db("""INSERT INTO dbo.TokenRequests (Scope, UserOid, Email, Name, Tokens, Reason, Channel, Status)
                     OUTPUT INSERTED.RequestId VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
                  (scope, oid, (user.get("email") or "").lower()[:256] or None, (user.get("name") or "").strip()[:200] or None,
                   tokens, reason, channel), True)[0]["RequestId"]
        new = True
    return get_request(rid), new


def get_request(rid: int) -> dict | None:
    rows = _db(f"SELECT {_REQ_COLS} FROM dbo.TokenRequests WHERE RequestId = ?", (int(rid),), True)
    return _req(rows[0]) if rows else None


def requests(scope: str, status_: str = "pending", q: str = "", oid: str | None = None) -> list[dict]:
    ensure()
    where, params = "Scope = ?", [scope]
    if oid:
        where += " AND UserOid = ?"
        params.append(oid.lower())
    if status_ in ("pending", "approved", "declined"):
        where += " AND Status = ?"
        params.append(status_)
    rows = _db(f"SELECT TOP 300 {_REQ_COLS} FROM dbo.TokenRequests WHERE {where} ORDER BY CASE WHEN Status = 'pending' THEN 0 ELSE 1 END, "
               "CASE WHEN Status = 'pending' THEN CreatedDate END ASC, ISNULL(DecidedDate, CreatedDate) DESC", tuple(params), True)
    out = [_req(r) for r in rows]
    if q:
        needle = q.lower()
        out = [r for r in out if needle in (r["name"] or "").lower() or needle in (r["email"] or "").lower()]
    return out


def pending_count(scope: str | None = None) -> dict:
    ensure()
    rows = _db("SELECT Scope, COUNT(*) AS N FROM dbo.TokenRequests WHERE Status = 'pending' GROUP BY Scope", (), True)
    counts = {sc: 0 for sc in SCOPES}
    counts.update({r["Scope"]: r["N"] for r in rows})
    return counts


def _grant(scope: str, r: dict, grant: str, amount: int, by: str) -> None:
    oid = r["oid"]
    s = settings(scope)
    row = own(scope, oid)
    if grant == "raise":
        base = _base(s, row)
        if base is None:                                   # unlimited: nothing to raise
            return
        set_person(scope, oid, r["email"], r["name"], "custom", base + amount, by)
        return
    _, end = window(s)
    if not row:
        _db("INSERT INTO dbo.TokenAllowances (Scope, UserOid, Email, Name, Mode, UpdatedBy) VALUES (?, ?, ?, ?, 'default', ?)",
            (scope, oid, r["email"], r["name"], by))
        row = own(scope, oid)
    extra = _extra(row) + amount                           # top-ups granted in the same period add up
    _db("UPDATE dbo.TokenAllowances SET Extra = ?, ExtraUntil = ?, UpdatedBy = ?, UpdatedDate = GETDATE() WHERE Scope = ? AND UserOid = ?",
        (extra, end, by, scope, oid))


def decide(ids: list, approve: bool, grant: str = "topup", amount: int | None = None, note: str | None = None, by: str = "admin") -> list[dict]:
    """Approve or decline pending requests (several at once). amount None = what each person asked for.
    Returns the requests that were decided now (already-decided ones are skipped)."""
    ensure()
    if grant not in GRANTS:
        raise ValueError("Choose a one-off top-up or a permanent increase.")
    if amount is not None and not 1000 <= int(amount) <= MAX_TOKENS:
        raise ValueError("Give at least 1,000 tokens.")
    note = (note or "").strip()[:MAX_REASON] or None
    done = []
    for rid in ids[:200]:
        r = get_request(rid)
        if not r or r["status"] != "pending":
            continue
        granted = (int(amount) if amount is not None else r["tokens"]) if approve else None
        changed = _db("""UPDATE dbo.TokenRequests SET Status = ?, GrantType = ?, Granted = ?, Note = ?, DecidedBy = ?, DecidedDate = GETDATE()
                         OUTPUT INSERTED.RequestId WHERE RequestId = ? AND Status = 'pending'""",
                      ("approved" if approve else "declined", grant if approve else None, granted, note, by, r["id"]), True)
        if not changed:                                    # someone else decided it a moment ago
            continue
        if approve:
            _grant(r["scope"], r, grant, granted, by)
        done.append(get_request(r["id"]))
    return done


def outcome_text(r: dict) -> str:
    """What the person is told about their request."""
    where = SCOPE_NAMES[r["scope"]]
    if r["status"] == "approved":
        s = settings(r["scope"])
        if r["grant"] == "raise":
            text = f"Good news: your {where} allowance has been raised by {fmt(r['granted'])} tokens."
        else:
            text = f"Good news: you have {fmt(r['granted'])} more {where} tokens until your allowance renews {when_text(window(s)[1])}."
    else:
        text = f"Your request for {fmt(r['tokens'])} more {where} tokens wasn't approved."
    return text + (f" Note from your administrator: {r['note']}" if r.get("note") else "")


# ---------------------------------------------------------------- cards and messages (Teams and the web chat)

def limit_card(scope: str, state: dict, name: str | None) -> dict:
    """Shown instead of an answer: the administrator's message, the person's usage, and a form to ask for more
    (or where their request stands)."""
    text = message(scope, state, name)
    body = [{"type": "ColumnSet", "columns": [
        {"type": "Column", "width": "auto", "items": [{"type": "TextBlock", "text": "⏳" if not state["blocked"] else "🔒", "size": "ExtraLarge"}]},
        {"type": "Column", "width": "stretch", "items": [
            {"type": "TextBlock", "text": "Allowance used up" if not state["blocked"] else "Not available", "size": "Small", "weight": "Bolder",
             "color": "Warning" if not state["blocked"] else "Attention", "spacing": "None"},
            {"type": "TextBlock", "text": text, "wrap": True, "spacing": "Small"}]}]}]
    actions = []
    if not state["blocked"]:
        body.append({"type": "TextBlock", "isSubtle": True, "size": "Small", "wrap": True, "spacing": "Medium",
                     "text": f"Used {fmt(state['used'])} of {fmt(state['limit'])} tokens · renews {state.get('renews_text') or ''}"})
        req = state.get("request")
        if req and req["status"] == "pending":
            body.append({"type": "TextBlock", "wrap": True, "spacing": "Medium", "weight": "Bolder",
                         "text": f"Your request for {fmt(req['tokens'])} more tokens is waiting for approval. You'll get a message when it's decided."})
        else:
            if req and req["status"] == "declined":
                body.append({"type": "TextBlock", "wrap": True, "spacing": "Medium", "isSubtle": True, "text": outcome_text(req)})
            options = [{"title": f"{label} ({fmt(n)})", "value": str(n)} for label, n in presets(scope)]
            body += [{"type": "TextBlock", "text": "Need more?", "weight": "Bolder", "spacing": "Large"},
                     {"type": "Input.ChoiceSet", "id": "tokens", "label": "How much", "style": "compact", "value": options[1]["value"],
                      "choices": options + [{"title": "Another amount…", "value": "other"}]},
                     {"type": "Input.Text", "id": "other", "label": "Another amount (tokens)", "placeholder": "e.g. 500000", "isRequired": False},
                     {"type": "Input.Text", "id": "reason", "label": "What do you need it for?", "isMultiline": True, "maxLength": MAX_REASON,
                      "placeholder": "e.g. Month-end reports for the finance team"}]
            actions.append({"type": "Action.Submit", "title": "Request more tokens", "style": "positive",
                            "data": {"action": SEND_ACTION, "scope": scope}})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5", "body": body}
    if actions:
        card["actions"] = actions
    return card


def admin_card(r: dict, state: dict | None = None) -> dict:
    """The Teams message administrators get for a new request."""
    import web_auth
    who = r["name"] or r["email"] or "Someone"
    facts = [{"title": "Asked for", "value": f"{fmt(r['tokens'])} tokens"}, {"title": "Where", "value": SCOPE_NAMES[r["scope"]]}]
    if state and state.get("limit") is not None:
        facts.append({"title": "Used", "value": f"{fmt(state['used'])} of {fmt(state['limit'])} · renews {state.get('renews_text')}"})
    if r.get("email"):
        facts.append({"title": "Email", "value": r["email"]})
    body = [{"type": "TextBlock", "text": "Token request", "size": "Small", "weight": "Bolder", "color": "Accent"},
            {"type": "TextBlock", "text": f"{who} is asking for more tokens", "size": "Medium", "weight": "Bolder", "wrap": True, "spacing": "None"},
            {"type": "FactSet", "facts": facts}]
    if r.get("reason"):
        body.append({"type": "TextBlock", "text": f"“{r['reason']}”", "wrap": True, "isSubtle": True})
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5", "body": body,
            "actions": [{"type": "Action.Submit", "title": "Approve (top-up)", "style": "positive",
                         "data": {"action": DECIDE_ACTION, "id": r["id"], "decision": "approve"}},
                        {"type": "Action.Submit", "title": "Decline", "style": "destructive",
                         "data": {"action": DECIDE_ACTION, "id": r["id"], "decision": "decline"}},
                        {"type": "Action.OpenUrl", "title": "Open Allowances", "url": f"{web_auth.public_url()}/admin/ai-models#allowances"}]}


def _send(email: str, text: str | None = None, card: dict | None = None) -> None:
    """A Teams message (best effort: only reaches people who have chatted with VIRA in Teams)."""
    async def go():
        try:
            from notifications import send_proactive_notification
            await send_proactive_notification(email, text or "", card)
        except Exception as ex:
            print(f"[Allowance] Couldn't message {email}: {type(ex).__name__}: {ex}")
    try:
        asyncio.get_running_loop().create_task(go())
    except RuntimeError:
        pass


def notify_admins(r: dict, state: dict | None = None) -> None:
    card = admin_card(r, state)
    for email in access_module._admin_emails():
        _send(email, card=card)


def notify_person(r: dict) -> None:
    if r.get("email"):
        _send(r["email"], text=outcome_text(r))


# ---------------------------------------------------------------- admin

def overview(scope: str, q: str = "") -> dict:
    """One scope: its settings, counts for the tiles, and everyone who used it this period or has their own allowance."""
    ensure()
    s = settings(scope)
    start, end = window(s)
    start_all = _from(start, s["reset_at"])
    where, extra = _scope_sql(scope)
    usage = _db(f"""SELECT UserOid, MAX(UserName) AS Name, LOWER(MAX(UserEmail)) AS Email, COUNT(*) AS Calls,
                           SUM(ISNULL(InputTokens, 0) + ISNULL(OutputTokens, 0)) AS Tokens, MAX(At) AS LastAt
                    FROM dbo.AIRouterCalls WHERE UserOid IS NOT NULL AND At >= ? AND At < ? AND {where}
                    GROUP BY UserOid""", (start_all, end, *extra), True)
    own_rows = {r["UserOid"]: r for r in _db("""SELECT UserOid, Email, Name, Mode, Tokens, ResetAt, Extra, ExtraUntil, UpdatedBy, UpdatedDate
                                                 FROM dbo.TokenAllowances WHERE Scope = ?""", (scope,), True)}
    pend = {r["oid"]: r for r in requests(scope, "pending")}
    folks = {}
    for r in usage:
        folks[r["UserOid"].lower()] = {"oid": r["UserOid"].lower(), "name": r["Name"], "email": r["Email"], "calls": r["Calls"],
                                       "used": int(r["Tokens"] or 0), "last": r["LastAt"].isoformat() if r["LastAt"] else None}
    for oid, r in own_rows.items():
        p = folks.setdefault(oid, {"oid": oid, "name": None, "email": None, "calls": 0, "used": 0, "last": None})
        p["name"], p["email"] = p["name"] or r["Name"], p["email"] or r["Email"]
    for oid, r in pend.items():
        p = folks.setdefault(oid, {"oid": oid, "name": None, "email": None, "calls": 0, "used": 0, "last": None})
        p["name"], p["email"] = p["name"] or r["name"], p["email"] or r["email"]
    near = out_ = total_used = 0
    for oid, p in folks.items():
        r = own_rows.get(oid)
        if r and r["ResetAt"] and r["ResetAt"] > start_all:
            p["used"] = used(scope, oid, _from(start_all, r["ResetAt"]), end)
        lim = _limit(s, r)
        p.update(limit=lim, base=_base(s, r), extra=_extra(r), mode=r["Mode"] if r else "default",
                 reset_at=r["ResetAt"].isoformat() if r and r["ResetAt"] else None,
                 by=r and r["UpdatedBy"], changed=r["UpdatedDate"].isoformat() if r and r["UpdatedDate"] else None,
                 request=pend.get(oid))
        pct = None if lim is None else (100 if lim == 0 else p["used"] / lim * 100)
        p["pct"] = None if pct is None else round(pct, 1)
        if lim is not None and lim > 0:
            out_ += pct >= 100
            near += 80 <= pct < 100
        total_used += p["used"]
    people = list(folks.values())
    if q:
        needle = q.lower().strip()
        people = [p for p in people if needle in (p["name"] or "").lower() or needle in (p["email"] or "").lower()]
    people.sort(key=lambda p: (-(p["request"] is not None), -(p["pct"] or 0), -p["used"], (p["name"] or p["email"] or "").lower()))
    avg = avg_answer(scope)
    return {"scope": scope,
            "settings": {**{k: v for k, v in s.items() if k != "reset_at"}, "reset_at": s["reset_at"].isoformat() if s["reset_at"] else None,
                         "from": start.isoformat(), "renews": end.isoformat(), "renews_text": when_text(end), "when": describe(s),
                         "default_message": DEFAULT_MESSAGES[scope][0], "default_blocked": DEFAULT_MESSAGES[scope][1]},
            "tiles": {"pending": len(pend), "near": near, "used_up": out_, "used": total_used, "people": len(folks)},
            "pending": pending_count(), "avg_tokens": avg,
            "people": people[:500], "total": len(people)}


def set_person(scope: str, oid: str, email: str | None, name: str | None, mode: str, tokens, by: str) -> None:
    ensure()
    oid = oid.lower()
    tokens = max(0, min(MAX_TOKENS, int(tokens))) if mode == "custom" else None
    old = own(scope, oid)
    if mode == "default" and not (old and (old["ResetAt"] or _extra(old))):
        _db("DELETE FROM dbo.TokenAllowances WHERE Scope = ? AND UserOid = ?", (scope, oid))
        return
    _db("""MERGE dbo.TokenAllowances AS t
           USING (SELECT ? AS Scope, ? AS UserOid, ? AS Email, ? AS Name, ? AS Mode, ? AS Tokens, ? AS UpdatedBy) AS s
           ON t.Scope = s.Scope AND t.UserOid = s.UserOid
           WHEN MATCHED THEN UPDATE SET Email = ISNULL(s.Email, t.Email), Name = ISNULL(s.Name, t.Name), Mode = s.Mode, Tokens = s.Tokens,
                UpdatedBy = s.UpdatedBy, UpdatedDate = GETDATE()
           WHEN NOT MATCHED THEN INSERT (Scope, UserOid, Email, Name, Mode, Tokens, UpdatedBy)
                VALUES (s.Scope, s.UserOid, s.Email, s.Name, s.Mode, s.Tokens, s.UpdatedBy);""",
        (scope, oid, (email or "").lower()[:256] or None, (name or "").strip()[:200] or None, mode, tokens, by))


def top_up(scope: str, oid: str, email: str | None, name: str | None, amount: int, by: str) -> None:
    """An administrator gives extra tokens until the next refresh, without a request."""
    _grant(scope, {"oid": oid.lower(), "email": (email or "").lower() or None, "name": name}, "topup", int(amount), by)


def reset(scope: str, oid: str | None, by: str, email: str | None = None, name: str | None = None) -> None:
    """Start counting again from now: one person, or everyone (oid None)."""
    ensure()
    if not oid:
        if not _db("SELECT 1 AS x FROM dbo.TokenAllowanceSettings WHERE Scope = ?", (scope,), True):
            s = _blank(scope)
            save_settings(scope, {"tokens": s["tokens"], "period": s["period"], "anchor": s["anchor"], "start": None,
                                  "message": None, "blocked_message": None}, by)
        _db("UPDATE dbo.TokenAllowanceSettings SET ResetAt = GETDATE(), UpdatedBy = ?, UpdatedDate = GETDATE() WHERE Scope = ?", (by, scope))
        _db("UPDATE dbo.TokenAllowances SET ResetAt = NULL WHERE Scope = ?", (scope,))
        _db("DELETE FROM dbo.TokenAllowances WHERE Scope = ? AND Mode = 'default' AND (Extra IS NULL OR ExtraUntil IS NULL OR ExtraUntil <= GETDATE())", (scope,))
        return
    oid = oid.lower()
    if not own(scope, oid):
        _db("INSERT INTO dbo.TokenAllowances (Scope, UserOid, Email, Name, Mode, UpdatedBy) VALUES (?, ?, ?, ?, 'default', ?)",
            (scope, oid, (email or "").lower()[:256] or None, (name or "").strip()[:200] or None, by))
    _db("UPDATE dbo.TokenAllowances SET ResetAt = GETDATE(), UpdatedBy = ?, UpdatedDate = GETDATE() WHERE Scope = ? AND UserOid = ?",
        (by, scope, oid))
