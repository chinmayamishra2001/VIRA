"""Connectors: the places a person lets VIRA read their data from (page /connectors). SharePoint is the first.

Connecting SharePoint means ticking the libraries to use, on one site or several, once. VIRA checks what this person may do there (sharepoint_library.py)
and remembers it. From then on they ask for their files in the chat (data_questions.py); nothing starts here. Administrators decide who may use a
connector with the module it belongs to (Roles and permissions > Modules).

People can also sign in with their own Microsoft account, which adds the SharePoint browser, OneDrive and the search over every
site. That needs an administrator's approval for the app, once. The rest of this text is about that sign-in.

What is kept: Microsoft's refresh token, which lets VIRA read as that person without asking them to sign in every hour. It is
in dbo.UserConnections so connections survive a restart, always encrypted with AES-256-GCM and bound to the person and the
connector. The key comes from CONNECTOR_ENCRYPTION_KEY, or else from the app registration's secret; with neither, nothing is
written and connections last until VIRA restarts. A refresh token is also useless without that app secret.
Disconnecting deletes it, and so does Microsoft refusing it (password changed, account closed, access withdrawn). Connections
nobody used for KEEP_DAYS are deleted too. Access tokens are never written down.

Routes: /connectors (page), GET /api/web/connectors, POST /api/web/connectors/{key}/disconnect (Microsoft sign-in)
        GET /api/web/libraries/sites (the sites and libraries to choose from), POST /api/web/libraries {site, library} or
        {libraries: [{site, library}, ...]} (several ticked at once), DELETE /api/web/libraries/{id}

New connector: add it to CONNECTORS, with its sign-in in web_auth.py.
"""
import asyncio
import base64
import hashlib
import os

from aiohttp import web

import web_auth

KEEP_DAYS = 90                         # Microsoft's refresh tokens also end after 90 days without use
CONNECTORS = {
    "sharepoint": {
        "name": "SharePoint", "icon": "folder-tree", "module": "sharepoint",
        "about": "Use the Excel and CSV files in your libraries from the chat.",
    },
}

_ready = False


def _stored_as(connector: str) -> str:
    """A developer's copy (PLAYGROUND) offers "sign in as", so it never reads connections made on a real server."""
    return connector + (":local" if web_auth.PLAYGROUND_MODE else "")


# ---------------------------------------------------------------- encryption (never falls back to plain text)

def _key():
    secret = os.getenv("CONNECTOR_ENCRYPTION_KEY") or web_auth.APP_SECRET
    return hashlib.sha256(b"vira-connectors|" + secret.encode()).digest() if secret else None


def _bound_to(oid: str, connector: str) -> bytes:
    return f"UserConnections|{oid}|{connector}".encode()


def seal(token: str, oid: str, connector: str):
    key = _key()
    if not key:
        return None
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(key).encrypt(nonce, token.encode(), _bound_to(oid, connector))).decode("ascii")


def unseal(sealed: str, oid: str, connector: str):
    key = _key()
    if not key or not sealed:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        blob = base64.b64decode(sealed)
        return AESGCM(key).decrypt(blob[:12], blob[12:], _bound_to(oid, connector)).decode()
    except Exception:
        return None                    # another key, or a row that was moved or changed: the person connects again


# ---------------------------------------------------------------- dbo.UserConnections

def _db(sql: str, params: tuple = (), fetch: bool = False):
    global _ready
    from config import bot_storage
    with bot_storage._get_connection() as conn:
        cursor = conn.cursor()
        if not _ready:
            cursor.execute("""
IF OBJECT_ID('dbo.UserConnections') IS NULL
    CREATE TABLE dbo.UserConnections (
        UserObjectId NVARCHAR(100) NOT NULL,
        Connector NVARCHAR(40) NOT NULL,
        Account NVARCHAR(320) NULL,                  -- the account they connected with, shown on the page
        Secret NVARCHAR(MAX) NOT NULL,               -- refresh token, AES-256-GCM (connectors.py)
        ConnectedAt DATETIME NOT NULL CONSTRAINT DF_UserConnections_Connected DEFAULT GETDATE(),
        LastUsedAt DATETIME NOT NULL CONSTRAINT DF_UserConnections_Used DEFAULT GETDATE(),
        CONSTRAINT PK_UserConnections PRIMARY KEY (UserObjectId, Connector))""")
            _ready = True
        cursor.execute(sql, params)
        rows = cursor.fetchall() if fetch else None
        conn.commit()
        return rows


