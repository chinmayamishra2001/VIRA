"""Each person's own accounts for VIRA plugins.

A plugin's connection can need each person to sign in to their own account (OAuth 2.0 with PKCE):
- an MCP server that signs people in ("signin": "user"): VIRA follows the MCP authorization spec (protected resource
  metadata, authorization server metadata, dynamic client registration, or the administrator's own OAuth client), and
  sends the person's token to the server;
- a built-in connection, for services that have no MCP server: Google (Gmail) and LinkedIn. The administrator registers
  an OAuth app with the provider and enters its client ID and secret in the plugin.

The person connects on the Plugins page (/plugins/{id}/connect, in a pop-up). Tokens are stored encrypted per person
(dbo.VIRAPluginAccounts), refreshed when they expire, and only used when that person asks VIRA something. Disconnecting
deletes them (and revokes them at Google).
"""
import asyncio
import base64
import hashlib
import html as htmllib
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import urlencode, urlsplit, quote

import aiohttp
from aiohttp import web

import web_auth
import plugins_module as pm
from bounded_cache import BoundedDict

CALLBACK = "/plugins/oauth/callback"
PENDING_SECONDS = 600
HTTP_TIMEOUT = 20
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
GRAPH = "https://graph.microsoft.com/v1.0"
ENTRA = "login.microsoftonline.com"          # Microsoft Entra ID: the Microsoft 365 and Power BI MCP servers sign people in here

_ready = False
_pending = BoundedDict(1000)                       # state -> what the sign-in needs when the person comes back

PROVIDERS = {
    "google": {"label": "Google (Gmail)", "short": "Google",
               "authorize": "https://accounts.google.com/o/oauth2/v2/auth", "token": "https://oauth2.googleapis.com/token",
               "userinfo": "https://openidconnect.googleapis.com/v1/userinfo", "revoke": "https://oauth2.googleapis.com/revoke",
               "base_scopes": ["openid", "email", "profile"], "pkce": True,
               "extra": {"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
               "setup": "In the Google Cloud console: enable the Gmail API; under APIs & Services > OAuth consent screen add the "
                        "Gmail scopes; then Credentials > Create credentials > OAuth client ID > Web application, and add the "
                        "redirect URI below. Gmail read access is a restricted scope: for accounts outside your Google "
                        "Workspace, Google must verify the app before people other than test users can connect."},
    "microsoft": {"label": "Microsoft Outlook", "short": "Outlook",
                  "authorize": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                  "token": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                  "userinfo": None, "revoke": None,
                  "base_scopes": ["openid", "profile", "email", "offline_access", "User.Read"], "pkce": True,
                  "extra": {"prompt": "select_account"},
                  "setup": "In the Microsoft Entra admin center: App registrations > New registration (or use VIRA's own app). "
                           "Supported account types: 'Accounts in any organizational directory and personal Microsoft accounts' "
                           "so people can connect Outlook.com and work mailboxes. Add a Web redirect URI (below), create a client "
                           "secret, and under API permissions add the delegated Microsoft Graph permissions User.Read, Mail.Read, "
                           "Calendars.Read and Mail.Send. Other organisations' admins may have to consent before their people can connect."},
    "linkedin": {"label": "LinkedIn", "short": "LinkedIn",
                 "authorize": "https://www.linkedin.com/oauth/v2/authorization", "token": "https://www.linkedin.com/oauth/v2/accessToken",
                 "userinfo": "https://api.linkedin.com/v2/userinfo", "revoke": None,
                 "base_scopes": ["openid", "profile", "email"], "pkce": False, "extra": {},
                 "setup": "In LinkedIn Developers: create an app, add the products 'Sign In with LinkedIn using OpenID Connect' "
                          "and 'Share on LinkedIn', and add the redirect URI below under Auth. LinkedIn only shares a person's "
                          "name, email and photo with apps, and lets them post; it doesn't give apps their feed, messages or "
                          "connections."},
}

BUILTIN_TOOLS = {
    "google": [
        {"name": "gmail_overview", "title": "Inbox overview", "read_only": True, "scopes": [GMAIL_READ],
         "description": "The user's Gmail address, how many unread emails they have, and the latest unread ones.",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "gmail_search", "title": "Search Gmail", "read_only": True, "scopes": [GMAIL_READ],
         "description": "Search the user's Gmail with Gmail search syntax, e.g. 'is:unread', 'from:amazon newer_than:7d', "
                        "'subject:invoice has:attachment'. Empty query: the latest emails.",
         "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "Gmail search"},
                                                           "max": {"type": "integer", "description": "1-20, default 10"}}}},
        {"name": "gmail_read", "title": "Read an email", "read_only": True, "scopes": [GMAIL_READ],
         "description": "Read one email by its id (from gmail_search or gmail_overview): sender, recipients, date, subject, text, attachment names.",
         "input_schema": {"type": "object", "properties": {"id": {"type": "string", "description": "The email's id"}}, "required": ["id"]}},
        {"name": "gmail_send", "title": "Send an email", "read_only": False, "scopes": [GMAIL_SEND],
         "description": "Send an email from the user's Gmail. To reply, use the original subject with 'Re: ' and quote it if useful.",
         "input_schema": {"type": "object", "properties": {"to": {"type": "string", "description": "Email address(es), comma separated"},
                                                           "cc": {"type": "string", "description": "Optional"},
                                                           "subject": {"type": "string"}, "body": {"type": "string", "description": "Plain text"}},
                          "required": ["to", "subject", "body"]}},
    ],
    "microsoft": [
        {"name": "outlook_overview", "title": "Inbox overview", "read_only": True, "scopes": ["Mail.Read"],
         "description": "The connected Outlook account, its unread count, and the latest unread emails.",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "outlook_search", "title": "Search Outlook", "read_only": True, "scopes": ["Mail.Read"],
         "description": "Search the connected Outlook mailbox (words, a sender's name or address, a subject). Empty query: the latest emails in the inbox.",
         "input_schema": {"type": "object", "properties": {"query": {"type": "string", "description": "What to look for"},
                                                           "max": {"type": "integer", "description": "1-20, default 10"}}}},
        {"name": "outlook_read", "title": "Read an email", "read_only": True, "scopes": ["Mail.Read"],
         "description": "Read one email by its id (from outlook_search or outlook_overview): sender, recipients, date, subject, text, attachment names.",
         "input_schema": {"type": "object", "properties": {"id": {"type": "string", "description": "The email's id"}}, "required": ["id"]}},
        {"name": "outlook_calendar", "title": "Upcoming events", "read_only": True, "scopes": ["Calendars.Read"],
         "description": "The connected account's calendar events from now for the next few days (times in UTC).",
         "input_schema": {"type": "object", "properties": {"days": {"type": "integer", "description": "1-14, default 7"}}}},
        {"name": "outlook_send", "title": "Send an email", "read_only": False, "scopes": ["Mail.Send"],
         "description": "Send an email from the connected Outlook account. To reply, use the original subject with 'Re: '.",
         "input_schema": {"type": "object", "properties": {"to": {"type": "string", "description": "Email address(es), comma separated"},
                                                           "cc": {"type": "string", "description": "Optional"},
                                                           "subject": {"type": "string"}, "body": {"type": "string", "description": "Plain text"}},
                          "required": ["to", "subject", "body"]}},
    ],
    "linkedin": [
        {"name": "linkedin_profile", "title": "Your LinkedIn profile", "read_only": True, "scopes": [],
         "description": "The user's LinkedIn name, email, photo and language (the details LinkedIn shares with apps).",
         "input_schema": {"type": "object", "properties": {}}},
        {"name": "linkedin_post", "title": "Post on LinkedIn", "read_only": False, "scopes": ["w_member_social"],
         "description": "Publish a text post on the user's LinkedIn.",
         "input_schema": {"type": "object", "properties": {"text": {"type": "string", "description": "The post"},
                                                           "visibility": {"type": "string", "description": "PUBLIC (default) or CONNECTIONS"}},
                          "required": ["text"]}},
    ],
}


