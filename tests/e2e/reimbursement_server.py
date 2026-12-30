"""The Reimbursements page on http://127.0.0.1:8098 with made-up people, to try it or to check it in a browser.

    .venv\\Scripts\\python tests\\e2e\\reimbursement_server.py

It is the real module (page, API, rules, OCR, background jobs) on a new, temporary SQLite database: no Microsoft, SQL Server, email
or Teams. Without OLLAMA_BASE_URL a pretend Ollama answers from the receipt's own lines; set OLLAMA_BASE_URL to use a real one.
Only this computer can open it: anyone can sign in as anyone (/as/tunde, /as/mgr, /as/hana, /as/fatima...).
"""
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.chdir(ROOT)
REAL_OLLAMA = os.environ.get("OLLAMA_BASE_URL", "").strip().rstrip("/")
os.environ.update(VIRA_REIMBURSEMENT="on", VIRA_PUBLIC_URL="http://127.0.0.1:8098", PLAYGROUND="true",
                  MSSQL_SERVER="127.0.0.1", MSSQL_DATABASE="none", MSSQL_CONNECTION_STRING="")       # no database server is ever contacted

from aiohttp import web  # noqa: E402

import access_module as A  # noqa: E402
import reimbursement_fakes as F  # noqa: E402
import reimbursement_module as M  # noqa: E402
import reimbursement_store as S  # noqa: E402
import web_auth  # noqa: E402
import webchat_module as wc  # noqa: E402

PORT = 8098
folder = tempfile.TemporaryDirectory(prefix="vira-reimb-", ignore_cleanup_errors=True)
db = F.SqliteDb(Path(folder.name) / "preview.db")
A._connect, A._db = db.connect, db.db
log = F.install(setattr, db)
SETTINGS = {"ollama_url": REAL_OLLAMA or f"http://127.0.0.1:{PORT}/pretend-ollama", "ollama_model": os.environ.get("OLLAMA_MODEL") or "qwen2.5:3b",
            "ollama_timeout": int(os.environ.get("OLLAMA_TIMEOUT_SECONDS") or 180), "max_mb": 10, "separate": True, "notify": True,
            "categories": ["Travel", "Accommodation", "Meals", "Transport", "Fuel", "Office supplies", "Communication", "Training", "Medical", "Other"]}
S.settings = lambda: SETTINGS


def pretend(body: dict) -> dict:
    """What a small model might answer, from the lines of the receipt. "Bistro" receipts get an invented total, to show the check."""
    text = body["messages"][1]["content"].split("<receipt>\n", 1)[1].rsplit("\n</receipt>", 1)[0]
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    find = lambda pattern: next((m.group(1) for line in lines if (m := re.search(pattern, line, re.I))), None)
    number = lambda t: float(t.replace(",", "")) if t else None
    day = re.search(r"(\d\d)/(\d\d)/(\d{4})", text)
    items = [{"description": m[1], "quantity": float(m[2]), "unit_price": number(m[3]), "amount": number(m[4])}
             for line in lines if (m := re.fullmatch(r"(.+?) (\d+) ([\d,]+\.\d\d) ([\d,]+\.\d\d)", line))]
    out = {"merchant": lines[0].title(), "date": f"{day[3]}-{day[2]}-{day[1]}" if day else None, "invoice_no": find(r"\b([A-Z]{2,4}-\d+)"),
           "currency": find(r"(NGN|USD|EUR|GBP)"), "subtotal": number(find(r"^subtotal ([\d,.]+)")), "tax": number(find(r"^vat.* ([\d,.]+)$")),
           "total": number(find(r"^total.*? ([\d,.]+)$")), "category": "Meals" if re.search("grill|bistro", text, re.I) else "Fuel" if "fuel" in text.lower() else "Travel",
           "items": items}
    return {**out, "total": 99999.0} if "bistro" in text.lower() else out


async def sign_in_as(request):
    p = F.PEOPLE.get(request.match_info["who"])
    if not p:
        raise web.HTTPNotFound()
    answer = web.HTTPFound(web_auth.safe_next(request.query.get("next") or "/reimbursements"))
    answer.set_cookie(web_auth.SESSION_COOKIE, web_auth.sign({"oid": p["oid"], "email": p["email"], "name": p["name"], "exp": int(time.time()) + 28800}),
                      httponly=True, samesite="Lax", path="/")
    return answer


async def people(request):
    return web.Response(content_type="text/html", text="<title>Preview</title><h1>Sign in as</h1>" + "".join(
        f'<p><a href="/as/{k}">{p["name"]}</a> ({p["department"]})</p>' for k, p in F.PEOPLE.items()) + '<p><a href="/app">The web app (menu only)</a></p>')


def template(name):
    async def show(request):
        return web.Response(text=A._template(name).replace("__COMPANY_SEARCH__", "false"), content_type="text/html")
    return show


async def about_me(request):
    user = web_auth.session(request) or {}
    return web.json_response({"name": user.get("name"), "email": user.get("email"), "access": {"locked": []}, "feedback": {}, "maxUploadMb": 50, "tasks": False,
                              "reimbursement": M.enabled()})


async def nothing(request):                                  # the rest of the web app isn't here
    return web.json_response({} if request.path.endswith(("/i18n", "/preferences", "/features")) else [])


app = web.Application()
app.router.add_get("/", people)
app.router.add_get(r"/as/{who}", sign_in_as)
app.router.add_get("/app", template("webchat.html"))
app.router.add_get("/guide", template("guide.html"))
app.router.add_get("/api/web/me", about_me)
app.router.add_get("/sent", lambda request: _sent())
M.add_routes(app)
app.router.add_static("/static", wc.STATIC)
app.add_subapp("/pretend-ollama", F.ollama_app(pretend, delay=2))
app.router.add_route("*", "/api/web/{rest:.*}", nothing)


async def _sent():
    return web.Response(text=json.dumps(log["sent"], indent=1), content_type="application/json")

if __name__ == "__main__":
    print(f"Open http://127.0.0.1:{PORT}/  (Ollama: {REAL_OLLAMA or 'pretend'})", flush=True)
    web.run_app(app, host="127.0.0.1", port=PORT, print=None)
