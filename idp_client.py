"""Vira IDP (Intelligent Document Processing) REST API: reads O&M manuals and logbooks (PDF or DOCX) and returns three
registries as JSON (maintenance checks, spare parts, troubleshooting).

Only idp_mcp.py (VIRA's IDP MCP server) uses this; VIRA and other apps go through the MCP server, not this file.

Settings (.env)
  IDP_BASE_URL  the IDP address, default the TEST environment (https://d1hqo2orpckrfu.cloudfront.net)
  IDP_JWT_SECRET  set: every call signs in as the person it is for, with a short pass VIRA makes for them (idp_auth.py).
                Nobody creates or pastes tokens then.
  IDP_TOKEN     used only while IDP_JWT_SECRET is empty: one bearer token the IDP accepts (its own JWT). Kept on the
                server only: never in pages, URLs or git. Read again from .env on every call, so a new one works at once.
  IDP_MODEL     the model the IDP uses, default claude-sonnet-5-5 (the IDP's recommended default)

How a document goes through (IDP API guide, TEST environment)
  1. small files: POST /api/extract/jobs with the file; large ones: POST /api/extract/uploads -> PUT the file to the
     pre-signed S3 address -> POST /api/extract/jobs with upload_key (one request through CloudFront must finish in ~60 s)
  2. GET /api/extract/jobs/{job_id} every few seconds -> status queued / running / done / error, progress 0..1
  3. done: `result` holds the extract; meta.run_id is its permanent id (GET /api/fabric/extracts/{run_id} later)

CloudFront can answer an unknown or refused path with the web app's index.html and HTTP 200, so every answer must be
JSON before it is trusted.
"""
import base64
import json
import os
import time
from pathlib import Path

import aiohttp

ENV_FILE = Path(__file__).resolve().parent / ".env"
DEFAULT_BASE = "https://d1hqo2orpckrfu.cloudfront.net"
DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_FILE_BYTES = 100 * 1024 * 1024       # the IDP's limit
DIRECT_UPLOAD_BYTES = 8 * 1024 * 1024    # above this, the pre-signed S3 upload (a direct upload must finish within ~60 s)
TIMEOUT = aiohttp.ClientTimeout(total=55)
UPLOAD_TIMEOUT = aiohttp.ClientTimeout(total=30 * 60)

# Document types VIRA offers -> the IDP's equipment_category. New IDP types are added here only.
DOCUMENT_TYPES = {
    "om_manual": {"category": "Default", "label": "O&M manual",
                  "returns": "maintenance checks, spare parts and troubleshooting"},
    "logbook": {"category": "Logbook", "label": "Logbook (dated field history)",
                "returns": "dated maintenance entries: date, work done, parts renewed, attended by, remarks"},
}


class IdpError(Exception):
    """A problem worth telling the person about (no token, expired token, refused, too large, ...)."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _setting(name, default=""):
    """From .env (read fresh, so a replaced token works at once), else the environment."""
    try:
        from dotenv import dotenv_values
        value = dotenv_values(ENV_FILE).get(name) if ENV_FILE.exists() else None
    except Exception:
        value = None
    return str(value or os.getenv(name) or default).strip().strip('"').strip("'")


def base_url() -> str:
    url = _setting("IDP_BASE_URL", DEFAULT_BASE).rstrip("/")
    if not url.startswith("https://"):
        raise IdpError("The IDP address (IDP_BASE_URL) must start with https://")
    return url


def model() -> str:
    return _setting("IDP_MODEL", DEFAULT_MODEL)


def token_expiry(token: str):
    """The token's expiry (epoch seconds) from its readable part, or None. Not a check of the signature (the IDP does that)."""
    try:
        part = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))).get("exp"))
    except Exception:
        return None


def _token() -> str:
    token = _setting("IDP_TOKEN")
    if not token:
        raise IdpError("The IDP isn't connected yet: IDP_TOKEN is missing on the VIRA server.")
    exp = token_expiry(token)
    if exp and exp < time.time():
        raise IdpError("VIRA's sign-in to the IDP has expired. Ask your VIRA administrator to renew IDP_TOKEN.", 401)
    return token


async def _headers(owner=None) -> dict:
    """Signed in as the person (owner: their Entra object id) when IDP_JWT_SECRET is set, else with IDP_TOKEN."""
    import idp_auth
    if not idp_auth.per_person():
        return {"Authorization": f"Bearer {_token()}", "Accept": "application/json"}
    return {"Authorization": f"Bearer {await idp_auth.token(owner)}", "Accept": "application/json"}


