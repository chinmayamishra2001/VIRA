"""Stand-ins for the Employee Reimbursement tests and the local preview (tests/e2e/reimbursement_server.py):
made-up people, an in-memory database, generated receipts and a pretend Ollama. Nothing here reaches Microsoft, a real
SQL Server or a real AI model.

SqliteDb runs the module's own SQL on SQLite. It only rewrites what SQLite spells differently (identity columns,
OUTPUT inserted.Id, OFFSET ... FETCH, YEAR/MONTH), so queries and transactions are exercised, but SQL Server itself is
not: tests/test_reimbursement.py runs the same flow there with VIRA_DB_TESTS=1.
"""
import io
import json
import re
import sqlite3
import threading
from datetime import date, datetime
from decimal import Decimal

sqlite3.register_adapter(Decimal, str)
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_adapter(datetime, lambda d: d.isoformat(sep=" "))
sqlite3.register_converter("DECIMAL", lambda b: Decimal(b.decode()).quantize(Decimal("0.01")))
sqlite3.register_converter("DATE", lambda b: date.fromisoformat(b.decode()[:10]))
sqlite3.register_converter("DATETIME2", lambda b: datetime.fromisoformat(b.decode()))


def _sql(sql: str) -> str:
    if "sp_getapplock" in sql:
        return "SELECT 0 AS r"
    sql = re.sub(r"SELECT OBJECT_ID\('dbo\.(\w+)', 'U'\) AS id", r"SELECT (SELECT 1 FROM dbo.sqlite_master WHERE name = '\1') AS id", sql)
    sql = re.sub(r"INT IDENTITY\(1,1\) PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT", sql)
    sql = re.sub(r"N?VARCHAR\((?:MAX|\d+)\)", "TEXT", sql).replace("VARBINARY(MAX)", "BLOB")
    if "OUTPUT inserted.Id" in sql:
        sql = sql.replace("OUTPUT inserted.Id", "") + " RETURNING Id"
    sql = re.sub(r"OFFSET (\?|\d+) ROWS FETCH NEXT (\?|\d+) ROWS ONLY", r"LIMIT \1, \2", sql)     # SQLite's "LIMIT offset, count"
    return re.sub(r"(CREATE (?:UNIQUE )?INDEX )(\w+) ON dbo\.", r"\1dbo.\2 ON ", sql)


class _Cursor:
    def __init__(self, cur):
        self._c = cur

    def execute(self, sql, params=()):
        self._c.execute(_sql(sql), tuple(params))
        return self

    def __getattr__(self, name):
        return getattr(self._c, name)


class _Conn:
    def __init__(self, uri):
        self._c = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES, timeout=20, isolation_level=None, check_same_thread=False)
        self._c.execute("ATTACH DATABASE ? AS dbo", (uri,))
        self._c.create_function("YEAR", 1, lambda v: int(str(v)[:4]))
        self._c.create_function("GETDATE", 0, lambda: datetime.now().isoformat(sep=" "))
        self._c.create_function("MONTH", 1, lambda v: int(str(v)[5:7]))
        self.autocommit = True
        self._c.execute("BEGIN IMMEDIATE")

    def cursor(self):
        return _Cursor(self._c.cursor())

    def commit(self):
        self._c.execute("COMMIT")

    def rollback(self):
        self._c.execute("ROLLBACK")

    def close(self):
        self._c.close()


class SqliteDb:
    """install(monkeypatch-like setattr) points access_module at a database file in a temporary folder."""

    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()

    def connect(self):
        return _Conn(self.path)

    def db(self, sql, params=(), fetch=False):
        with self.lock:
            conn = self.connect()
            try:
                cur = conn.cursor()
                cur.execute(sql, params)
                rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()] if fetch else None
                conn.commit()
                return rows
            finally:
                conn.close()


# ---------------------------------------------------------------- people

def oid(n: int) -> str:
    return f"11111111-2222-3333-4444-8888000000{n:02d}"


PEOPLE, CHAINS = {}, {}


def _p(key, n, name, managers=(), department="Operations", **more):
    PEOPLE[key] = {"oid": oid(n), "email": f"{key}@test.invalid", "name": name, "enabled": True, "guest": False, "protected": False,
                   "job": "Engineer", "department": department, **more}
    CHAINS[key] = list(managers)


