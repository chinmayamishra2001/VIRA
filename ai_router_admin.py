"""Configuration > AI models: the AI router for administrators.

  /admin/ai-models                   the page (administrators only)
  GET  /api/web/ai-providers         every signed-in person: the providers they can pick in the web chat
  GET  /api/admin/ai-models          providers' readiness, the model catalogue, usage since start and the last 7 days
  POST /api/admin/ai-models/preview  which model would answer a prompt, why, and the failover order (nothing is answered)

These replace the llm-router-mcp server's list_models, usage_stats and route tools. Keys are never returned.
"""

import asyncio

from aiohttp import web

import access_module as A
import ai_router
from ai_router import service


async def page(request):
    if not __import__("web_auth").session(request):
        raise __import__("web_auth").login_redirect(request)
    await A._require_admin(request, api=False)
    return web.Response(text=A._template("aimodels.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


PERIODS = ("today", "yesterday", "7", "30", "month", "custom")


def _period(query) -> tuple:
    """(start, end, label) for the page's period: today, yesterday, the last 7 or 30 days, this month, or from/to dates
    (YYYY-MM-DD, both days included). Calendar days on the server's clock, like the log's times."""
    from datetime import datetime, timedelta, date
    today = datetime.combine(date.today(), datetime.min.time())
    kind = query.get("period") or query.get("days") or "7"
    kind = {"1": "today"}.get(kind, kind)
    if kind == "custom":
        try:
            start = datetime.strptime(query.get("from", ""), "%Y-%m-%d")
            end = datetime.strptime(query.get("to", "") or query.get("from", ""), "%Y-%m-%d") + timedelta(days=1)
        except ValueError:
            raise ValueError("Choose a start and end date.")
        if end <= start:
            start, end = end - timedelta(days=1), start + timedelta(days=1)
        if (end - start).days > 366:
            raise ValueError("Choose a period of a year or less.")
        return start, end, f"{start:%d %b %Y} – {(end - timedelta(days=1)):%d %b %Y}"
    if kind == "yesterday":
        return today - timedelta(days=1), today, "Yesterday"
    if kind == "month":
        return today.replace(day=1), today + timedelta(days=1), "This month"
    if kind in ("7", "30"):
        return today - timedelta(days=int(kind) - 1), today + timedelta(days=1), f"Last {kind} days"
    return today, today + timedelta(days=1), "Today"


WHO = "COALESCE(NULLIF(UserName, ''), UserEmail, UserOid)"


def _model_q(query) -> str | None:
    """The model the page is filtered to (its name in VIRA), or None for all models."""
    m = str(query.get("model") or "").strip()[:60]
    return m or None


def _history(start, end, label: str = "", model: str | None = None) -> dict:
    service._ensure()
    w, p = "At >= ? AND At < ?", (start, end)
    if model:
        w, p = w + " AND Model = ?", (*p, model)
    by_model = A._db(f"""SELECT Model, Provider, COUNT(*) AS Calls, SUM(ISNULL(InputTokens, 0)) AS InputTokens,
                         SUM(ISNULL(OutputTokens, 0)) AS OutputTokens, SUM(CostUsd) AS Cost, SUM(CASE WHEN CostUsd IS NULL THEN 1 ELSE 0 END) AS Unpriced,
                         SUM(CASE WHEN Failovers > 0 THEN 1 ELSE 0 END) AS AfterFailover, AVG(Ms) AS AvgMs
                         FROM dbo.AIRouterCalls WHERE {w} AND Model IS NOT NULL GROUP BY Model, Provider ORDER BY Calls DESC""", p, fetch=True)
    by_feature = A._db(f"""SELECT ISNULL(Feature, 'general') AS Feature, COUNT(*) AS Calls, SUM(CostUsd) AS Cost,
                           SUM(CASE WHEN Model IS NULL THEN 1 ELSE 0 END) AS Failed
                           FROM dbo.AIRouterCalls WHERE {w} GROUP BY ISNULL(Feature, 'general') ORDER BY Calls DESC""", p, fetch=True)
    by_level = A._db(f"SELECT Level, COUNT(*) AS Calls FROM dbo.AIRouterCalls WHERE {w} AND Level IS NOT NULL GROUP BY Level", p, fetch=True)
    totals = A._db(f"""SELECT COUNT(*) AS Calls, SUM(CostUsd) AS Cost, SUM(CASE WHEN Failovers > 0 AND Model IS NOT NULL THEN 1 ELSE 0 END) AS AfterFailover,
                       SUM(CASE WHEN Model IS NULL THEN 1 ELSE 0 END) AS Failed, COUNT(DISTINCT UserOid) AS Users,
                       SUM(CASE WHEN UserOid IS NOT NULL THEN CostUsd END) AS UserCost, SUM(CASE WHEN RequestedModel IS NOT NULL OR RequestedProvider IS NOT NULL OR RequestedLevel IS NOT NULL THEN 1 ELSE 0 END) AS Chosen
                       FROM dbo.AIRouterCalls WHERE {w}""", p, fetch=True)[0]
    recent = A._db(f"""SELECT TOP 25 At, Feature, Level, Category, DecidedBy, Model, Provider, InputTokens, OutputTokens, CostUsd, Failovers, Finish, Ms, Error,
                       UserOid, UserName, UserEmail, RequestedProvider, RequestedLevel, RequestedModel FROM dbo.AIRouterCalls WHERE {w} ORDER BY At DESC, CallId DESC""", p, fetch=True)
    num = lambda v: float(v) if v is not None else None
    users = totals["Users"] or 0
    return {"label": label, "from": start.strftime("%Y-%m-%d"), "to": (end - __import__("datetime").timedelta(days=1)).strftime("%Y-%m-%d"),
            "totals": {"calls": totals["Calls"] or 0, "cost": num(totals["Cost"]) or 0.0, "after_failover": totals["AfterFailover"] or 0,
                       "failed": totals["Failed"] or 0, "users": users, "chosen": totals["Chosen"] or 0,
                       "cost_per_user": (num(totals["UserCost"]) or 0.0) / users if users else None},
            "by_model": [{"model": r["Model"], "provider": r["Provider"], "calls": r["Calls"], "input_tokens": r["InputTokens"],
                          "output_tokens": r["OutputTokens"], "cost": num(r["Cost"]), "unpriced": r["Unpriced"],
                          "after_failover": r["AfterFailover"], "avg_ms": r["AvgMs"]} for r in by_model],
            "by_feature": [{"feature": r["Feature"], "calls": r["Calls"], "cost": num(r["Cost"]), "failed": r["Failed"]} for r in by_feature],
            "by_level": {r["Level"]: r["Calls"] for r in by_level},
            "recent": [{"at": A._iso(r["At"]), "feature": r["Feature"], "level": r["Level"], "category": r["Category"], "decided_by": r["DecidedBy"],
                        "model": r["Model"], "provider": r["Provider"], "input_tokens": r["InputTokens"], "output_tokens": r["OutputTokens"],
                        "cost": num(r["CostUsd"]), "failovers": r["Failovers"], "finish": r["Finish"], "ms": r["Ms"], "error": r["Error"],
                        "chosen": {"model": r["RequestedModel"], "provider": r["RequestedProvider"], "level": r["RequestedLevel"]}
                                  if r["RequestedModel"] or r["RequestedProvider"] or r["RequestedLevel"] else None,
                        "user": {"oid": r["UserOid"], "name": r["UserName"], "email": r["UserEmail"]} if r["UserOid"] else None} for r in recent]}


def _users(start, end, q: str = "", sort: str = "cost", limit: int = 100, model: str | None = None) -> dict:
    """AI use per person in the period: the top people by cost (or answers), or the people whose name or email matches q."""
    service._ensure()
    where, params = "At >= ? AND At < ? AND UserOid IS NOT NULL", [start, end]
    only = " AND Model = ?" if model else ""                       # one model only (the page's model filter)
    if model:
        where += only
        params.append(model)
    if q:
        like = "%" + q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]") + "%"
        where += " AND UserOid IN (SELECT DISTINCT UserOid FROM dbo.AIRouterCalls WHERE UserOid IS NOT NULL AND (UserName LIKE ? OR UserEmail LIKE ? OR UserOid = ?))"
        params += [like, like, q.lower()]
    order = "Calls DESC, Cost DESC" if sort == "answers" else "ISNULL(SUM(CostUsd), 0) DESC, Calls DESC"
    rows = A._db(f"""SELECT TOP {int(limit)} UserOid, MAX(UserName) AS Name, MAX(UserEmail) AS Email, COUNT(*) AS Calls,
                     SUM(ISNULL(InputTokens, 0)) AS InputTokens, SUM(ISNULL(OutputTokens, 0)) AS OutputTokens, SUM(CostUsd) AS Cost,
                     SUM(CASE WHEN Model IS NULL THEN 1 ELSE 0 END) AS Failed, MAX(At) AS LastAt,
                     SUM(CASE WHEN RequestedModel IS NOT NULL OR RequestedProvider IS NOT NULL OR RequestedLevel IS NOT NULL THEN 1 ELSE 0 END) AS Chosen,
                     (SELECT TOP 1 c.Model FROM dbo.AIRouterCalls c WHERE c.UserOid = x.UserOid AND c.At >= ? AND c.At < ? AND c.Model IS NOT NULL{only.replace("Model", "c.Model")}
                      GROUP BY c.Model ORDER BY COUNT(*) DESC) AS TopModel
                     FROM dbo.AIRouterCalls x WHERE {where} GROUP BY UserOid ORDER BY {order}""",
                 (start, end, *([model] if model else []), *params), fetch=True)
    totals = A._db(f"""SELECT COUNT(DISTINCT UserOid) AS Users, SUM(CASE WHEN UserOid IS NOT NULL THEN CostUsd END) AS UserCost,
                      SUM(CASE WHEN UserOid IS NULL THEN 1 ELSE 0 END) AS NoUserCalls, SUM(CASE WHEN UserOid IS NULL THEN CostUsd END) AS NoUserCost
                      FROM dbo.AIRouterCalls WHERE At >= ? AND At < ?{only}""", (start, end, *([model] if model else [])), fetch=True)[0]
    num = lambda v: float(v) if v is not None else None
    return {"users": [{"oid": r["UserOid"], "name": r["Name"], "email": r["Email"], "calls": r["Calls"], "input_tokens": r["InputTokens"],
                       "output_tokens": r["OutputTokens"], "cost": num(r["Cost"]), "failed": r["Failed"], "last": A._iso(r["LastAt"]),
                       "top_model": r["TopModel"], "chosen": r["Chosen"] or 0} for r in rows],
            "total_users": totals["Users"] or 0, "total_cost": num(totals["UserCost"]) or 0.0,
            "no_user": {"calls": totals["NoUserCalls"] or 0, "cost": num(totals["NoUserCost"]) or 0.0}}


def _user_detail(oid: str, start, end, model: str | None = None) -> dict:
    """One person's AI use in the period: by model, by feature and by day."""
    service._ensure()
    p = (oid, start, end, model) if model else (oid, start, end)
    w = "UserOid = ? AND At >= ? AND At < ?" + (" AND Model = ?" if model else "")
    num = lambda v: float(v) if v is not None else None
    by_model = A._db(f"""SELECT Model, Provider, COUNT(*) AS Calls, SUM(ISNULL(InputTokens, 0)) AS InputTokens, SUM(ISNULL(OutputTokens, 0)) AS OutputTokens,
                         SUM(CostUsd) AS Cost FROM dbo.AIRouterCalls WHERE {w} AND Model IS NOT NULL GROUP BY Model, Provider ORDER BY Calls DESC""", p, fetch=True)
    by_feature = A._db(f"""SELECT ISNULL(Feature, 'general') AS Feature, COUNT(*) AS Calls, SUM(CostUsd) AS Cost FROM dbo.AIRouterCalls WHERE {w}
                           GROUP BY ISNULL(Feature, 'general') ORDER BY Calls DESC""", p, fetch=True)
    by_day = A._db(f"""SELECT CONVERT(date, At) AS Day, COUNT(*) AS Calls, SUM(CostUsd) AS Cost FROM dbo.AIRouterCalls WHERE {w}
                       GROUP BY CONVERT(date, At) ORDER BY Day""", p, fetch=True)
    return {"by_model": [{"model": r["Model"], "provider": r["Provider"], "calls": r["Calls"], "input_tokens": r["InputTokens"],
                          "output_tokens": r["OutputTokens"], "cost": num(r["Cost"])} for r in by_model],
            "by_feature": [{"feature": r["Feature"], "calls": r["Calls"], "cost": num(r["Cost"])} for r in by_feature],
            "by_day": [{"day": r["Day"].isoformat(), "calls": r["Calls"], "cost": num(r["Cost"])} for r in by_day]}


def _setup() -> dict:
    """Per provider: what an administrator set up here, where its key comes from, and who may use it. No secrets."""
    from ai_router import store
    import os
    from pathlib import Path
    saved = store.load()
    restricted = A._restricted()
    env_key = {"anthropic": bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                                 or (Path.home() / ".config" / "anthropic").is_dir()),
               "openai": bool(os.environ.get("OPENAI_API_KEY")),
               "gemini": bool(__import__("ai_router.providers.gemini_api", fromlist=["_key"])._key()),
               "bedrock": bool(os.environ.get("AWS_ACCESS_KEY_ID") or os.environ.get("AWS_PROFILE") or os.environ.get("AWS_BEARER_TOKEN_BEDROCK"))}
    out = {}
    for p in store.PROVIDERS:
        module = service.MODULE_FOR[p]
        cfg = saved.get(p) or {}
        grants = A._db(f"""SELECT PrincipalType, COUNT(*) AS n FROM dbo.AccessGrants x WHERE ModuleKey = ? AND {A.ACTIVE}
                           GROUP BY PrincipalType""", (module,), fetch=True)
        roles = A._db("SELECT COUNT(*) AS n FROM dbo.AccessRolePermissions WHERE Permission = ?", (module,), fetch=True)[0]["n"]
        out[p] = {"enabled": cfg.get("enabled"), "options": cfg.get("options") or {},
                  "key": {"source": "vira" if cfg.get("secret") else ("server" if env_key[p] else None), "hint": cfg.get("hint") if cfg.get("secret") else None},
                  "access": {"module": module, "restricted": bool(restricted.get(module)), "roles": roles,
                             "grants": {r["PrincipalType"]: r["n"] for r in grants}}}
    return out


