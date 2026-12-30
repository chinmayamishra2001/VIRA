"""Microsoft 365 flows inside VIRA Automations (page /automations). Everything happens in VIRA: the page never sends the person
to the Power Automate site and never says "Power Automate".

- One environment only: POWER_AUTOMATE_ENV, else the company's default environment ("Default-<tenant id>").
- Connect: the person signs in once with their work account (/auth/powerautomate, delegated, so Microsoft decides what they
  may see and do). The refresh token is kept encrypted (connectors.py, connection "powerautomate"), like SharePoint's.
- My automations: their flows in that environment, with on/off, run now (asking for the flow's inputs if it has any), run
  history, rename and delete.
- Templates (TEMPLATES): VIRA asks for the details (a SharePoint list, a Teams channel, an approver...) and creates the flow
  itself through the flow API. Each app a flow uses needs the person's own connection to it in that environment; VIRA reuses
  one they have, or creates one. A few apps then need Microsoft's sign-in for that app once (a small pop-up on Microsoft's
  sign-in page, /automations/consent receives the answer); that can't be skipped.
- Pickers work from links the person pastes (a list, a channel, a plan, a form): VIRA never lists sites or teams for them,
  so nobody sees what they couldn't open already.

Needs, on VIRA's app registration (Microsoft Entra), delegated with admin consent: Power Automate (Microsoft Flow Service)
Flows.Read.All and Flows.Manage.All, and PowerApps Service User (for the connections). POWER_AUTOMATE=off hides it all.

The connector operations below follow Microsoft's published connector definitions; check a new template once on a real
account before offering it widely.
"""
import asyncio
import json
import os
import re
import secrets
import time
import uuid
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

import aiohttp
from aiohttp import web

import web_auth

FLOW = "https://service.flow.microsoft.com"
APPS = "https://service.powerapps.com"
FLOW_API = "https://api.flow.microsoft.com/providers/Microsoft.ProcessSimple"
APPS_API = "https://api.powerapps.com/providers/Microsoft.PowerApps"
VERSION = "api-version=2016-11-01"
SIGN_IN = f"openid profile offline_access {FLOW}/Flows.Read.All {FLOW}/Flows.Manage.All"
SCOPES = os.getenv("POWER_AUTOMATE_SCOPES") or f"{SIGN_IN} {APPS}/User"       # consent for both, at once
CONNECTOR = "powerautomate"
MODULE = "automations"
SIGN_IN_AGAIN = web_auth.SIGN_IN_AGAIN
_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

_tokens = {}                          # (person, resource) -> (access token, expires)
_locks = {}


class FlowError(Exception):
    """Something the person should be told, as it is."""


class NotConnected(Exception):
    pass


def enabled() -> bool:
    return os.getenv("POWER_AUTOMATE", "on").strip().lower() not in ("0", "off", "false", "no")


def env() -> str:
    value = (os.getenv("POWER_AUTOMATE_ENV") or "").strip() or (f"Default-{web_auth.TENANT_ID}" if web_auth.TENANT_ID else "")
    return value if _ID.match(value or "") else ""


# ---------------------------------------------------------------- connectors and templates

API = {"outlook": "shared_office365", "teams": "shared_teams", "sharepoint": "shared_sharepointonline",
       "approvals": "shared_approvals", "forms": "shared_microsoftforms", "planner": "shared_planner"}
CONNECTORS = {                                              # label, sprite icon, colour
    "outlook": ("Outlook", "mail", "#0078d4"),
    "teams": ("Teams", "message-square", "#5b5fc7"),
    "sharepoint": ("SharePoint", "folder-tree", "#038387"),
    "planner": ("Planner", "list", "#31752f"),
    "approvals": ("Approvals", "circle-check", "#0066ff"),
    "forms": ("Forms", "file-text", "#008272"),
    "button": ("Button", "play", "#0f6cbd"),
}
CATEGORIES = {"approval": "Approval", "teams": "Teams", "tasks": "Tasks & Planner"}

HINT = {
    "list": "Open the list in SharePoint and copy the address from the browser.",
    "library": "Open the document library in SharePoint and copy the address from the browser.",
    "channel": "In Teams, choose ⋯ next to the channel, then Get link to channel, and paste it here.",
    "plan": "Open the plan in Planner and copy the address from the browser.",
    "team": "A channel link from the team that owns the plan (⋯ next to a channel > Get link to channel).",
    "form": "Open the form for editing and copy the address from the browser (it contains id=…).",
    "people": "Names or email addresses, separated by commas.",
}


def _f(key, kind, label, required=True, placeholder=""):
    return {"key": key, "type": kind, "label": label, "required": required, "placeholder": placeholder, "hint": HINT.get(kind, "")}


