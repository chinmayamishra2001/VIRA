"""Connected SharePoint libraries: a person gives a site and a library, VIRA works out whether THEY may read or edit it, and lists
the Excel, CSV, Word and PDF files in it that they may open.

VIRA's own app does the reading (it needs no sign-in from the person), and the app can read every site. So every answer here
is checked against the permissions SharePoint gives for that library and for each single file, live:
- rights() compares the permission entries with the person: themselves, their Microsoft groups (also as owner), everyone in
  the company, and SharePoint groups.
- Who is in a SharePoint group can only be read with the group sync (sharepoint_group_sync.py). Without it, access that comes
  only through such a group can't be confirmed, and then the answer is no. One exception: the site of a Microsoft 365 group
  (every team in Teams has one). SharePoint creates its groups "<name> Members" (number 5) and "<name> Owners" (number 3) with
  exactly that team's members and owners in them, so for the team's own site they are taken as such. Someone could change that
  by hand; SHAREPOINT_TEAM_SITES=false turns this off, and the group sync, when it knows the group, always decides instead.
- Nothing about a site, library or file is told to someone who can't open it, not even that it exists.

my_sites() is the list to choose from: the sites of the person's teams, of files they used lately, of spreadsheets the company's
index shows them, and of libraries they connected, each with the libraries they may use. It can't be every site: the company has
thousands, and asking about each would take hours. Other sites can be typed in.

A library is remembered per person in dbo.UserLibraries: only which one, never any rights. Those are checked again every time.
"""
import asyncio
import os
import re
import time
from urllib.parse import quote, unquote, urlsplit

import aiohttp
from yarl import URL

import sharepoint_module as sp
from net_tls import tls_context

TABLES, DOCUMENTS = (".xlsx", ".xlsm", ".csv"), (".docx", ".pdf")
LISTED = TABLES + DOCUMENTS
NONE, READ, EDIT, FULL = 0, 1, 2, 3
LEVELS = {NONE: "none", READ: "read", EDIT: "edit", FULL: "full"}
ROLES = {"read": READ, "write": EDIT, "owner": FULL, "sp.full control": FULL}      # anything else (e.g. restrictedView): no
PAGE, LIST_SECONDS, RIGHTS_SECONDS, MAX_PAGES = 50, 300, 300, 40
# One answer for "no access", "no such site" and "can't be confirmed", so nobody learns from it what exists.
NO_ACCESS = ("VIRA couldn't confirm that you have access to that site and library. Please check both names. If they're right, you may have access only "
             "through a SharePoint group, which VIRA can't always look into: ask the owner to share the library with you directly, or ask IT for help.")

SITES_SECONDS, MOST_SITES, TEAM_SECONDS, TRY_FIRST = 600, 60, 3600, 6
NOT_FOR_FILES = {"site assets", "style library", "form templates", "teams wiki data", "site pages", "site collection documents", "site collection images"}

_people, _lists, _rights = {}, {}, {}
_mine, _mine_locks, _teams, _token = {}, {}, {}, {}
_ready = False


class Refused(Exception):
    """The message is for the person."""


# ---------------------------------------------------------------- Microsoft Graph, as VIRA's app

async def _app_token() -> str:
    """One token for a few minutes, instead of a sign-in for every single question."""
    if time.time() - _token.get("at", 0) > 300:
        from clients import get_graph_token
        token = await get_graph_token() or await get_graph_token()           # the company network drops one now and then
        if not token:
            raise sp.GraphError(503, "no app token")
        _token.update(at=time.time(), token=token)
    return _token["token"]


async def _app(path, method="GET", body=None, headers=None):
    token = await _app_token()
    url = URL(path if path.startswith("https://") else sp.GRAPH + path, encoded=True)
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()), timeout=aiohttp.ClientTimeout(total=40)) as http:
        for attempt in range(3):
            async with http.request(method, url, json=body, headers={"Authorization": f"Bearer {token}", **(headers or {})}) as resp:
                if resp.status in (429, 503) and attempt < 2:
                    await asyncio.sleep(min(10, int(resp.headers.get("Retry-After") or 2)))
                    continue
                data = await resp.json(content_type=None)
                if resp.status >= 400:
                    raise sp.GraphError(resp.status, str(((data or {}).get("error") or {}).get("message", ""))[:200])
                return data


