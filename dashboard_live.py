"""Editing a dashboard on the dashboard itself: "Open and edit" under a dashboard opens it live in VIRA (/dashboard/<key>).

The page (templates/dashboard.html, edit mode) recalculates and redraws in the browser as people change it: the colour
theme, the title, each chart (type, position, top 5/10/15/20, name, remove), the key figures (add, name, remove), the filters
(add, remove) and new charts. Only chart types that suit each chart's data are offered (dashboard_data._check_chart, so the
page and the PDF never disagree), and a new chart is checked here before it is drawn. Save sends the plan back; VIRA
rebuilds the dashboard from it without the AI (PDF, preview, Power BI version) and posts it in the chat where the dashboard
was made, in Teams too. Only the person who made the dashboard can open or change it, and only while VIRA keeps it
(dashboard_module._last: a few hours).
"""
import asyncio
import json
import secrets
import time

from aiohttp import web

import dashboard_data as dd
import dashboard_render as render
import web_auth

TYPES = (("bar", "Bar"), ("column", "Column"), ("trend", "Line"), ("split", "Doughnut"), ("stacked", "Stacked"), ("heatmap", "Matrix"))
TOPS = (5, 10, 15, 20)
RAW_KEYS = ("type", "title", "label", "agg", "column", "of", "dimension", "series", "grain", "top", "where", "asked", "page", "size")
_pages = {}                           # page key -> conversation id (dashboard_module._last holds the dashboard itself)


def page_key(conversation_id) -> str:
    key = secrets.token_urlsafe(16)
    for old in [k for k, c in _pages.items() if c == conversation_id]:      # only the newest dashboard of a chat is editable
        _pages.pop(old, None)
    while len(_pages) >= 2000:
        _pages.pop(next(iter(_pages)))
    _pages[key] = conversation_id
    return key


def _entry(key, oid):
    """The dashboard behind a page key, when it is this person's and still kept."""
    import dashboard_module as dm
    conversation_id = _pages.get(key)
    entry = dm._last.get(conversation_id) if conversation_id else None
    if not entry or entry.get("page") != key or (entry["owner"] or "").lower() != (oid or "").lower() \
            or time.time() - entry["at"] > dm.KEEP_SECONDS:
        return None
    return entry


def table_of(entry):
    found = entry["found"]
    return next((d for d in found if d.name == entry["plan"].get("table")), found[0])


def _raw(spec) -> dict:
    return {k: spec[k] for k in RAW_KEYS if k in spec}


def variants(data, spec) -> dict:
    """{type: checked chart} for the types this chart can be shown as (its own first)."""
    if spec.get("type") == "histogram":
        return {"histogram": spec}
    out = {}
    for kind, _ in TYPES:
        checked = dd._check_chart(data, {**_raw(spec), "type": kind})
        if checked and checked["type"] == kind:
            out[kind] = checked
    return dict(sorted(out.items(), key=lambda kv: kv[0] != spec.get("type"))) or {spec["type"]: spec}


def options(data) -> tuple:
    """(measures, dimensions, filter columns): what "Add a chart" and "Add a filter" offer."""
    measures = [{"value": "count", "label": "Number of records"}]
    for c in data.columns:
        if c.kind == "number":
            if c.additive:
                measures.append({"value": f"sum|{c.name}", "label": f"Total {dd.words(c.name)}"})
            measures.append({"value": f"avg|{c.name}", "label": f"Average {dd.words(c.name)}"})
    dims = [{"value": c.name, "label": dd.words(c.name)} for c in data.columns
            if (c.kind == "date" and len({v for v in c.values if v is not None}) > 1) or (c.kind in ("category", "id") and c.size >= 2)]
    filters = [{"value": c.name, "label": dd.words(c.name)} for c in data.columns if c.kind == "category" and 2 <= c.size <= 60]
    return measures[:40], dims[:40], filters


def kpi_options(data) -> list:
    """What "Add a key figure" offers: {"value": "agg|column|of", "label"}."""
    up = lambda t: t[:1].upper() + t[1:]
    out = [{"value": "count||", "label": "Number of records"}, {"value": "share||", "label": "% of records that are… (choose below)"}]
    numbers = [c for c in data.columns if c.kind == "number"]
    for c in numbers:
        name = dd.words(c.name)
        out += ([{"value": f"sum|{c.name}|", "label": f"Total {name}"}] if c.additive else []) + [
            {"value": f"avg|{c.name}|", "label": f"Average {name}"}, {"value": f"min|{c.name}|", "label": f"Lowest {name}"},
            {"value": f"max|{c.name}|", "label": f"Highest {name}"}]
    out += [{"value": f"distinct|{c.name}|", "label": f"Number of different {dd.words(c.name)}"} for c in data.columns if c.kind in ("category", "id")]
    adds = [c for c in numbers if c.additive]
    out += [{"value": f"ratio|{a.name}|{b.name}", "label": f"{up(dd.words(a.name))} as % of {dd.words(b.name)}"} for a in adds for b in adds if a is not b]
    return out[:80]