TEMPLATES = {
    "sp_item_approval": {
        "title": "Start an approval when a new item is added to a SharePoint list", "kind": "Automated",
        "connectors": ["sharepoint", "approvals", "outlook"], "categories": ["approval"],
        "about": "Each new list item goes to your approver; the person who added it gets the answer by email.",
        "fields": [_f("list", "list", "SharePoint list"), _f("approver", "people", "Approver")]},
    "button_approval": {
        "title": "Ask for an approval with a button", "kind": "Instant",
        "connectors": ["button", "approvals", "outlook"], "categories": ["approval"],
        "about": "Press Run, type what needs approving, and the answer comes back to you by email.",
        "fields": [_f("approver", "people", "Approver"), _f("title", "text", "Approval title", placeholder="e.g. Purchase request")]},
    "file_approval": {
        "title": "Approval for new files in a SharePoint library", "kind": "Automated",
        "connectors": ["sharepoint", "approvals", "outlook"], "categories": ["approval", "files"],
        "about": "Every new file in the library goes to your approver; you get the answer by email.",
        "fields": [_f("library", "library", "SharePoint library"), _f("approver", "people", "Approver")]},
    "sp_item_teams": {
        "title": "Tell a Teams channel about new SharePoint list items", "kind": "Automated",
        "connectors": ["sharepoint", "teams"], "categories": ["teams"],
        "about": "A message in the channel for every new item, with a link to it.",
        "fields": [_f("list", "list", "SharePoint list"), _f("channel", "channel", "Teams channel")]},
    "sp_file_teams": {
        "title": "Tell a Teams channel when a file is added to a SharePoint library", "kind": "Automated",
        "connectors": ["sharepoint", "teams"], "categories": ["teams", "files"],
        "about": "A message in the channel for every new file, with a link to it.",
        "fields": [_f("library", "library", "SharePoint library"), _f("channel", "channel", "Teams channel")]},
    "sp_item_email": {
        "title": "Email me when a new item is added to a SharePoint list", "kind": "Automated",
        "connectors": ["sharepoint", "outlook"], "categories": ["files"],
        "about": "An email to you for every new item, with a link to it.",
        "fields": [_f("list", "list", "SharePoint list")]},
    "mail_attachments_sp": {
        "title": "Save email attachments to a SharePoint library", "kind": "Automated",
        "connectors": ["outlook", "sharepoint"], "categories": ["inbox", "files"],
        "about": "Attachments of new emails (optionally only from one sender) are saved in the library.",
        "fields": [_f("library", "library", "SharePoint library"), _f("folder", "folder", "Folder in the library (optional)", False, "e.g. Attachments"),
                   _f("sender", "people", "Only from (optional)", False)]},
    "mail_to_teams": {
        "title": "Post emails from someone to a Teams channel", "kind": "Automated",
        "connectors": ["outlook", "teams"], "categories": ["inbox", "teams"],
        "about": "Emails from the sender you choose are shared in the channel: who, subject and the first lines.",
        "fields": [_f("sender", "people", "From"), _f("channel", "channel", "Teams channel")]},
    "forms_teams": {
        "title": "Tell a Teams channel about new form responses", "kind": "Automated",
        "connectors": ["forms", "teams"], "categories": ["teams"],
        "about": "A message in the channel for every response to your form.",
        "fields": [_f("form", "form", "Form"), _f("channel", "channel", "Teams channel")]},
    "forms_planner": {
        "title": "Create a Planner task for each form response", "kind": "Automated",
        "connectors": ["forms", "planner"], "categories": ["tasks"],
        "about": "Every response to your form becomes a task in the plan.",
        "fields": [_f("form", "form", "Form"), _f("plan", "plan", "Planner plan"), _f("team", "team", "Team that owns the plan")]},
    "button_email_team": {
        "title": "Email my team with a button", "kind": "Instant",
        "connectors": ["button", "outlook"], "categories": ["inbox"],
        "about": "Press Run, type a note, and it is emailed to the people you chose.",
        "fields": [_f("to", "people", "Send to"), _f("subject", "text", "Subject", placeholder="e.g. Quick update")]},
}


def gallery() -> dict:
    connectors = {k: {"name": n, "icon": i, "color": c} for k, (n, i, c) in CONNECTORS.items()}
    items = [{"key": k, **{f: t[f] for f in ("title", "kind", "connectors", "categories", "about", "fields")}} for k, t in TEMPLATES.items()]
    return {"templates": items, "categories": CATEGORIES, "connectors": connectors}


# ---------------------------------------------------------------- signing in

async def _token(oid: str, resource: str = FLOW) -> str:
    import connectors
    oid = (oid or "").lower()
    saved = _tokens.get((oid, resource))
    if saved and saved[1] > time.time():
        return saved[0]
    async with _locks.setdefault(oid, asyncio.Lock()):
        saved = _tokens.get((oid, resource))
        if saved and saved[1] > time.time():
            return saved[0]
        refresh = await connectors.recall(oid, CONNECTOR)
        if not refresh:
            raise NotConnected()
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{web_auth.TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": web_auth.APP_ID, "client_secret": web_auth.APP_SECRET, "grant_type": "refresh_token",
                                       "refresh_token": refresh, "scope": f"{resource}/.default offline_access"}) as resp:
                tokens = await resp.json(content_type=None) or {}
        if "access_token" not in tokens:
            reason = str(tokens.get("error_description") or tokens.get("error") or "no token")[:200]
            print(f"[Flows] Renewing the connection failed: {reason}")
            if tokens.get("error") in SIGN_IN_AGAIN:
                try:
                    await connectors.forget(oid, CONNECTOR)
                except Exception as ex:
                    print(f"[Flows] Couldn't delete the ended connection: {type(ex).__name__}: {ex}")
                raise NotConnected()
            raise FlowError("Microsoft didn't let VIRA reach your flows just now. Please try again in a moment.")
        if tokens.get("refresh_token") and tokens["refresh_token"] != refresh:
            await connectors.keep(oid, CONNECTOR, tokens["refresh_token"])
        _tokens[(oid, resource)] = (tokens["access_token"], time.time() + int(tokens.get("expires_in", 3600)) - 120)
        return tokens["access_token"]


