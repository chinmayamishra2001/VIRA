"""Publish a dashboard to the person's own Power BI workspace: the "Publish to Power BI" button under a dashboard.

1. The person connects their work account to Power BI once (/auth/powerbi, in a new tab): delegated sign-in, so Power BI
   decides what they may do. The refresh token is kept encrypted (connectors.py, connection "powerbi"), like SharePoint's.
2. VIRA lists the workspaces where they are Admin, Member or Contributor (Fabric: GET /workspaces?roles=...); they choose one.
3. VIRA creates the semantic model (TMDL) and the report (PBIR) there from dashboard_pbip.files() with the Fabric item APIs,
   loads the data (Power BI refresh; the records are inside the model, so no gateway or credentials), and replies with a
   link that opens the report in the browser, Teams or the Power BI app. Publishing the same dashboard to the same workspace
   again updates it in place.

Needs, on VIRA's app registration (Microsoft Entra): the delegated Power BI Service permissions Workspace.Read.All,
Item.ReadWrite.All and Dataset.ReadWrite.All, with admin consent, and the redirect URI <public url>/auth/callback (already
there for sign-in). Publishing needs a Power BI licence that allows it (usually Pro or Premium Per User) and a workspace
role of Contributor or above; Power BI says so when either is missing, and VIRA passes that on. POWERBI_PUBLISH=off hides
the button.
"""
import asyncio
import base64
import os
import re
import secrets
import time
import uuid
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

import web_auth

FABRIC = "https://api.fabric.microsoft.com/v1"
POWERBI = "https://api.powerbi.com/v1.0/myorg"
RESOURCE_PBI = "https://analysis.windows.net/powerbi/api"
RESOURCE_FABRIC = "https://api.fabric.microsoft.com"
SCOPES = os.getenv("POWERBI_SCOPES") or ("openid profile offline_access " + " ".join(
    f"{RESOURCE_PBI}/{s}" for s in ("Workspace.Read.All", "Item.ReadWrite.All", "Dataset.ReadWrite.All")))
CONNECTOR = "powerbi"
PUBLISH, CHOOSE = "dashboard_publish", "dashboard_publish_to"
ACTIONS = (PUBLISH, CHOOSE)
ROLES = "Admin,Member,Contributor"
KEEP_SECONDS, KEEP_MOST = 3 * 3600, 30
REFRESH_WAIT = 300                    # seconds to wait for Power BI to load the data
SIGN_IN_AGAIN = web_auth.SIGN_IN_AGAIN

_ready = {}                           # key -> a dashboard that can be published (see offer)
_tokens = {}                          # (person, resource) -> (access token, expires)
_locks = {}


class PublishError(Exception):
    """Something the person should be told, as it is."""


class NotConnected(Exception):
    pass


def enabled() -> bool:
    return os.getenv("POWERBI_PUBLISH", "on").strip().lower() not in ("0", "off", "false", "no")


# ---------------------------------------------------------------- dashboards waiting to be published

def offer(user, data, plan) -> str:
    """Remembers a dashboard for its "Publish to Power BI" button; the card only holds the key."""
    now = time.time()
    for key in [k for k, v in _ready.items() if now - v["at"] > KEEP_SECONDS]:
        _ready.pop(key, None)
    while len(_ready) >= KEEP_MOST:
        _ready.pop(next(iter(_ready)))
    key = secrets.token_urlsafe(12)
    _ready[key] = {"owner": user["object_id"], "data": data, "plan": plan, "title": plan.get("title") or "Dashboard", "at": now,
                   "published": {}}
    return key