async def api_state(request):
    await A._require_admin(request)
    try:
        start, end, label = _period(request.query)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    history, setup, models = await asyncio.gather(asyncio.to_thread(_history, start, end, label, _model_q(request.query)),
                                                  asyncio.to_thread(_setup), asyncio.to_thread(_used_models))
    return web.json_response({"status": ai_router.status(), "setup": setup, "since_start": service.stats.snapshot(), "history": history,
                              "used_models": models})


def _used_models() -> list[str]:
    """Every model that has answered (for the page's model filter, with the catalogue's)."""
    service._ensure()
    return [r["Model"] for r in A._db("SELECT DISTINCT Model FROM dbo.AIRouterCalls WHERE Model IS NOT NULL ORDER BY Model", fetch=True)]


async def api_users(request):
    """AI use per person: the top 100 in the period (by cost or answers), or the people a search finds."""
    await A._require_admin(request)
    try:
        start, end, label = _period(request.query)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    q = str(request.query.get("q") or "").strip()[:100]
    sort = "answers" if request.query.get("sort") == "answers" else "cost"
    return web.json_response({"label": label, **await asyncio.to_thread(_users, start, end, q, sort, 100, _model_q(request.query))})


async def api_user(request):
    await A._require_admin(request)
    try:
        start, end, _ = _period(request.query)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(await asyncio.to_thread(_user_detail, request.match_info["oid"].lower()[:100], start, end, _model_q(request.query)))


