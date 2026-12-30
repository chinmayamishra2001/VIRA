"""Live dashboards (Enterprise Knowledge Search › Live dashboards on VIRA web): dashboards that stay connected to their data.

Each one comes from one data source (live_sources.py: a SharePoint or OneDrive Excel/CSV file, a SharePoint list, a database table
an administrator set up, or a CSV/Excel file at a web address). Only the design is saved (dbo.LiveDashboards: the plan, the source,
never the data); opening the dashboard reads the source again as that person, so it shows today's figures and stops working for
someone who has lost access. While it is open the page asks every few minutes whether the data changed (a cheap "stamp": the file's
change time, the list's, a checksum of the table) and updates itself; Refresh reads it again at once.

Made here ("New live dashboard": source, then the KPIs or VIRA's choice; the AI designs it once, dashboard_module._ask_plan) or from a
dashboard in the chat made from a SharePoint or OneDrive file ("Keep it live"). It is changed on the dashboard itself (the edit mode
of templates/dashboard.html, dashboard_live.edit_payload) and saved here, no AI needed. Only its maker sees it.
"""
import asyncio
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timezone

from aiohttp import web

import dashboard_data as dd
import dashboard_live as dl
import dashboard_render as render
import live_sources as ls
import web_auth
from bounded_cache import BoundedDict

MAX_PER_PERSON = 30
CHECK_SECONDS = 300                                  # how often an open dashboard asks whether its data changed
CACHE_MOST = 40
_cache = BoundedDict(1000)                                          # id -> {"stamp", "found", "info", "at"}: the last read, for quick checks
_ready = False


def _db(sql, params=(), fetch=False):
    global _ready
    from config import bot_storage
    with bot_storage._get_connection() as conn:
        cursor = conn.cursor()
        if not _ready:
            cursor.execute("""
IF OBJECT_ID('dbo.LiveDashboards') IS NULL
BEGIN
    CREATE TABLE dbo.LiveDashboards (
        Id NVARCHAR(32) NOT NULL PRIMARY KEY,
        UserObjectId NVARCHAR(100) NOT NULL,
        Title NVARCHAR(200) NOT NULL,
        Source NVARCHAR(MAX) NOT NULL,               -- where the data is (live_sources.py), never the data
        PlanJson NVARCHAR(MAX) NOT NULL,             -- the design, as dashboard_module._slim keeps it
        Notes NVARCHAR(MAX) NULL,                    -- what VIRA told the person when it was made (KPIs it couldn't make)
        Version NVARCHAR(20) NOT NULL,
        Stamp NVARCHAR(64) NULL,
        SourceChangedAt NVARCHAR(40) NULL,
        CheckedAt DATETIME NULL,
        CreatedAt DATETIME NOT NULL CONSTRAINT DF_LiveDashboards_Created DEFAULT GETDATE(),
        UpdatedAt DATETIME NOT NULL CONSTRAINT DF_LiveDashboards_Updated DEFAULT GETDATE());
    CREATE INDEX IX_LiveDashboards_User ON dbo.LiveDashboards (UserObjectId);
END""")
            _ready = True
        cursor.execute(sql, params)
        if not fetch:
            conn.commit()
            return None
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, r)) for r in cursor.fetchall()]


def _row(oid, dash_id):
    if not re.fullmatch(r"[\w-]{8,32}", str(dash_id or "")):
        return None
    rows = _db("SELECT * FROM dbo.LiveDashboards WHERE Id = ? AND UserObjectId = ?", (dash_id, oid), True)
    return rows[0] if rows else None


def _user(request):
    user = web_auth.session(request)
    if not user:
        raise web.HTTPUnauthorized()
    return user


async def _allowed(user) -> bool:
    import access_module
    import dashboard_module as dm
    return await access_module.can(user["oid"], dm.MODULE)


def _same_origin(request):
    import webchat_module
    if not webchat_module._same_origin(request):
        raise web.HTTPForbidden()


def _iso_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- reading the data