def _card(body, actions=()) -> dict:
    return {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": body, "actions": list(actions)}


def _address(path, on_web) -> str:
    return path if on_web else web_auth.public_url() + path


# ---------------------------------------------------------------- signing in to Power BI

async def _token(oid, resource) -> str:
    """An access token for Power BI (resource RESOURCE_PBI) or Fabric (RESOURCE_FABRIC) acting as this person. NotConnected
    when they haven't connected, or Microsoft ended the connection."""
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
            print(f"[Power BI] Renewing the connection failed: {reason}")
            if tokens.get("error") in SIGN_IN_AGAIN:
                try:
                    await connectors.forget(oid, CONNECTOR)
                except Exception as ex:
                    print(f"[Power BI] Couldn't delete the ended connection: {type(ex).__name__}: {ex}")
                raise NotConnected()
            raise PublishError("Microsoft didn't let VIRA reach Power BI just now. Please try again in a moment.")
        if tokens.get("refresh_token") and tokens["refresh_token"] != refresh:
            await connectors.keep(oid, CONNECTOR, tokens["refresh_token"])
        _tokens[(oid, resource)] = (tokens["access_token"], time.time() + int(tokens.get("expires_in", 3600)) - 120)
        return tokens["access_token"]


async def connect(request: web.Request) -> web.Response:
    """/auth/powerbi: the person connects their work account to Power BI (opened in a new tab from the card)."""
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    nonce = secrets.token_urlsafe(16)
    state = web_auth.sign({"next": web_auth.safe_next(request.query.get("next") or "/app"), "nonce": nonce, "purpose": "powerbi",
                           "oid": user["oid"], "exp": int(time.time()) + 600})
    query = {"client_id": web_auth.APP_ID, "response_type": "code", "redirect_uri": f"{web_auth.public_url()}/auth/callback",
             "response_mode": "query", "scope": SCOPES, "state": state, "nonce": nonce}
    if user.get("email"):
        query["login_hint"] = user["email"]
    raise web.HTTPFound(f"https://login.microsoftonline.com/{web_auth.TENANT_ID or 'organizations'}/oauth2/v2.0/authorize?{urlencode(query)}")


async def callback(request: web.Request, state: dict) -> web.Response:
    """Back from Microsoft (web_auth.callback sends purpose "powerbi" here): keep the connection."""
    import jwt
    import connectors
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{web_auth.TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": web_auth.APP_ID, "client_secret": web_auth.APP_SECRET, "grant_type": "authorization_code",
                                       "code": request.query["code"], "redirect_uri": f"{web_auth.public_url()}/auth/callback",
                                       "scope": SCOPES}) as resp:
                tokens = await resp.json()
        claims = jwt.decode(tokens["id_token"], options={"verify_signature": False})      # straight from Microsoft over TLS
        if claims.get("aud") != web_auth.APP_ID or claims.get("nonce") != state.get("nonce"):
            raise ValueError("token is not for this sign-in")
        oid = (claims.get("oid") or "").lower()
        if oid != (state.get("oid") or "").lower():
            return web_auth._page(request, "Please connect Power BI with the same work account you use for VIRA.", state["next"], 403)
        if not tokens.get("refresh_token"):
            raise ValueError("Microsoft gave no refresh token")
        await connectors.keep(oid, CONNECTOR, tokens["refresh_token"], claims.get("preferred_username") or claims.get("email") or "your account")
        _tokens.pop((oid, RESOURCE_PBI), None)
        _tokens.pop((oid, RESOURCE_FABRIC), None)
        print(f"[Power BI] Connected for {claims.get('preferred_username')}")
    except Exception as ex:
        print(f"[Power BI] Connecting failed: {type(ex).__name__}: {ex}")
        return web_auth._page(request, "Connecting to Power BI failed. Please try again.", state.get("next", "/app"), 400)
    return web_auth._page(request, "Power BI is connected. Go back to VIRA and press Publish to Power BI again.", state["next"])


# ---------------------------------------------------------------- the Fabric and Power BI APIs