async def _batch(urls) -> list:
    """[(status, body)] for many questions, 20 at a time. Waits when Microsoft asks VIRA to slow down."""
    answers, gate = [(0, {})] * len(urls), asyncio.Semaphore(4)

    async def ask(numbers):
        async with gate:
            for attempt in range(4):
                data = await _app("/$batch", "POST", {"requests": [{"id": str(n), "method": "GET", "url": urls[n]} for n in numbers]})
                again, wait = [], 2
                for r in data.get("responses", []):
                    n = int(r["id"])
                    if r.get("status") in (429, 503) and attempt < 3:
                        again.append(n)
                        wait = max(wait, int((r.get("headers") or {}).get("Retry-After") or 0))
                    else:
                        answers[n] = (r.get("status") or 0, r.get("body") or {})
                if not again:
                    return
                numbers = again
                await asyncio.sleep(min(wait, 15))
    await asyncio.gather(*(ask(list(range(i, min(i + 20, len(urls))))) for i in range(0, len(urls), 20)))
    return answers


async def _permissions(targets) -> dict:
    """{(drive, item): [permission entries]} for up to a few hundred items; None where they couldn't be read."""
    now = time.time()
    for key in [k for k, v in _rights.items() if now - v[0] > RIGHTS_SECONDS]:
        _rights.pop(key, None)
    missing = [t for t in dict.fromkeys(targets) if t not in _rights]
    answers = await _batch([f"/drives/{drive}/{'root' if item == 'root' else 'items/' + item}/permissions?$top=200" for drive, item in missing])
    for target, (status, body) in zip(missing, answers):
        if status == 200:                                  # of a very long list, the entries seen count
            _rights[target] = (now, body.get("value", []))
    return {t: _rights[t][1] if t in _rights else None for t in targets}


# ---------------------------------------------------------------- who the person is, and what they may do

async def _person(oid) -> dict:
    saved = _people.get(oid)
    if saved and time.time() - saved["at"] < RIGHTS_SECONDS:
        return saved
    import knowledge
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", oid or ""):
        raise Refused(NO_ACCESS)
    details, (user_id, groups) = await asyncio.gather(_app(f"/users/{oid}?$select=id,userPrincipalName,mail,userType,accountEnabled"),
                                                      knowledge.fetch_user_security_groups(oid))
    if not user_id or details.get("accountEnabled") is False:
        raise Refused(NO_ACCESS)
    person = {"at": time.time(), "id": details["id"].lower(), "groups": {str(g).lower() for g in groups},
              "names": {str(details.get(k) or "").lower() for k in ("userPrincipalName", "mail")} - {""},
              "member": str(details.get("userType") or "Member").lower() == "member", "teams": await _team_sites(oid)}
    _people[oid] = person
    return person


async def _team_sites(oid) -> dict:
    """{site address: {"group", "name", "site"}} for the Microsoft 365 groups they are a member or owner of."""
    if os.getenv("SHAREPOINT_TEAM_SITES", "true").strip().lower() in ("0", "false", "no", "off"):
        return {}
    ask = "microsoft.graph.group?$select=id,displayName,groupTypes&$top=999"
    answers = await _batch([f"/users/{oid}/memberOf/{ask}", f"/users/{oid}/ownedObjects/{ask}"])
    groups = {g["id"]: g.get("displayName") or "" for _, body in answers for g in body.get("value", []) if "Unified" in (g.get("groupTypes") or [])}
    now = time.time()
    new = [g for g in groups if now - _teams.get(g, (0, None))[0] > TEAM_SECONDS]
    for g, (status, body) in zip(new, await _batch([f"/groups/{g}/sites/root?$select=id,displayName,webUrl" for g in new])):
        if status in (200, 404):
            _teams[g] = (now, {"id": body["id"], "name": body.get("displayName") or groups[g], "url": body.get("webUrl") or ""} if status == 200 else None)
    return {_teams[g][1]["url"].rstrip("/").lower(): {"group": g.lower(), "name": name, "site": _teams[g][1]}
            for g, name in groups.items() if _teams.get(g, (0, None))[1] and _teams[g][1]["url"]}


