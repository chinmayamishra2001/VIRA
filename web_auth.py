"""Microsoft sign-in for VIRA's web pages: the web app (/app) and the flipbook viewer.

Sign-in uses VIRA's own app registration (MICROSOFT_APP_ID / MICROSOFT_APP_PASSWORD / MICROSOFT_APP_TENANT_ID).
In Entra ID, add <public URL>/auth/callback under Authentication > Web > Redirect URIs.

The signed-in user is kept in a signed cookie (SESSION_HOURS). Only work accounts from MICROSOFT_APP_TENANT_ID can
sign in when the tenant is set.

Developer sign-in: when VIRA runs with PLAYGROUND=true AND the browser is on this computer, the sign-in page also
offers "sign in as" by email (the user is looked up in Microsoft Graph), so the web app can be tried before the
redirect URI is registered. It is never offered on a server reached over the network.
"""
import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import aiohttp

from net_tls import tls_context as _tls
from aiohttp import web
from dotenv import load_dotenv

# This module can be imported before config.py has loaded .env (app.py imports the feature modules first).
load_dotenv(Path(__file__).resolve().parent / ".env", override=True)

TENANT_ID =os.getenv("MICROSOFT_APP_TENANT_ID") or ""
APP_ID, APP_SECRET = os.getenv("MICROSOFT_APP_ID") or "", os.getenv("MICROSOFT_APP_PASSWORD") or ""
PLAYGROUND_MODE = os.getenv("PLAYGROUND", "").strip().lower() in ("1", "true", "yes")
SESSION_COOKIE = "vira_session"
SESSION_HOURS = int(os.getenv("VIRA_SESSION_HOURS", "8"))   # how long a sign-in lasts (phone users may prefer days)
TEMPLATES = Path(__file__).resolve().parent / "templates"
SIGNING_KEY = (os.getenv("VIRA_WEB_SECRET") or os.getenv("FLIPBOOK_SECRET") or "").encode() or \
    (hashlib.sha256(b"vira-web|" + APP_SECRET.encode()).digest() if APP_SECRET else secrets.token_bytes(32))


def public_url() -> str:
    return (os.getenv("VIRA_PUBLIC_URL") or os.getenv("FLIPBOOK_PUBLIC_URL")
            or f"http://localhost:{os.getenv('PORT', '3978')}").rstrip("/")


# ---------------------------------------------------------------- signed values (cookies, tickets, state)

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + _b64(hmac.new(SIGNING_KEY, body.encode(), hashlib.sha256).digest())


def unsign(token: str):
    """The payload if the signature is valid and "exp" hasn't passed, else None."""
    try:
        body, signature = (token or "").split(".", 1)
        if not hmac.compare_digest(_unb64(signature), hmac.new(SIGNING_KEY, body.encode(), hashlib.sha256).digest()):
            return None
        payload = json.loads(_unb64(body))
        return payload if payload.get("exp", 0) > time.time() else None
    except Exception:
        return None


def session(request: web.Request):
    """The signed-in user ({oid, tid, name, email, ...}) or None."""
    user = unsign(request.cookies.get(SESSION_COOKIE))
    if user and user.get("oid"):                      # AI answers made for this request are logged as this person's
        try:
            from ai_router.service import set_user
            set_user(user["oid"], user.get("name"), user.get("email"))
        except Exception:
            pass
    return user


def safe_next(target: str) -> str:
    target = target or "/start"
    return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/start"


def login_redirect(request: web.Request) -> web.HTTPFound:
    return web.HTTPFound(f"/auth/login?{urlencode({'next': request.path_qs})}")


def _from_this_computer(request: web.Request) -> bool:
    if request.headers.get("X-Forwarded-For"):
        return False
    try:
        return ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        return False


def dev_login_allowed(request: web.Request) -> bool:
    return PLAYGROUND_MODE and _from_this_computer(request)


def _start_session(payload: dict, target: str) -> web.HTTPFound:
    response = web.HTTPFound(safe_next(target))
    response.set_cookie(SESSION_COOKIE, sign({**payload, "exp": int(time.time()) + SESSION_HOURS * 3600}),
                        max_age=SESSION_HOURS * 3600, httponly=True, samesite="Lax",
                        secure=public_url().startswith("https://"), path="/")
    return response