async def connect(request: web.Request) -> web.Response:
    """/auth/powerautomate: the person connects their work account (Microsoft's sign-in, then back to VIRA)."""
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    nonce = secrets.token_urlsafe(16)
    state = web_auth.sign({"next": web_auth.safe_next(request.query.get("next") or "/automations"), "nonce": nonce,
                           "purpose": "powerautomate", "oid": user["oid"], "exp": int(time.time()) + 600})
    query = {"client_id": web_auth.APP_ID, "response_type": "code", "redirect_uri": f"{web_auth.public_url()}/auth/callback",
             "response_mode": "query", "scope": SCOPES, "state": state, "nonce": nonce}
    if user.get("email"):
        query["login_hint"] = user["email"]
    raise web.HTTPFound(f"https://login.microsoftonline.com/{web_auth.TENANT_ID or 'organizations'}/oauth2/v2.0/authorize?{urlencode(query)}")


async def callback(request: web.Request, state: dict) -> web.Response:
    """Back from Microsoft (web_auth.callback sends purpose "powerautomate" here): keep the connection."""
    import jwt
    import connectors
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{web_auth.TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": web_auth.APP_ID, "client_secret": web_auth.APP_SECRET, "grant_type": "authorization_code",
                                       "code": request.query["code"], "redirect_uri": f"{web_auth.public_url()}/auth/callback",
                                       "scope": SIGN_IN}) as resp:            # one resource per token; the other comes from the refresh token
                tokens = await resp.json()
        claims = jwt.decode(tokens["id_token"], options={"verify_signature": False})      # straight from Microsoft over TLS
        if claims.get("aud") != web_auth.APP_ID or claims.get("nonce") != state.get("nonce"):
            raise ValueError("token is not for this sign-in")
        oid = (claims.get("oid") or "").lower()
        if oid != (state.get("oid") or "").lower():
            return web_auth._page(request, "Please connect your flows with the same work account you use for VIRA.", state["next"], 403)
        if not tokens.get("refresh_token"):
            raise ValueError("Microsoft gave no refresh token")
        await connectors.keep(oid, CONNECTOR, tokens["refresh_token"], claims.get("preferred_username") or claims.get("email") or "your account")
        for key in [k for k in _tokens if k[0] == oid]:
            _tokens.pop(key, None)
        print(f"[Flows] Connected for {claims.get('preferred_username')}")
    except Exception as ex:
        print(f"[Flows] Connecting failed: {type(ex).__name__}: {ex}")
        return web_auth._page(request, "Connecting your Microsoft flows failed. Please try again.", state.get("next", "/automations"), 400)
    raise web.HTTPFound(state["next"])


# ---------------------------------------------------------------- the flow and connection APIs

async def _call(oid: str, method: str, url: str, body=None, resource: str = FLOW, retry: bool = True):
    token = await _token(oid, resource)
    full = url if "api-version=" in url else f"{url}{'&' if '?' in url else '?'}{VERSION}"
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=40)) as http:
        async with http.request(method, full, json=body, headers={"Authorization": f"Bearer {token}"}) as resp:
            text = await resp.text()
            status = resp.status
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        data = {}
    if status == 401 and retry:
        _tokens.pop(((oid or "").lower(), resource), None)
        return await _call(oid, method, url, body, resource, retry=False)
    if status >= 400:
        err = (data or {}).get("error") or {}
        message = str(err.get("message") or "")[:300]
        print(f"[Flows] {method} {url.split('?')[0]} -> {status} {err.get('code', '')}: {message}")
        if status == 403:
            raise FlowError("Microsoft says you don't have permission for this.")
        if status == 404:
            raise FlowError("That flow wasn't found. It may have been deleted.")
        raise FlowError(message or "Microsoft didn't accept that. Please try again.")
    return data or {}


async def _api(oid, method, path, body=None):
    return await _call(oid, method, FLOW_API + path, body, FLOW)


async def _apps(oid, method, path, body=None):
    return await _call(oid, method, APPS_API + path, body, APPS)


def _check(*ids):
    for value in ids:
        if not _ID.match(value or ""):
            raise FlowError("That isn't a flow VIRA knows.")


def _kind(trigger: dict) -> str:
    t = (trigger.get("type") or "").lower()
    k = (trigger.get("kind") or "").lower()
    if t == "recurrence":
        return "Scheduled"
    if t == "request" and k in ("button", "powerapp", "powerappv2", "skills", "virtualagent", ""):
        return "Instant"
    return "Automated"


def _flow(f: dict) -> dict:
    p = f.get("properties") or {}
    trigger = ((p.get("definitionSummary") or {}).get("triggers") or [{}])[0] or {}
    names = []
    for ref in (p.get("connectionReferences") or {}).values():
        name = (ref or {}).get("displayName")
        if name and name not in names:
            names.append(name)
    kind = _kind(trigger)
    return {"id": f.get("name"), "name": p.get("displayName") or f.get("name"), "on": p.get("state") == "Started",
            "kind": kind, "manual": kind == "Instant" and (trigger.get("type") or "").lower() == "request",
            "connectors": names[:6], "modified": p.get("lastModifiedTime")}