async def _api(http, oid, method, url, json_body=None):
    """(status, headers, body). Fabric URLs use a Fabric token, Power BI URLs a Power BI one."""
    resource = RESOURCE_FABRIC if url.startswith(FABRIC) else RESOURCE_PBI
    for attempt in range(2):
        token = await _token(oid, resource)
        async with http.request(method, url, json=json_body, headers={"Authorization": f"Bearer {token}"}) as resp:
            body = await resp.json(content_type=None) if resp.content_length != 0 else None
            if resp.status == 401 and attempt == 0:
                _tokens.pop(((oid or "").lower(), resource), None)          # ended early: once more with a new token
                continue
            if resp.status == 429 and attempt == 0:
                await asyncio.sleep(min(30, int(resp.headers.get("Retry-After") or 5)))
                continue
            return resp.status, resp.headers, body
    return resp.status, resp.headers, body


def _problem(status, body, doing) -> PublishError:
    """What Power BI said, as something the person can act on."""
    error = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else body if isinstance(body, dict) else {}
    code = str(error.get("errorCode") or error.get("code") or "")
    message = str(error.get("message") or "")[:200]
    print(f"[Power BI] {doing} failed: HTTP {status} {code} {message}")
    if status in (401, 403) or code in ("Unauthorized", "InsufficientPrivileges", "PowerBINotAuthorizedException"):
        return PublishError("Power BI didn't allow that. To publish you need a role of Contributor or higher in the workspace, and a "
                            "Power BI licence that allows publishing (usually Pro). Your Power BI administrator can help.")
    if status == 404:
        return PublishError("That workspace is no longer available to you. Please choose another one.")
    return PublishError(f"Power BI couldn't finish {doing.lower()} ({code or 'HTTP ' + str(status)}). Please try again in a moment.")


async def _finish(http, oid, status, headers, body, doing):
    """The result of a call that may run on in the background (202: poll the operation, then read its result)."""
    if status in (200, 201):
        return body
    if status != 202:
        raise _problem(status, body, doing)
    location = headers.get("Location")
    deadline = time.time() + 600
    while time.time() < deadline:
        await asyncio.sleep(min(10, max(1, int(headers.get("Retry-After") or 3))))
        status, headers, state = await _api(http, oid, "GET", location)
        if status != 200:
            raise _problem(status, state, doing)
        if state.get("status") == "Succeeded":
            status, _, result = await _api(http, oid, "GET", location.rstrip("/") + "/result")
            return result if status == 200 else {}
        if state.get("status") == "Failed":
            raise _problem(400, state, doing)
    raise PublishError(f"Power BI is taking a long time {doing.lower()}. Please check the workspace in a few minutes.")


async def workspaces(oid) -> list:
    """[{"id", "name", "personal"}] where the person may publish, My workspace first, then by name."""
    out, url = [], f"{FABRIC}/workspaces?roles={ROLES}"
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=30)) as http:
        while url:
            status, _, body = await _api(http, oid, "GET", url)
            if status != 200:
                raise _problem(status, body, "Listing your workspaces")
            out += [{"id": w["id"], "name": w.get("displayName") or "Workspace", "personal": w.get("type") == "Personal"}
                    for w in body.get("value", []) if w.get("type") in ("Workspace", "Personal")]
            url = body.get("continuationUri")
    return sorted(out, key=lambda w: (not w["personal"], w["name"].lower()))