async def _json(resp) -> dict:
    """The IDP's JSON answer; raises IdpError for errors and for CloudFront's index.html stand-in."""
    ctype = resp.headers.get("Content-Type", "")
    raw = await resp.read()
    data = None
    if "json" in ctype:
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    if resp.status >= 400 or data is None:
        detail = data.get("detail") if isinstance(data, dict) else None
        detail = detail if isinstance(detail, str) else (json.dumps(detail)[:300] if detail else "")
        raise IdpError(_explain(resp.status, detail, data is None), resp.status)
    return data


def _explain(status, detail, not_json) -> str:
    if status in (401, 403) and (_setting("IDP_JWT_SECRET") or _setting("IDP_JWT_SECRET_ARN")):
        import idp_auth
        if idp_auth.jwt_mode():
            if detail == "Invalid or expired authentication token":
                print("[IDP sign-in] The IDP refused a pass VIRA made: VIRA's key doesn't match the IDP's JWT_SECRET")
                idp_auth.forget_key()
                return "The IDP didn't accept VIRA's sign-in. Please tell your VIRA administrator."
            if "inactive" in (detail or "") or "disabled" in (detail or ""):
                return "Your IDP account is inactive. Ask the IDP administrator to switch it on."
            if status == 401:
                return "The IDP doesn't have you as a user yet. Ask the IDP administrator to add you."
    if status == 401:
        return "The IDP refused VIRA's sign-in (expired or invalid IDP_TOKEN)."
    if status == 403:
        return f"The IDP refused this: {detail or 'not allowed for this account'}"
    if status == 404:
        return detail or "Not found on the IDP (or it belongs to someone else, or it expired)."
    if status == 409:
        return detail or "The IDP refused this change: the document changed or was already signed off."
    if status == 429:
        return "The IDP's limit of extractions per hour was reached. Please try again later."
    if status in (502, 503, 504):
        return "The IDP is busy or unavailable right now. Please try again in a few minutes."
    if status == 400:
        return f"The IDP couldn't use this: {detail or 'bad input'}"
    if not_json:
        return "The IDP gave an unexpected answer (not JSON). Its address may be wrong."
    return detail or f"The IDP answered HTTP {status}."


async def health() -> dict:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}/api/health") as resp:
            return await _json(resp)


async def me(owner=None) -> dict:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}/api/auth/me", headers=await _headers(owner)) as resp:
            data = await _json(resp)
    return {k: data.get(k) for k in ("email", "role", "allowed_models", "preferred_model")}


def plain_name(filename) -> str:
    """The file name as the IDP should show it: accents made plain, no quotes or control characters (they'd break the form)."""
    import re
    import unicodedata
    name = unicodedata.normalize("NFKD", str(filename or "")).encode("ascii", "ignore").decode()
    name = re.sub(r'[\x00-\x1f"\\/]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = re.sub(r"\s+(\.\w+)$", r"\1", name)
    return name[-200:] if name and not name.startswith(".") else "document.pdf"


async def create_upload(filename: str, size: int, owner=None) -> dict:
    """A pre-signed S3 address for a large file: {upload_url, upload_key, content_type}."""
    if size <= 0:
        raise IdpError("The file is empty.", 400)
    if size > MAX_FILE_BYTES:
        raise IdpError("The file is larger than the IDP's 100 MB limit.", 400)
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.post(f"{base_url()}/api/extract/uploads", headers=await _headers(owner),
                             json={"filename": filename, "size": size}) as resp:
            data = await _json(resp)
    if not data.get("upload_url") or not data.get("object_key"):
        raise IdpError("The IDP didn't give an upload address.")
    return {"upload_url": data["upload_url"], "upload_key": data["object_key"],
            "content_type": data.get("content_type") or "application/octet-stream"}


async def _put(upload: dict, content: bytes) -> None:
    async with aiohttp.ClientSession(timeout=UPLOAD_TIMEOUT) as http:
        async with http.put(upload["upload_url"], data=content, headers={"Content-Type": upload["content_type"]}) as resp:
            if resp.status >= 300:
                raise IdpError(f"The file couldn't be stored for the IDP (HTTP {resp.status}).", resp.status)


def _category(document_type: str) -> str:
    kind = DOCUMENT_TYPES.get(document_type)
    if not kind:
        raise IdpError(f"Unknown document type {document_type!r}. Known: {', '.join(DOCUMENT_TYPES)}.", 400)
    return kind["category"]


async def start(document_type: str, filename: str = None, content: bytes = None, upload_key: str = None,
                page_start: int = None, page_end: int = None, model_id: str = None, owner=None,
                sharepoint_item_id: str = None) -> dict:
    """Start an extraction of an uploaded file, an upload_key, or a file in the IDP's SharePoint library
    (sharepoint_item_id, from sharepoint_files); returns {job_id, status, message, position}."""
    form = aiohttp.FormData(quote_fields=False)        # the default sends "2 2.pdf" as "2%202.pdf"
    form.add_field("equipment_category", _category(document_type))
    form.add_field("gemini_model", model_id or model())          # the IDP's field name for the model, whatever the provider
    if document_type == "logbook":
        form.add_field("parse_strategy", "ocr")                   # logbooks are scans
    for name, value in (("page_start", page_start), ("page_end", page_end)):
        if value:
            form.add_field(name, str(int(value)))
    sent_file = False
    if sharepoint_item_id:
        form.add_field("sharepoint_item_id", _safe_item(sharepoint_item_id))
        sent_file = True
    elif content is not None:
        if not content:
            raise IdpError("The file is empty.", 400)
        if len(content) > MAX_FILE_BYTES:
            raise IdpError("The file is larger than the IDP's 100 MB limit.", 400)
        if len(content) > DIRECT_UPLOAD_BYTES:            # large: straight to S3 first
            upload = await create_upload(plain_name(filename), len(content), owner=owner)
            await _put(upload, content)
            upload_key = upload["upload_key"]
        else:
            form.add_field("file", content, filename=plain_name(filename), content_type="application/octet-stream")
            sent_file = True
    if not sent_file:
        if not upload_key:
            raise IdpError("Send the file, or an upload_key from create_upload.", 400)
        form.add_field("upload_key", _safe_key(upload_key))
    async with aiohttp.ClientSession(timeout=UPLOAD_TIMEOUT) as http:
        async with http.post(f"{base_url()}/api/extract/jobs", headers=await _headers(owner), data=form) as resp:
            data = await _json(resp)
    if not data.get("job_id"):
        raise IdpError("The IDP didn't return a job id.")
    return {k: data.get(k) for k in ("job_id", "status", "message", "position")}


async def job(job_id: str, owner=None) -> dict:
    """The job's state; `result` (the full extract) once status is done."""
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}/api/extract/jobs/{_safe_id(job_id)}", headers=await _headers(owner)) as resp:
            return await _json(resp)


