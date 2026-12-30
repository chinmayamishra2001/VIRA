"""Microsoft Graph for SharePoint: the calls, error types and file shape that sharepoint_files.py and sharepoint_library.py use.

The SharePoint browser that used to live here (/sharepoint, /api/web/sp/...) was removed: on VIRA web, SharePoint is reached only
through the libraries connected on the Connectors page. /sharepoint now opens Connectors, so old links still go somewhere useful.
"""
import re

import aiohttp
from aiohttp import web

import web_auth
from net_tls import tls_context

GRAPH = "https://graph.microsoft.com/v1.0"
ID_RE = re.compile(r"^[A-Za-z0-9!,._\-]{1,300}$")          # Graph site / drive / item / list ids


class NotConnected(Exception):
    pass


class GraphError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _check_id(*values):
    for v in values:
        if not ID_RE.match(v or ""):
            raise web.HTTPBadRequest(text="Unknown item")


async def _graph(oid: str, path: str, method: str = "GET", body: dict = None, headers: dict = None, again: bool = True):
    token = await web_auth.graph_token(oid)
    if not token:
        raise NotConnected()
    h = {"Authorization": f"Bearer {token}", **(headers or {})}
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                     timeout=aiohttp.ClientTimeout(total=40)) as http:
        async with http.request(method, path if path.startswith("https://") else GRAPH + path, json=body, headers=h) as resp:
            if resp.status == 401:
                web_auth.expire_graph_token(oid)           # ended early (e.g. a password change): try once with a new token
                if again:
                    return await _graph(oid, path, method, body, headers, again=False)
                raise NotConnected()
            data = await resp.json(content_type=None) if resp.content_length != 0 else {}
            if resp.status >= 400:
                message = ((data or {}).get("error") or {}).get("message", "") if isinstance(data, dict) else ""
                raise GraphError(resp.status, message or f"HTTP {resp.status}")
            return data


def _item(i: dict, drive_id: str = None) -> dict:
    remote = i.get("remoteItem") or {}
    src = remote or i
    parent = src.get("parentReference") or {}
    return {"id": src.get("id"), "drive": drive_id or parent.get("driveId"), "name": src.get("name") or i.get("name"),
            "folder": bool(src.get("folder")), "children": (src.get("folder") or {}).get("childCount"),
            "size": src.get("size"), "url": src.get("webUrl") or i.get("webUrl"),
            "modified": src.get("lastModifiedDateTime") or i.get("lastModifiedDateTime"),
            "by": ((src.get("lastModifiedBy") or {}).get("user") or {}).get("displayName"),
            "site": parent.get("siteId")}


async def _to_connectors(request: web.Request) -> web.Response:
    raise web.HTTPFound("/app?open=connectors")


def add_routes(app: web.Application) -> None:
    app.router.add_get("/sharepoint", _to_connectors)