_p("head", 1, "Hadiza Head")
_p("mgr", 2, "Musa Manager", ["head"])
_p("tunde", 3, "Tunde Staff", ["mgr", "head"])
_p("bola", 4, "Bola Staff", ["mgr", "head"], "Drilling")
_p("hana", 5, "Hana People", ["head"], "Human Resources")
_p("hugo", 6, "Hugo People", ["head"], "Human Resources")
_p("fatima", 7, "Fatima Finance", ["head"], "Finance")
_p("femi", 8, "Femi Finance", ["head"], "Finance")
_p("boss", 9, "Big Boss", protected=True)
_p("vera", 10, "Vera Vicepresident", ["boss"])
_p("gone", 11, "Gone Manager", ["head"], enabled=False)
_p("sola", 12, "Sola Staff", ["gone", "head"])
_p("admin", 13, "Adaeze Admin", ["head"], "IT")
_p("broken", 14, "Bimpe Broken")
HR_PEOPLE, FINANCE_PEOPLE = {"hana", "hugo"}, {"fatima", "femi"}
BY_OID = {p["oid"]: k for k, p in PEOPLE.items()}


def me(key: str) -> dict:
    p = PEOPLE[key]
    return {"oid": p["oid"], "email": p["email"], "name": p["name"], "hr": key in HR_PEOPLE, "finance": key in FINANCE_PEOPLE}


def chain_of(key: str):
    return None if key == "broken" else [dict(PEOPLE[m]) for m in CHAINS[key]]


GROUP_HR = "aaaaaaaa-0000-0000-0000-000000000001"


def access_tables(db: SqliteDb) -> None:
    """The permission tables access_module reads, with the made-up people's roles: hana directly, hugo through a group, fatima and femi
    through their department, and admin through an Administrator role that lists every module."""
    for sql in ("CREATE TABLE dbo.AccessRoles (RoleId INT, Name TEXT)", "CREATE TABLE dbo.AccessRolePermissions (RoleId INT, Permission TEXT)",
                "CREATE TABLE dbo.AccessAssignments (AssignmentId INT IDENTITY(1,1) PRIMARY KEY, RoleId INT, PrincipalType TEXT, PrincipalKey TEXT, "
                "DisplayName TEXT, Detail TEXT, ExpiresAt TEXT)",
                "CREATE TABLE dbo.AccessGrants (GrantId INT IDENTITY(1,1) PRIMARY KEY, ModuleKey TEXT, PrincipalType TEXT, PrincipalKey TEXT, "
                "DisplayName TEXT, Detail TEXT, ExpiresAt TEXT)"):
        db.db(sql)
    for rid, name, perms in ((1, "Administrator", ("admin", "reimburse_hr", "reimburse_finance")), (2, "HR approvers", ("reimburse_hr",)),
                             (3, "Finance approvers", ("reimburse_finance",))):
        db.db("INSERT INTO dbo.AccessRoles VALUES (?, ?)", (rid, name))
        for p in perms:
            db.db("INSERT INTO dbo.AccessRolePermissions VALUES (?, ?)", (rid, p))
    for rid, kind, key, detail in ((1, "user", oid(13), "admin@test.invalid · Administrator"), (2, "user", oid(5), "hana@test.invalid · Engineer"),
                                   (2, "group", GROUP_HR, "HR team"), (3, "department", "finance", None)):
        db.db("INSERT INTO dbo.AccessAssignments (RoleId, PrincipalType, PrincipalKey, DisplayName, Detail) VALUES (?, ?, ?, ?, ?)", (rid, kind, key, key, detail))


def install(set_attr, db: SqliteDb) -> dict:
    """Replaces the directory, permissions, audit and senders with local ones. Returns what they recorded and a "down" set
    ("directory") the caller can fill."""
    import access_module as A
    import executive_protection
    import task_hierarchy as H
    import task_notify
    log = {"sent": [], "audit": [], "refused": [], "graph": [], "down": set()}

    async def profile(who):
        if "directory" in log["down"]:
            raise RuntimeError("directory down")
        key = BY_OID[str(who).lower()]
        p = PEOPLE[key]
        return {"email": p["email"], "name": p["name"], "department": p["department"], "groups": {GROUP_HR} if key == "hugo" else set(), "group_names": {}}

    async def graph(path):
        log["graph"].append(path)
        people = [PEOPLE["hugo"]] if path.startswith(f"/groups/{GROUP_HR}/") else [p for p in PEOPLE.values() if p["department"] == "Finance"]
        return {"value": [{"mail": p["email"], "accountEnabled": p["enabled"]} for p in people]}

    async def chain(who, fresh=False):
        return None if "directory" in log["down"] else chain_of(BY_OID[str(who).lower()])

    async def can(who, module):
        return module == "reimburse" and "reimburse" not in log["down"]

    async def check(who, module, channel, via, name=None):
        log["refused"].append(who)
        return False

    async def teams(email, text, card=None):
        log["sent"].append(("teams", email, text))
        return email.startswith("mgr")                    # only the manager has ever chatted with VIRA in Teams

    async def mail(email, subject, body):
        if "mail" in log["down"]:
            raise RuntimeError("mail down")
        log["sent"].append(("email", email, subject))
        return True
    access_tables(db)
    for target, name, value in ((A, "profile", profile), (A, "_graph", graph), (A, "can", can), (A, "check", check), (A, "_ensure_tables", lambda: None),
                                (A, "_audit", lambda *a: log["audit"].append(a)), (H, "chain", chain), (task_notify, "TEAMS", teams),
                                (task_notify, "EMAIL", mail), (task_notify, "teams_allowed", lambda email: True),
                                (executive_protection, "is_protected", lambda v: "boss@test.invalid" in str(v).lower())):
        set_attr(target, name, value)
    return log