def _edit(entry, key, plan, data) -> dict:
    return edit_payload(entry["version"], f"/api/web/dashboard/{key}", plan, data)


def edit_payload(version, base, plan, data) -> dict:
    """What the page's edit mode offers, with its routes under base (/save, /chart, /kpi): here and for live dashboards."""
    measures, dims, filters = options(data)
    kinds = [variants(data, c) for c in plan["charts"]]
    return {"version": version, "saveUrl": f"{base}/save", "checkUrl": f"{base}/chart",
            "layout": plan.get("layout") or "two", "layouts": [["two", "Two charts a row"], ["three", "Three charts a row"], ["one", "One chart a row"]],
            "maxPages": dd.MAX_PAGES,
            "theme": plan.get("theme") or "corporate", "themes": {k: {"name": render.THEME_NAMES[k], "light": v[0], "dark": v[1]}
                                                                for k, v in render.THEME_COLOURS.items()},
            "raw": {"kpis": [_raw(k) for k in plan["kpis"]], "charts": [_raw(c) for c in plan["charts"]]},
            "variants": kinds, "rawVariants": [{t: _raw(v) for t, v in vs.items()} for vs in kinds],
            "tops": list(TOPS), "measures": measures, "dims": dims,
            "filterOptions": filters, "maxFilters": dd.MAX_FILTERS, "maxCharts": dd.MAX_CHARTS,
            "kpiOptions": kpi_options(data), "maxKpis": dd.MAX_KPIS, "kpiUrl": f"{base}/kpi",
            # the columns a new filter or chart may need, with their names (labels) for filters and axes
            "columns": [m["value"].split("|", 1)[1] for m in measures if "|" in m["value"]] + [d["value"] for d in dims] + [f["value"] for f in filters],
            "named": [d["value"] for d in dims] + [f["value"] for f in filters]}


def _checked(entry, data):
    plan = dd.check_plan(entry["plan"], data, False)
    render.arrange(plan["charts"], data, plan.get("layout"))
    return plan


async def page(request: web.Request) -> web.Response:
    """GET /dashboard/<key>: the dashboard, live and editable, for the person who made it."""
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    key = request.match_info["key"]
    entry = _entry(key, user["oid"])
    if not entry:
        return web.Response(status=404, content_type="text/html", text="<!doctype html><meta charset=utf-8><title>Dashboard</title>"
                            "<p style='font:16px system-ui;padding:24px'>This dashboard is no longer available to edit. Ask VIRA to make it again.</p>")
    data = table_of(entry)
    plan = await asyncio.to_thread(_checked, entry, data)
    html = await asyncio.to_thread(render.build_html, data, plan, entry.get("source_text") or "", entry.get("footer") or "",
                                   _edit(entry, key, plan, data))
    return web.Response(body=html, content_type="text/html", headers={"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN"})


async def check_chart(request: web.Request) -> web.Response:
    """POST /api/web/dashboard/<key>/chart {agg, column, dimension}: a new chart, checked, with its other types."""
    import webchat_module
    if not webchat_module._same_origin(request):
        raise web.HTTPForbidden()
    user = web_auth.session(request)
    entry = _entry(request.match_info["key"], user["oid"]) if user else None
    if not entry:
        raise web.HTTPNotFound(text="This dashboard is no longer available to edit.")
    return chart_reply(table_of(entry), await request.json())


def chart_reply(data, body) -> web.Response:
    """A new chart from the page, checked against the data, with its other types."""
    dim = data.column(str(body.get("dimension") or ""))
    agg, column = str(body.get("agg") or "count"), data.column(str(body.get("column") or ""))
    if not dim or agg not in ("count", "sum", "avg") or (agg != "count" and not column):
        return web.json_response({"error": "Please choose what to show and what to show it by."}, status=400)
    spec = dd._check_chart(data, {"type": "trend" if dim.kind == "date" else "bar", "agg": agg,
                                  "column": column.name if column and agg != "count" else None, "dimension": dim.name, "where": []})
    if not spec:
        return web.json_response({"error": "That chart doesn't work with this data. Please choose something else."}, status=400)
    kinds = variants(data, spec)
    return web.json_response({"chart": render.ready(data, spec), "raw": _raw(spec),
                              "variants": {t: render.ready(data, v) for t, v in kinds.items()},
                              "raws": {t: _raw(v) for t, v in kinds.items()}})