async def flows(oid: str) -> list:
    data = await _api(oid, "GET", f"/environments/{env()}/flows?$top=50")      # Microsoft allows at most 50 a page
    found = list(data.get("value", []))
    for _ in range(5):                                                         # up to 300 flows
        nxt = data.get("nextLink") or data.get("@odata.nextLink")
        if not nxt or not str(nxt).startswith("https://api.flow.microsoft.com/"):
            break
        data = await _call(oid, "GET", nxt, None, FLOW)
        found += data.get("value", [])
    items = [_flow(f) for f in found if f.get("name")]
    return sorted(items, key=lambda f: f.get("modified") or "", reverse=True)


async def set_state(oid, flow, on: bool) -> None:
    _check(flow)
    await _api(oid, "POST", f"/environments/{env()}/flows/{flow}/{'start' if on else 'stop'}")


async def rename(oid, flow, name: str) -> None:
    _check(flow)
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:120]
    if not name:
        raise FlowError("Give it a name.")
    await _api(oid, "PATCH", f"/environments/{env()}/flows/{flow}", {"properties": {"displayName": name}})


async def delete(oid, flow) -> None:
    _check(flow)
    await _api(oid, "DELETE", f"/environments/{env()}/flows/{flow}")


async def runs(oid, flow) -> list:
    _check(flow)
    data = await _api(oid, "GET", f"/environments/{env()}/flows/{flow}/runs?$top=10")
    out = []
    for r in data.get("value", []):
        p = r.get("properties") or {}
        out.append({"status": p.get("status") or "", "start": p.get("startTime"), "end": p.get("endTime"),
                    "error": str((p.get("error") or {}).get("message") or "")[:300]})
    return out


async def run_now(oid, flow, inputs=None) -> dict:
    """Runs a button flow. {"ask": [...]} when it takes inputs and none were given; {"note": ...} once started."""
    _check(flow)
    data = await _api(oid, "GET", f"/environments/{env()}/flows/{flow}")
    triggers = (((data.get("properties") or {}).get("definition") or {}).get("triggers") or {})
    name = next((k for k, t in triggers.items() if (t or {}).get("type", "").lower() == "request"), None)
    if not name:
        raise FlowError("Only flows started with a button can be run from here. The others run on their own.")
    schema = (triggers[name].get("inputs") or {}).get("schema") or {}
    props = schema.get("properties") or {}
    if props and inputs is None:
        return {"ask": [{"key": k, "title": (v or {}).get("title") or k, "required": k in (schema.get("required") or [])} for k, v in props.items()][:10]}
    body = {k: str((inputs or {}).get(k) or "")[:2000] for k in props}
    missing = [props[k].get("title") or k for k in (schema.get("required") or []) if not body.get(k)]
    if missing:
        raise FlowError(f"Please fill in: {', '.join(missing)}.")
    cb = await _api(oid, "POST", f"/environments/{env()}/flows/{flow}/triggers/{quote(name, safe='')}/listCallbackUrl")
    target = (cb.get("response") or {}).get("value") or cb.get("value")
    if not target or not str(target).startswith("https://"):
        raise FlowError("Microsoft didn't give VIRA a way to start this flow.")
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=30)) as http:
        async with http.post(target, json=body) as resp:
            status = resp.status
    if status >= 400:
        raise FlowError(f"The flow didn't start ({status}).")
    return {"note": "Started. Its history shows how it went."}


# ---------------------------------------------------------------- connections (the person's own, one per app)

def _env_filter() -> str:
    return "$filter=" + quote(f"environment eq '{env()}'")


async def _existing_connection(oid, api):
    data = await _apps(oid, "GET", f"/apis/{api}/connections?{_env_filter()}")
    for c in data.get("value", []):
        p = c.get("properties") or {}
        mine = str((p.get("createdBy") or {}).get("id") or "").lower() == oid.lower()
        ok = any(str(s.get("status")).lower() == "connected" for s in (p.get("statuses") or []))
        if mine and ok:
            return c.get("name")
    return None


async def _consent_link(oid, api, name) -> str:
    state = web_auth.sign({"oid": oid.lower(), "api": api, "conn": name, "exp": int(time.time()) + 900})
    data = await _apps(oid, "POST", f"/apis/{api}/connections/{name}/getConsentLink?{_env_filter()}",
                       {"redirectUrl": f"{web_auth.public_url()}/automations/consent?s={quote(state)}"})
    link = data.get("consentLink") or ((data.get("value") or [{}])[0] or {}).get("link")
    if not link or not str(link).startswith("https://"):
        raise FlowError("Microsoft didn't give VIRA a sign-in for this app. Please try again.")
    return link


async def connection(oid, api) -> tuple:
    """(connection name, sign-in link or None): the person's connection to this app, made if they have none."""
    name = await _existing_connection(oid, api)
    if name:
        return name, None
    name = f"{api.replace('_', '-')}-{uuid.uuid4().hex}"
    made = await _apps(oid, "PUT", f"/apis/{api}/connections/{name}?{_env_filter()}",
                       {"properties": {"environment": {"id": f"/providers/Microsoft.PowerApps/environments/{env()}", "name": env()}}})
    statuses = (made.get("properties") or {}).get("statuses") or []
    if any(str(s.get("status")).lower() == "connected" for s in statuses):
        return name, None
    return name, await _consent_link(oid, api, name)