def _save(oid, connector, token, account) -> bool:
    name = _stored_as(connector)
    sealed = seal(token, oid, name)
    if not sealed:
        print("[Connectors] No encryption key: this connection lasts until VIRA restarts (set CONNECTOR_ENCRYPTION_KEY).")
        return False
    _db("DELETE FROM dbo.UserConnections WHERE LastUsedAt < DATEADD(DAY, ?, GETDATE())", (-KEEP_DAYS,))
    _db("""MERGE dbo.UserConnections AS t USING (SELECT ? AS UserObjectId, ? AS Connector, ? AS Account, ? AS Secret, ? AS IsNew) AS s
           ON t.UserObjectId = s.UserObjectId AND t.Connector = s.Connector
           WHEN MATCHED THEN UPDATE SET Secret = s.Secret, Account = COALESCE(s.Account, t.Account), LastUsedAt = GETDATE(),
                                        ConnectedAt = CASE WHEN s.IsNew = 1 THEN GETDATE() ELSE t.ConnectedAt END
           WHEN NOT MATCHED THEN INSERT (UserObjectId, Connector, Account, Secret) VALUES (s.UserObjectId, s.Connector, s.Account, s.Secret);""",
        (oid, name, account, sealed, 1 if account else 0))
    return True


async def keep(oid: str, connector: str, token: str, account: str = None) -> bool:
    """Remembers a connection (account: only when the person has just connected). False: it lasts until VIRA restarts."""
    try:
        return await asyncio.to_thread(_save, oid, connector, token, account)
    except Exception as ex:
        print(f"[Connectors] Couldn't save a {connector} connection: {type(ex).__name__}: {ex}")
        return False


async def recall(oid: str, connector: str):
    """The stored refresh token, or None."""
    name = _stored_as(connector)
    try:
        rows = await asyncio.to_thread(_db, "SELECT Secret FROM dbo.UserConnections WHERE UserObjectId = ? AND Connector = ?", (oid, name), True)
    except Exception as ex:
        print(f"[Connectors] Couldn't read a {connector} connection: {type(ex).__name__}: {ex}")
        return None
    return unseal(rows[0][0], oid, name) if rows else None


async def forget(oid: str, connector: str) -> None:
    """Deletes the stored connection. Errors are raised: nobody should be told it's gone when it isn't."""
    await asyncio.to_thread(_db, "DELETE FROM dbo.UserConnections WHERE UserObjectId = ? AND Connector = ?", (oid, _stored_as(connector)))


async def _details(oid: str, connector: str) -> dict:
    try:
        rows = await asyncio.to_thread(_db, "SELECT Account, ConnectedAt FROM dbo.UserConnections WHERE UserObjectId = ? AND Connector = ?",
                                       (oid, _stored_as(connector)), True)
        return {"account": rows[0][0], "since": rows[0][1].isoformat(), "lasting": True} if rows else {"lasting": False}
    except Exception as ex:
        print(f"[Connectors] Couldn't read the details of a connection: {type(ex).__name__}: {ex}")
        return {"lasting": False}


# ---------------------------------------------------------------- page

async def api_list(request: web.Request) -> web.Response:
    """Every connector with where this person stands. "connected" is checked with Microsoft, not assumed."""
    import access_module
    import sharepoint_library as sl
    import webchat_module as wc
    user = wc._user(request)
    out = []
    for key, c in CONNECTORS.items():
        item = {"key": key, **{k: c[k] for k in ("name", "icon", "about", "module")},
                "connect": f"/auth/{key}", "allowed": await access_module.can(user["oid"], c["module"]), "connected": False, "problem": None, "libraries": []}
        if not item["allowed"]:
            out.append(item)
            continue
        try:
            item["libraries"] = [_public(lib) for lib in await sl.connected(user["oid"])]
        except Exception as ex:
            print(f"[Connectors] Couldn't list the libraries: {type(ex).__name__}: {ex}")
            item["problem"] = "Your libraries couldn't be loaded. Please try again in a moment."
        try:
            item["connected"] = bool(await web_auth.graph_token(user["oid"]))
        except Exception as ex:
            print(f"[Connectors] Couldn't check {key}: {type(ex).__name__}: {ex}")
            item.update(connected=True, problem="Microsoft can't be reached right now, so this connection couldn't be checked.")
        if item["connected"]:
            item.update(await _details(user["oid"], key))
        out.append(item)
    return web.json_response({"connectors": out}, headers={"Cache-Control": "no-store"})


