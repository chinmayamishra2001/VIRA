"""The Automations page (/automations) and its API. The automations themselves: automations.py.

  GET    /automations                              the page (module "automations")
  GET    /api/web/automations                      mine, the templates, whether automations run on this server
  POST   /api/web/automations/draft                {text} (the AI builds it) or {template}: a new automation, off
  PUT    /api/web/automations/{id}                 {name?, spec?, enabled?}
  POST   /api/web/automations/{id}/run             run it now (a test)
  GET    /api/web/automations/{id}/runs            its history
  DELETE /api/web/automations/{id}
  GET    /api/admin/automations?q=                 administrators: everyone's (turned on at least once)
  POST   /api/admin/automations/{id}/pause         {reason} | /resume (the owner gets an email)
  /api/admin/automations/assignments...            give automations to people, groups, departments (automation_assign.py)
"""

from __future__ import annotations

import asyncio

from aiohttp import web

import access_module as A
import automations as AU
import web_auth


async def page(request):
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await A.check((user.get("oid") or "").lower(), AU.MODULE, "web page", "/automations", user.get("name")):
        return A.forbidden_response(AU.MODULE)
    return web.Response(text=A._template("automations.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


def _err(text: str, status: int = 400):
    return web.json_response({"error": text}, status=status)


async def _owner(request) -> dict:
    """The signed-in person who may use Automations ({oid, email, name}); raises a JSON 401/403 otherwise."""
    import webchat_module
    user = web_auth.session(request)
    if not user:
        raise web.HTTPUnauthorized(text='{"error": "Sign in again."}', content_type="application/json")
    oid = (user.get("oid") or "").lower()
    if not await A.can(oid, AU.MODULE):
        raise web.HTTPForbidden(text='{"error": "You don\'t have access to Automations."}', content_type="application/json")
    if request.method != "GET" and not webchat_module._same_origin(request):
        raise web.HTTPForbidden(text='{"error": "Refused."}', content_type="application/json")
    email = (user.get("email") or "").lower()
    if not email:
        try:
            email = ((await A.profile(oid)) or {}).get("email") or ""
        except Exception:
            email = ""
    if not email:
        raise web.HTTPForbidden(text='{"error": "VIRA couldn\'t find your mailbox."}', content_type="application/json")
    return {"oid": oid, "email": email.lower(), "name": user.get("name")}


def _id(request) -> int:
    try:
        return int(request.match_info["id"])
    except (KeyError, ValueError):
        raise web.HTTPNotFound()


async def api_list(request):
    me = await _owner(request)
    return web.json_response({"items": await asyncio.to_thread(AU.list_for, me["oid"]), "templates": AU.templates(),
                              "runner": AU.runner_on(), "limit": AU.MAX_PER_PERSON, "admin": await A.can(me["oid"], "admin"),
                              "actions": {k: v[0] for k, v in AU.ACTIONS.items()}, "gather": AU.GATHER,
                              "email_only": [k for k, v in AU.ACTIONS.items() if v[1]], "groups": AU.GROUPS})


async def api_draft(request):
    me = await _owner(request)
    body = await request.json()
    try:
        if body.get("template"):
            t = AU.TEMPLATES.get(str(body["template"]))
            if not t:
                return _err("Unknown template.")
            name, spec, req = t[0], t[3], None
        else:
            built = await AU.build(str(body.get("text") or ""))
            name, spec, req = built["name"], built["spec"], str(body.get("text") or "")
        aid = await asyncio.to_thread(AU.create, me, name, spec, req)
    except ValueError as exc:
        return _err(str(exc))
    return web.json_response({"item": AU._row(await asyncio.to_thread(AU.get, aid, me["oid"]))})


async def api_save(request):
    me = await _owner(request)
    aid = _id(request)
    row = await asyncio.to_thread(AU.get, aid, me["oid"])
    if not row:
        return _err("Not found.", 404)
    body = await request.json()
    try:
        await asyncio.to_thread(AU.update, aid, me["oid"], name=body.get("name") if isinstance(body.get("name"), str) else None,
                                spec=body.get("spec") if isinstance(body.get("spec"), dict) else None)
        if isinstance(body.get("enabled"), bool):
            await asyncio.to_thread(AU.set_enabled, aid, me["oid"], body["enabled"])
            A._audit(me["email"], "automation." + ("on" if body["enabled"] else "off"), f"{row['Name']} (#{aid})")
    except ValueError as exc:
        return _err(str(exc))
    return web.json_response({"item": AU._row(await asyncio.to_thread(AU.get, aid, me["oid"]))})


async def api_run(request):
    me = await _owner(request)
    aid = _id(request)
    try:
        result = await AU.run_now(aid, me["oid"])
    except LookupError:
        return _err("Not found.", 404)
    except ValueError as exc:
        return _err(str(exc), 409)
    return web.json_response({"result": result, "item": AU._row(await asyncio.to_thread(AU.get, aid, me["oid"]))})


async def api_runs(request):
    me = await _owner(request)
    aid = _id(request)
    if not await asyncio.to_thread(AU.get, aid, me["oid"]):
        return _err("Not found.", 404)
    return web.json_response({"runs": await asyncio.to_thread(AU.runs, aid)})


async def api_delete(request):
    me = await _owner(request)
    aid = _id(request)
    row = await asyncio.to_thread(AU.get, aid, me["oid"])
    try:
        if not row or not await asyncio.to_thread(AU.delete, aid, me["oid"]):
            return _err("Not found.", 404)
    except ValueError as exc:
        return _err(str(exc), 409)
    if not row["Draft"]:
        A._audit(me["email"], "automation.delete", f"{row['Name']} (#{aid})")
    return web.json_response({"ok": True})


async def api_admin_list(request):
    await A._require_admin(request)
    return web.json_response({"items": await asyncio.to_thread(AU.list_all, (request.query.get("q") or "")[:80])})


async def api_admin_pause(request):
    import automation_assign
    user = await A._require_admin(request)
    body = await request.json() if request.can_read_body else {}
    reason = str((body or {}).get("reason") or "")
    ok = await asyncio.to_thread(AU.pause, _id(request), user.get("email") or "admin", reason)
    if not ok:
        return _err("Not found.", 404)
    emailed = await automation_assign.email_paused(await asyncio.to_thread(AU.get, _id(request)), user, reason, True)   # the owner is told by email
    return web.json_response({"ok": True, "emailed": emailed})


async def api_admin_resume(request):
    user = await A._require_admin(request)
    import automation_assign
    try:
        ok = await asyncio.to_thread(AU.resume, _id(request), user.get("email") or "admin")
    except ValueError as exc:
        return _err(str(exc))
    if not ok:
        return _err("Not found.", 404)
    emailed = await automation_assign.email_paused(await asyncio.to_thread(AU.get, _id(request)), user, "", False)
    return web.json_response({"ok": True, "emailed": emailed})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/automations", page)
    app.router.add_get("/api/web/automations", api_list)
    app.router.add_post("/api/web/automations/draft", api_draft)
    app.router.add_put(r"/api/web/automations/{id:\d+}", api_save)
    app.router.add_delete(r"/api/web/automations/{id:\d+}", api_delete)
    app.router.add_post(r"/api/web/automations/{id:\d+}/run", api_run)
    app.router.add_get(r"/api/web/automations/{id:\d+}/runs", api_runs)
    app.router.add_get("/api/admin/automations", api_admin_list)
    app.router.add_post(r"/api/admin/automations/{id:\d+}/pause", api_admin_pause)
    app.router.add_post(r"/api/admin/automations/{id:\d+}/resume", api_admin_resume)
    import automation_assign
    import power_automate
    automation_assign.add_routes(app)                 # before /{id} routes would never match "assignments": ids are digits only
    power_automate.add_routes(app)

    async def start(app):
        app["automations_task"] = asyncio.create_task(AU.loop())

    async def stop(app):
        task = app.get("automations_task")
        if task:
            task.cancel()
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