async def consent(request: web.Request) -> web.Response:
    """/automations/consent: Microsoft's sign-in for one app sends the person back here (in the pop-up)."""
    user = web_auth.session(request)
    state = web_auth.unsign(request.query.get("s"))
    ok = False
    if user and state and state.get("oid") == (user.get("oid") or "").lower() and request.query.get("code"):
        try:
            await _apps(state["oid"], "POST", f"/apis/{state['api']}/connections/{state['conn']}/confirmConsentCode?{_env_filter()}",
                        {"code": request.query["code"], "objectId": state["oid"], "tenantId": web_auth.TENANT_ID})
            ok = True
        except Exception as ex:
            print(f"[Flows] Confirming a connection failed: {type(ex).__name__}: {ex}")
    text = "Signed in. You can close this window." if ok else "That sign-in didn't work. Close this window and try again."
    body = (f"<!DOCTYPE html><meta charset=utf-8><title>VIRA</title><body style='font:15px Segoe UI,system-ui;padding:30px'>{text}"
            f"<script>try{{opener&&opener.postMessage({{vira:'flow-consent',ok:{'true' if ok else 'false'}}},location.origin)}}catch(e){{}}"
            f"{'setTimeout(()=>close(),600)' if ok else ''}</script>")
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- reading the links people paste

def _text(value, most=200) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:most]


def _lit(value: str) -> str:
    """Text the person typed, safe inside a flow (never read as an expression)."""
    value = str(value or "").replace("@{", "@@{")
    return "@" + value if value.startswith("@") and not value.startswith("@@") else value


async def _sharepoint(link: str, library: bool) -> dict:
    import sharepoint_library as SL
    u = urlparse(_text(link, 2000))
    if u.scheme != "https" or not u.netloc.lower().endswith(".sharepoint.com"):
        raise FlowError("Paste the SharePoint address (it starts with https:// and has sharepoint.com in it).")
    parts = [p for p in unquote(u.path).split("/") if p]
    site_path = "/" + "/".join(parts[:2]) if len(parts) >= 2 and parts[0].lower() in ("sites", "teams") else ""
    try:
        site = await SL._app(f"/sites/{u.netloc}" + (":" + quote(site_path) if site_path else "") + "?$select=id,webUrl,displayName")
        data = await SL._app(f"/sites/{site['id']}/lists?$select=id,displayName,webUrl,list&$top=500")
    except Exception as ex:
        print(f"[Flows] Reading a SharePoint link failed: {type(ex).__name__}: {ex}")
        raise FlowError("VIRA couldn't open that SharePoint address. Check it and paste it again.")
    wanted = unquote(link).lower()
    best = None
    for item in data.get("value", []):
        url = unquote(item.get("webUrl") or "").lower().rstrip("/")
        if url and (wanted == url or wanted.startswith(url + "/")) and (not best or len(url) > len(best["webUrl"])):
            best = {**item, "webUrl": url}
    if not best:
        raise FlowError("That address isn't a list or library. Open the list itself and copy the address.")
    is_library = ((best.get("list") or {}).get("template") or "").lower() == "documentlibrary"
    if library and not is_library:
        raise FlowError(f"“{best.get('displayName')}” is a list, not a document library.")
    if not library and is_library:
        raise FlowError(f"“{best.get('displayName')}” is a document library, not a list.")
    site_url = (site.get("webUrl") or "").rstrip("/")
    folder = unquote(next(i.get("webUrl") for i in data["value"] if i.get("id") == best["id"]))[len(unquote(site_url)):]
    return {"site": site_url, "id": best["id"], "name": best.get("displayName") or "", "folder": folder or "/"}


def _channel(link: str) -> dict:
    u = urlparse(_text(link, 2000))
    q = parse_qs(u.query)
    m = re.search(r"/l/channel/([^/]+)/", u.path)
    group = (q.get("groupId") or [""])[0]
    if u.netloc.lower() not in ("teams.microsoft.com", "teams.cloud.microsoft") or not m or not re.match(r"^[0-9a-fA-F-]{36}$", group):
        raise FlowError("Paste a Teams channel link: in Teams choose ⋯ next to the channel, then Get link to channel.")
    return {"group": group, "channel": unquote(m.group(1)), "name": unquote(u.path.rstrip("/").rsplit("/", 1)[-1])}


def _plan(link: str) -> str:
    text = _text(link, 2000)
    m = re.search(r"(?:planId=|/plan/|/PlanViews/)([A-Za-z0-9_-]{20,40})", text)
    if not m:
        raise FlowError("Paste the address of the plan from Planner (it contains the plan's ID).")
    return m.group(1)


def _form(link: str) -> str:
    q = parse_qs(urlparse(_text(link, 3000)).query)
    form = (q.get("id") or q.get("FormId") or [""])[0]
    if not re.match(r"^[A-Za-z0-9_-]{20,200}$", form):
        raise FlowError("Paste the form's address while editing it (it contains id=…). A short forms link can't be used.")
    return form


async def _people(value, required: bool) -> str:
    import mail_calendar
    if not _text(value):
        if required:
            raise FlowError("Say who: a name or an email address.")
        return ""
    found, problems = await mail_calendar.resolve_recipients(_text(value, 1000))
    if problems:
        raise FlowError("; ".join(problems))
    return ";".join(found)


