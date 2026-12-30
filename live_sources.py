"""Where a live dashboard's data comes from (live_dashboards.py), read again whenever the dashboard is opened or checked.

A source is a small dict, saved with the dashboard; never the data itself:
- {"kind": "file", "item": {...}}: an Excel or CSV file in SharePoint or OneDrive (sharepoint_files.download, which checks that the
  person may still open it, through a connected library or their own Microsoft sign-in).
- {"kind": "list", "site": id, "list": id, "name", "url"}: a SharePoint list, read with the person's own Microsoft sign-in, so
  SharePoint itself decides what they may see.
- {"kind": "sql", "connection": key, "schema", "table"}: a table or view in a database an administrator set up in LIVE_SQL_SOURCES
  (a JSON list of {"name", "connection" (ODBC), "schemas" (optional), "people" (optional: emails or "@domain")}). Give it a
  login that may only read what people should see: everyone allowed to use the connection sees the whole table.
- {"kind": "url", "url": "https://..."}: a CSV or Excel file at a web address (e.g. a published CSV). Only https, and never an
  address inside the company network.

check() says cheaply whether the data changed (a "stamp": the file's change time, the list's, a checksum of the table, the web
file's ETag); read() returns the tables. Both raise SourceError with words for the person.
"""
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import quote, unquote, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver

import ppt_module as pm

SPREADSHEETS = (".xlsx", ".xlsm", ".csv")
MAX_BYTES = 30 * 1024 * 1024
LIST_SKIP = {"ContentType", "Attachments", "Edit", "LinkTitleNoMenu", "LinkTitle", "DocIcon", "ItemChildCount", "FolderChildCount",
             "_ComplianceFlags", "_ComplianceTag", "_ComplianceTagWrittenTime", "_ComplianceTagUserId", "_IsRecord", "AppAuthor",
             "AppEditor", "_UIVersionString", "ComplianceAssetId", "_ColorTag", "Author", "Editor"}
IDENT = re.compile(r"^[\w .$#@-]{1,128}$")


class SourceError(Exception):
    """status: 403 no access, 404 gone, 409 not connected, 413 too large, 502 the source failed."""
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def label(src) -> str:
    kind = src.get("kind")
    if kind == "file":
        return str(src["item"].get("name") or "file")
    if kind == "list":
        return f"{src.get('name') or 'SharePoint list'} (SharePoint list)"
    if kind == "sql":
        found = connection(src.get("connection"))
        return f"{src.get('schema')}.{src.get('table')} in {found['name'] if found else 'a database'}"
    parts = urlsplit(src.get("url") or "")
    name = unquote(parts.path.rstrip("/").rsplit("/", 1)[-1])[:80]
    return f"{name} from {parts.netloc}" if name and "." in name else parts.netloc or "a web address"


def kind_words(src) -> str:
    return {"file": "SharePoint or OneDrive file", "list": "SharePoint list", "sql": "Database", "url": "Web link"}.get(src.get("kind"), "")


async def check(oid, src, email="") -> dict:
    """{"stamp" (None: only a full read can tell), "changed" (ISO, when known), "by", "url"}."""
    kind = src.get("kind")
    try:
        if kind == "file":
            return await _file_check(oid, src)
        if kind == "list":
            return await _list_check(oid, src)
        if kind == "sql":
            return await asyncio.to_thread(_sql_check, src, email)
        if kind == "url":
            return await _url_check(src)
    except SourceError:
        raise
    except Exception as ex:
        raise _error(ex) from ex
    raise SourceError(400, "This dashboard's data source isn't supported.")


async def read(oid, src, email="") -> tuple:
    """(tables, {"stamp", "changed", "by", "url"})."""
    kind = src.get("kind")
    try:
        if kind == "file":
            return await _file_read(oid, src)
        if kind == "list":
            return await _list_read(oid, src)
        if kind == "sql":
            return await asyncio.to_thread(_sql_read, src, email)
        if kind == "url":
            return await _url_read(src)
    except SourceError:
        raise
    except Exception as ex:
        raise _error(ex) from ex
    raise SourceError(400, "This dashboard's data source isn't supported.")


def _error(ex) -> SourceError:
    import sharepoint_library as sl
    import sharepoint_module as sp
    print(f"[LIVE] Reading a source failed: {type(ex).__name__}: {ex}")
    if isinstance(ex, sp.NotConnected):
        return SourceError(409, "VIRA needs your Microsoft sign-in to read this. Sign in on the Connectors page, then open the dashboard again.")
    if isinstance(ex, sl.Refused):
        return SourceError(403, str(ex))
    status = getattr(ex, "status", None)
    if status in (401, 403):
        return SourceError(403, "You don't have access to this data any more, or VIRA couldn't confirm it.")
    if status == 404:
        return SourceError(404, "The data was moved or deleted, so this dashboard can't be updated.")
    if status == 413:
        return SourceError(413, "The data is now too large for a dashboard.")
    return SourceError(502, "VIRA couldn't reach the data just now. Please try again in a moment.")