def _page(request: web.Request, message: str = "", target: str = "/start", status: int = 200) -> web.Response:
    esc = lambda t: (t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    html = (TEMPLATES / "signin.html").read_text(encoding="utf-8")
    html = html.replace("__NEXT__", esc(quote(target, safe="/?=&#"))).replace("__MESSAGE__", esc(message)) \
        .replace("__DEV__", "true" if dev_login_allowed(request) else "false")
    return web.Response(text=html, content_type="text/html", status=status, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- routes

REOPEN = {"/automations": "/app?open=automations", "/connectors": "/app?open=connectors", "/compress": "/app?open=compress", "/sign": "/app?open=sign",
          "/reimbursements": "/app?open=reimbursements"}   # pages the web app opens again by itself


def _break_out_of_frame(target: str) -> web.Response:
    """Microsoft's sign-in refuses to load inside a frame ("login.microsoftonline.com refused to connect"). A page in the web
    app's in-app window whose session ended lands here: the whole tab signs in, then returns to the app (and the page)."""
    back = REOPEN.get(target.split("?")[0].rstrip("/"), "/app")
    url = "/auth/login?" + urlencode({"next": back})
    body = ("<!DOCTYPE html><meta charset=utf-8><title>VIRA</title><body style='font:15px Segoe UI,system-ui;padding:30px'>"
            f"<p>Please sign in again. <a href='{url}' target='_top'>Sign in</a></p>"
            f"<script>try{{window.top.location.replace({json.dumps(url)})}}catch(e){{}}</script>")
    return web.Response(text=body, content_type="text/html", headers={"Cache-Control": "no-store"})


async def login(request: web.Request) -> web.Response:
    target = safe_next(request.query.get("next"))
    if request.headers.get("Sec-Fetch-Dest") == "iframe":      # asked from inside a frame (the web app's in-app window)
        return _break_out_of_frame(target)
    if dev_login_allowed(request):
        return _page(request, target=target)            # offers Microsoft sign-in and developer sign-in
    raise web.HTTPFound(f"/auth/microsoft?{urlencode({'next': target})}")


async def microsoft(request: web.Request) -> web.Response:
    nonce = secrets.token_urlsafe(16)
    state = sign({"next": safe_next(request.query.get("next")), "nonce": nonce, "exp": int(time.time()) + 600})
    query = urlencode({"client_id": APP_ID, "response_type": "code", "redirect_uri": f"{public_url()}/auth/callback",
                       "response_mode": "query", "scope": "openid profile email", "state": state, "nonce": nonce,
                       "prompt": "select_account"})
    raise web.HTTPFound(f"https://login.microsoftonline.com/{TENANT_ID or 'organizations'}/oauth2/v2.0/authorize?{query}")


# ---------------------------------------------------------------- reading SharePoint as the signed-in person
# "Connect to SharePoint" asks Microsoft for a token that acts as the user (delegated), so SharePoint itself only returns
# the sites, lists and documents that person may open. Needs, on the app registration: the redirect URI
# <public url>/auth/callback (platform "Web") and the delegated Microsoft Graph permissions below (admin consent).
# Tokens never reach the browser. The short-lived access token stays in memory; the refresh token is also kept, encrypted, in
# the database (connectors.py), so people stay connected after a restart until they disconnect on the Connectors page.
GRAPH_SCOPES = "openid profile offline_access https://graph.microsoft.com/Sites.Read.All https://graph.microsoft.com/Files.Read.All"
_graph_tokens = {}            # user object id -> {"access", "refresh", "expires"}
_graph_locks = {}             # user object id -> lock: one renewal at a time, and none that undoes a disconnect
SIGN_IN_AGAIN = {"invalid_grant", "interaction_required", "consent_required", "login_required"}      # Microsoft ended the connection


def _store_graph_tokens(oid: str, tokens: dict) -> None:
    oid = (oid or "").lower()
    _graph_tokens[oid] = {"access": tokens["access_token"], "refresh": tokens.get("refresh_token") or _graph_tokens.get(oid, {}).get("refresh"),
                          "expires": time.time() + int(tokens.get("expires_in", 3600)) - 120}


def _graph_lock(oid: str) -> asyncio.Lock:
    return _graph_locks.setdefault(oid, asyncio.Lock())


async def forget_graph_token(oid: str) -> None:
    """Disconnects: the connection is gone from memory and from the database (an error is raised if it couldn't be deleted)."""
    import connectors
    oid = (oid or "").lower()
    async with _graph_lock(oid):
        _graph_tokens.pop(oid, None)
        await connectors.forget(oid, "sharepoint")


def expire_graph_token(oid: str) -> None:
    """Microsoft no longer accepts the access token: get a new one next time."""
    entry = _graph_tokens.get((oid or "").lower())
    if entry:
        entry["expires"] = 0


async def graph_token(oid: str):
    """An access token for Microsoft Graph acting as this user, or None if they aren't connected (or Microsoft ended it). Raises
    aiohttp.ClientError when Microsoft can't be reached or refuses for another reason: the connection itself may be fine."""
    import connectors
    oid = (oid or "").lower()
    if not oid:
        return None
    async with _graph_lock(oid):
        entry = _graph_tokens.get(oid) or {}
        if entry.get("expires", 0) > time.time():
            return entry["access"]
        refresh = entry.get("refresh") or await connectors.recall(oid, "sharepoint")
        if not refresh:
            _graph_tokens.pop(oid, None)
            return None
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": APP_ID, "client_secret": APP_SECRET, "grant_type": "refresh_token",
                                       "refresh_token": refresh, "scope": GRAPH_SCOPES}) as resp:
                tokens = await resp.json(content_type=None) or {}
        if "access_token" not in tokens:
            reason = str(tokens.get("error_description") or tokens.get("error") or "no token")[:200]
            print(f"[Web sign-in] Renewing the SharePoint connection failed: {reason}")
            if tokens.get("error") not in SIGN_IN_AGAIN:
                raise aiohttp.ClientError("Microsoft sign-in didn't renew the connection")
            _graph_tokens.pop(oid, None)
            try:
                await connectors.forget(oid, "sharepoint")
            except Exception as ex:
                print(f"[Web sign-in] Couldn't delete the ended connection: {type(ex).__name__}: {ex}")
            return None
        _store_graph_tokens(oid, tokens)
        await connectors.keep(oid, "sharepoint", _graph_tokens[oid]["refresh"])
        return tokens["access_token"]