def _digest(tables) -> str:
    h = hashlib.sha256()
    for t in tables:
        h.update(json.dumps([t.name, t.header, t.rows], ensure_ascii=False, default=str).encode())
    return h.hexdigest()[:32]


async def _read(dash_id, oid, email, src):
    """The source read now: {"stamp", "found", "info", "at"} (kept for quick checks)."""
    tables, info = await ls.read(oid, src, email)
    try:
        found = await asyncio.to_thread(dd.prepare, tables)
    except dd.TooManyRows as ex:
        raise ls.SourceError(413, f"{ex}: more than a dashboard can show ({dd.MAX_ROWS:,}).")
    if not found:
        raise ls.SourceError(422, "VIRA couldn't find a table in the data: it needs a row of column names with one record per row below.")
    got = {"stamp": info.get("stamp") or _digest(tables), "found": found, "info": info, "at": time.time()}
    if dash_id:
        _cache.pop(dash_id, None)
        while len(_cache) >= CACHE_MOST:
            _cache.pop(next(iter(_cache)))
        _cache[dash_id] = got
    return got


async def _current(row, user, force=False):
    """The data as it is now: the last read when the source says nothing changed, otherwise read again."""
    src = json.loads(row["Source"])
    cached = _cache.get(row["Id"])
    if cached and not force:
        info = await ls.check(user["oid"], src, user.get("email"))
        if info.get("stamp") and info["stamp"] == cached["stamp"]:
            return cached
    got = await _read(row["Id"], user["oid"], user.get("email"), src)
    await asyncio.to_thread(_db, "UPDATE dbo.LiveDashboards SET Stamp = ?, SourceChangedAt = ?, CheckedAt = GETDATE() WHERE Id = ?",
                            (got["stamp"], str(got["info"].get("changed") or "")[:40], row["Id"]))
    return got


def _table(found, name):
    match = next((d for d in found if d.name == name), None)
    return match or found[0], match is None and bool(name)


def _built(row, got):
    """(data, the checked plan, notes about what changed in the data's layout)."""
    saved = json.loads(row["PlanJson"])
    data, moved = _table(got["found"], saved.get("table"))
    plan = dd.check_plan({**saved, "table": data.name}, data, False)
    render.arrange(plan["charts"], data, plan.get("layout"))
    notes = []
    if moved:
        notes.append(f"The table this dashboard used isn't in the data any more, so it shows {data.name.split(' / ')[-1]} instead.")
    lost = (len(saved.get("charts") or []) - len(plan["charts"]), len(saved.get("kpis") or []) - len(plan["kpis"]))
    if lost[0] > 0 or lost[1] > 0:
        what = " and ".join(x for x in (f"{lost[1]} key figure(s)" if lost[1] > 0 else "", f"{lost[0]} chart(s)" if lost[0] > 0 else "") if x)
        notes.append(f"{what} aren't shown: the data no longer has the columns or values they use.")
    return data, plan, notes + [n for n in data.notes if n not in notes]


# ---------------------------------------------------------------- pages

async def list_page(request: web.Request) -> web.Response:
    """GET /dashboards: the person's live dashboards, and New live dashboard."""
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    import access_module
    return web.Response(text=access_module._template("live_dashboards.html"), content_type="text/html", headers={"Cache-Control": "no-cache"})


def _message_page(title, text, dash_id=None, connect=False) -> web.Response:
    import html
    buttons = [f'<a class="b" href="/dashboards/{dash_id}?refresh=1">Try again</a>' if dash_id else "",
               '<a class="b" href="/connectors" target="_top">Open Connectors</a>' if connect else "",
               '<a class="b ghost" href="/dashboards">All live dashboards</a>']
    page = ("<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)} · VIRA</title><style>body{{margin:0;font:15px/1.5 'Segoe UI',system-ui,sans-serif;background:#f6f7fb;color:#16142b}}"
            "@media(prefers-color-scheme:dark){body{background:#0c0b17;color:#eeedf9}.c{background:#16152a!important;border-color:#2a2846!important}}"
            ".c{max-width:560px;margin:8vh auto;padding:24px;background:#fff;border:1px solid #e7e6f2;border-radius:18px}h1{font-size:19px;margin:0 0 8px}"
            ".b{display:inline-block;margin:14px 8px 0 0;padding:9px 15px;border-radius:10px;background:#5b5bd6;color:#fff;text-decoration:none;font-weight:600}"
            ".b.ghost{background:none;color:inherit;border:1px solid #8885}</style>"
            f"<div class=c><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>{''.join(buttons)}</div></html>")
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})