async def check_kpi(request: web.Request) -> web.Response:
    """POST /api/web/dashboard/<key>/kpi {measure: "agg|column|of", where: {column, value} or null}: a new key figure, checked."""
    import webchat_module
    if not webchat_module._same_origin(request):
        raise web.HTTPForbidden()
    user = web_auth.session(request)
    entry = _entry(request.match_info["key"], user["oid"]) if user else None
    if not entry:
        raise web.HTTPNotFound(text="This dashboard is no longer available to edit.")
    return kpi_reply(table_of(entry), await request.json())


def kpi_reply(data, body) -> web.Response:
    """A new key figure from the page, checked against the data."""
    agg, column, of = (str(body.get("measure") or "count||") + "||").split("|")[:3]
    where = body.get("where") if isinstance(body.get("where"), dict) else None
    raw = {"agg": agg, "column": column or None, "of": of or None,
           "where": [{"column": str(where.get("column") or ""), "values": [str(where.get("value") or "")]}] if where else []}
    if agg == "share" and not where:
        return web.json_response({"error": "Choose which records to count, under “Only”."}, status=400)
    spec = dd._check_kpi(data, raw) if agg in dd.AGGS + ("share", "ratio") else None
    if not spec:
        return web.json_response({"error": "That key figure doesn't work with this data. Please choose something else."}, status=400)
    return web.json_response({"kpi": render.ready(data, spec), "raw": _raw(spec)})


def _clean(plan, data) -> dict:
    """Only what a plan may hold, from the page (check_plan then checks every part against the data)."""
    plan = plan if isinstance(plan, dict) else {}
    pick = lambda items, most: [_raw(x) for x in (items if isinstance(items, list) else []) if isinstance(x, dict)][:most]
    pages = plan.get("pages")
    return {"table": data.name, "title": str(plan.get("title") or "")[:90], "theme": str(plan.get("theme") or ""),
            "layout": str(plan.get("layout") or ""),
            "pages": [str(n)[:30] for n in pages if isinstance(n, (str, int, float))][:dd.MAX_PAGES] if isinstance(pages, list) else [],
            "filters": [str(f) for f in plan.get("filters") or [] if isinstance(f, str)][:dd.MAX_FILTERS],
            "kpis": pick(plan.get("kpis"), dd.MAX_KPIS), "charts": pick(plan.get("charts"), dd.MAX_CHARTS)}


async def save(request: web.Request) -> web.Response:
    """POST /api/web/dashboard/<key>/save {v, plan}: rebuild the dashboard from the page's plan and post it in the chat."""
    import access_module
    import background
    import dashboard_module as dm
    import webchat_module
    if not webchat_module._same_origin(request):
        raise web.HTTPForbidden()
    user = web_auth.session(request)
    entry = _entry(request.match_info["key"], user["oid"]) if user else None
    if not entry:
        return web.json_response({"error": "This dashboard is no longer available to edit. Ask VIRA to make it again."}, status=404)
    body = await request.json()
    if body.get("v") != entry.get("version"):
        return web.json_response({"error": "This dashboard has changed since you opened it. Please open the newest one."}, status=409)
    if not await access_module.can(user["oid"], dm.MODULE):
        return web.json_response({"error": "You don't have access to change dashboards."}, status=403)
    data = table_of(entry)
    plan = _clean(body.get("plan"), data)
    if not plan["charts"] and not plan["kpis"]:
        return web.json_response({"error": "Please keep at least one chart or key figure."}, status=400)
    activity = entry.get("activity")
    if activity is None:
        return web.json_response({"error": "VIRA can't post to that chat any more. Please ask again in the chat."}, status=409)
    chat = background._ChatSender(activity)
    release = None
    if str(getattr(activity, "channel_id", "") or "") == "webchat" and background.web_hold:
        release = background.web_hold(activity.conversation.id)        # the chat shows "VIRA is working" while it's rebuilt

    async def rebuild():
        try:
            await dm._build(chat, "", entry["found"], entry["sources"], entry["source"], entry["user"], entry["connect"], None, None, given=plan)
        except Exception as ex:
            print(f"[DASHBOARD] Saving the edited dashboard failed: {type(ex).__name__}: {ex}")
            try:
                await chat.send_activity("Sorry, I couldn't update the dashboard. Please try again.")
            except Exception:
                pass
        finally:
            if release:
                release()
    task = asyncio.get_running_loop().create_task(rebuild())
    background._tasks.add(task)
    task.add_done_callback(background._tasks.discard)
    return web.json_response({"ok": True})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/dashboard/{key}", page)
    app.router.add_post("/api/web/dashboard/{key}/chart", check_chart)
    app.router.add_post("/api/web/dashboard/{key}/kpi", check_kpi)
    app.router.add_post("/api/web/dashboard/{key}/save", save)
