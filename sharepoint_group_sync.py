"""SharePoint group sync: keeps sharepoint_group_map.json fresh, so knowledge search shows each person only the
documents their SharePoint groups can open.

Python version of sync_sharepoint_groups.ps1, for hosts without the Windows certificate store (the AWS container).
It writes the same file in the same format; knowledge.py reloads it when it changes and ignores it once it is more
than 2 hours old, so this runs every hour by default.

Signs in to SharePoint as VIRA's app (MICROSOFT_APP_ID / MICROSOFT_APP_TENANT_ID) with a certificate, because
SharePoint's REST API only accepts certificates for app-only sign-in, not client secrets.

Settings (.env or environment):
- SHAREPOINT_CERT_PEM            the certificate and its private key, PEM, or the PEM base64-encoded on one line.
                                 Not set: the sync is off (the Windows scheduled task may be doing it instead).
- SHAREPOINT_SYNC_SITES          comma-separated site URLs (default: the 5 sites below)
- SHAREPOINT_GROUP_SYNC_MINUTES  minutes between runs (default 60; keep it under 120)
- SHAREPOINT_GROUP_MAP_FILE      where to write the map (same setting knowledge.py reads)

Run once by hand: python sharepoint_group_sync.py
"""
import asyncio
import base64
import json
import os
import time
import uuid
from urllib.parse import urlsplit

import aiohttp
import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from net_tls import tls_context

DEFAULT_SITES = [
    "https://bqubeglobal.sharepoint.com/sites/PMO",
    "https://bqubeglobal.sharepoint.com/sites/Test",
    "https://bqubeglobal.sharepoint.com/sites/drilling",
    "https://bqubeglobal.sharepoint.com/sites/cs",
    "https://bqubeglobal.sharepoint.com/sites/bogel",
]
RETRY_SECONDS = 300
HEADERS = {"Accept": "application/json;odata=nometadata"}
LOG = "[SharePoint Sync]"


def map_file() -> str:
    return os.getenv("SHAREPOINT_GROUP_MAP_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "sharepoint_group_map.json")


def sites() -> list:
    raw = os.getenv("SHAREPOINT_SYNC_SITES", "")
    return [s.strip() for s in raw.split(",") if s.strip()] or DEFAULT_SITES


def interval_seconds() -> int:
    try:
        minutes = int(os.getenv("SHAREPOINT_GROUP_SYNC_MINUTES", "60"))
    except ValueError:
        minutes = 60
    return max(5, minutes) * 60


def _pem() -> bytes:
    raw = (os.getenv("SHAREPOINT_CERT_PEM") or "").strip()
    if not raw:
        return b""
    if "-----BEGIN" in raw:
        return raw.replace("\\n", "\n").encode()
    return base64.b64decode(raw)


def enabled() -> bool:
    return bool(_pem()) and bool(os.getenv("MICROSOFT_APP_ID")) and bool(os.getenv("MICROSOFT_APP_TENANT_ID"))


def _credentials():
    pem = _pem()
    key = serialization.load_pem_private_key(pem, password=None)
    cert = x509.load_pem_x509_certificate(pem)
    return key, cert


def _client_assertion(tenant: str, client: str, key, cert) -> str:
    """A signed JWT that proves VIRA holds the certificate's private key (x5t = the certificate's SHA-1 thumbprint)."""
    x5t = base64.urlsafe_b64encode(cert.fingerprint(hashes.SHA1())).rstrip(b"=").decode()   # nosec B303: x5t is defined as the SHA-1 thumbprint
    now = int(time.time())
    claims = {"aud": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", "iss": client, "sub": client,
              "jti": str(uuid.uuid4()), "nbf": now, "exp": now + 600}
    return jwt.encode(claims, key, algorithm="RS256", headers={"x5t": x5t})


async def _token(http: aiohttp.ClientSession, resource: str, key, cert) -> str:
    tenant, client = os.getenv("MICROSOFT_APP_TENANT_ID"), os.getenv("MICROSOFT_APP_ID")
    data = {"client_id": client, "scope": f"{resource}/.default", "grant_type": "client_credentials",
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": _client_assertion(tenant, client, key, cert)}
    async with http.post(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", data=data) as r:
        body = await r.json(content_type=None)
        if r.status != 200 or "access_token" not in body:
            raise RuntimeError(f"sign-in failed (HTTP {r.status}): {body.get('error')}: {str(body.get('error_description', ''))[:200]}")
        return body["access_token"]


async def _get(http: aiohttp.ClientSession, url: str, token: str) -> list:
    async with http.get(url, headers={**HEADERS, "Authorization": f"Bearer {token}"}) as r:
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}: {(await r.text())[:200]}")
        return (await r.json(content_type=None)).get("value") or []


def _skip(title: str) -> bool:
    t = (title or "").lower()
    return t.startswith("limited access") or t.startswith("sharinglinks.")


async def run_once() -> bool:
    """Reads every group's members on each site and replaces the map file. Keeps the previous file on failure."""
    key, cert = _credentials()
    groups, skipped, tokens = {}, 0, {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60),
                                     connector=aiohttp.TCPConnector(ssl=tls_context())) as http:
        for site in sites():
            site = site.rstrip("/")
            parts = urlsplit(site)
            resource = f"{parts.scheme}://{parts.netloc}"
            site_key = site.lower()
            try:
                if resource not in tokens:
                    tokens[resource] = await _token(http, resource, key, cert)
                token = tokens[resource]
                site_groups = await _get(http, f"{site}/_api/web/sitegroups?$select=Id,Title&$top=5000", token)
            except Exception as e:
                print(f"{LOG} SKIPPED site {site}: {e}")
                skipped += 1
                continue
            read, hidden = 0, 0
            for g in site_groups:
                if _skip(g.get("Title")):
                    continue
                try:
                    users = await _get(http, f"{site}/_api/web/sitegroups({g['Id']})/users?$select=LoginName&$top=5000", token)
                    groups[f"spg:{site_key}:{g['Id']}"] = [u.get("LoginName") for u in users if u.get("LoginName")]
                    read += 1
                except Exception as e:
                    skipped += 1
                    if str(e).startswith("HTTP 403"):
                        hidden += 1  # group membership visible to its members only; same for the PowerShell job
                    else:
                        print(f"{LOG} SKIPPED group {g.get('Id')} '{g.get('Title')}' on {site}: {e}")
            note = f", {hidden} skipped (membership hidden from VIRA: HTTP 403)" if hidden else ""
            print(f"{LOG} {site}: {read} groups read{note}")
    if not groups:
        print(f"{LOG} FAILED, keeping the previous file: no site groups could be read")
        return False
    path = map_file()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"generated_at": int(time.time()), "groups": groups}, f, indent=2)
    os.replace(tmp, path)
    print(f"{LOG} OK: {len(groups)} site groups written to {path} ({skipped} skipped)")
    return True


async def loop() -> None:
    if not enabled():
        print(f"{LOG} Off (set SHAREPOINT_CERT_PEM, MICROSOFT_APP_ID and MICROSOFT_APP_TENANT_ID to turn it on)")
        return
    every = interval_seconds()
    while True:
        try:
            ok = await run_once()
        except Exception as e:
            print(f"{LOG} Run failed, keeping the previous file: {type(e).__name__}: {e}")
            ok = False
        await asyncio.sleep(every if ok else min(every, RETRY_SECONDS))


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv()
    if not enabled():
        raise SystemExit("Set SHAREPOINT_CERT_PEM, MICROSOFT_APP_ID and MICROSOFT_APP_TENANT_ID first.")
    raise SystemExit(0 if asyncio.run(run_once()) else 1)