async def view_page(request: web.Request) -> web.Response:
    """GET /dashboards/<id>: the dashboard with today's data, editable, checking for new data while it is open."""
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    row = await asyncio.to_thread(_row, user["oid"], request.match_info["id"])
    if not row:
        return _message_page("Dashboard not found", "This live dashboard doesn't exist, or it isn't yours.")
    if not await _allowed(user):
        return _message_page("No access", "You don't have access to dashboards.")
    try:
        got = await _current(row, user, force=request.query.get("refresh") == "1")
    except ls.SourceError as ex:
        return _message_page(row["Title"], str(ex), row["Id"], connect=ex.status == 409)
    data, plan, notes = await asyncio.to_thread(_built, row, got)
    src, info = json.loads(row["Source"]), got["info"]
    saved_notes = json.loads(row["Notes"] or "[]")
    live = {"id": row["Id"], "checkUrl": f"/api/web/live/{row['Id']}/check", "stamp": got["stamp"], "every": CHECK_SECONDS,
            "source": ls.label(src), "kind": ls.kind_words(src), "sourceUrl": info.get("url") if str(info.get("url") or "").startswith("https://") else None,
            "changed": info.get("changed"), "by": info.get("by"), "checked": datetime.fromtimestamp(got["at"], timezone.utc).isoformat(timespec="seconds"),
            "pdfUrl": f"/api/web/live/{row['Id']}/pdf", "listUrl": "/dashboards", "notes": saved_notes + notes}
    edit = dl.edit_payload(row["Version"], f"/api/web/live/{row['Id']}", plan, data)
    import ppt_module as pm
    footer = render.footer_text(pm.generated_by(user))
    source = f"{data.count:,} records from {ls.label(src)}"
    html = await asyncio.to_thread(render.build_html, data, plan, source, footer, edit, live)
    return web.Response(body=html, content_type="text/html", headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"})


# ---------------------------------------------------------------- the open dashboard's calls

async def _open_row(request):
    _same_origin(request)
    user = _user(request)
    row = await asyncio.to_thread(_row, user["oid"], request.match_info["id"])
    if not row:
        raise web.HTTPNotFound(text="This live dashboard doesn't exist, or it isn't yours.")
    return user, row


async def check(request: web.Request) -> web.Response:
    """GET /api/web/live/<id>/check?stamp=: whether the data changed since the page was made ({changed, stamp, checked})."""
    user, row = await _open_row(request)
    src = json.loads(row["Source"])
    try:
        info = await ls.check(user["oid"], src, user.get("email"))
        stamp = info.get("stamp")
        if not stamp:                                 # the source can't tell cheaply: read it (kept, so the reload is quick)
            stamp = (await _read(row["Id"], user["oid"], user.get("email"), src))["stamp"]
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=200)
    await asyncio.to_thread(_db, "UPDATE dbo.LiveDashboards SET CheckedAt = GETDATE() WHERE Id = ?", (row["Id"],))
    return web.json_response({"changed": stamp != request.query.get("stamp"), "stamp": stamp, "checked": _iso_now()})


async def _data_for(user, row):
    got = await _current(row, user)
    return (await asyncio.to_thread(_built, row, got))[0]


async def new_chart(request: web.Request) -> web.Response:
    user, row = await _open_row(request)
    try:
        return dl.chart_reply(await _data_for(user, row), await request.json())
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)