def _stamp(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:32]


# ---------------------------------------------------------------- SharePoint and OneDrive files

async def _file_check(oid, src):
    import sharepoint_files as sf
    now = await sf.details(oid, src["item"])
    return {"stamp": _stamp(now.get("modified"), now.get("size")), "changed": now.get("modified"), "by": now.get("by"), "url": now.get("url")}


async def _file_read(oid, src):
    import sharepoint_files as sf
    item = src["item"]
    if not str(item.get("name") or "").lower().endswith(SPREADSHEETS):
        raise SourceError(400, "A live dashboard needs an Excel or CSV file.")
    now, data = await sf.download(oid, item, min(pm.file_limit(item["name"]), MAX_BYTES))
    _, tables = await pm.read_source(now["name"], data, None)
    return tables, {"stamp": _stamp(now.get("modified"), now.get("size")), "changed": now.get("modified"), "by": now.get("by"),
                    "url": now.get("url")}


# ---------------------------------------------------------------- SharePoint lists (the person's own Microsoft sign-in)

async def list_from_link(oid, link) -> dict:
    """The list behind a link like https://x.sharepoint.com/sites/Finance/Lists/Projects/AllItems.aspx."""
    import sharepoint_module as sp
    parts = urlsplit(link)
    if not parts.netloc.lower().endswith(".sharepoint.com"):
        raise SourceError(400, "That isn't a SharePoint address.")
    path = [p for p in unquote(parts.path).split("/") if p]
    site_path = "/" + "/".join(path[:2]) if len(path) >= 2 and path[0].lower() in ("sites", "teams") else ""
    try:
        site = await sp._graph(oid, f"/sites/{parts.netloc}:{quote(site_path)}?$select=id,displayName,webUrl" if site_path
                               else f"/sites/{parts.netloc}?$select=id,displayName,webUrl")
    except Exception as ex:
        raise _error(ex) from ex
    wanted = unquote(link).lower().split("?")[0]
    for found in await site_lists(oid, site["id"]):
        if wanted.startswith(found["url"].lower().rstrip("/") + "/") or wanted.rstrip("/") == found["url"].lower().rstrip("/"):
            return {"kind": "list", "site": site["id"], "list": found["id"], "name": found["name"], "url": found["url"]}
    raise SourceError(404, "VIRA couldn't find a list at that address that you can open.")


async def find_sites(oid, words) -> list:
    import sharepoint_module as sp
    try:
        data = await sp._graph(oid, f"/sites?search={quote(words[:80] or '*')}&$select=id,displayName,webUrl&$top=25")
    except Exception as ex:
        raise _error(ex) from ex
    return [{"id": s["id"], "name": s.get("displayName") or s.get("webUrl"), "url": s.get("webUrl")} for s in data.get("value", []) if s.get("id")]


async def site_lists(oid, site) -> list:
    import sharepoint_module as sp
    try:
        data = await sp._graph(oid, f"/sites/{site}/lists?$select=id,displayName,webUrl,list,lastModifiedDateTime&$top=200")
    except Exception as ex:
        raise _error(ex) from ex
    return [{"id": l["id"], "name": l.get("displayName"), "url": l.get("webUrl") or "", "changed": l.get("lastModifiedDateTime")}
            for l in data.get("value", []) if not (l.get("list") or {}).get("hidden")
            and (l.get("list") or {}).get("template") not in ("documentLibrary", "webPageLibrary", "pictureLibrary")]


async def _list_check(oid, src):
    import sharepoint_module as sp
    meta = await sp._graph(oid, f"/sites/{src['site']}/lists/{src['list']}?$select=id,displayName,webUrl,lastModifiedDateTime")
    return {"stamp": _stamp(meta.get("lastModifiedDateTime")), "changed": meta.get("lastModifiedDateTime"), "by": None, "url": meta.get("webUrl")}