async def api_save_provider(request):
    """Switch a provider on or off in VIRA, save or remove its key, change its options."""
    from ai_router import store
    user = await A._require_admin(request)
    provider = request.match_info["provider"]
    if provider not in store.PROVIDERS:
        raise web.HTTPNotFound()
    body = await request.json()
    secret = str(body.get("secret") or "").strip()
    if secret and (len(secret) < 8 or len(secret) > 4000 or any(c.isspace() for c in secret)):
        return web.json_response({"error": "That doesn't look like an API key. Paste the whole key, with no spaces."}, status=400)
    options = body.get("options") if isinstance(body.get("options"), dict) else None
    if provider == "bedrock" and secret and not ((options or {}).get("access_key_id") or (store.load().get("bedrock") or {}).get("options", {}).get("access_key_id")):
        return web.json_response({"error": "Enter the access key ID together with the secret access key."}, status=400)
    if options and options.get("base_url") and not str(options["base_url"]).startswith("https://"):
        return web.json_response({"error": "The base URL must start with https://"}, status=400)
    await asyncio.to_thread(store.save, provider, user.get("email") or "admin",
                            enabled=body["enabled"] if isinstance(body.get("enabled"), bool) else None,
                            secret=secret or None, clear_secret=body.get("clear_secret") is True, options=options)
    service.reload()
    return web.json_response({"ok": True, "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


async def api_test_provider(request):
    """A free check with the provider's key (lists models; nothing is generated, nothing is billed)."""
    await A._require_admin(request)
    provider = request.match_info["provider"]
    router = ai_router.get_router()
    if router is None or provider not in router.providers:
        return web.json_response({"ok": False, "message": "Routing is off."})
    p = router.providers[provider]
    p._status = None
    ready, why = p.status()
    if not ready:
        return web.json_response({"ok": False, "message": why})
    try:
        if provider == "anthropic":
            page = await p._get_client().models.list(limit=5)
            names = [m.id for m in page.data]
        elif provider == "openai":
            page = await p._get_client().models.list()
            names = [m.id for m in page.data][:5]
        elif provider == "gemini":
            import aiohttp
            from net_tls import tls_context
            from ai_router.providers.gemini_api import _key
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=20)) as http:
                async with http.get("https://generativelanguage.googleapis.com/v1beta/models?pageSize=5",
                                    headers={"x-goog-api-key": p.secret or _key()}) as r:
                    data = await r.json(content_type=None)
                    if r.status != 200:
                        raise RuntimeError((data.get("error") or {}).get("message") or f"HTTP {r.status}")
                    names = [m["name"].split("/")[-1] for m in data.get("models", [])]
        else:
            return web.json_response({"ok": True, "message": "AWS credentials found. The first Bedrock answer confirms model access."})
    except Exception as exc:
        return web.json_response({"ok": False, "message": f"The key didn't work: {str(exc)[:200]}"})
    return web.json_response({"ok": True, "message": "Connected." + (f" Models include {', '.join(names[:3])}." if names else "")})