async def new_kpi(request: web.Request) -> web.Response:
    user, row = await _open_row(request)
    try:
        return dl.kpi_reply(await _data_for(user, row), await request.json())
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)


async def save(request: web.Request) -> web.Response:
    """POST /api/web/live/<id>/save {v, plan}: the design changed on the dashboard, saved (no AI)."""
    user, row = await _open_row(request)
    if not await _allowed(user):
        return web.json_response({"error": "You don't have access to change dashboards."}, status=403)
    body = await request.json()
    if body.get("v") != row["Version"]:
        return web.json_response({"error": "This dashboard was changed somewhere else since you opened it. Please reload it."}, status=409)
    try:
        data = await _data_for(user, row)
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    plan = dl._clean(body.get("plan"), data)
    if not plan["charts"] and not plan["kpis"]:
        return web.json_response({"error": "Please keep at least one chart or key figure."}, status=400)
    checked = dd.check_plan(plan, data, False)
    import dashboard_module as dm
    version = secrets.token_urlsafe(8)[:12]
    await asyncio.to_thread(_db, "UPDATE dbo.LiveDashboards SET Title = ?, PlanJson = ?, Notes = NULL, Version = ?, UpdatedAt = GETDATE() WHERE Id = ?",
                            (checked["title"][:200], json.dumps(dm._slim(checked, data.name), ensure_ascii=False), version, row["Id"]))
    return web.json_response({"ok": True, "v": version})


async def pdf(request: web.Request) -> web.Response:
    """GET /api/web/live/<id>/pdf: the dashboard with today's data, as a PDF."""
    user = _user(request)
    row = await asyncio.to_thread(_row, user["oid"], request.match_info["id"])
    if not row:
        raise web.HTTPNotFound()
    import dashboard_module as dm
    import ppt_module as pm
    try:
        got = await _current(row, user)
    except ls.SourceError as ex:
        return _message_page(row["Title"], str(ex), row["Id"], connect=ex.status == 409)
    data, plan, _ = await asyncio.to_thread(_built, row, got)
    figures, results = await asyncio.to_thread(dm._figures, data, plan)
    src = json.loads(row["Source"])
    pdf_bytes, _ = await asyncio.to_thread(render.build_pages, data, plan, results, figures, f"{data.count:,} records from {ls.label(src)}",
                                           render.footer_text(pm.generated_by(user)))
    stem = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _-]+", "", plan["title"])).strip()[:60] or "Dashboard"
    return web.Response(body=pdf_bytes, content_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.pdf"', "Cache-Control": "no-store"})


async def remove(request: web.Request) -> web.Response:
    user, row = await _open_row(request)
    await asyncio.to_thread(_db, "DELETE FROM dbo.LiveDashboards WHERE Id = ? AND UserObjectId = ?", (row["Id"], user["oid"]))
    _cache.pop(row["Id"], None)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- the list page's calls

def _shape(row) -> dict:
    src = json.loads(row["Source"])
    return {"id": row["Id"], "title": row["Title"], "source": ls.label(src), "kind": src.get("kind"), "kindWords": ls.kind_words(src),
            "changed": row["SourceChangedAt"] or None, "checked": row["CheckedAt"].isoformat() if row["CheckedAt"] else None,
            "url": f"/dashboards/{row['Id']}"}


async def overview(request: web.Request) -> web.Response:
    """GET /api/web/live: the person's dashboards and what they can connect to."""
    user = _user(request)
    import sharepoint_library as sl
    rows = await asyncio.to_thread(_db, "SELECT * FROM dbo.LiveDashboards WHERE UserObjectId = ? ORDER BY UpdatedAt DESC", (user["oid"],), True)
    try:
        libraries = [{"id": l["id"], "site": l["site"], "library": l["library"]} for l in await sl.connected(user["oid"]) if l["access"] != "none"]
    except Exception as ex:
        print(f"[LIVE] Libraries: {type(ex).__name__}: {ex}")
        libraries = []
    microsoft = bool(await web_auth.graph_token(user["oid"]))
    return web.json_response({"dashboards": [_shape(r) for r in rows], "libraries": libraries, "microsoft": microsoft,
                              "sql": ls.allowed_connections(user.get("email")), "max": MAX_PER_PERSON, "allowed": await _allowed(user)})


def _file_row(item, library=None) -> dict:
    import sharepoint_files as sf
    return {"id": item["id"], "drive": item.get("drive"), "name": item["name"], "where": sf.place(item) if not library else item.get("path") or "",
            "changed": item.get("modified"), "by": item.get("by"), "library": library}


async def files(request: web.Request) -> web.Response:
    """GET /api/web/live/files?library=<id>&q= (a connected library) or ?mine=1&q= (their own sign-in): Excel and CSV files."""
    user = _user(request)
    import sharepoint_files as sf
    import sharepoint_library as sl
    q = str(request.query.get("q") or "")[:100]
    try:
        if request.query.get("library"):
            got = await sl.files(user["oid"], int(request.query["library"]), q)
            return web.json_response({"files": [_file_row(i, int(request.query["library"])) for i in got["files"] if sf.is_table(i)][:100]})
        items, _ = await sf.find(user["oid"], sf.search_words(q))
        return web.json_response({"files": [_file_row(i) for i in items if sf.is_table(i)][:50]})
    except Exception as ex:
        return web.json_response({"error": str(ls._error(ex))}, status=400)


async def sites(request: web.Request) -> web.Response:
    user = _user(request)
    try:
        return web.json_response({"sites": await ls.find_sites(user["oid"], str(request.query.get("q") or ""))})
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)