async def _list_read(oid, src):
    import dashboard_data as dd
    import sharepoint_module as sp
    base = f"/sites/{src['site']}/lists/{src['list']}"
    meta, cols = await asyncio.gather(sp._graph(oid, f"{base}?$select=id,displayName,webUrl,lastModifiedDateTime"),
                                      sp._graph(oid, f"{base}/columns?$top=300"))
    keep = [c for c in cols.get("value", []) if c.get("name") and c["name"] not in LIST_SKIP and not c.get("hidden")
            and (not c.get("readOnly") or c["name"] in ("Created", "Modified"))
            and not c.get("personOrGroup") and not c.get("lookup") and not c.get("thumbnail") and not c.get("geolocation")]
    header = [c.get("displayName") or c["name"] for c in keep] + ["Created by"]
    rows, url = [], f"{base}/items?$expand=fields&$top=999"
    while url and len(rows) <= dd.MAX_ROWS:
        page = await sp._graph(oid, url)
        for item in page.get("value", []):
            fields = item.get("fields") or {}
            rows.append([_cell(fields.get(c["name"])) for c in keep] + [((item.get("createdBy") or {}).get("user") or {}).get("displayName") or ""])
        url = page.get("@odata.nextLink")
    if len(rows) > dd.MAX_ROWS:
        raise SourceError(413, f"The list has more than {dd.MAX_ROWS:,} items, more than a dashboard can show.")
    name = meta.get("displayName") or src.get("name") or "List"
    return [pm.Table(name, header, rows)], {"stamp": _stamp(meta.get("lastModifiedDateTime")), "changed": meta.get("lastModifiedDateTime"),
                                            "by": None, "url": meta.get("webUrl")}


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return "; ".join(_cell(v) for v in value)
    if isinstance(value, dict):
        return str(value.get("LookupValue") or value.get("Label") or value.get("Url") or value.get("Description") or "")
    text = str(value)
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", text):   # SharePoint dates: the day (UTC midnight for date-only columns)
        return text[:10] if text.endswith("T00:00:00Z") else text.replace("T", " ").rstrip("Z")
    return text


# ---------------------------------------------------------------- databases (set up by an administrator)

def connections() -> list:
    try:
        found = json.loads(os.getenv("LIVE_SQL_SOURCES", "") or "[]")
    except ValueError:
        print("[LIVE] LIVE_SQL_SOURCES isn't valid JSON; no database connections are offered")
        return []
    out = []
    for n, c in enumerate(found if isinstance(found, list) else []):
        if isinstance(c, dict) and c.get("connection") and c.get("name"):
            key = re.sub(r"[^a-z0-9]+", "-", str(c["name"]).lower()).strip("-")[:40] or f"db{n}"
            out.append({**c, "key": key})
    return out


def connection(key):
    return next((c for c in connections() if c["key"] == key), None)


def may_use(conn, email) -> bool:
    people = [str(p).strip().lower() for p in conn.get("people") or [] if str(p).strip()]
    email = str(email or "").lower()
    return not people or any(email == p or (p.startswith("@") and email.endswith(p)) for p in people)


def allowed_connections(email) -> list:
    return [{"key": c["key"], "name": c["name"]} for c in connections() if may_use(c, email)]


def _sql(src_or_key, email):
    import pyodbc
    conn = connection(src_or_key if isinstance(src_or_key, str) else src_or_key.get("connection"))
    if not conn or not may_use(conn, email):
        raise SourceError(403, "You can't use that database connection, or it was removed.")
    db = pyodbc.connect(conn["connection"], timeout=15, readonly=True)
    db.timeout = 60
    return db, conn


def sql_tables(key, email) -> list:
    db, conn = _sql(key, email)
    with db:
        cur = db.cursor()
        cur.execute("SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM INFORMATION_SCHEMA.TABLES ORDER BY TABLE_SCHEMA, TABLE_NAME")
        schemas = {str(s).lower() for s in conn.get("schemas") or []}
        return [{"schema": r[0], "table": r[1], "view": r[2] == "VIEW"} for r in cur.fetchall()
                if (not schemas or str(r[0]).lower() in schemas) and str(r[0]).lower() not in ("sys", "information_schema")][:500]


def _qualified(db, conn, src) -> str:
    """[schema].[table], only when it is one of the connection's own tables or views."""
    schema, table = str(src.get("schema") or ""), str(src.get("table") or "")
    if not IDENT.match(schema) or not IDENT.match(table):
        raise SourceError(400, "That table name isn't valid.")
    cur = db.cursor()
    cur.execute("SELECT 1 FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?", (schema, table))
    schemas = {str(s).lower() for s in conn.get("schemas") or []}
    if not cur.fetchone() or (schemas and schema.lower() not in schemas):
        raise SourceError(404, "That table or view isn't there any more.")
    return f"[{schema.replace(']', ']]')}].[{table.replace(']', ']]')}]"


def _sql_check(src, email):
    db, conn = _sql(src, email)
    with db:
        name = _qualified(db, conn, src)
        try:
            cur = db.cursor()
            cur.execute(f"SELECT COUNT_BIG(*), CHECKSUM_AGG(BINARY_CHECKSUM(*)) FROM {name}")
            count, checksum = cur.fetchone()
            return {"stamp": _stamp(count, checksum), "changed": None, "by": None, "url": None}
        except Exception as ex:                       # some column types can't be checksummed: then only a full read tells
            print(f"[LIVE] Checksum not available for {name}: {type(ex).__name__}")
            return {"stamp": None, "changed": None, "by": None, "url": None}