async def api_disconnect(request: web.Request) -> web.Response:
    import webchat_module as wc
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = wc._user(request)
    key = request.match_info["key"]
    if key not in CONNECTORS:
        raise web.HTTPNotFound()
    try:
        await web_auth.forget_graph_token(user["oid"])
    except Exception as ex:
        print(f"[Connectors] Disconnecting {key} failed: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "The connection couldn't be removed. Please try again."}, status=500)
    print(f"[Connectors] {user.get('email')} disconnected {key}")
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- SharePoint libraries

def _public(lib) -> dict:
    return {k: lib.get(k) for k in ("id", "site", "library", "url", "access")}


def _library_api(handler):
    """Signed-in people with the SharePoint module, from VIRA's own pages; problems become a sentence for the person."""
    async def wrapped(request: web.Request) -> web.Response:
        import access_module
        import sharepoint_library as sl
        import webchat_module as wc
        if request.method != "GET" and not wc._same_origin(request):
            raise web.HTTPForbidden()
        user = wc._user(request)
        if not await access_module.can(user["oid"], "sharepoint"):
            access_module.log(user["oid"], "sharepoint", False, "web page", request.path[:120], user.get("name"))
            return web.json_response({"error": "You don't have access to SharePoint in VIRA."}, status=403)
        try:
            return web.json_response(await handler(request, user, sl), headers={"Cache-Control": "no-store"})
        except sl.Refused as ex:
            return web.json_response({"error": str(ex)}, status=403)
        except (ValueError, TypeError):
            return web.json_response({"error": "Something in that request wasn't right. Please try again."}, status=400)
        except Exception as ex:
            print(f"[Connectors] {request.method} {request.path} failed: {type(ex).__name__}: {ex}")
            return web.json_response({"error": "SharePoint didn't respond as expected. Please try again in a moment."}, status=502)
    return wrapped


MOST_AT_ONCE = 25


async def _count(sl, oid, lib) -> tuple:
    """(how many files they can open in it, True when there are more than that), or (None, False) when that can't be said now."""
    try:
        listed = await sl.files(oid, lib["id"])
        return len(listed["files"]), listed["next"] is not None
    except Exception as ex:                                  # the connection is made; the number is only a confirmation
        print(f"[Connectors] Couldn't count the files: {type(ex).__name__}: {ex}")
        return None, False


async def _connect_many(sl, user, wanted) -> dict:
    """Several libraries ticked at once, on one or more sites: {"connected": [...], "failed": [...]}. Each site is asked once, and
    each library is connected only when it is one this person may use there."""
    if not isinstance(wanted, list) or not wanted:
        raise sl.Refused("Please tick at least one library.")
    if len(wanted) > MOST_AT_ONCE:
        raise sl.Refused(f"Please connect at most {MOST_AT_ONCE} libraries at a time.")
    sites = {}
    for w in wanted:
        if not isinstance(w, dict):
            raise ValueError("not a library")
        site, library = str(w.get("site") or "").strip()[:500], str(w.get("library") or "").strip()[:200]
        if not site or not library:
            raise ValueError("site and library needed")
        sites.setdefault(site, []).append(library)
    connected, failed = [], []
    for site, names in sites.items():                       # one site after another: Microsoft limits how fast VIRA may ask
        try:
            usable = (await sl.connect(user["oid"], site, "")).get("choose") or []
        except sl.Refused as ex:
            failed += [{"site": site, "library": n, "error": str(ex)} for n in names]
            continue
        for name in dict.fromkeys(names):
            lib = next((x for x in usable if x["library"].lower() == name.lower()), None)
            if lib is None:
                failed.append({"site": site, "library": name, "error": sl.NO_ACCESS})
                continue
            connected.append(await sl.remember(user["oid"], lib))
    counts = await asyncio.gather(*(_count(sl, user["oid"], lib) for lib in connected))
    print(f"[Connectors] {user.get('email')} connected {len(connected)} libraries ({len(failed)} not)")
    return {"connected": [{"library": _public(lib), "files": n, "more": more} for lib, (n, more) in zip(connected, counts)],
            "failed": [{k: f[k] for k in ("library", "error")} for f in failed]}


@_library_api
async def api_connect_library(request, user, sl):
    body = await request.json()
    if "libraries" in body:                                  # several ticked at once
        return await _connect_many(sl, user, body["libraries"])
    site, library = str(body.get("site") or "").strip(), str(body.get("library") or "").strip()
    if not site:
        raise sl.Refused("Please enter the SharePoint site.")
    found = await sl.connect(user["oid"], site, library)
    if "library" in found:
        lib = await sl.remember(user["oid"], found["library"])
        print(f"[Connectors] {user.get('email')} connected a library ({lib['access']})")
        count, more = await _count(sl, user["oid"], lib)
        return {"library": _public(lib), "files": count, "more": more}
    return {"choose": [{k: lib[k] for k in ("library", "site", "siteUrl", "access")} for lib in found["choose"]], "named": found["named"], "asked": library}


@_library_api
async def api_my_sites(request, user, sl):
    return {"sites": await sl.my_sites(user["oid"])}


@_library_api
async def api_remove_library(request, user, sl):
    await sl.forget(user["oid"], request.match_info["id"])
    return {"ok": True}


async def page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    import access_module
    return web.Response(text=access_module._template("connectors.html"), content_type="text/html", headers={"Cache-Control": "no-cache"})


def add_routes(app: web.Application) -> None:
    app.router.add_get("/connectors", page)
    app.router.add_get("/api/web/connectors", api_list)
    app.router.add_post("/api/web/connectors/{key}/disconnect", api_disconnect)
    app.router.add_get("/api/web/libraries/sites", api_my_sites)
    app.router.add_post("/api/web/libraries", api_connect_library)
    app.router.add_delete(r"/api/web/libraries/{id:\d+}", api_remove_library)