async def lists(request: web.Request) -> web.Response:
    user = _user(request)
    try:
        return web.json_response({"lists": await ls.site_lists(user["oid"], str(request.query.get("site") or "")[:300])})
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)


async def sql_tables(request: web.Request) -> web.Response:
    user = _user(request)
    try:
        return web.json_response({"tables": await asyncio.to_thread(ls.sql_tables, request.match_info["key"], user.get("email"))})
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    except Exception as ex:
        print(f"[LIVE] Database tables: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "VIRA couldn't reach that database just now."}, status=400)


async def _source(user, body) -> dict:
    """A source from the page, rebuilt from what VIRA itself looks up: never a file's details as the browser sent them."""
    import sharepoint_files as sf
    import sharepoint_library as sl
    import sharepoint_module as sp
    kind = body.get("kind")
    oid = user["oid"]
    try:
        if kind == "file" and body.get("library"):
            lib = next((l for l in await sl.connected(oid) if l["id"] == int(body["library"]) and l["access"] != "none"), None)
            if not lib:
                raise ls.SourceError(403, "You no longer have access to that library.")
            sp._check_id(lib["drive"], str(body.get("id") or ""))
            item = sp._item(await sl._app(f"/drives/{lib['drive']}/items/{body['id']}?$select=id,name,size,file,webUrl,lastModifiedDateTime,lastModifiedBy,parentReference"), lib["drive"])
            item = {**item, "library": {k: lib[k] for k in ("drive", "site", "siteUrl", "library")}}
            await sf.details(oid, item)                   # may they open it?
            return {"kind": "file", "item": {k: item[k] for k in ("id", "drive", "name", "url", "library")}}
        if kind == "file":
            sp._check_id(str(body.get("drive") or ""), str(body.get("id") or ""))
            item = await sf.details(oid, {"drive": body["drive"], "id": body["id"]})
            return {"kind": "file", "item": {k: item[k] for k in ("id", "drive", "name", "url")}}
        if kind == "list":
            meta = await sp._graph(oid, f"/sites/{str(body.get('site'))[:300]}/lists/{str(body.get('list'))[:100]}?$select=id,displayName,webUrl")
            return {"kind": "list", "site": str(body["site"])[:300], "list": meta["id"], "name": meta.get("displayName"), "url": meta.get("webUrl")}
        if kind == "sql":
            conn = ls.connection(str(body.get("connection") or ""))
            if not conn or not ls.may_use(conn, user.get("email")):
                raise ls.SourceError(403, "You can't use that database connection.")
            return {"kind": "sql", "connection": conn["key"], "schema": str(body.get("schema") or "")[:128], "table": str(body.get("table") or "")[:128]}
        if kind == "link":
            link = str(body.get("url") or "").strip()[:2000]
            if sf.LINK_RE.fullmatch(link) or sf.LINK_RE.match(link):
                if re.search(r"/Lists/", link, re.I):
                    return await ls.list_from_link(oid, link)
                if await web_auth.graph_token(oid):
                    item = await sf.from_link(oid, link)
                    item = await sf.details(oid, item)
                    return {"kind": "file", "item": {k: item[k] for k in ("id", "drive", "name", "url")}}
                share = "u!" + __import__("base64").urlsafe_b64encode(link.encode()).decode().rstrip("=")
                item = await sf.connected_only(oid, await sl.from_link(oid, share))
                return {"kind": "file", "item": {k: item[k] for k in ("id", "drive", "name", "url", "library")}}
            return {"kind": "url", "url": ls.check_url(link)}
    except ls.SourceError:
        raise
    except Exception as ex:
        raise ls._error(ex) from ex
    raise ls.SourceError(400, "Please choose where the data is.")


async def preview(request: web.Request) -> web.Response:
    """POST /api/web/live/preview {source}: the tables in it, to choose from ({source, tables: [{name, rows, columns}]})."""
    _same_origin(request)
    user = _user(request)
    try:
        src = await _source(user, await request.json())
        got = await _read(None, user["oid"], user.get("email"), src)
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    return web.json_response({"source": src, "label": ls.label(src), "tables": [
        {"name": d.name, "short": d.name.split(" / ")[-1], "rows": d.count, "columns": [c.name for c in d.columns][:30]} for d in got["found"]]})


async def create(request: web.Request) -> web.Response:
    """POST /api/web/live {source, table, kpis, title}: VIRA designs the dashboard from the data (once), saves it, returns its address."""
    _same_origin(request)
    user = _user(request)
    if not await _allowed(user):
        return web.json_response({"error": "You don't have access to dashboards."}, status=403)
    body = await request.json()
    count = (await asyncio.to_thread(_db, "SELECT COUNT(*) AS n FROM dbo.LiveDashboards WHERE UserObjectId = ?", (user["oid"],), True))[0]["n"]
    if count >= MAX_PER_PERSON:
        return web.json_response({"error": f"You have {MAX_PER_PERSON} live dashboards, the most VIRA keeps. Remove one first."}, status=400)
    try:
        src = await _source(user, body.get("source") or {})
        got = await _read(None, user["oid"], user.get("email"), src)
    except ls.SourceError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    data, _ = _table(got["found"], str(body.get("table") or ""))
    kpis = [k.strip(" -•*\t") for k in re.split(r"\n|;|,(?![^(]*\))", str(body.get("kpis") or "")[:1500]) if k.strip(" -•*\t")][:12]
    title = str(body.get("title") or "").strip()[:90]
    request_text = "Create a dashboard" + (f" called \"{title}\"" if title else "") + (
        " with these KPIs:\n" + "\n".join(f"- {k}" for k in kpis) if kpis else "")
    import dashboard_module as dm
    notes = []
    try:
        asked = await dm._ask_plan(request_text, [data], None, None)
        message = str(asked.get("message") or "").strip()[:400]
    except Exception as ex:
        print(f"[LIVE] The AI plan failed, using the fixed rules: {type(ex).__name__}: {ex}")
        asked, message = {}, ""
        notes.append("VIRA couldn't reach the AI, so it used the standard layout" + (" and not your KPIs" if kpis else "") + ". You can change it on the dashboard.")
    asked["table"] = data.name
    if title:
        asked["title"] = title
    plan = await asyncio.to_thread(dd.check_plan, asked, data)
    if not plan["charts"] and not plan["kpis"]:
        return web.json_response({"error": message or "VIRA couldn't find anything to show from this data."}, status=400)
    notes += [f"Your KPI “{k}” couldn't be made: {why}" for k, why in dm.own_kpis_missing(plan, asked)]
    if message and not any(k.lower() in message.lower() for k, _ in dm.own_kpis_missing(plan, asked)):
        notes.append(message)
    dash_id = secrets.token_urlsafe(12)
    await asyncio.to_thread(_db, """INSERT INTO dbo.LiveDashboards (Id, UserObjectId, Title, Source, PlanJson, Notes, Version, Stamp, SourceChangedAt, CheckedAt)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, GETDATE())""",
                            (dash_id, user["oid"], plan["title"][:200], json.dumps(src, ensure_ascii=False), json.dumps(dm._slim(plan, data.name), ensure_ascii=False),
                             json.dumps(notes, ensure_ascii=False) if notes else None, secrets.token_urlsafe(8)[:12], got["stamp"],
                             str(got["info"].get("changed") or "")[:40]))
    _cache[dash_id] = got
    return web.json_response({"id": dash_id, "url": f"/dashboards/{dash_id}", "notes": notes})


async def keep_from_chat(user, entry) -> dict:
    """A dashboard made in the chat from a SharePoint or OneDrive file, kept as a live dashboard: {"id", "url"} or {"error"}."""
    item = next((s.get("item") for s in entry.get("sources") or [] if s.get("item")), None)
    if not item or not str(item.get("name") or "").lower().endswith(ls.SPREADSHEETS):
        return {"error": "Only a dashboard made from an Excel or CSV file in SharePoint or OneDrive can stay live."}
    count = (await asyncio.to_thread(_db, "SELECT COUNT(*) AS n FROM dbo.LiveDashboards WHERE UserObjectId = ?", (user["object_id"],), True))[0]["n"]
    if count >= MAX_PER_PERSON:
        return {"error": f"You have {MAX_PER_PERSON} live dashboards, the most VIRA keeps. Remove one on the Live dashboards page first."}
    src = {"kind": "file", "item": {k: item[k] for k in ("id", "drive", "name", "url", "library") if k in item}}
    plan = entry["plan"]
    dash_id = secrets.token_urlsafe(12)
    await asyncio.to_thread(_db, """INSERT INTO dbo.LiveDashboards (Id, UserObjectId, Title, Source, PlanJson, Version, CheckedAt)
        VALUES (?, ?, ?, ?, ?, ?, GETDATE())""", (dash_id, user["object_id"], str(plan.get("title") or "Dashboard")[:200],
                                                 json.dumps(src, ensure_ascii=False), json.dumps(plan, ensure_ascii=False), secrets.token_urlsafe(8)[:12]))
    return {"id": dash_id, "url": f"/dashboards/{dash_id}"}


def add_routes(app: web.Application) -> None:
    app.router.add_get("/dashboards", list_page)
    app.router.add_get("/dashboards/{id}", view_page)
    app.router.add_get("/api/web/live", overview)
    app.router.add_post("/api/web/live", create)
    app.router.add_get("/api/web/live/files", files)
    app.router.add_get("/api/web/live/sites", sites)
    app.router.add_get("/api/web/live/lists", lists)
    app.router.add_get("/api/web/live/sql/{key}/tables", sql_tables)
    app.router.add_post("/api/web/live/preview", preview)
    app.router.add_get("/api/web/live/{id}/check", check)
    app.router.add_post("/api/web/live/{id}/chart", new_chart)
    app.router.add_post("/api/web/live/{id}/kpi", new_kpi)
    app.router.add_post("/api/web/live/{id}/save", save)
    app.router.add_get("/api/web/live/{id}/pdf", pdf)
    app.router.add_delete("/api/web/live/{id}", remove)