async def connect_graph(request: web.Request) -> web.Response:
    user = session(request)
    if not user:
        raise login_redirect(request)
    nonce = secrets.token_urlsafe(16)
    state = sign({"next": safe_next(request.query.get("next") or "/app?open=connectors"), "nonce": nonce, "purpose": "graph",
                  "oid": user["oid"], "exp": int(time.time()) + 600})
    query = {"client_id": APP_ID, "response_type": "code", "redirect_uri": f"{public_url()}/auth/callback",
             "response_mode": "query", "scope": GRAPH_SCOPES, "state": state, "nonce": nonce}
    if user.get("email"):
        query["login_hint"] = user["email"]
    raise web.HTTPFound(f"https://login.microsoftonline.com/{TENANT_ID or 'organizations'}/oauth2/v2.0/authorize?{urlencode(query)}")


def _our_tenant(claims: dict) -> bool:
    """Only work accounts of the company's own tenant. Without MICROSOFT_APP_TENANT_ID nobody is let in (VAPT A5): a
    missing setting must never mean "any company's Microsoft account"."""
    return bool(TENANT_ID) and str(claims.get("tid") or "").lower() == TENANT_ID.strip().lower()


async def _graph_callback(request: web.Request, state: dict) -> web.Response:
    import jwt
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": APP_ID, "client_secret": APP_SECRET, "grant_type": "authorization_code",
                                       "code": request.query["code"], "redirect_uri": f"{public_url()}/auth/callback",
                                       "scope": GRAPH_SCOPES}) as resp:
                tokens = await resp.json()
        claims = jwt.decode(tokens["id_token"], options={"verify_signature": False})
        if claims.get("aud") != APP_ID or claims.get("nonce") != state.get("nonce"):
            raise ValueError("token is not for this sign-in")
        if not _our_tenant(claims):
            return _page(request, "Please connect SharePoint with your company work account.", state["next"], 403)
        if (claims.get("oid") or "").lower() != (state.get("oid") or "").lower():     # connected with a different account than the one signed in to VIRA
            return _page(request, "Please connect SharePoint with the same work account you use for VIRA.", state["next"], 403)
        import connectors
        async with _graph_lock(claims["oid"].lower()):
            _store_graph_tokens(claims["oid"], tokens)
            if tokens.get("refresh_token"):
                await connectors.keep(claims["oid"].lower(), "sharepoint", tokens["refresh_token"],
                                      claims.get("preferred_username") or claims.get("email") or "your account")
        print(f"[Web sign-in] SharePoint connected for {claims.get('preferred_username')}")
    except Exception as ex:
        print(f"[Web sign-in] Connecting SharePoint failed: {type(ex).__name__}: {ex}")
        return _page(request, "Connecting to SharePoint failed. Please try again.", state.get("next", "/app"), 400)
    raise web.HTTPFound(state["next"])