def _through_team(group, person, site_url) -> bool:
    """A SharePoint group that is this team's own Members or Owners group, with the person in the team as such."""
    team = person.get("teams", {}).get(site_url.rstrip("/").lower())
    if not team:
        return False
    number, title = str(group.get("id")), str(group.get("displayName") or "")
    return (number == "5" and title == f"{team['name']} Members" and team["group"] in person["groups"]) \
        or (number == "3" and title == f"{team['name']} Owners" and f"{team['group']}_o" in person["groups"])


def _is_person(entry, person) -> bool:
    """Whether one "granted to" is this person, a group they're in, or everyone in the company."""
    login = str((entry.get("siteUser") or {}).get("loginName") or "").lower()
    if login:                                              # the most exact: it tells a group's owners from its members
        if "|membership|" in login:
            return login.rsplit("|", 1)[1] in person["names"]
        if "spo-grid-all-users" in login or login == "c:0(.s|true":
            return person["member"]
        found = re.search(r"\|([0-9a-f]{8}-[0-9a-f-]{27}(?:_o)?)$", login)
        return bool(found) and found[1] in person["groups"]
    return str((entry.get("user") or {}).get("id") or "").lower() == person["id"] \
        or str((entry.get("group") or {}).get("id") or "").lower() in person["groups"]


def rights(entries, person, site_url) -> tuple:
    """(what they may do, True when a SharePoint group that can't be looked into might give more)."""
    import knowledge
    known = {k.lower() for k in knowledge.load_sharepoint_group_map()}
    level, unsure = NONE, NONE
    for p in entries or []:
        gives = max((ROLES.get(str(r).lower(), NONE) for r in p.get("roles") or []), default=NONE)
        if not gives:
            continue
        link = p.get("link")
        if link:                                           # a sharing link: only the people it was made for
            named = p.get("grantedToIdentitiesV2") or []
            if link.get("scope") == "users" and any(_is_person(e, person) for e in named):
                level = max(level, gives)
            continue
        entry = p.get("grantedToV2") or {}
        group = entry.get("siteGroup")
        if group and not entry.get("siteUser"):
            claim = f"spg:{site_url.rstrip('/').lower()}:{group.get('id')}"
            if claim in person["groups"]:
                level = max(level, gives)
            elif claim not in known and _through_team(group, person, site_url):
                level = max(level, gives)
            elif claim not in known:
                unsure = max(unsure, gives)
        elif _is_person(entry, person):
            level = max(level, gives)
    return level, unsure > level


# ---------------------------------------------------------------- finding the site and the library

def _host() -> str:
    return os.getenv("SHAREPOINT_HOST", "bqubeglobal.sharepoint.com").lower()


async def _sites(text) -> list:
    """Sites for a link or a name. Not yet checked against the person."""
    text = str(text or "").strip()[:500]
    link = re.match(r"(?:https?://)?([\w-]+\.sharepoint\.com)(/[^?#]*)?", text, re.I)
    paths = []
    if link:
        if link[1].lower() != _host():
            return []
        part = re.match(r"/(?::\w:/(?:r/)?)?(sites|teams|s|t)/([^/]+)", unquote(link[2] or "/"), re.I)       # also /:x:/s/PMO/... sharing links
        paths = [f"/{ {'s': 'sites', 't': 'teams'}.get(part[1].lower(), part[1].lower()) }/{part[2]}"] if part else ["/"]
    else:
        slug = re.sub(r"[^\w-]+", "", text)
        paths = [f"/sites/{slug}", f"/teams/{slug}"] if slug else []

    async def one(path):
        try:
            return await _app(f"/sites/{_host()}" + (":" + quote(path) if path != "/" else "") + "?$select=id,displayName,webUrl")
        except sp.GraphError as ex:
            if ex.status in (400, 404, 403):
                return None
            raise
    found = [s for s in await asyncio.gather(*(one(p) for p in paths)) if s]
    if not found and not link and text:                    # the site's title instead of the name in its address
        data = await _app(f"/sites?search={quote(text, safe='')}&$select=id,displayName,webUrl&$top=50")
        found = [s for s in data.get("value", []) if str(s.get("displayName") or "").strip().lower() == text.lower()][:5]
    return [{"id": s["id"], "name": s.get("displayName") or "Site", "url": s.get("webUrl") or ""} for s in found if s.get("id")]