class NeedsAccount(Exception):
    """The person hasn't connected their account (or it has to be connected again)."""


# ---------------------------------------------------------------- storage

def ensure() -> None:
    global _ready
    if _ready:
        return
    pm._db("""
IF OBJECT_ID('dbo.VIRAPluginAccounts') IS NULL
CREATE TABLE dbo.VIRAPluginAccounts (
    PluginId INT NOT NULL,
    UserOid NVARCHAR(64) NOT NULL,
    AccountName NVARCHAR(200) NULL,
    AccountEmail NVARCHAR(320) NULL,
    AccountSub NVARCHAR(200) NULL,                -- the person's id at the provider
    Picture NVARCHAR(600) NULL,
    AccessToken NVARCHAR(MAX) NULL,               -- encrypted
    RefreshToken NVARCHAR(MAX) NULL,              -- encrypted
    ExpiresAt DATETIME2 NULL,
    Scope NVARCHAR(2000) NULL,
    ConnectedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginAccounts_At DEFAULT SYSUTCDATETIME(),
    UpdatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginAccounts_Up DEFAULT SYSUTCDATETIME(),
    CONSTRAINT PK_VIRAPluginAccounts PRIMARY KEY (PluginId, UserOid));
IF OBJECT_ID('dbo.VIRAPluginOAuthClients') IS NULL
CREATE TABLE dbo.VIRAPluginOAuthClients (
    PluginId INT NOT NULL PRIMARY KEY,
    ClientKey NVARCHAR(128) NOT NULL,             -- which server and redirect the registration is for
    Metadata NVARCHAR(MAX) NULL,                  -- the authorization server's metadata
    ClientId NVARCHAR(400) NOT NULL,
    ClientSecret NVARCHAR(MAX) NULL,              -- encrypted
    CreatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginOAuthClients_At DEFAULT SYSUTCDATETIME());""")
    _ready = True


def accounts_for(oid: str) -> dict:
    """{plugin id: {"name", "email", "picture"}} for one person (called inside a database thread)."""
    ensure()
    rows = pm._db("SELECT PluginId, AccountName, AccountEmail, Picture FROM dbo.VIRAPluginAccounts WHERE UserOid = ?", (oid,), fetch=True)
    return {r["PluginId"]: {"name": r["AccountName"] or "", "email": r["AccountEmail"] or "", "picture": r["Picture"] or ""} for r in rows}


def forget_plugin(pid: int) -> None:
    """The plugin's connection changed or it was deleted: everyone connects again (database thread)."""
    ensure()
    pm._db("DELETE FROM dbo.VIRAPluginAccounts WHERE PluginId = ?", (pid,))
    pm._db("DELETE FROM dbo.VIRAPluginOAuthClients WHERE PluginId = ?", (pid,))


def needs_account(connector: dict) -> bool:
    return bool(connector) and (connector.get("type") == "builtin" or connector.get("signin") == "user")


def redirect_uri() -> str:
    return web_auth.public_url() + CALLBACK


def builtin_tools(provider: str) -> list:
    return [{k: v for k, v in t.items() if k != "scopes"} for t in BUILTIN_TOOLS.get(provider, [])]


def admin_info() -> dict:
    return {"redirect_uri": redirect_uri(),
            "builtin": {k: {"label": v["label"], "setup": v["setup"], "tools": builtin_tools(k)} for k, v in PROVIDERS.items()}}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- HTTP helpers

def _is_https(url: str) -> bool:
    return urlsplit(url or "").scheme == "https"