async def callback(request: web.Request) -> web.Response:
    state = unsign(request.query.get("state"))
    if request.query.get("error") and state and session(request):
        # back from Microsoft without a code: "Return to the application without granting consent", "Need admin
        # approval", or cancelled. The person is still signed in to VIRA, so they go back to the web app with a message.
        error = request.query.get("error", "")
        print(f"[Web sign-in] {'SharePoint connection' if state.get('purpose') == 'graph' else 'Sign-in'} not completed: "
              f"{error} {(request.query.get('error_description') or '')[:160]}")
        notice = {"graph": "sharepoint_consent", "powerbi": "powerbi_consent",
                  "powerautomate": "powerautomate_consent"}.get(state.get("purpose"), "signin_cancelled")
        target = "/app" if state.get("purpose") in ("graph", "powerbi") else state.get("next") or "/app"
        raise web.HTTPFound(f"{target}{'&' if '?' in target else '?'}notice={notice}")
    if request.query.get("error") or not state or not request.query.get("code"):
        return _page(request, request.query.get("error_description") or "The sign-in took too long. Please try again.",
                     status=400)
    if state.get("purpose") == "graph":
        return await _graph_callback(request, state)
    if state.get("purpose") == "powerautomate":               # Automations > My flows: the person connects Power Automate
        import power_automate
        return await power_automate.callback(request, state)
    if state.get("purpose") == "powerbi":                     # "Publish to Power BI": the person connects Power BI
        import powerbi_publish
        return await powerbi_publish.callback(request, state)
    import jwt
    try:
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=_tls()), timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.post(f"https://login.microsoftonline.com/{TENANT_ID or 'organizations'}/oauth2/v2.0/token",
                                 data={"client_id": APP_ID, "client_secret": APP_SECRET,
                                       "grant_type": "authorization_code", "code": request.query["code"],
                                       "redirect_uri": f"{public_url()}/auth/callback",
                                       "scope": "openid profile email"}) as resp:
                tokens = await resp.json()
        # Received straight from Microsoft over TLS, so the signature needn't be re-checked; the claims still are.
        claims = jwt.decode(tokens["id_token"], options={"verify_signature": False})
        if claims.get("aud") != APP_ID or claims.get("nonce") != state.get("nonce"):
            raise ValueError("token is not for this sign-in")
        if not _our_tenant(claims):
            return _page(request, "Please sign in with your company work account.", state["next"], 403)
    except Exception as ex:
        print(f"[Web sign-in] Failed: {type(ex).__name__}: {ex}")
        return _page(request, "Microsoft sign-in failed. Please try again.", state.get("next", "/app"), 400)
    raise _start_session({"oid": claims.get("oid"), "tid": claims.get("tid"), "name": claims.get("name"),
                          "email": (claims.get("email") or claims.get("preferred_username") or "").lower()},
                         state["next"])


async def dev_login(request: web.Request) -> web.Response:
    if not dev_login_allowed(request):
        raise web.HTTPNotFound()
    form = await request.post()
    email, target = str(form.get("email") or "").strip().lower(), safe_next(str(form.get("next") or "/start"))
    if "@" not in email:
        return _page(request, "Enter the work email address to sign in as.", target, 400)
    from clients import get_graph_token
    try:
        token = await get_graph_token()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.get(f"https://graph.microsoft.com/v1.0/users/{quote(email)}"
                                "?$select=id,displayName,mail,userPrincipalName",
                                headers={"Authorization": f"Bearer {token}"}) as resp:
                user = await resp.json() if resp.status == 200 else None
    except Exception as ex:
        print(f"[Web sign-in] Developer lookup failed: {type(ex).__name__}: {ex}")
        user = None
    if not user:
        return _page(request, f"No user {email} was found in your Microsoft 365 directory.", target, 400)
    print(f"[Web sign-in] Developer sign-in as {email} (PLAYGROUND mode, local browser)")
    raise _start_session({"oid": user["id"], "tid": TENANT_ID, "name": user.get("displayName"),
                          "email": (user.get("mail") or user.get("userPrincipalName") or email).lower(), "dev": True},
                         target)


async def logout(request: web.Request) -> web.Response:
    response = web.HTTPFound("/auth/login")
    response.del_cookie(SESSION_COOKIE, path="/")
    raise response


def add_routes(app: web.Application) -> None:
    app.router.add_get("/auth/login", login)
    app.router.add_get("/auth/microsoft", microsoft)
    app.router.add_get("/auth/callback", callback)
    app.router.add_get("/auth/sharepoint", connect_graph)
    app.router.add_post("/auth/dev", dev_login)
    app.router.add_get("/auth/logout", logout)