def _parts(files, prefix) -> list:
    """A project folder's files as definition parts (base64, CRLF line ends like Power BI Desktop's)."""
    return [{"path": path[len(prefix):], "payload": base64.b64encode(text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")).decode(),
             "payloadType": "InlineBase64"} for path, text in files.items() if path.startswith(prefix)]


async def _create(http, oid, ws, kind, name, parts, doing):
    """Creates the item; if the name is taken, a dated name ("Sales (17 Dec 11:20)")."""
    for attempt in range(3):
        status, headers, body = await _api(http, oid, "POST", f"{FABRIC}/workspaces/{ws}/{kind}",
                                           {"displayName": name, "definition": {"parts": parts}})
        code = str(((body or {}).get("errorCode") if isinstance(body, dict) else "") or "")
        if code == "ItemDisplayNameAlreadyInUse" and attempt < 2:
            name = f"{name.split(' (')[0]} ({time.strftime('%d %b %H:%M')}{'' if attempt == 0 else ' ' + uuid.uuid4().hex[:4]})"
            continue
        result = await _finish(http, oid, status, headers, body, doing)
        if not (result or {}).get("id"):
            raise PublishError(f"Power BI didn't say what it created while {doing.lower()}. Please check the workspace.")
        return result["id"]


async def _update(http, oid, ws, kind, item, parts, doing) -> bool:
    """Replaces an item published earlier; False when it's gone (deleted in Power BI), so a new one is made."""
    status, headers, body = await _api(http, oid, "POST", f"{FABRIC}/workspaces/{ws}/{kind}/{item}/updateDefinition",
                                       {"definition": {"parts": parts}})
    if status == 404:
        return False
    await _finish(http, oid, status, headers, body, doing)
    return True


async def _load(http, oid, ws, model):
    """Has Power BI load the records into the model, and waits until it has (the report shows nothing until then)."""
    status, headers, body = await _api(http, oid, "POST", f"{POWERBI}/groups/{ws}/datasets/{model}/refreshes", {"notifyOption": "NoNotification"})
    if status not in (200, 202):
        raise _problem(status, body, "Loading the data")
    deadline = time.time() + REFRESH_WAIT
    while time.time() < deadline:
        await asyncio.sleep(4)
        status, _, body = await _api(http, oid, "GET", f"{POWERBI}/groups/{ws}/datasets/{model}/refreshes?$top=1")
        last = ((body or {}).get("value") or [{}])[0] if status == 200 else {}
        if last.get("status") == "Completed":
            return
        if last.get("status") in ("Failed", "Disabled"):
            print(f"[Power BI] Loading the data failed: {str(last.get('serviceExceptionJson'))[:300]}")
            raise PublishError("Power BI couldn't load the data into the report. Please try again, or try a smaller part of the data.")
    print("[Power BI] Still loading the data; the report will fill in when it's done")


async def publish(oid, entry, workspace, status=None) -> str:
    """Publishes (or updates) the dashboard in the workspace; the link to the report."""
    import dashboard_pbip
    stem, files = await asyncio.to_thread(dashboard_pbip.files, entry["data"], entry["plan"], entry["title"])
    model_parts = _parts(files, f"{stem}.SemanticModel/")
    report_parts = [p for p in _parts(files, f"{stem}.Report/") if p["path"] != "definition.pbir"]
    earlier = entry["published"].get(workspace["id"])
    ws = workspace["id"]
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=web_auth._tls()), timeout=aiohttp.ClientTimeout(total=120)) as http:
        if status:
            await status(f"Publishing {entry['title']} to {workspace['name']}.")
        model = earlier and earlier[0]
        if not (model and await _update(http, oid, ws, "semanticModels", model, model_parts, "Updating the data model")):
            model = await _create(http, oid, ws, "semanticModels", entry["title"], model_parts, "Creating the data model")
        if status:
            await status("Loading the data in Power BI.")
        await _load(http, oid, ws, model)
        pbir = {"$schema": dashboard_pbip.SCHEMA + dashboard_pbip.REPORT_SCHEMAS["pbir"] + "/schema.json", "version": "4.0",
                "datasetReference": {"byConnection": {"connectionString": f"semanticmodelid={model}"}}}
        report_parts.append({"path": "definition.pbir", "payload": base64.b64encode(dashboard_pbip._dump(pbir).encode("utf-8")).decode(),
                             "payloadType": "InlineBase64"})
        if status:
            await status("Creating the report.")
        report = earlier and earlier[1]
        if not (report and await _update(http, oid, ws, "reports", report, report_parts, "Updating the report")):
            report = await _create(http, oid, ws, "reports", entry["title"], report_parts, "Creating the report")
    entry["published"][ws] = (model, report)
    return f"https://app.powerbi.com/groups/{'me' if workspace['personal'] else ws}/reports/{report}"


# ---------------------------------------------------------------- the buttons