async def api_add_model(request):
    """Add a model to the catalogue (any model ID the provider offers)."""
    from ai_router import store
    user = await A._require_admin(request)
    body = await request.json()
    ai_router.get_router()
    try:
        spec = store.clean_model(body, service.BUILTIN | service.CUSTOM)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    await asyncio.to_thread(store.save_model, spec.pop("name"), user.get("email") or "admin", enabled=True, spec=spec)
    service.reload()
    return web.json_response({"ok": True, "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


async def api_save_model(request):
    """Switch a model on or off; change a model an administrator added."""
    from ai_router import store
    user = await A._require_admin(request)
    name = request.match_info["name"]
    router = ai_router.get_router()
    if router is None or router.settings.model_by_name(name) is None:
        raise web.HTTPNotFound()
    body = await request.json()
    spec = None
    if body.get("spec") is not None:
        if name not in service.CUSTOM:
            return web.json_response({"error": "Models from router.toml can only be switched on or off here."}, status=400)
        try:
            spec = store.clean_model(body["spec"], service.BUILTIN, editing=name)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        spec.pop("name")
    enabled = body["enabled"] if isinstance(body.get("enabled"), bool) else None
    label = body.get("label").strip() if isinstance(body.get("label"), str) else None
    blurb = body.get("blurb").strip() if isinstance(body.get("blurb"), str) else None
    if label is not None:
        if len(label) > 40:
            return web.json_response({"error": "Keep the name to 40 characters or fewer."}, status=400)
        if label and any(pub["label"].lower() == label.lower() for other, pub in service.PUBLIC.items() if other != name):
            return web.json_response({"error": f"Another model is already shown to people as '{label}'. Choose a different name."}, status=400)
        if label and any(w in label.lower() for w in ("claude", "anthropic", "openai", "gpt", "gemini", "google", "bedrock", "amazon", "nova")):
            return web.json_response({"error": "Use a name that doesn't reveal the provider or the model."}, status=400)
    if blurb is not None and len(blurb) > 160:
        return web.json_response({"error": "Keep the description to 160 characters or fewer."}, status=400)
    levels, reset_levels = None, spec is not None                   # editing an added model sets its categories in the form
    if "levels" in body:
        levels = _levels(body["levels"])
        if body["levels"] is not None and not levels:
            return web.json_response({"error": "Choose at least one category for the model, or switch the model off."}, status=400)
        if levels is None or tuple(levels) == tuple(service.DEFAULT_LEVELS.get(name, ())):
            levels, reset_levels = None, True                       # the default: nothing to keep
    access, everyone = None, False                                  # who may use it: {"everyone": true} or {"people": [...]}
    if isinstance(body.get("access"), dict):
        if body["access"].get("everyone") is True:
            everyone = True
        else:
            access = _people(body["access"])
            if not access:
                return web.json_response({"error": "Add at least one person, or choose Everyone."}, status=400)
    await asyncio.to_thread(store.save_model, name, user.get("email") or "admin", enabled=enabled, spec=spec, label=label, blurb=blurb,
                            levels=levels, reset_levels=reset_levels, access=access, access_everyone=everyone)
    service.reload()
    return web.json_response({"ok": True, "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


def _levels(raw) -> list[str] | None:
    """The categories an administrator ticked, in VIRA's order; None when none were sent."""
    if not isinstance(raw, list):
        return None
    return [lv for lv in ("simple", "moderate", "complex", "expert") if lv in raw] or None


async def api_assign_capability(request):
    """Choose which models serve one capability (category); each model keeps its other categories."""
    from ai_router import store
    user = await A._require_admin(request)
    level = request.match_info["level"]
    router = ai_router.get_router()
    if level not in store.CAPABILITIES or router is None:
        raise web.HTTPNotFound()
    body = await request.json()
    wanted = body.get("models")
    if not isinstance(wanted, list) or not all(isinstance(m, str) for m in wanted):
        return web.json_response({"error": "Send the list of models."}, status=400)
    models = {spec.name: spec for spec in router.settings.models}
    unknown = [m for m in wanted if m not in models]
    if unknown:
        return web.json_response({"error": f"Unknown model: {', '.join(unknown)}."}, status=400)
    changes, empty = {}, []
    for name, spec in models.items():
        now = set(spec.levels)
        new = now | {level} if name in wanted else now - {level}
        if new == now:
            continue
        if not new:
            empty.append(name)
        changes[name] = [lv for lv in ("simple", "moderate", "complex", "expert") if lv in new]
    if empty:
        return web.json_response({"error": f"{', '.join(empty)} would have no category left. Give it another category first, "
                                           f"or switch it off."}, status=400)
    actor = user.get("email") or "admin"
    for name, levels in changes.items():
        default = tuple(service.DEFAULT_LEVELS.get(name, ()))
        if tuple(levels) == default:
            await asyncio.to_thread(store.save_model, name, actor, reset_levels=True)
        else:
            await asyncio.to_thread(store.save_model, name, actor, levels=levels)
    service.reload()
    return web.json_response({"ok": True, "changed": len(changes), "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


async def api_delete_model(request):
    from ai_router import store
    user = await A._require_admin(request)
    if not await asyncio.to_thread(store.delete_model, request.match_info["name"], user.get("email") or "admin"):
        return web.json_response({"error": "Only models added here can be removed. Switch router.toml's models off instead."}, status=400)
    service.reload()
    return web.json_response({"ok": True, "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


# ---------------------------------------------------------------- Allowances: tokens per person, Internal and External

import re as _re
_OID = _re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _scope(request) -> str:
    import token_allowance as TA
    scope = request.match_info["scope"]
    if scope not in TA.SCOPES:
        raise web.HTTPNotFound()
    return scope


def _by(user) -> str:
    return user.get("email") or user.get("name") or "admin"


def _people(body) -> list[dict]:
    """[{oid, email?, name?}] from the page; only real account ids, each once."""
    out, seen = [], set()
    for p in (body.get("people") or [])[:500]:
        oid = str((p or {}).get("oid") or "").strip().lower()
        if _OID.fullmatch(oid) and oid not in seen:
            seen.add(oid)
            email, name = (p or {}).get("email"), (p or {}).get("name")
            out.append({"oid": oid, "email": str(email).strip().lower()[:256] if email else None,
                        "name": str(name).strip()[:200] if name else None})
    return out


def _bad(text):
    return web.json_response({"error": text}, status=400)


async def api_allowances(request):
    """One scope (internal | external): settings, tile counts and the people list."""
    import token_allowance as TA
    await A._require_admin(request)
    return web.json_response(await asyncio.to_thread(TA.overview, _scope(request), (request.query.get("q") or "")[:80]))


async def api_allowance_settings(request):
    """PUT {tokens (null = unlimited), period, anchor, start, message, blocked_message}."""
    import token_allowance as TA
    user = await A._require_admin(request)
    scope = _scope(request)
    try:
        value = TA.clean_settings(await request.json())
    except ValueError as exc:
        return _bad(str(exc))
    await asyncio.to_thread(TA.save_settings, scope, value, _by(user))
    return await api_allowances(request)


async def api_allowance_people(request):
    """PUT {people: [{oid, email, name}], mode: default | custom | unlimited | blocked, tokens (custom)}: one or many people."""
    import token_allowance as TA
    user = await A._require_admin(request)
    scope = _scope(request)
    body = await request.json()
    people, mode = _people(body), body.get("mode")
    if not people:
        return _bad("Choose at least one person.")
    if mode not in TA.MODES:
        return _bad("Choose Default, Own amount, Unlimited or Blocked.")
    tokens = None
    if mode == "custom":
        try:
            tokens = int(body.get("tokens"))
        except (TypeError, ValueError):
            return _bad("Enter the number of tokens.")
        if not 1 <= tokens <= TA.MAX_TOKENS:
            return _bad("Enter a number of tokens between 1 and 1,000,000,000 (or choose Blocked).")

    def run():
        for p in people:
            TA.set_person(scope, p["oid"], p["email"], p["name"], mode, tokens, _by(user))
    await asyncio.to_thread(run)
    return await api_allowances(request)


async def api_allowance_topup(request):
    """POST {people: [...], tokens}: extra tokens until the next refresh."""
    import token_allowance as TA
    user = await A._require_admin(request)
    scope = _scope(request)
    body = await request.json()
    people = _people(body)
    try:
        tokens = int(body.get("tokens"))
    except (TypeError, ValueError):
        return _bad("Enter the number of tokens.")
    if not people or not 1000 <= tokens <= TA.MAX_TOKENS:
        return _bad("Choose people and at least 1,000 tokens.")

    def run():
        for p in people:
            TA.top_up(scope, p["oid"], p["email"], p["name"], tokens, _by(user))
    await asyncio.to_thread(run)
    return await api_allowances(request)


async def api_allowance_reset(request):
    """POST {people: [...]}: start counting again from now; no people = everyone."""
    import token_allowance as TA
    user = await A._require_admin(request)
    scope = _scope(request)
    body = await request.json()
    people = _people(body)

    def run():
        if body.get("everyone"):
            TA.reset(scope, None, _by(user))
        for p in people:
            TA.reset(scope, p["oid"], _by(user), p["email"], p["name"])
    if not people and not body.get("everyone"):
        return _bad("Choose at least one person.")
    await asyncio.to_thread(run)
    return await api_allowances(request)


async def api_token_requests(request):
    """GET ?status=pending|approved|declined|all&q=: requests for more tokens in one scope."""
    import token_allowance as TA
    await A._require_admin(request)
    scope = _scope(request)
    oid = (request.query.get("oid") or "").lower()
    rows = await asyncio.to_thread(TA.requests, scope, request.query.get("status") or "pending", (request.query.get("q") or "")[:80],
                                   oid if _OID.fullmatch(oid) else None)
    return web.json_response({"requests": rows, "pending": await asyncio.to_thread(TA.pending_count)})


async def api_token_decide(request):
    """POST {ids: [...], decision: approve | decline, grant: topup | raise, amount (null = what each asked), note}."""
    import token_allowance as TA
    user = await A._require_admin(request)
    body = await request.json()
    ids = [int(i) for i in (body.get("ids") or []) if str(i).isdigit()][:200]
    if not ids:
        return _bad("Choose at least one request.")
    if body.get("decision") not in ("approve", "decline"):
        return _bad("Approve or decline?")
    amount = body.get("amount")
    try:
        amount = None if amount in (None, "") else int(amount)
        done = await asyncio.to_thread(TA.decide, ids, body["decision"] == "approve", body.get("grant") or "topup", amount,
                                       body.get("note"), _by(user))
    except (TypeError, ValueError) as exc:
        return _bad(str(exc) or "Check the amount.")
    for r in done:
        TA.notify_person(r)
    return web.json_response({"decided": len(done), "pending": await asyncio.to_thread(TA.pending_count)})


async def api_save_capability(request):
    """Rename a capability people choose in the web chat, change its description, or hide it."""
    from ai_router import store
    user = await A._require_admin(request)
    level = request.match_info["level"]
    if level not in store.CAPABILITIES:
        raise web.HTTPNotFound()
    body = await request.json()
    label = body.get("label") if isinstance(body.get("label"), str) else None
    description = body.get("description") if isinstance(body.get("description"), str) else None
    if label is not None and len(label.strip()) > 40:
        return web.json_response({"error": "Keep the name to 40 characters or fewer."}, status=400)
    if description is not None and len(description.strip()) > 160:
        return web.json_response({"error": "Keep the description to 160 characters or fewer."}, status=400)
    await asyncio.to_thread(store.save_capability, level, user.get("email") or "admin", label=label, description=description,
                            hidden=body["hidden"] if isinstance(body.get("hidden"), bool) else None)
    return web.json_response({"ok": True, "status": ai_router.status(), "setup": await asyncio.to_thread(_setup)})


async def api_preview(request):
    await A._require_admin(request)
    body = await request.json()
    prompt = str(body.get("prompt") or "").strip()[:4000]
    if not prompt:
        return web.json_response({"error": "Type a request to preview."}, status=400)
    strategy = body.get("strategy") if body.get("strategy") in ("heuristic", "hybrid", "llm") else None
    floor = body.get("min_level") if body.get("min_level") in ("simple", "moderate", "complex", "expert") else None
    try:
        return web.json_response(await ai_router.preview(prompt, strategy=strategy, min_level=floor))
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=409)


async def api_choices(request):
    """Every signed-in person: the providers they can pick in the web chat (only those Roles and permissions allow)."""
    import web_auth
    user = web_auth.session(request)
    if not user:
        raise web.HTTPUnauthorized()
    return web.json_response(await service.choices(user.get("oid"), user.get("email")))


def add_routes(app: web.Application) -> None:
    app.router.add_get("/api/web/ai-providers", api_choices)
    app.router.add_get("/admin/ai-models", page)
    app.router.add_get("/api/admin/ai-models", api_state)
    app.router.add_get("/api/admin/ai-models/users", api_users)
    app.router.add_get(r"/api/admin/ai-models/users/{oid}", api_user)
    app.router.add_post("/api/admin/ai-models/allowances/requests/decide", api_token_decide)
    app.router.add_get(r"/api/admin/ai-models/allowances/{scope}", api_allowances)
    app.router.add_put(r"/api/admin/ai-models/allowances/{scope}", api_allowance_settings)
    app.router.add_put(r"/api/admin/ai-models/allowances/{scope}/people", api_allowance_people)
    app.router.add_post(r"/api/admin/ai-models/allowances/{scope}/topup", api_allowance_topup)
    app.router.add_post(r"/api/admin/ai-models/allowances/{scope}/reset", api_allowance_reset)
    app.router.add_get(r"/api/admin/ai-models/allowances/{scope}/requests", api_token_requests)
    app.router.add_post("/api/admin/ai-models/preview", api_preview)
    app.router.add_put(r"/api/admin/ai-models/providers/{provider}", api_save_provider)
    app.router.add_post(r"/api/admin/ai-models/providers/{provider}/test", api_test_provider)
    app.router.add_post("/api/admin/ai-models/models", api_add_model)
    app.router.add_put(r"/api/admin/ai-models/models/{name}", api_save_model)
    app.router.add_delete(r"/api/admin/ai-models/models/{name}", api_delete_model)
    app.router.add_put(r"/api/admin/ai-models/capabilities/{level}", api_save_capability)
    app.router.add_put(r"/api/admin/ai-models/capabilities/{level}/models", api_assign_capability)