async def _libraries(site) -> list:
    data, out = await _app(f"/sites/{site['id']}/drives?$select=id,name,webUrl&$top=500"), []
    for d in data.get("value", []):
        out.append({"drive": d["id"], "library": d.get("name") or "Library", "url": d.get("webUrl") or "", "site": site["name"], "siteUrl": site["url"]})
    return out


def _called(lib, name) -> bool:
    last = unquote(lib["url"].rstrip("/").rsplit("/", 1)[-1])
    plain = lambda t: re.sub(r"\s+", " ", str(t)).strip().lower()
    return plain(name) in (plain(lib["library"]), plain(last))


async def connect(oid, site_text, library_text) -> dict:
    """{"library": ...} when the person may use it; {"choose": [...]} with the libraries of that site they may use when none is
    named or the name isn't one of them. Refused otherwise."""
    person, sites = await asyncio.gather(_person(oid), _sites(site_text))
    if not sites:
        raise Refused(NO_ACCESS)
    libraries = [lib for group in await asyncio.gather(*(_libraries(s) for s in sites)) for lib in group]
    wanted = str(library_text or "").strip()[:200]
    if re.match(r"https?://", wanted, re.I):
        site_text, wanted = wanted, ""
    if not wanted and "sharepoint.com/" in str(site_text).lower():       # a link to the library itself
        path = unquote(urlsplit(str(site_text) if "://" in str(site_text) else "https://" + str(site_text)).path).lower() + "/"
        inside = [lib for lib in libraries if path.startswith(unquote(urlsplit(lib["url"]).path).lower().rstrip("/") + "/")]
        if inside:
            wanted = max(inside, key=lambda lib: len(lib["url"]))["library"]
    entries = await _permissions([(lib["drive"], "root") for lib in libraries])
    usable, unsure_count = [], 0
    for lib in libraries:
        level, unsure = rights(entries[(lib["drive"], "root")], person, lib["siteUrl"])
        if level:
            usable.append({**lib, "access": LEVELS[level]})
        unsure_count += bool(unsure)
    if wanted:
        named = [lib for lib in usable if _called(lib, wanted)]
        if len(named) == 1:
            return {"library": named[0]}
        if len(named) > 1:
            return {"choose": named, "named": True}
    if usable:
        return {"choose": sorted(usable, key=lambda lib: lib["library"].lower()), "named": False}
    if unsure_count:                                       # for IT: the group sync would settle it
        print(f"[SharePoint library] {unsure_count} librar{'y' if unsure_count == 1 else 'ies'} may be open to someone through a SharePoint group VIRA can't look into")
    raise Refused(NO_ACCESS)


# ---------------------------------------------------------------- the sites to choose from

def _site_path(url) -> str:
    """"/sites/PMO" for any address inside that site on the company's SharePoint, or ""."""
    parts = urlsplit(str(url or ""))
    found = re.match(r"/(sites|teams)/([^/]+)", unquote(parts.path), re.I)
    return f"/{found[1].lower()}/{found[2]}" if found and (parts.hostname or "").lower() == _host() else ""


async def _used_lately(oid) -> list:
    """Addresses of files they used or that were shared with them. Only a hint where to look."""
    out = []
    for status, body in await _batch([f"/users/{oid}/insights/used?$top=200", f"/users/{oid}/insights/shared?$top=200"]):
        for i in body.get("value", []) if status == 200 else []:
            out += [(i.get("resourceVisualization") or {}).get("containerWebUrl"), (i.get("resourceReference") or {}).get("webUrl")]
    return out


async def _indexed_lately(oid) -> list:
    import sharepoint_files as sf
    if not sf.index_available() or not sf.company_search():           # the Connectors page is VIRA web: no company index unless allowed
        return []
    return [e.get("metadata_spo_item_weburi") for e in await sf._query_index(oid, order="metadata_spo_item_last_modified desc")]