def _https_public(url: str) -> bool:
    parts = urlsplit(url or "")
    return parts.scheme == "https" and bool(parts.hostname) and pm._public_host(parts.hostname)


async def _http():
    from net_tls import tls_context
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT))


async def _call(http, method: str, url: str, *, check=True, **kw):
    """(status, json or text, headers). Server-side calls only go to public https addresses."""
    if check and not await asyncio.to_thread(_https_public, url):
        raise ValueError("VIRA can only sign in through public https addresses.")
    async with http.request(method, url, allow_redirects=False, **kw) as resp:
        raw = await resp.content.read(2_000_000)
        text = raw.decode("utf-8", "replace")
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = text
        return resp.status, data, resp.headers


# ---------------------------------------------------------------- MCP sign-in discovery (MCP authorization spec)

def _well_known(base: str, name: str) -> list:
    p = urlsplit(base)
    origin, path = f"{p.scheme}://{p.netloc}", p.path.rstrip("/")
    # RFC 8414 puts .well-known before the path; OpenID Connect (Microsoft Entra) puts it after
    return ([f"{origin}/.well-known/{name}{path}", f"{origin}{path}/.well-known/{name}"] if path else []) + [f"{origin}/.well-known/{name}"]


def _entra_tenant(issuer: str) -> str:
    """Microsoft servers name Entra's shared /organizations (or /common) endpoint, which an app registered for one tenant
    can't use: sign people in on VIRA's own tenant instead (MICROSOFT_APP_TENANT_ID)."""
    p = urlsplit(issuer)
    if p.hostname != ENTRA or not web_auth.TENANT_ID:
        return issuer
    return f"{p.scheme}://{p.netloc}" + re.sub(r"^/(common|organizations)(?=/|$)", "/" + web_auth.TENANT_ID, p.path)


def _id_token_profile(tokens: dict) -> dict:
    """Name and email from the ID token, which came straight from the token endpoint (shown only, never trusted for access)."""
    try:
        part = str(tokens.get("id_token") or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return {"sub": claims.get("oid") or claims.get("sub"), "name": claims.get("name"),
            "email": claims.get("email") or claims.get("preferred_username")} if isinstance(claims, dict) else {}


async def _mcp_auth(http, url: str) -> dict:
    """The authorization server metadata for an MCP server, and the scopes it asks for."""
    if not await asyncio.to_thread(_https_public, url):
        raise ValueError("VIRA can only connect to MCP servers on the internet.")
    prm_urls = []
    try:                                                    # an unauthenticated request says where the metadata is
        async with http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                        "params": {"protocolVersion": pm.MCP_VERSION, "capabilities": {}, "clientInfo": {"name": "VIRA", "version": "1.0"}}},
                             headers={"Accept": "application/json, text/event-stream"}, allow_redirects=False) as resp:
            found = re.search(r'resource_metadata="([^"]+)"', resp.headers.get("WWW-Authenticate", ""))
            if found:
                prm_urls.append(found.group(1))
    except aiohttp.ClientError:
        pass
    prm = None
    for candidate in prm_urls + _well_known(url, "oauth-protected-resource"):
        try:
            status, data, _ = await _call(http, "GET", candidate)
        except (ValueError, aiohttp.ClientError):
            continue
        if status == 200 and isinstance(data, dict) and data.get("authorization_servers"):
            prm = data
            break
    issuer = prm["authorization_servers"][0] if prm else "{0.scheme}://{0.netloc}".format(urlsplit(url))   # older servers: the server itself
    issuer = _entra_tenant(issuer)
    meta = None
    for candidate in _well_known(issuer, "oauth-authorization-server") + _well_known(issuer, "openid-configuration"):
        try:
            status, data, _ = await _call(http, "GET", candidate)
        except (ValueError, aiohttp.ClientError):
            continue
        if status == 200 and isinstance(data, dict) and data.get("authorization_endpoint") and data.get("token_endpoint"):
            meta = data
            break
    if not meta:
        raise ValueError("The MCP server doesn't say how people sign in to it. Use a shared token instead.")
    for key in ("authorization_endpoint", "token_endpoint"):
        if not _is_https(meta[key]):
            raise ValueError("The MCP server's sign-in addresses must use https.")
    return {"meta": meta, "scopes": (prm or {}).get("scopes_supported") or [], "resource": (prm or {}).get("resource") or url}