async def _read(template: dict, values: dict) -> dict:
    out = {}
    for f in template["fields"]:
        raw = (values or {}).get(f["key"])
        if f["type"] == "people":
            out[f["key"]] = await _people(raw, f["required"])
            continue
        if not _text(raw):
            if f["required"]:
                raise FlowError(f"Fill in “{f['label']}”.")
            out[f["key"]] = ""
            continue
        if f["type"] in ("list", "library"):
            out[f["key"]] = await _sharepoint(raw, f["type"] == "library")
        elif f["type"] in ("channel", "team"):
            out[f["key"]] = _channel(raw)
        elif f["type"] == "plan":
            out[f["key"]] = _plan(raw)
        elif f["type"] == "form":
            out[f["key"]] = _form(raw)
        elif f["type"] == "folder":
            folder = _text(raw, 200).strip("/")
            if ".." in folder or re.search(r'[\\:*?"<>|#%]', folder):
                raise FlowError("That folder name can't be used.")
            out[f["key"]] = folder
        else:
            out[f["key"]] = _text(raw, 200)
    return out


# ---------------------------------------------------------------- building the flows

def _op(api, operation, parameters, after=None, kind="OpenApiConnection") -> dict:
    return {"type": kind, "runAfter": after or {},
            "inputs": {"host": {"apiId": f"/providers/Microsoft.PowerApps/apis/{api}", "connectionName": api, "operationId": operation},
                       "parameters": parameters, "authentication": "@parameters('$authentication')"}}


def _trigger(api, operation, parameters, kind="OpenApiConnection", poll=False) -> dict:
    t = _op(api, operation, parameters, kind=kind)
    t.pop("runAfter")
    t["splitOn"] = "@triggerOutputs()?['body/value']"
    if poll:
        t["recurrence"] = {"interval": 5, "frequency": "Minute"}
    return t


def _button(title: str) -> dict:
    return {"type": "Request", "kind": "Button", "inputs": {"schema": {"type": "object", "required": [], "properties": {
        "text": {"title": title, "type": "string", "x-ms-dynamically-added": True, "description": title, "x-ms-content-hint": "TEXT"}}}}}


def _approval(assigned: str, title: str, details: str, after=None) -> dict:
    return _op(API["approvals"], "StartAndWaitForAnApproval", {
        "approvalType": "Basic", "WebhookApprovalCreationInput/title": title, "WebhookApprovalCreationInput/assignedTo": assigned,
        "WebhookApprovalCreationInput/details": details, "WebhookApprovalCreationInput/enableNotifications": True,
        "WebhookApprovalCreationInput/enableReassignment": True}, after, kind="OpenApiConnectionWebhook")


def _mail(to: str, subject: str, body: str, after=None) -> dict:
    return _op(API["outlook"], "SendEmailV2", {"emailMessage/To": to, "emailMessage/Subject": subject, "emailMessage/Body": body}, after)


def _post(ch: dict, html: str, after=None) -> dict:
    return _op(API["teams"], "PostMessageToConversation", {"poster": "Flow bot", "location": "Channel", "body/recipient/groupId": ch["group"],
                                                          "body/recipient/channelId": ch["channel"], "body/messageBody": html}, after)


OUTCOME = "@{body('Approval')?['outcome']}"