async def extract(run_id: str, owner=None) -> dict:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}/api/fabric/extracts/{_safe_id(run_id)}", headers=await _headers(owner)) as resp:
            return await _json(resp)


# ---------------------------------------------------------------- review and sign-off (needs each person signed in)
# The IDP's review workflow: rows and documents start "Pending Review"; the owner submits for sign-off ("Pending Sign-Off"),
# which emails their assigned approver; the approver (or an admin) approves, rejects or asks for revision. The IDP checks
# who may do what; idp_reviews.py also checks first, so people only see the buttons that will work.

async def pending_approvals(owner=None) -> list:
    """Approvers: what waits for them; admins: everything pending; others: their own submissions."""
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}/api/fabric/pending-approvals", headers=await _headers(owner)) as resp:
            data = await _json(resp)
    return [i for i in (data.get("items") or []) if isinstance(i, dict)]


async def review_sync(run_id: str, payload: dict, owner=None) -> dict:
    """POST review-sync: a new document status, and, when given, whole registries with their rows' review fields."""
    async with aiohttp.ClientSession(timeout=UPLOAD_TIMEOUT) as http:
        async with http.post(f"{base_url()}/api/fabric/extracts/{_safe_id(run_id)}/review-sync",
                             headers=await _headers(owner), json=payload) as resp:
            return await _json(resp)


# ---------------------------------------------------------------- the IDP site's other features, as the person
# History, share links, notifications and the document assistant: the same calls the IDP's own pages make.

async def _get(path: str, owner=None, params: dict = None) -> dict:
    async with aiohttp.ClientSession(timeout=TIMEOUT) as http:
        async with http.get(f"{base_url()}{path}", headers=await _headers(owner), params=params or None) as resp:
            return await _json(resp)


async def _post(path: str, owner=None, body: dict = None, timeout=TIMEOUT) -> dict:
    async with aiohttp.ClientSession(timeout=timeout) as http:
        async with http.post(f"{base_url()}{path}", headers=await _headers(owner), json=body or {}) as resp:
            return await _json(resp)


async def extracts(owner=None, all_users: bool = False, limit: int = 100) -> list:
    """Every finished extraction of this person (IDP admins: everyone's, with all_users), newest first."""
    params = {"limit": str(max(1, min(int(limit), 500)))}
    if all_users:
        params["all_users"] = "true"
    data = await _get("/api/fabric/extracts", owner, params)
    return [i for i in (data.get("items") or []) if isinstance(i, dict)]


