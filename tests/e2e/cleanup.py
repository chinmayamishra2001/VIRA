import os, sys, json, shutil
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, REPO); os.chdir(REPO)
_where = (os.environ.get("VIRA_TEST_MSSQL_SERVER", "") + " " + os.environ.get("VIRA_TEST_MSSQL_DATABASE", "")).lower()
if not _where.strip() or any(w in _where for w in ("uat", "prod", "database.windows.net")):
    sys.exit("refusing to run: VIRA_TEST_MSSQL_SERVER must be a LOCAL test database (never UAT or production)")
os.environ.update(MSSQL_SERVER=os.environ["VIRA_TEST_MSSQL_SERVER"], MSSQL_DATABASE=os.environ.get("VIRA_TEST_MSSQL_DATABASE", "VIRA_Test"), MSSQL_USER="", MSSQL_PASSWORD="", MSSQL_CONNECTION_STRING="")
import dotenv; _l = dotenv.load_dotenv; dotenv.load_dotenv = lambda *a, **k: _l(*a, **{**k, "override": False})
import sign_module as SM, access_module as A, webchat_module as wc
STAFF, STAFF2 = "11111111-2222-3333-4444-777700000002", "11111111-2222-3333-4444-777700000003"
ids = [r["Id"] for r in SM._db("SELECT Id FROM dbo.SignEnvelopes WHERE OwnerOid IN (?, ?)", (STAFF, STAFF2), fetch=True)]
for i in ids:
    for t in ("SignFields", "SignRecipients", "SignEvents", "SignFiles"):
        SM._db(f"DELETE FROM dbo.{t} WHERE EnvelopeId = ?", (i,))
    SM._db("DELETE FROM dbo.SignEnvelopes WHERE Id = ?", (i,))
SM._db("DELETE FROM dbo.SignSaved WHERE Oid IN (?, ?, ?)", (STAFF, STAFF2, "11111111-2222-3333-4444-777700000004"))
SM._db("DELETE FROM dbo.SignSettings WHERE Name = 'vira_cert'")
tpls = [r["Id"] for r in SM._db("SELECT Id FROM dbo.SignTemplates WHERE OwnerOid IN (?, ?)", (STAFF, STAFF2), fetch=True)]
for t in tpls: SM._tpl_delete(t)
print("templates removed", len(tpls))
n_audit = A._db("SELECT COUNT(*) AS n FROM dbo.AccessAudit WHERE Actor IN ('x@example.com', 'colleague@example.com', 'dana@example.com', ?, ?)", (STAFF, STAFF2), fetch=True)[0]["n"]
A._db("DELETE FROM dbo.AccessAudit WHERE Actor IN ('x@example.com', 'colleague@example.com', 'dana@example.com', ?, ?)", (STAFF, STAFF2))
for tbl, col in (("AIRouterCalls", "UserOid"), ("WebUserPreferences", "Oid")):
    try: A._db(f"DELETE FROM dbo.{tbl} WHERE {col} IN (?, ?)", (STAFF, STAFF2))
    except Exception as ex: print("skip", tbl, ex)
gone = 0
for f in (wc.FILES / "downloads").iterdir():
    m = f / "meta.json"
    if m.exists() and json.loads(m.read_text()).get("oid") in (STAFF, STAFF2):
        shutil.rmtree(f); gone += 1
try:       # memos: the test users' memos, the TEST companies and their number counters (SEEPCO, set up on first start, stays)
    D4 = "11111111-2222-3333-4444-777700000004"
    nt = SM._db("DELETE FROM dbo.MemoTemplates WHERE OwnerOid IN (?, ?, ?) OR Name LIKE '%TEST%'", (STAFF, STAFF2, D4))
    nm = SM._db("DELETE FROM dbo.Memos WHERE OwnerOid IN (?, ?, ?)", (STAFF, STAFF2, D4))
    tc = [r["Id"] for r in SM._db("SELECT Id FROM dbo.MemoCompanies WHERE Name LIKE '%TEST%'", fetch=True)]
    for c in tc:
        SM._db("DELETE FROM dbo.Memos WHERE CompanyId = ?", (c,)); SM._db("DELETE FROM dbo.MemoNumbers WHERE CompanyId = ?", (c,))
        SM._db("DELETE FROM dbo.MemoCompanies WHERE Id = ?", (c,))
    print(f"memos removed {nm}, test companies {len(tc)}; memo rows left:",
          [SM._db(f"SELECT COUNT(*) AS n FROM dbo.{t}", fetch=True)[0]["n"] for t in ("Memos", "MemoCompanies", "MemoNumbers", "MemoTemplates")], "templates removed", nt)
except Exception as ex: print("skip memos", ex)
left = [SM._db(f"SELECT COUNT(*) AS n FROM dbo.{t}", fetch=True)[0]["n"] for t in ("SignEnvelopes", "SignRecipients", "SignFields", "SignEvents", "SignFiles", "SignSaved", "SignSettings")]
print(f"envelopes removed {len(ids)}, audit rows {n_audit}, My documents folders {gone}; rows left in Sign tables: {left}")