# ---------------------------------------------------------------- receipts

RECEIPT_LINES = ["LEKKI GRILL HOUSE", "12 Admiralty Way, Lagos", "Invoice No: LGH-20418", "Date: 14/12/2026", "",
                 "Jollof rice   2   4,500.00   9,000.00", "Grilled fish   1   7,500.00   7,500.00", "",
                 "Subtotal   16,500.00", "VAT 7.5%   1,237.50", "TOTAL NGN   17,737.50", "Thank you"]
GOOD_REPLY = {"merchant": "Lekki Grill House", "date": "2026-12-14", "invoice_no": "LGH-20418", "currency": "NGN", "subtotal": 16500.0,
              "tax": 1237.5, "total": 17737.5, "category": "Meals",
              "items": [{"description": "Jollof rice", "quantity": 2, "unit_price": 4500, "amount": 9000},
                        {"description": "Grilled fish", "quantity": 1, "unit_price": 7500, "amount": 7500}]}


def picture(lines=None, size=(900, 1100), ink=20, paper=255, font_size=34):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", size, (paper,) * 3)
    draw, font = ImageDraw.Draw(img), ImageFont.load_default(font_size)
    for n, line in enumerate(lines or RECEIPT_LINES):
        parts = re.split(r"\s{3,}", line)
        for col, part in enumerate(parts):                 # columns, as on a real receipt
            x = 60 if col == 0 else size[0] - 60 - draw.textlength(part, font=font) - (len(parts) - 1 - col) * 190
            draw.text((x, 60 + n * int(font_size * 2)), part, font=font, fill=(ink,) * 3)
    return img


def image_bytes(img, kind="PNG", **options) -> bytes:
    out = io.BytesIO()
    img.save(out, kind, **options)
    return out.getvalue()


def text_pdf(lines=None, password=None) -> bytes:
    import pymupdf
    with pymupdf.open() as doc:
        page = doc.new_page()
        for n, line in enumerate(lines or RECEIPT_LINES):
            page.insert_text((60, 70 + n * 22), line, fontsize=12)
        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw=password, owner_pw=password) if password else doc.tobytes()


def scanned_pdf(img=None, pages=1) -> bytes:
    import pymupdf
    data = image_bytes(img or picture(), "JPEG", quality=85)
    with pymupdf.open() as doc:
        for _ in range(pages):
            page = doc.new_page()
            page.insert_image(page.rect, stream=data)
        return doc.tobytes()


# ---------------------------------------------------------------- a pretend Ollama

def ollama_app(reply=None, status=200, delay=0.0, seen=None):
    """An aiohttp app that answers /api/chat like Ollama. reply: a dict (sent as JSON), text, or a function of the request."""
    import asyncio
    from aiohttp import web

    async def chat(request):
        body = await request.json()
        if seen is not None:
            seen.append(body)
        if delay:
            await asyncio.sleep(delay)
        if status != 200:
            return web.json_response({"error": f"model '{body.get('model')}' not found"}, status=status)
        answer = reply(body) if callable(reply) else GOOD_REPLY if reply is None else reply
        return web.json_response({"message": {"role": "assistant", "content": answer if isinstance(answer, str) else json.dumps(answer)},
                                  "done": True, "done_reason": "stop"})

    async def tags(request):
        return web.json_response({"models": [{"name": "qwen2.5:3b"}]})
    app = web.Application()
    app.router.add_post("/api/chat", chat)
    app.router.add_get("/api/tags", tags)
    return app