def _sql_read(src, email):
    import dashboard_data as dd
    db, conn = _sql(src, email)
    with db:
        name = _qualified(db, conn, src)
        cur = db.cursor()
        cur.execute(f"SELECT TOP ({dd.MAX_ROWS + 1}) * FROM {name}")
        header = [d[0] for d in cur.description]
        rows = [[_sql_cell(v) for v in r] for r in cur.fetchall()]
        if len(rows) > dd.MAX_ROWS:
            raise SourceError(413, f"The table has more than {dd.MAX_ROWS:,} rows, more than a dashboard can show. Ask for a smaller view.")
        try:
            cur.execute(f"SELECT COUNT_BIG(*), CHECKSUM_AGG(BINARY_CHECKSUM(*)) FROM {name}")
            stamp = _stamp(*cur.fetchone())
        except Exception:
            stamp = None
    return [pm.Table(str(src["table"]), header, rows)], {"stamp": stamp, "changed": None, "by": None, "url": None}


def _sql_cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d") if (v.hour, v.minute, v.second) == (0, 0, 0) else v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, (bytes, bytearray)):
        return ""
    return str(v)


# ---------------------------------------------------------------- files at a web address

class _PublicOnly(AbstractResolver):
    """Resolves names only to public internet addresses, also after a redirect, so a link can't reach VIRA's own network."""

    def __init__(self):
        self._inner = DefaultResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        found = await self._inner.resolve(host, port, family)
        public = [f for f in found if ipaddress.ip_address(f["host"]).is_global]
        if not public:
            raise SourceError(400, "That address isn't on the public internet, so VIRA won't read it.")
        return public

    async def close(self):
        await self._inner.close()


def check_url(url) -> str:
    url = str(url or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise SourceError(400, "Please give an https:// address of a CSV or Excel file.")
    try:
        if not ipaddress.ip_address(parts.hostname).is_global:
            raise SourceError(400, "That address isn't on the public internet, so VIRA won't read it.")
    except ValueError:
        pass                                          # a name: checked when it is resolved
    return url


def _session():
    from net_tls import tls_context
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context(), resolver=_PublicOnly()),
                                 timeout=aiohttp.ClientTimeout(total=60))


async def _url_check(src):
    url = check_url(src["url"])
    async with _session() as http:
        try:
            async with http.head(url, allow_redirects=True, max_redirects=3) as resp:
                tag = resp.headers.get("ETag") or resp.headers.get("Last-Modified")
                if resp.status < 400 and tag and resp.url.scheme == "https":
                    return {"stamp": _stamp(tag), "changed": resp.headers.get("Last-Modified"), "by": None, "url": url}
        except aiohttp.ClientError:
            pass
    return {"stamp": None, "changed": None, "by": None, "url": url}            # no ETag: only reading it again tells


async def _url_read(src):
    url = check_url(src["url"])
    async with _session() as http:
        async with http.get(url, allow_redirects=True, max_redirects=3) as resp:
            if resp.url.scheme != "https":
                raise SourceError(400, "That address sent VIRA to a page that isn't secure (https), so it wasn't read.")
            if resp.status >= 400:
                raise SourceError(404 if resp.status in (404, 410) else 403 if resp.status in (401, 403) else 502,
                                  "VIRA couldn't read that address. Check it opens without signing in.")
            data = bytearray()
            async for chunk in resp.content.iter_chunked(256 * 1024):
                data += chunk
                if len(data) > MAX_BYTES:
                    raise SourceError(413, "The file at that address is too large for a dashboard.")
            kind, tag = resp.headers.get("Content-Type", "").lower(), resp.headers.get("ETag") or resp.headers.get("Last-Modified")
            modified = resp.headers.get("Last-Modified")
    data = bytes(data)
    path = unquote(urlsplit(url).path).lower()
    name = os.path.basename(path) or "data"
    if data[:2] == b"PK" or "spreadsheetml" in kind or path.endswith((".xlsx", ".xlsm")):
        name = name if name.endswith((".xlsx", ".xlsm")) else name + ".xlsx"
    elif "html" in kind or data.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
        raise SourceError(400, "That address shows a web page, not a CSV or Excel file. Use the file's own (download or published CSV) link.")
    else:
        name = name if name.endswith(".csv") else name + ".csv"
    _, tables = await pm.read_source(name, data, None)
    return tables, {"stamp": _stamp(tag) if tag else hashlib.sha256(data).hexdigest()[:32], "changed": modified, "by": None, "url": url}