async def _mcp_client(http, pid: int, connector: dict, row: dict, auth: dict) -> dict:
    """The OAuth client VIRA uses with this MCP server: the administrator's, or one registered automatically."""
    if connector.get("oauth_client_id"):
        return {"id": connector["oauth_client_id"], "secret": pm._decrypt(row.get("ConnectorSecret") or "")}
    if urlsplit(auth["meta"]["authorization_endpoint"]).hostname == ENTRA and web_auth.APP_ID and web_auth.APP_SECRET:
        return {"id": web_auth.APP_ID, "secret": web_auth.APP_SECRET}     # Microsoft servers: VIRA's own app registration
    key = hashlib.sha256(f"{auth['meta'].get('issuer')}|{redirect_uri()}|{connector['url']}".encode()).hexdigest()
    saved = await asyncio.to_thread(pm._db, "SELECT ClientKey, ClientId, ClientSecret FROM dbo.VIRAPluginOAuthClients WHERE PluginId = ?", (pid,), True)
    if saved and saved[0]["ClientKey"] == key:
        return {"id": saved[0]["ClientId"], "secret": pm._decrypt(saved[0]["ClientSecret"] or "")}
    endpoint = auth["meta"].get("registration_endpoint")
    if not endpoint:
        raise ValueError("The MCP server doesn't let VIRA register automatically. Ask the administrator to enter an OAuth client ID for this plugin.")
    status, data, _ = await _call(http, "POST", endpoint, json={
        "client_name": "VIRA", "redirect_uris": [redirect_uri()], "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})
    if status not in (200, 201) or not isinstance(data, dict) or not data.get("client_id"):
        raise ValueError("The MCP server refused VIRA's registration.")
    client = {"id": data["client_id"], "secret": data.get("client_secret") or ""}

    def store():
        pm._db("DELETE FROM dbo.VIRAPluginOAuthClients WHERE PluginId = ?", (pid,))
        pm._db("INSERT INTO dbo.VIRAPluginOAuthClients (PluginId, ClientKey, Metadata, ClientId, ClientSecret) VALUES (?, ?, ?, ?, ?)",
               (pid, key, json.dumps(auth["meta"])[:100000], client["id"], pm._encrypt(client["secret"]) if client["secret"] else None))
    await asyncio.to_thread(store)
    return client


async def _plan(http, row: dict) -> dict:
    """Everything needed to send a person to sign in, and to swap the code for tokens."""
    connector = json.loads(row.get("Connector") or "null") or {}
    pid = row["PluginId"]
    if connector.get("type") == "builtin":
        prov = PROVIDERS[connector["provider"]]
        enabled = set(connector.get("enabled_tools") or [])
        scopes = list(prov["base_scopes"])
        for tool in BUILTIN_TOOLS[connector["provider"]]:
            if tool["name"] in enabled:
                scopes += [s for s in tool["scopes"] if s not in scopes]
        return {"authorize": prov["authorize"], "token": prov["token"], "client_id": connector.get("client_id") or "",
                "client_secret": pm._decrypt(row.get("ConnectorSecret") or ""), "scopes": scopes, "pkce": prov["pkce"],
                "extra": dict(prov["extra"]), "resource": None, "userinfo": prov["userinfo"], "auth_method": "client_secret_post"}
    if connector.get("type") == "mcp" and connector.get("signin") == "user":
        auth = await _mcp_auth(http, connector["url"])
        client = await _mcp_client(http, pid, connector, row, auth)
        methods = auth["meta"].get("token_endpoint_auth_methods_supported") or ["client_secret_post"]
        scopes = (connector.get("oauth_scopes") or "").split() or list(auth["scopes"])      # the administrator's choice, or all the server lists
        entra = urlsplit(auth["meta"]["authorization_endpoint"]).hostname == ENTRA
        if entra:      # a refresh token (offline_access) and the person's name (openid profile email); Entra v2 refuses "resource"
            scopes += [s for s in ("openid", "profile", "email", "offline_access") if s not in scopes]
        return {"authorize": auth["meta"]["authorization_endpoint"], "token": auth["meta"]["token_endpoint"], "client_id": client["id"],
                "client_secret": client["secret"], "scopes": scopes, "pkce": True, "extra": {},
                "resource": None if entra else auth["resource"], "userinfo": None if entra else auth["meta"].get("userinfo_endpoint"),
                "auth_method": "client_secret_basic" if "client_secret_post" not in methods and client["secret"] else "client_secret_post"}
    if not connector:                                       # e.g. a gallery plugin whose ready-made connection is still only in the editor
        raise ValueError("This plugin's connection isn't saved yet. Save the plugin, then connect.")
    raise ValueError("This plugin doesn't need you to connect an account.")


async def _token_request(http, plan: dict, form: dict) -> dict:
    form = {k: v for k, v in form.items() if v}
    headers = {"Accept": "application/json"}
    if plan["client_secret"] and plan["auth_method"] == "client_secret_basic":
        headers["Authorization"] = "Basic " + base64.b64encode(f"{quote(plan['client_id'])}:{quote(plan['client_secret'])}".encode()).decode()
    else:
        form["client_id"] = plan["client_id"]
        if plan["client_secret"]:
            form["client_secret"] = plan["client_secret"]
    status, data, _ = await _call(http, "POST", plan["token"], data=form, headers=headers)
    if status != 200 or not isinstance(data, dict) or not data.get("access_token"):
        detail = data.get("error_description") or data.get("error") if isinstance(data, dict) else ""
        raise ValueError(f"The sign-in didn't finish ({str(detail or status)[:200]}).")
    return data


# ---------------------------------------------------------------- connect: start, come back, disconnect

async def _plugin_for(oid: str, pid: int) -> tuple:
    state = await pm.state_for(oid)
    entry = next((p for p in state["catalog"] if p["id"] == pid), None)
    if not entry:
        raise web.HTTPNotFound()
    rows = await asyncio.to_thread(pm._db, "SELECT * FROM dbo.VIRAPlugins WHERE PluginId = ? AND Enabled = 1", (pid,), True)
    if not rows:
        raise web.HTTPNotFound()
    return entry, rows[0]


def _finish(request, slug: str, ok: bool, message: str = "", popup: bool = True):
    """Back from signing in: tell the Plugins page (pop-up) or go back to it."""
    if not popup:
        target = f"/plugins?open={quote(slug)}&" + ("connected=1" if ok else "error=" + quote(message[:200]))
        raise web.HTTPFound(target)
    payload = json.dumps({"type": "vira-plugin-account", "slug": slug, "ok": ok, "error": message})
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")   # the sign-in server's error text can't end the <script>
    body = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>VIRA</title>
<style>body{{font:15px system-ui,sans-serif;display:grid;place-items:center;height:100vh;margin:0;background:#f5f6fb;color:#14122b}}
div{{text-align:center;max-width:360px;padding:24px}}b{{display:block;font-size:18px;margin-bottom:6px}}</style></head>
<body><div><b>{"Connected" if ok else "Not connected"}</b>{htmllib.escape(message or ("You can close this window and go back to VIRA." if ok else ""))}</div>
<script>try {{ window.opener && window.opener.postMessage({payload}, location.origin); }} catch (e) {{}}
setTimeout(function () {{ window.close(); }}, {600 if ok else 4000});</script></body></html>"""
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store", "Content-Security-Policy":
                        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"})


async def connect_start(request):
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web_auth.login_redirect(request)
    oid, pid = user["oid"].lower(), int(request.match_info["id"])
    popup = request.query.get("popup") == "1"
    entry, row = await _plugin_for(oid, pid)
    try:
        async with await _http() as http:
            plan = await _plan(http, row)
    except ValueError as ex:
        return _finish(request, entry["slug"], False, str(ex), popup)
    except Exception as ex:
        print(f"[Plugins] Sign-in for {entry['slug']} couldn't start: {type(ex).__name__}: {ex}")
        return _finish(request, entry["slug"], False, "VIRA couldn't reach the sign-in page. Try again later.", popup)
    if not plan["client_id"]:
        return _finish(request, entry["slug"], False, "Your administrator hasn't finished setting up this connection yet.", popup)
    now = time.time()
    for key in [k for k, v in _pending.items() if v["exp"] < now]:
        _pending.pop(key, None)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    _pending[state] = {"oid": oid, "pid": pid, "slug": entry["slug"], "verifier": verifier, "popup": popup, "plan": plan,
                       "status": entry["status"], "exp": now + PENDING_SECONDS}
    query = {"response_type": "code", "client_id": plan["client_id"], "redirect_uri": redirect_uri(), "state": state, **plan["extra"]}
    if plan["scopes"]:
        query["scope"] = " ".join(plan["scopes"])
    if plan["pkce"]:
        query["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query["code_challenge_method"] = "S256"
    if plan["resource"]:
        query["resource"] = plan["resource"]
    joiner = "&" if "?" in plan["authorize"] else "?"
    raise web.HTTPFound(plan["authorize"] + joiner + urlencode(query))


async def connect_callback(request):
    pending = _pending.pop(request.query.get("state") or "", None)
    if not pending or pending["exp"] < time.time():
        return web.Response(text="This sign-in link has expired. Go back to VIRA and connect again.", status=400)
    user = web_auth.session(request)
    if not user or (user.get("oid") or "").lower() != pending["oid"]:
        return web.Response(text="Sign in to VIRA with the same account, then connect again.", status=403)
    slug, popup, plan = pending["slug"], pending["popup"], pending["plan"]
    if request.query.get("error"):
        message = "You cancelled the sign-in." if request.query["error"] == "access_denied" else \
            f"The sign-in didn't finish ({request.query.get('error_description') or request.query['error']})."[:300]
        return _finish(request, slug, False, message, popup)
    try:
        async with await _http() as http:
            tokens = await _token_request(http, plan, {"grant_type": "authorization_code", "code": request.query.get("code"),
                                                       "redirect_uri": redirect_uri(), "resource": plan["resource"],
                                                       "code_verifier": pending["verifier"] if plan["pkce"] else None})
            profile = _id_token_profile(tokens) if urlsplit(plan["authorize"]).hostname == ENTRA else {}
            if not profile and plan["userinfo"]:
                try:
                    status, data, _ = await _call(http, "GET", plan["userinfo"], headers={"Authorization": f"Bearer {tokens['access_token']}"})
                    profile = data if status == 200 and isinstance(data, dict) else {}
                except Exception:
                    profile = {}
            if not profile and urlsplit(plan["authorize"]).hostname == "login.microsoftonline.com":   # Microsoft: the profile from Graph
                try:
                    status, data, _ = await _call(http, "GET", f"{GRAPH}/me?$select=id,displayName,mail,userPrincipalName",
                                                  headers={"Authorization": f"Bearer {tokens['access_token']}"})
                    if status == 200 and isinstance(data, dict):
                        profile = {"sub": data.get("id"), "name": data.get("displayName"), "email": data.get("mail") or data.get("userPrincipalName")}
                except Exception:
                    profile = {}
            if not profile and urlsplit(plan["authorize"]).hostname == "github.com":   # GitHub's sign-in has no userinfo: ask its API
                try:
                    status, data, _ = await _call(http, "GET", "https://api.github.com/user", headers={
                        "Authorization": f"Bearer {tokens['access_token']}", "Accept": "application/vnd.github+json"})
                    if status == 200 and isinstance(data, dict):
                        profile = {"sub": str(data.get("id") or ""), "name": data.get("name") or data.get("login"),
                                   "email": data.get("email") or (f"@{data['login']}" if data.get("login") else ""), "picture": data.get("avatar_url")}
                except Exception:
                    profile = {}
            await _save_account(pending, tokens, profile)
            await _first_tools(http, pending["pid"], tokens["access_token"])
    except ValueError as ex:
        return _finish(request, slug, False, str(ex), popup)
    except Exception as ex:
        print(f"[Plugins] Sign-in for {slug} failed: {type(ex).__name__}: {ex}")
        return _finish(request, slug, False, "The sign-in didn't finish. Try again.", popup)
    print(f"[Plugins] {pending['oid']} connected their account to {slug}")
    return _finish(request, slug, True, "", popup)


async def _save_account(pending: dict, tokens: dict, profile: dict) -> None:
    expires = _now() + timedelta(seconds=int(tokens.get("expires_in") or 3600)) if tokens.get("expires_in") else None
    name = str(profile.get("name") or " ".join(x for x in (profile.get("given_name"), profile.get("family_name")) if x) or profile.get("preferred_username") or "")[:200]
    email = str(profile.get("email") or "")[:320]
    values = (name or None, email or None, str(profile.get("sub") or "")[:200] or None, str(profile.get("picture") or "")[:600] or None,
              pm._encrypt(tokens["access_token"]), pm._encrypt(tokens["refresh_token"]) if tokens.get("refresh_token") else None,
              expires, str(tokens.get("scope") or "")[:2000] or None)

    def save():
        ensure()
        pm._db("DELETE FROM dbo.VIRAPluginAccounts WHERE PluginId = ? AND UserOid = ?", (pending["pid"], pending["oid"]))
        pm._db("""INSERT INTO dbo.VIRAPluginAccounts (AccountName, AccountEmail, AccountSub, Picture, AccessToken, RefreshToken, ExpiresAt, Scope, PluginId, UserOid)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", values + (pending["pid"], pending["oid"]))
        if pending["status"] == "available":                # connecting an account also turns the plugin on
            pm._install(pending["pid"], pending["oid"])
    await asyncio.to_thread(save)
    pm._forget(pending["oid"])


async def _first_tools(http, pid: int, token: str) -> None:
    """An MCP server that signs people in: list its tools with the first person's token if the administrator couldn't."""
    rows = await asyncio.to_thread(pm._db, "SELECT Connector FROM dbo.VIRAPlugins WHERE PluginId = ?", (pid,), True)
    connector = json.loads((rows[0]["Connector"] if rows else None) or "null") or {}
    if connector.get("type") != "mcp" or connector.get("tools"):
        return
    try:
        found = await pm._discover(connector["url"], {"Authorization": f"Bearer {token}"})
    except Exception as ex:
        print(f"[Plugins] Couldn't list the tools of plugin {pid}: {type(ex).__name__}: {ex}")
        return
    connector.update(server=found["server"], tools=found["tools"], enabled_tools=[t["name"] for t in found["tools"]],
                     confirm_tools=[t["name"] for t in found["tools"] if not t["read_only"]])
    await asyncio.to_thread(pm._db, "UPDATE dbo.VIRAPlugins SET Connector = ? WHERE PluginId = ?", (json.dumps(connector), pid))
    pm._forget()


async def disconnect(request):
    user = pm._user(request)
    oid, pid = user["oid"].lower(), int(request.match_info["id"])
    rows = await asyncio.to_thread(pm._db, """SELECT a.AccessToken, a.RefreshToken, p.Connector FROM dbo.VIRAPluginAccounts a
                                             JOIN dbo.VIRAPlugins p ON p.PluginId = a.PluginId WHERE a.PluginId = ? AND a.UserOid = ?""", (pid, oid), True)
    if rows:
        connector = json.loads(rows[0]["Connector"] or "null") or {}
        if connector.get("type") == "builtin" and PROVIDERS[connector["provider"]]["revoke"]:
            token = pm._decrypt(rows[0]["RefreshToken"] or "") or pm._decrypt(rows[0]["AccessToken"] or "")
            try:
                async with await _http() as http:
                    await _call(http, "POST", PROVIDERS[connector["provider"]]["revoke"], data={"token": token})
            except Exception:
                pass                                         # deleting it here is what matters
        await asyncio.to_thread(pm._db, "DELETE FROM dbo.VIRAPluginAccounts WHERE PluginId = ? AND UserOid = ?", (pid, oid))
    pm._forget(oid)
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- tokens for a person

async def token(row: dict, oid: str) -> tuple:
    """(access token, account) for this person and plugin, refreshed if needed. Raises NeedsAccount."""
    rows = await asyncio.to_thread(pm._db, "SELECT * FROM dbo.VIRAPluginAccounts WHERE PluginId = ? AND UserOid = ?", (row["PluginId"], oid), True)
    if not rows:
        raise NeedsAccount("not connected")
    account = rows[0]
    access = pm._decrypt(account["AccessToken"] or "")
    if access and (not account["ExpiresAt"] or account["ExpiresAt"] > _now() + timedelta(seconds=60)):
        return access, account
    refresh = pm._decrypt(account["RefreshToken"] or "")
    if not refresh:
        raise NeedsAccount("expired")
    try:
        async with await _http() as http:
            plan = await _plan(http, row)
            tokens = await _token_request(http, plan, {"grant_type": "refresh_token", "refresh_token": refresh, "resource": plan["resource"]})
    except Exception as ex:
        print(f"[Plugins] Refreshing plugin {row['PluginId']} for {oid} failed: {type(ex).__name__}: {ex}")
        raise NeedsAccount("expired")
    expires = _now() + timedelta(seconds=int(tokens.get("expires_in") or 3600))
    await asyncio.to_thread(pm._db, """UPDATE dbo.VIRAPluginAccounts SET AccessToken = ?, RefreshToken = COALESCE(?, RefreshToken), ExpiresAt = ?,
                                      UpdatedAt = SYSUTCDATETIME() WHERE PluginId = ? AND UserOid = ?""",
                            (pm._encrypt(tokens["access_token"]), pm._encrypt(tokens["refresh_token"]) if tokens.get("refresh_token") else None,
                             expires, row["PluginId"], oid))
    return tokens["access_token"], account


# ---------------------------------------------------------------- built-in tools (services without an MCP server)

def _header(msg: dict, name: str) -> str:
    return next((h["value"] for h in (msg.get("payload") or {}).get("headers") or [] if h.get("name", "").lower() == name.lower()), "")


def _b64url(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")


def _body_text(part: dict) -> tuple:
    """(plain text, attachment names) of a Gmail message part, walking nested parts."""
    texts, html_texts, files = [], [], []

    def walk(p):
        mime, body = p.get("mimeType", ""), p.get("body") or {}
        if p.get("filename"):
            files.append(p["filename"])
        elif mime == "text/plain" and body.get("data"):
            texts.append(_b64url(body["data"]))
        elif mime == "text/html" and body.get("data"):
            html_texts.append(_b64url(body["data"]))
        for child in p.get("parts") or []:
            walk(child)
    walk(part)
    if texts:
        return "\n".join(texts), files
    raw = "\n".join(html_texts)
    raw = re.sub(r"(?is)<(script|style).*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", raw)
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", raw)), files


async def _gmail(http, token: str, path: str, method="GET", **kw):
    status, data, _ = await _call(http, method, GMAIL + path, headers={"Authorization": f"Bearer {token}"}, check=False, **kw)
    if status == 401:
        raise NeedsAccount("expired")
    if status == 403:
        raise PermissionError("Google didn't allow this. The account may not have given VIRA access to Gmail; connect it again and allow Gmail.")
    if status >= 400:
        raise RuntimeError(f"Gmail answered {status}: {str((data or {}).get('error', {}).get('message') if isinstance(data, dict) else data)[:200]}")
    return data


async def _gmail_list(http, token: str, query: str, count: int) -> list:
    data = await _gmail(http, token, "/messages?" + urlencode({"q": query or "", "maxResults": count}))
    ids = [m["id"] for m in data.get("messages") or []][:count]

    async def one(mid):
        m = await _gmail(http, token, f"/messages/{mid}?format=metadata&metadataHeaders=From&metadataHeaders=Subject&metadataHeaders=Date")
        return {"id": mid, "from": _header(m, "From"), "subject": _header(m, "Subject"), "date": _header(m, "Date"),
                "snippet": htmllib.unescape(m.get("snippet") or ""), "unread": "UNREAD" in (m.get("labelIds") or [])}
    return await asyncio.gather(*(one(i) for i in ids))


async def _graph(http, token: str, path: str, method="GET", headers=None, **kw):
    status, data, _ = await _call(http, method, GRAPH + path, headers={"Authorization": f"Bearer {token}", **(headers or {})}, check=False, **kw)
    if status == 401:
        raise NeedsAccount("expired")
    if status == 403:
        raise PermissionError("Microsoft didn't allow this. The account may not have given VIRA access to it; connect it again and allow it.")
    if status >= 400:
        message = (data.get("error") or {}).get("message") if isinstance(data, dict) else data
        raise RuntimeError(f"Outlook answered {status}: {str(message)[:200]}")
    return data


def _outlook_brief(m: dict) -> dict:
    sender = (m.get("from") or {}).get("emailAddress") or {}
    return {"id": m.get("id"), "from": f"{sender.get('name') or ''} <{sender.get('address') or ''}>".strip(), "subject": m.get("subject"),
            "date": m.get("receivedDateTime"), "snippet": (m.get("bodyPreview") or "")[:300], "unread": m.get("isRead") is False}


BRIEF = "id,subject,from,receivedDateTime,bodyPreview,isRead"


EMAILS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


async def run_builtin(provider: str, tool: str, args: dict, access: str, account: dict) -> dict:
    async with await _http() as http:
        if provider == "google":
            if tool == "gmail_overview":
                profile = await _gmail(http, access, "/profile")
                inbox = await _gmail(http, access, "/labels/INBOX")
                return {"account": profile.get("emailAddress"), "unread_in_inbox": inbox.get("messagesUnread"),
                        "emails_in_inbox": inbox.get("messagesTotal"), "latest_unread": await _gmail_list(http, access, "is:unread in:inbox", 5)}
            if tool == "gmail_search":
                count = max(1, min(int(args.get("max") or 10), 20))
                return {"query": args.get("query") or "", "emails": await _gmail_list(http, access, str(args.get("query") or ""), count)}
            if tool == "gmail_read":
                mid = str(args.get("id") or "")
                if not re.match(r"^[A-Za-z0-9_-]{6,64}$", mid):
                    return {"error": "That isn't a Gmail email id. Search first with gmail_search."}
                m = await _gmail(http, access, f"/messages/{mid}?format=full")
                text, files = _body_text(m.get("payload") or {})
                text = re.sub(r"\n\s*\n\s*\n+", "\n\n", text).strip()
                return {"id": mid, "from": _header(m, "From"), "to": _header(m, "To"), "cc": _header(m, "Cc"), "date": _header(m, "Date"),
                        "subject": _header(m, "Subject"), "text": text[:6000] + ("…" if len(text) > 6000 else ""), "attachments": files}
            if tool == "gmail_send":
                to = [a.strip() for a in str(args.get("to") or "").split(",") if a.strip()]
                cc = [a.strip() for a in str(args.get("cc") or "").split(",") if a.strip()]
                if not to or not all(EMAILS_RE.match(a) for a in to + cc) or len(to + cc) > 20:
                    return {"error": "Check the email addresses (comma separated, up to 20)."}
                msg = EmailMessage()
                msg["To"], msg["Subject"] = ", ".join(to), str(args.get("subject") or "")[:300]
                if cc:
                    msg["Cc"] = ", ".join(cc)
                msg.set_content(str(args.get("body") or "")[:20000])
                raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
                sent = await _gmail(http, access, "/messages/send", method="POST", json={"raw": raw})
                return {"status": "Sent", "id": sent.get("id"), "to": to}
        if provider == "microsoft":
            if tool == "outlook_overview":
                me = await _graph(http, access, "/me?$select=displayName,mail,userPrincipalName")
                inbox = await _graph(http, access, "/me/mailFolders/inbox?$select=unreadItemCount,totalItemCount")
                latest = await _graph(http, access, "/me/mailFolders/inbox/messages?" + urlencode(
                    {"$filter": "isRead eq false", "$top": 5, "$select": BRIEF, "$orderby": "receivedDateTime desc"}))
                return {"account": me.get("mail") or me.get("userPrincipalName"), "name": me.get("displayName"),
                        "unread_in_inbox": inbox.get("unreadItemCount"), "emails_in_inbox": inbox.get("totalItemCount"),
                        "latest_unread": [_outlook_brief(m) for m in latest.get("value") or []]}
            if tool == "outlook_search":
                count = max(1, min(int(args.get("max") or 10), 20))
                query = re.sub(r'["\\]', " ", str(args.get("query") or "")).strip()[:200]
                path = ("/me/messages?" + urlencode({"$search": f'"{query}"', "$top": count, "$select": BRIEF}) if query else
                        "/me/mailFolders/inbox/messages?" + urlencode({"$top": count, "$select": BRIEF, "$orderby": "receivedDateTime desc"}))
                data = await _graph(http, access, path)
                return {"query": query, "emails": [_outlook_brief(m) for m in data.get("value") or []]}
            if tool == "outlook_read":
                mid = str(args.get("id") or "")
                if not re.match(r"^[A-Za-z0-9_=+/-]{10,400}$", mid):
                    return {"error": "That isn't an Outlook email id. Search first with outlook_search."}
                m = await _graph(http, access, f"/me/messages/{quote(mid, safe='')}?$select=subject,from,toRecipients,ccRecipients,receivedDateTime,body,hasAttachments",
                                 headers={"Prefer": 'outlook.body-content-type="text"'})
                files = []
                if m.get("hasAttachments"):
                    att = await _graph(http, access, f"/me/messages/{quote(mid, safe='')}/attachments?$select=name")
                    files = [a.get("name") for a in att.get("value") or []]
                people = lambda key: ", ".join((r.get("emailAddress") or {}).get("address", "") for r in m.get(key) or [])
                text = re.sub(r"\n\s*\n\s*\n+", "\n\n", ((m.get("body") or {}).get("content") or "")).strip()
                return {"id": mid, "from": _outlook_brief(m)["from"], "to": people("toRecipients"), "cc": people("ccRecipients"),
                        "date": m.get("receivedDateTime"), "subject": m.get("subject"), "text": text[:6000] + ("…" if len(text) > 6000 else ""),
                        "attachments": files}
            if tool == "outlook_calendar":
                days = max(1, min(int(args.get("days") or 7), 14))
                start = _now().replace(microsecond=0)
                data = await _graph(http, access, "/me/calendarView?" + urlencode({
                    "startDateTime": start.isoformat() + "Z", "endDateTime": (start + timedelta(days=days)).isoformat() + "Z",
                    "$orderby": "start/dateTime", "$top": 30, "$select": "subject,start,end,location,organizer,isOnlineMeeting,isAllDay"}),
                    headers={"Prefer": 'outlook.timezone="UTC"'})
                return {"from": start.isoformat() + "Z", "days": days, "events": [
                    {"subject": e.get("subject"), "start": (e.get("start") or {}).get("dateTime"), "end": (e.get("end") or {}).get("dateTime"),
                     "all_day": e.get("isAllDay"), "where": (e.get("location") or {}).get("displayName"), "online": e.get("isOnlineMeeting"),
                     "organizer": ((e.get("organizer") or {}).get("emailAddress") or {}).get("name")} for e in data.get("value") or []]}
            if tool == "outlook_send":
                to = [a.strip() for a in str(args.get("to") or "").split(",") if a.strip()]
                cc = [a.strip() for a in str(args.get("cc") or "").split(",") if a.strip()]
                if not to or not all(EMAILS_RE.match(a) for a in to + cc) or len(to + cc) > 20:
                    return {"error": "Check the email addresses (comma separated, up to 20)."}
                rcpt = lambda xs: [{"emailAddress": {"address": a}} for a in xs]
                await _graph(http, access, "/me/sendMail", method="POST", json={"message": {
                    "subject": str(args.get("subject") or "")[:300], "body": {"contentType": "Text", "content": str(args.get("body") or "")[:20000]},
                    "toRecipients": rcpt(to), "ccRecipients": rcpt(cc)}, "saveToSentItems": True})
                return {"status": "Sent", "to": to}
        if provider == "linkedin":
            headers = {"Authorization": f"Bearer {access}"}
            if tool == "linkedin_profile":
                status, data, _ = await _call(http, "GET", PROVIDERS["linkedin"]["userinfo"], headers=headers, check=False)
                if status == 401:
                    raise NeedsAccount("expired")
                if status != 200 or not isinstance(data, dict):
                    return {"error": f"LinkedIn answered {status}."}
                return {"name": data.get("name"), "email": data.get("email"), "photo": data.get("picture"), "language": data.get("locale"),
                        "note": "LinkedIn only shares these details with apps (not the feed, messages or connections)."}
            if tool == "linkedin_post":
                sub = (account or {}).get("AccountSub")
                if not sub:
                    raise NeedsAccount("expired")
                visibility = "CONNECTIONS" if str(args.get("visibility") or "").upper() == "CONNECTIONS" else "PUBLIC"
                body = {"author": f"urn:li:person:{sub}", "lifecycleState": "PUBLISHED",
                        "specificContent": {"com.linkedin.ugc.ShareContent": {"shareCommentary": {"text": str(args.get("text") or "")[:3000]},
                                                                              "shareMediaCategory": "NONE"}},
                        "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": visibility}}
                status, data, hdrs = await _call(http, "POST", "https://api.linkedin.com/v2/ugcPosts", check=False, json=body,
                                                 headers={**headers, "X-Restli-Protocol-Version": "2.0.0"})
                if status == 401:
                    raise NeedsAccount("expired")
                if status == 403:
                    return {"error": "LinkedIn didn't allow posting. The account must be connected again with posting allowed."}
                if status not in (200, 201):
                    return {"error": f"LinkedIn answered {status}."}
                post_id = hdrs.get("x-restli-id") or (data.get("id") if isinstance(data, dict) else None)
                return {"status": "Posted", "visibility": visibility, "id": post_id}
    return {"error": f"Unknown tool {tool}."}


def add_routes(app) -> None:
    app.router.add_get(r"/plugins/{id:\d+}/connect", connect_start)
    app.router.add_get(CALLBACK, connect_callback)
    app.router.add_delete(r"/api/web/plugins/{id:\d+}/account", disconnect)