async def runs(owner=None, day: str = "", status: str = "", limit: int = 50) -> list:
    """The person's extraction runs, failures included: {status, error, filename, duration_ms, pages, counts, score, ...}.
    day: "today", YYYY-MM-DD, or "" for every day."""
    params = {"limit": str(max(1, min(int(limit), 200))), "day": day or ""}
    if status:
        params["status"] = status
    data = await _get("/api/me/extract-history", owner, params)
    return [i for i in (data.get("items") or []) if isinstance(i, dict)]


async def share(run_id: str, owner=None) -> dict:
    """A read-only link to the extraction on the IDP's site, valid 24 hours: {share_url, expires_at}. Owner or admin only."""
    data = await _post(f"/api/fabric/extracts/{_safe_id(run_id)}/share", owner)
    if not data.get("share_url"):
        raise IdpError("The IDP didn't give a share link.")
    return {"share_url": data["share_url"], "expires_at": data.get("expires_at"), "hours": data.get("expires_in_hours") or 24}


async def notifications(owner=None, unread_only: bool = False, limit: int = 50) -> dict:
    """{items: [{id, event_type, run_id, title, body, actor_email, created_at, read}], unread}."""
    data = await _get("/api/notifications", owner, {"unread_only": "true" if unread_only else "false",
                                                    "limit": str(max(1, min(int(limit), 100)))})
    return {"items": [i for i in (data.get("items") or []) if isinstance(i, dict)], "unread": int(data.get("unread") or 0)}


async def notification_read(notif_id: str, owner=None) -> dict:
    return await _post(f"/api/notifications/{_safe_id(notif_id)}/read", owner)


async def notifications_read_all(owner=None) -> dict:
    return await _post("/api/notifications/read-all", owner)


async def notifications_clear(owner=None) -> dict:
    return await _post("/api/notifications/clear", owner)


async def ask(question: str, context: str, model_id: str = None, owner=None) -> dict:
    """The IDP's document assistant (its Copilot): an answer from the given document text. Counts against the
    person's daily IDP limit. {answer, model, remaining, limit}."""
    body = {"question": str(question or "")[:2000], "context": str(context or "")[:12000]}
    if model_id:
        body["model"] = model_id
    data = await _post("/api/copilot", owner, body, timeout=aiohttp.ClientTimeout(total=150))
    return {"answer": data.get("answer") or "", "model": data.get("model"),
            "remaining": data.get("copilot_remaining_today"), "limit": data.get("copilot_daily_limit")}


async def sharepoint_files(owner=None, folder_id: str = None) -> dict:
    """A folder of the IDP's SharePoint library, as the person may see it (non-admins stay inside the folder an IDP admin
    gave them): {configured, folder: {id, name}, parent_id, folders: [{id, name, items}], files: [{id, name, size, modified, url}]}."""
    params = {"folder_id": _safe_item(folder_id)} if folder_id else None
    data = await _get("/api/integrations/sharepoint/files", owner, params)
    cur = data.get("current_folder") if isinstance(data.get("current_folder"), dict) else None
    return {"configured": bool(data.get("configured", True)),
            "folder": {"id": cur.get("id"), "name": cur.get("name")} if cur else None,
            "parent_id": data.get("parent_folder_id"),
            "folders": [{"id": f.get("id"), "name": f.get("name"), "items": f.get("item_count")}
                        for f in (data.get("folders") or []) if isinstance(f, dict) and f.get("id")],
            "files": [{"id": f.get("id"), "name": f.get("name"), "size": int(f.get("size") or 0), "modified": f.get("last_modified"),
                       "url": f.get("web_url")}
                      for f in (data.get("files") or []) if isinstance(f, dict) and f.get("id")]}


def _safe_item(value) -> str:
    """A SharePoint (Graph) item id: letters, digits and ! - _ . (e.g. 01ABC..., b!xyz...)."""
    value = str(value or "").strip()
    if not value or len(value) > 200 or not all(c.isalnum() or c in "!-_." for c in value):
        raise IdpError("That SharePoint item doesn't look right.", 400)
    return value


def _safe_key(value) -> str:
    """An S3 object key from create_upload (letters, digits and - _ . /)."""
    value = str(value or "").strip()
    if not value or len(value) > 400 or ".." in value or not all(c.isalnum() or c in "-_./" for c in value):
        raise IdpError("That upload_key doesn't look right.", 400)
    return value


def _safe_id(value) -> str:
    value = str(value or "").strip()
    if not value or len(value) > 120 or not all(c.isalnum() or c in "-_." for c in value):
        raise IdpError("That id doesn't look right.", 400)
    return value