async def my_sites(oid) -> list:
    """[{"site", "siteUrl", "libraries": [{"library", "access"}], "all"}], by name: what this person can choose from. Kept for a few
    minutes; choosing a library checks it again. "all" is False for a site with many libraries: only a few were looked at,
    those with files they used first, and the page asks for the others (connect without a library) when they choose that site."""
    async with _mine_locks.setdefault(oid, asyncio.Lock()):        # the page asks ahead: a second question waits for the first
        saved = _mine.get(oid)
        if saved and time.time() - saved[0] < SITES_SECONDS:
            return saved[1]

        async def hint(coro, what):
            try:
                return await coro
            except Exception as ex:
                print(f"[SharePoint library] No {what} for the list of sites: {type(ex).__name__}: {ex}")
                return []
        person, used, indexed, kept = await asyncio.gather(_person(oid), hint(_used_lately(oid), "recent files"), hint(_indexed_lately(oid), "indexed files"),
                                                   hint(asyncio.to_thread(_db, "SELECT SiteUrl FROM dbo.UserLibraries WHERE UserObjectId = ?", (oid,), True), "connected libraries"))
        sites = {_site_path(t["site"]["url"]).lower(): t["site"] for t in person["teams"].values() if _site_path(t["site"]["url"])}
        hints = {p.lower(): p for p in map(_site_path, [r["SiteUrl"] for r in kept] + used + indexed) if p and p.lower() not in sites}
        paths = list(hints.values())[:max(0, MOST_SITES - len(sites))]
        for path, (status, body) in zip(paths, await _batch([f"/sites/{_host()}:{quote(p)}?$select=id,displayName,webUrl" for p in paths])):
            if status == 200:
                sites[path.lower()] = {"id": body["id"], "name": body.get("displayName") or path.rsplit("/", 1)[-1], "url": body.get("webUrl") or ""}
        found = list(sites.values())
        seen = [unquote(str(u)).lower() for u in used + indexed if u]
        libraries, whole = [], {}
        for s, (status, body) in zip(found, await _batch([f"/sites/{s['id']}/drives?$select=id,name,webUrl&$top=500" for s in found])):
            these = [{"drive": d["id"], "library": d.get("name") or "Library", "siteUrl": s["url"], "at": unquote(str(d.get("webUrl") or "")).lower().rstrip("/") + "/"}
                     for d in (body.get("value", []) if status == 200 else []) if str(d.get("name") or "").strip().lower() not in NOT_FOR_FILES]
            whole[s["url"]] = len(these) <= TRY_FIRST
            libraries += sorted(these, key=lambda lib: -sum(u.startswith(lib["at"]) for u in seen))[:TRY_FIRST]
        entries = await _permissions([(lib["drive"], "root") for lib in libraries])
        out = []
        for s in found:
            usable = [{"library": lib["library"], "access": LEVELS[level]} for lib in libraries if lib["siteUrl"] == s["url"]
                      if (level := rights(entries[(lib["drive"], "root")], person, s["url"])[0])]
            if usable:
                out.append({"site": s["name"], "siteUrl": s["url"], "libraries": sorted(usable, key=lambda x: x["library"].lower()),
                            "all": whole[s["url"]]})
        out.sort(key=lambda s: s["site"].lower())
        for key in [k for k, v in _mine.items() if time.time() - v[0] > SITES_SECONDS]:
            _mine.pop(key, None)
        _mine[oid] = (time.time(), out)
        return out


# ---------------------------------------------------------------- dbo.UserLibraries