def build(key: str, v: dict, me: str) -> dict:
    """The flow definition for a template, from the details the person gave (already checked by _read)."""
    sp_item = lambda lst: _trigger(API["sharepoint"], "GetOnNewItems", {"dataset": lst["site"], "table": lst["id"]}, poll=True)
    sp_file = lambda lib: _trigger(API["sharepoint"], "GetOnNewFileItems", {"dataset": lib["site"], "table": lib["id"]}, poll=True)
    item_link = "@{triggerOutputs()?['body/{Link}']}"
    file_name = "@{triggerOutputs()?['body/{FilenameWithExtension}']}"
    if key == "sp_item_approval":
        trig = {"When_an_item_is_created": sp_item(v["list"])}
        acts = {"Approval": _approval(v["approver"], "Approve: @{triggerOutputs()?['body/Title']}",
                                      f"A new item was added to {_lit(v['list']['name'])}: {item_link}"),
                "Tell_the_author": _mail("@{triggerOutputs()?['body/Author/Email']}", f"Your item was {OUTCOME}",
                                         f"<p>Your item <b>@{{triggerOutputs()?['body/Title']}}</b> in {_lit(v['list']['name'])} was {OUTCOME}.</p><p>{item_link}</p>",
                                         {"Approval": ["Succeeded"]})}
    elif key == "button_approval":
        trig = {"manual": _button("What needs approving?")}
        acts = {"Approval": _approval(v["approver"], _lit(v["title"]), "@{triggerBody()?['text']}"),
                "Tell_me": _mail("@{triggerOutputs()?['headers']?['x-ms-user-email']}", f"{_lit(v['title'])}: {OUTCOME}",
                                 f"<p>Your request was {OUTCOME}.</p><p>@{{triggerBody()?['text']}}</p>", {"Approval": ["Succeeded"]})}
    elif key == "file_approval":
        trig = {"When_a_file_is_created": sp_file(v["library"])}
        acts = {"Approval": _approval(v["approver"], f"Approve file: {file_name}", f"New file in {_lit(v['library']['name'])}: {item_link}"),
                "Tell_me": _mail(me, f"{file_name} was {OUTCOME}", f"<p>{file_name} in {_lit(v['library']['name'])} was {OUTCOME}.</p><p>{item_link}</p>",
                                 {"Approval": ["Succeeded"]})}
    elif key == "sp_item_teams":
        trig = {"When_an_item_is_created": sp_item(v["list"])}
        acts = {"Post_message": _post(v["channel"], f"<p>New item in <b>{_lit(v['list']['name'])}</b>: @{{triggerOutputs()?['body/Title']}}</p>"
                                                    f"<p><a href=\"{item_link}\">Open it</a></p>")}
    elif key == "sp_file_teams":
        trig = {"When_a_file_is_created": sp_file(v["library"])}
        acts = {"Post_message": _post(v["channel"], f"<p>New file in <b>{_lit(v['library']['name'])}</b>: {file_name}</p><p><a href=\"{item_link}\">Open it</a></p>")}
    elif key == "sp_item_email":
        trig = {"When_an_item_is_created": sp_item(v["list"])}
        acts = {"Email_me": _mail(me, f"New item in {_lit(v['list']['name'])}: @{{triggerOutputs()?['body/Title']}}",
                                  f"<p>A new item was added to {_lit(v['list']['name'])}.</p><p><a href=\"{item_link}\">Open it</a></p>")}
    elif key == "mail_attachments_sp":
        params = {"folderPath": "Inbox", "importance": "Any", "fetchOnlyWithAttachment": True, "includeAttachments": True}
        if v.get("sender"):
            params["from"] = v["sender"]
        trig = {"When_a_new_email_arrives": _trigger(API["outlook"], "OnNewEmailV3", params, kind="OpenApiConnectionNotification")}
        folder = v["library"]["folder"].rstrip("/") + (f"/{v['folder']}" if v.get("folder") else "")
        acts = {"For_each_attachment": {"type": "Foreach", "runAfter": {}, "foreach": "@triggerOutputs()?['body/attachments']", "actions": {
            "Create_file": _op(API["sharepoint"], "CreateFile", {"dataset": v["library"]["site"], "folderPath": _lit(folder),
                                                                 "name": "@items('For_each_attachment')?['name']",
                                                                 "body": "@base64ToBinary(items('For_each_attachment')?['contentBytes'])"})}}}
    elif key == "mail_to_teams":
        trig = {"When_a_new_email_arrives": _trigger(API["outlook"], "OnNewEmailV3", {"folderPath": "Inbox", "importance": "Any", "from": v["sender"]},
                                                     kind="OpenApiConnectionNotification")}
        acts = {"Post_message": _post(v["channel"], "<p><b>@{triggerOutputs()?['body/subject']}</b><br>From @{triggerOutputs()?['body/from']}</p>"
                                                    "<p>@{triggerOutputs()?['body/bodyPreview']}</p>")}
    elif key == "forms_teams":
        trig = {"When_a_new_response_is_submitted": _trigger(API["forms"], "CreateFormWebhook", {"form_id": v["form"]}, kind="OpenApiConnectionWebhook")}
        acts = {"Response": _op(API["forms"], "GetFormResponseById", {"form_id": v["form"], "response_id": "@triggerOutputs()?['body/resourceData/responseId']"}),
                "Post_message": _post(v["channel"], "<p>New form response from <b>@{body('Response')?['responder']}</b> at @{body('Response')?['submitDate']}</p>",
                                      {"Response": ["Succeeded"]})}
    elif key == "forms_planner":
        trig = {"When_a_new_response_is_submitted": _trigger(API["forms"], "CreateFormWebhook", {"form_id": v["form"]}, kind="OpenApiConnectionWebhook")}
        acts = {"Response": _op(API["forms"], "GetFormResponseById", {"form_id": v["form"], "response_id": "@triggerOutputs()?['body/resourceData/responseId']"}),
                "Create_task": _op(API["planner"], "CreateTask_V3", {"body/groupId": v["team"]["group"], "body/planId": v["plan"],
                                                                     "body/title": "Form response from @{body('Response')?['responder']}"},
                                   {"Response": ["Succeeded"]})}
    elif key == "button_email_team":
        trig = {"manual": _button("Your note")}
        acts = {"Send_email": _mail(v["to"], _lit(v["subject"]), "<p>@{triggerBody()?['text']}</p>")}
    else:
        raise FlowError("That template doesn't exist.")
    return {"$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#",
            "contentVersion": "1.0.0.0",
            "parameters": {"$connections": {"defaultValue": {}, "type": "Object"}, "$authentication": {"defaultValue": {}, "type": "SecureObject"}},
            "triggers": trig, "actions": acts}


async def create(oid: str, me: str, key: str, name: str, values: dict, turn_on: bool) -> dict:
    """{"flow": ...} once made; {"connect": [{app, label, link}]} when the person must sign in to an app first."""
    template = TEMPLATES.get(key)
    if not template:
        raise FlowError("That template doesn't exist.")
    name = _text(name, 120) or template["title"]
    v = await _read(template, values)
    definition = build(key, v, me)
    refs, needed = {}, []
    for c in template["connectors"]:
        api = API.get(c)
        if not api:
            continue
        conn, link = await connection(oid, api)
        if link:
            needed.append({"app": c, "label": CONNECTORS[c][0], "link": link})
        refs[api] = {"connectionName": conn, "id": f"/providers/Microsoft.PowerApps/apis/{api}", "source": "Embedded"}
    if needed:
        return {"connect": needed}
    made = await _api(oid, "POST", f"/environments/{env()}/flows", {"properties": {
        "displayName": name, "definition": definition, "connectionReferences": refs, "state": "Started" if turn_on else "Stopped",
        "environment": {"name": env()}}})
    return {"flow": _flow(made)}