async def handle(context, value) -> bool:
    """"Publish to Power BI" (choose a workspace) and the card's "Publish"."""
    import background
    activity = context.activity
    owner = (getattr(getattr(activity, "from_property", None), "aad_object_id", None) or "").lower()
    entry = _ready.get(str(value.get("key") or ""))
    on_web = getattr(activity, "channel_id", None) == "webchat"
    if not entry or entry["owner"].lower() != owner or time.time() - entry["at"] > KEEP_SECONDS:
        await context.send_activity("That dashboard is no longer available to publish. Please create it again.")
        return True
    if value.get("action") == PUBLISH:
        try:
            found = await workspaces(owner)
        except NotConnected:
            await _send_card(context, _card(
                [{"type": "TextBlock", "text": "Connect Power BI once", "weight": "Bolder", "size": "Medium", "wrap": True},
                 {"type": "TextBlock", "wrap": True, "isSubtle": True, "spacing": "Small",
                  "text": "Sign in with your work account so VIRA can publish to your Power BI workspaces. VIRA can only use the "
                          "workspaces Power BI lets you publish to. Then press Publish to Power BI again."}],
                [{"type": "Action.OpenUrl", "title": "Connect Power BI", "url": _address("/auth/powerbi?next=/app", on_web)}]))
            return True
        except PublishError as ex:
            await context.send_activity(str(ex))
            return True
        if not found:
            await context.send_activity("Power BI has no workspace where you can publish. Ask a workspace admin to give you the "
                                        "Contributor role, or check that you have a Power BI licence that allows publishing.")
            return True
        entry["workspaces"] = {w["id"]: w for w in found}
        choices = [{"title": ("My workspace" if w["personal"] else w["name"]), "value": w["id"]} for w in found]
        await _send_card(context, _card(
            [{"type": "TextBlock", "text": "Publish to Power BI", "weight": "Bolder", "size": "Medium", "wrap": True},
             {"type": "TextBlock", "wrap": True, "isSubtle": True, "spacing": "Small",
              "text": f"Choose where to put **{entry['title']}**. These are the workspaces Power BI lets you publish to."},
             {"type": "Input.ChoiceSet", "id": "keepWorkspace", "label": "Workspace", "style": "filtered" if len(choices) > 5 else "compact",
              "placeholder": "Choose a workspace", "choices": choices, "value": choices[0]["value"]}],
            [{"type": "Action.Submit", "title": "Publish", "style": "positive", "data": {"action": CHOOSE, "key": value["key"]}}]))
        return True
    workspace = (entry.get("workspaces") or {}).get(str(value.get("keepWorkspace") or ""))
    if not workspace:
        await context.send_activity("Please choose a workspace from the list, then press Publish.")
        return True

    async def work(chat):
        try:
            url = await publish(owner, entry, workspace, lambda text: background.status(chat, text))
        except NotConnected:
            await chat.send_activity("Your Power BI connection has ended. Press Publish to Power BI again to reconnect.")
            return
        except PublishError as ex:
            await chat.send_activity(str(ex))
            return
        except (aiohttp.ClientError, asyncio.TimeoutError) as ex:
            print(f"[Power BI] {type(ex).__name__}: {ex}")
            await chat.send_activity("VIRA couldn't reach Power BI just now. Please try again in a moment.")
            return
        where = "My workspace" if workspace["personal"] else workspace["name"]
        await _send_card(chat, _card(
            [{"type": "TextBlock", "wrap": True, "text": f"Published **{entry['title']}** to **{where}** in Power BI."},
             {"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small", "spacing": "Small",
              "text": "It holds the records behind the charts: people who can open that workspace can see them."}],
            [{"type": "Action.OpenUrl", "title": "Open in Power BI", "url": url}]))
    await background.run(context, work, "Power BI publish")
    return True


async def _send_card(chat, card):
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment
    await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)]))


def add_routes(app: web.Application) -> None:
    app.router.add_get("/auth/powerbi", connect)