def _db(sql, params=(), fetch=False):
    global _ready
    from config import bot_storage
    with bot_storage._get_connection() as conn:
        cursor = conn.cursor()
        if not _ready:
            cursor.execute("""
IF OBJECT_ID('dbo.UserLibraries') IS NULL
    CREATE TABLE dbo.UserLibraries (
        LibraryId INT IDENTITY(1,1) PRIMARY KEY,
        UserObjectId NVARCHAR(100) NOT NULL,
        DriveId NVARCHAR(200) NOT NULL,
        Site NVARCHAR(300) NOT NULL,
        SiteUrl NVARCHAR(600) NOT NULL,
        Library NVARCHAR(300) NOT NULL,
        Url NVARCHAR(1000) NOT NULL,
        AddedAt DATETIME NOT NULL CONSTRAINT DF_UserLibraries_Added DEFAULT GETDATE(),
        CONSTRAINT UQ_UserLibraries UNIQUE (UserObjectId, DriveId))""")
            _ready = True
        cursor.execute(sql, params)
        rows = [dict(zip([c[0] for c in cursor.description], r)) for r in cursor.fetchall()] if fetch else None
        conn.commit()
        return rows


def _shape(row) -> dict:
    return {"id": row["LibraryId"], "drive": row["DriveId"], "site": row["Site"], "siteUrl": row["SiteUrl"], "library": row["Library"], "url": row["Url"]}


async def remember(oid, lib) -> dict:
    await asyncio.to_thread(_db, """IF NOT EXISTS (SELECT 1 FROM dbo.UserLibraries WHERE UserObjectId = ? AND DriveId = ?)
        INSERT INTO dbo.UserLibraries (UserObjectId, DriveId, Site, SiteUrl, Library, Url) VALUES (?, ?, ?, ?, ?, ?)""",
                            (oid, lib["drive"], oid, lib["drive"], lib["site"][:300], lib["siteUrl"][:600], lib["library"][:300], lib["url"][:1000]))
    rows = await asyncio.to_thread(_db, "SELECT * FROM dbo.UserLibraries WHERE UserObjectId = ? AND DriveId = ?", (oid, lib["drive"]), True)
    return {**_shape(rows[0]), "access": lib["access"]}


async def forget(oid, library_id) -> None:
    await asyncio.to_thread(_db, "DELETE FROM dbo.UserLibraries WHERE UserObjectId = ? AND LibraryId = ?", (oid, int(library_id)))


async def connected(oid) -> list:
    """The person's libraries with what they may do there now; "none" when they lost access."""
    rows = [_shape(r) for r in await asyncio.to_thread(_db, "SELECT * FROM dbo.UserLibraries WHERE UserObjectId = ? ORDER BY AddedAt", (oid,), True)]
    if not rows:
        return []
    person, entries = await asyncio.gather(_person(oid), _permissions([(r["drive"], "root") for r in rows]))
    return [{**r, "access": LEVELS[rights(entries[(r["drive"], "root")], person, r["siteUrl"])[0]]} for r in rows]


# ---------------------------------------------------------------- files

async def _listed(drive) -> tuple:
    """(every Excel, CSV, Word and PDF file in the library, newest first; True when the library was too big to read to the end). Not
    yet checked against anyone: only for use inside this module."""
    saved = _lists.get(drive)
    if saved and time.time() - saved[0] < LIST_SECONDS:
        return saved[1], saved[2]
    found, pages = {}, 0
    url = f"/drives/{drive}/root/delta?$select=id,name,size,file,deleted,webUrl,lastModifiedDateTime,lastModifiedBy,parentReference&$top=1000"
    while url and pages < MAX_PAGES:
        data = await _app(url)
        pages += 1
        for i in data.get("value", []):
            if i.get("deleted"):
                found.pop(i["id"], None)
            elif i.get("file") is not None and str(i.get("name") or "").lower().endswith(LISTED) and not str(i["name"]).startswith("~$"):
                folder = unquote(str((i.get("parentReference") or {}).get("path") or "").partition("root:")[2]).strip("/")
                found[i["id"]] = {**sp._item(i, drive), "folder": False, "path": folder}
        url = data.get("@odata.nextLink")
    items = sorted(found.values(), key=lambda i: str(i["modified"] or ""), reverse=True)
    for key in [k for k, v in _lists.items() if time.time() - v[0] > LIST_SECONDS]:
        _lists.pop(key, None)
    _lists[drive] = (time.time(), items, bool(url))
    return items, bool(url)


