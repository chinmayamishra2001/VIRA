"""VIRA Tasks: people and management chains from Microsoft Entra ID, read live for every routing decision.

Unlike access_manager.find_manager (one level, None for both "no manager" and "lookup failed", cached an hour), this
returns either a COMPLETE chain or an explicit failure:
- chain(oid) -> list of managers, level 1 (direct manager) first; [] when the person has no manager; None when the
  directory could not be read. It reads /users/{id}/manager one level at a time (accountEnabled included), up to 10
  levels; 404 is the top of the chain, any other non-200 is a failure (never a partial chain); a loop (A manages B
  manages A) stops safely. Successful reads are cached for at most 10 minutes.
- user(oid or email) -> ("ok", person) | ("not_found", None) | ("error", None).
- find_people(name) -> ("ok", [people]) | ("error", []), through clients.find_people_by_name.
People are dicts for task_rules: {"oid", "email", "name", "enabled", "guest", "protected", "job", "department"}.
Object ids are compared in lower case. Every HTTP call goes through _get(), so tests replace it and never reach Graph.
"""
import time
import urllib.parse

from bounded_cache import BoundedDict

GRAPH = "https://graph.microsoft.com/v1.0"
SELECT = "id,displayName,mail,userPrincipalName,accountEnabled,userType,jobTitle,department"
MAX_LEVELS = 10
CACHE_SECONDS = 600
_chains = BoundedDict(2000)            # oid -> (expires, chain): successful reads only


async def _get(path: str):
    """(HTTP status, JSON body) for a Graph GET; status 0 when there's no token or the call itself failed."""
    import aiohttp
    from clients import get_graph_token
    from net_tls import tls_context
    try:
        token = await get_graph_token()
        if not token:
            return 0, None
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                         timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.get(GRAPH + path, headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"}) as resp:
                body = await resp.json(content_type=None) if resp.status == 200 else None
                return resp.status, body
    except Exception as ex:
        print(f"[Tasks] Directory call failed: {type(ex).__name__}")
        return 0, None


def _protected(email: str) -> bool:
    try:
        from executive_protection import is_protected
        return is_protected(email)
    except Exception:
        return False


def person(u: dict) -> dict:
    email = (u.get("mail") or u.get("userPrincipalName") or "").strip().lower()
    upn = (u.get("userPrincipalName") or "").lower()
    return {"oid": str(u.get("id") or "").lower(), "email": email, "name": u.get("displayName") or email,
            "enabled": u.get("accountEnabled") is not False, "guest": u.get("userType") == "Guest" or "#ext#" in upn,
            "protected": _protected(email), "job": u.get("jobTitle") or "", "department": u.get("department") or ""}


async def user(key: str):
    """A person by object id or email: ("ok", person), ("not_found", None) or ("error", None)."""
    key = str(key or "").strip()
    if not key:
        return "not_found", None
    status, body = await _get(f"/users/{urllib.parse.quote(key)}?$select={SELECT}")
    if status == 200 and body and body.get("id"):
        return "ok", person(body)
    if status == 404 and "@" in key:                    # an email that isn't the sign-in name: look it up by mail
        flt = urllib.parse.quote(f"mail eq '{key.replace(chr(39), chr(39) * 2)}'")
        status, body = await _get(f"/users?$filter={flt}&$top=2&$select={SELECT}")
        if status == 200:
            found = (body or {}).get("value") or []
            return ("ok", person(found[0])) if len(found) == 1 else ("not_found", None)
    if status == 404:
        return "not_found", None
    return "error", None


async def chain(oid: str, fresh: bool = False):
    """The person's managers, direct manager first: a complete list, [] for no manager, or None when the directory
    failed."""
    start = str(oid or "").strip().lower()
    if not start:
        return None
    hit = _chains.get(start)
    if hit and not fresh and hit[0] > time.time():
        return list(hit[1])
    managers, seen, current = [], {start}, start
    for _ in range(MAX_LEVELS):
        status, body = await _get(f"/users/{urllib.parse.quote(current)}/manager?$select={SELECT}")
        if status == 404:
            break                                           # the top of the chain
        if status != 200 or not body or not body.get("id"):
            return None                                     # never a partial chain
        m = person(body)
        if m["oid"] in seen:
            break                                           # a loop in the directory: stop safely
        managers.append(m)
        seen.add(m["oid"])
        current = m["oid"]
    _chains[start] = (time.time() + CACHE_SECONDS, managers)
    return list(managers)


async def find_people(query: str, limit: int = 10):
    """("ok", [people without oid]) or ("error", []): name or email as typed. Pick one, then resolve it with user()."""
    from clients import find_people_by_name
    found = await find_people_by_name(str(query or "").strip(), limit)
    if found is None:
        return "error", []
    return "ok", [{"oid": "", "email": (p.get("email") or "").lower(), "name": p.get("name") or "",
                   "job": p.get("job_title") or "", "department": p.get("department") or "",
                   "enabled": True, "guest": False, "protected": _protected(p.get("email") or "")} for p in found]


def forget(oid: str = "") -> None:
    """Drop cached chains (one person, or all): the overnight refresh reads fresh."""
    if oid:
        _chains.pop(str(oid).lower(), None)
    else:
        _chains.clear()