# ---------------------------------------------------------------- web routes

async def _person(request: web.Request) -> dict:
    import access_module as A
    import webchat_module
    user = web_auth.session(request)
    if not user:
        raise web.HTTPUnauthorized(text='{"error": "Please sign in again."}', content_type="application/json")
    if not enabled() or not env() or not await A.can(user["oid"], MODULE):
        raise web.HTTPForbidden(text='{"error": "You don\'t have access to Automations."}', content_type="application/json")
    if request.method != "GET" and not webchat_module._same_origin(request):
        raise web.HTTPForbidden(text='{"error": "Refused."}', content_type="application/json")
    return {**user, "oid": user["oid"].lower()}


def _fail(ex: Exception) -> web.Response:
    if isinstance(ex, NotConnected):
        return web.json_response({"error": "Connect your Microsoft flows first.", "connect": True}, status=409)
    if isinstance(ex, FlowError):
        return web.json_response({"error": str(ex)}, status=400)
    print(f"[Flows] {type(ex).__name__}: {ex}")
    return web.json_response({"error": "Your flows couldn't be reached just now. Please try again."}, status=502)


async def _audit(user, action, detail):
    import access_module as A
    try:
        await asyncio.to_thread(A._audit, user.get("email") or user["oid"], f"flow_{action}", str(detail)[:900])
    except Exception as ex:
        print(f"[Flows] Couldn't write the audit row: {type(ex).__name__}: {ex}")


async def api_info(request: web.Request) -> web.Response:
    import connectors
    user = await _person(request)
    out = {**gallery(), "connected": False, "account": None}
    if await connectors.recall(user["oid"], CONNECTOR):
        out["connected"] = True
        out["account"] = (await connectors._details(user["oid"], CONNECTOR)).get("account")
    return web.json_response(out)


async def api_flows(request: web.Request) -> web.Response:
    user = await _person(request)
    try:
        return web.json_response({"flows": await flows(user["oid"])})
    except Exception as ex:
        return _fail(ex)


async def api_create(request: web.Request) -> web.Response:
    user = await _person(request)
    body = await request.json()
    try:
        out = await create(user["oid"], (user.get("email") or "").lower(), str(body.get("template") or ""), body.get("name"),
                           body.get("values") or {}, bool(body.get("on")))
        if "flow" in out:
            await _audit(user, "create", f"{out['flow']['id']} {body.get('template')}")
        return web.json_response(out)
    except Exception as ex:
        return _fail(ex)


async def api_action(request: web.Request) -> web.Response:
    user = await _person(request)
    flow, op = request.match_info["flow"], request.match_info["op"]
    try:
        if op in ("on", "off"):
            await set_state(user["oid"], flow, op == "on")
            out = {"note": "Turned on." if op == "on" else "Turned off."}
        else:
            try:
                body = await request.json() if request.can_read_body else {}
            except ValueError:
                body = {}
            out = await run_now(user["oid"], flow, body.get("inputs"))
            if "ask" in out:
                return web.json_response(out)
        await _audit(user, op, flow)
        return web.json_response(out)
    except Exception as ex:
        return _fail(ex)


async def api_change(request: web.Request) -> web.Response:
    user = await _person(request)
    flow = request.match_info["flow"]
    try:
        if request.method == "DELETE":
            await delete(user["oid"], flow)
            await _audit(user, "delete", flow)
            return web.json_response({"note": "Deleted."})
        body = await request.json()
        await rename(user["oid"], flow, body.get("name"))
        await _audit(user, "rename", flow)
        return web.json_response({"note": "Renamed."})
    except Exception as ex:
        return _fail(ex)


async def api_runs(request: web.Request) -> web.Response:
    user = await _person(request)
    try:
        return web.json_response({"runs": await runs(user["oid"], request.match_info["flow"])})
    except Exception as ex:
        return _fail(ex)


async def api_disconnect(request: web.Request) -> web.Response:
    import connectors
    user = await _person(request)
    await connectors.forget(user["oid"], CONNECTOR)
    for key in [k for k in _tokens if k[0] == user["oid"]]:
        _tokens.pop(key, None)
    return web.json_response({"ok": True})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/auth/powerautomate", connect)
    app.router.add_get("/automations/consent", consent)
    app.router.add_get("/api/web/powerautomate", api_info)
    app.router.add_get("/api/web/powerautomate/flows", api_flows)
    app.router.add_post("/api/web/powerautomate/create", api_create)
    app.router.add_get("/api/web/powerautomate/flows/{flow}/runs", api_runs)
    app.router.add_post("/api/web/powerautomate/flows/{flow}/{op:on|off|run}", api_action)
    app.router.add_patch("/api/web/powerautomate/flows/{flow}", api_change)
    app.router.add_delete("/api/web/powerautomate/flows/{flow}", api_change)
    app.router.add_post("/api/web/powerautomate/disconnect", api_disconnect)