async def _allowed(oid, lib, items) -> list:
    """Only the files this person may open, each with what they may do."""
    person, entries = await asyncio.gather(_person(oid), _permissions([(lib["drive"], i["id"]) for i in items]))
    out = []
    for i in items:
        level, _ = rights(entries[(lib["drive"], i["id"])], person, lib["siteUrl"])
        if level:
            out.append({**i, "access": LEVELS[level], "library": {k: lib[k] for k in ("drive", "site", "siteUrl", "library")}})
    return out


async def files(oid, library_id, words="", start=0) -> dict:
    """One page of the files they may open: {"library", "files", "next" (None at the end), "partial"}."""
    rows = [lib for lib in await connected(oid) if lib["id"] == int(library_id)]
    if not rows or rows[0]["access"] == "none":
        raise Refused(NO_ACCESS if not rows else "You no longer have access to this library.")
    lib = rows[0]
    items, partial = await _listed(lib["drive"])
    asked = [w for w in re.split(r"\s+", str(words or "").strip().lower()[:100]) if w]
    items = [i for i in items if all(w in f"{i['path']}/{i['name']}".lower() for w in asked)]
    page, at = [], max(0, int(start))
    while at < len(items) and len(page) < PAGE:
        page += await _allowed(oid, lib, items[at:at + PAGE])
        at += PAGE
    return {"library": lib, "files": page, "next": at if at < len(items) else None, "partial": partial}


async def find(oid, words, matches, only=None, least=None, most=300, kinds=TABLES) -> tuple:
    """(files in the person's connected libraries for a request in chat, newest first; True when older ones weren't looked at).
    matches(item) says how many of the words its name has; least: how many are enough (all of them when not given). only: the ids
    of the libraries to look in. most: how many files to check at the most, as each one's permissions are asked for. kinds: the
    endings of the files wanted."""
    libs = [lib for lib in await connected(oid) if lib["access"] != "none" and (only is None or lib["id"] in only)]
    newest = lambda i: str(i["modified"] or "")
    groups, more = [], False
    for lib, (items, partial) in zip(libs, await asyncio.gather(*(_listed(lib["drive"]) for lib in libs))):
        groups.append([(lib["id"], i) for i in items if i["name"].lower().endswith(kinds) and (not words or matches(i) >= (least or len(words)))])
        more = more or partial
    # each library has its share first, so one that changes all the time doesn't push another's files out; the rest by date
    share = most // max(1, len(groups))
    found = [f for g in groups for f in g[:share]]
    found += sorted((f for g in groups for f in g[share:]), key=lambda f: newest(f[1]), reverse=True)[:most - len(found)]
    more = more or sum(len(g) for g in groups) > len(found)
    checked = await asyncio.gather(*(_allowed(oid, lib, [i for owner, i in found if owner == lib["id"]]) for lib in libs))
    return sorted((i for group in checked for i in group), key=newest, reverse=True), more


async def from_link(oid, share) -> dict:
    """The file behind a pasted link (share: Graph's form of it), when this person may open it."""
    try:
        raw = await _app(f"/shares/{share}/driveItem?$select=id,name,size,file,folder,webUrl,lastModifiedDateTime,lastModifiedBy,parentReference")
    except sp.GraphError as ex:
        raise Refused("I couldn't open that link. Please check it, or tell me the file's name.") from ex
    item = sp._item(raw)
    if not item["drive"] or not item["site"]:
        raise Refused("I couldn't open that link. Please tell me the file's name instead.")
    site = await _app(f"/sites/{item['site']}?$select=displayName,webUrl")
    lib = {"drive": item["drive"], "site": site.get("displayName") or "", "siteUrl": site.get("webUrl") or "", "library": ""}
    allowed = await _allowed(oid, lib, [item])
    if not allowed:
        raise Refused("You don't have access to that file, or VIRA couldn't confirm it.")
    return {**allowed[0], "folder": item["folder"]}


async def may_open(oid, item) -> bool:
    """Checked with SharePoint right now, just before a file is read."""
    _rights.pop((item["drive"], item["id"]), None)
    _people.pop(oid, None)
    return bool(await _allowed(oid, {**item["library"], "drive": item["drive"]}, [item]))
