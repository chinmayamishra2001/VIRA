"""VIRA's IDP MCP server: the Vira IDP (Intelligent Document Processing) offered as MCP tools, so VIRA and any other app
that speaks MCP use one connection to the IDP instead of each building their own.

Endpoint   POST /mcp/idp   (MCP Streamable HTTP, JSON answers; stateless: no Mcp-Session-Id)
Sign-in    Authorization: Bearer <key>
             - VIRA itself uses an internal key made from its signing key (never leaves this server)
             - another app uses IDP_MCP_KEY from .env (give it only to that app's server; never in a web page)
           X-IDP-User: <who the request is for> (their Entra object id or email). Required for every tool that touches
           extractions: each person only sees their own. The key holder is trusted to say who the person is.
Tools      list_document_types, start_extraction, create_upload, get_extraction_status, get_extraction_rows,
           list_extractions, and review and sign-off: list_reviews, get_review, get_review_rows, submit_for_signoff,
           sign_off, review_rows (see TOOLS below; these need IDP_JWT_SECRET, idp_reviews.py)

Who the IDP sees: with IDP_JWT_SECRET set, the person themselves (X-IDP-User must then be their Entra object id; VIRA makes
their pass, idp_auth.py); otherwise VIRA's one IDP account (IDP_TOKEN). Either way this server
also keeps who started which job (dbo.IdpExtractions), so each person only sees their own.
"""
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from collections import OrderedDict

from aiohttp import web

import idp_client
from idp_client import DOCUMENT_TYPES, IdpError

PATH = "/mcp/idp"
SERVER_INFO = {"name": "vira-idp", "title": "Vira IDP (document extraction)", "version": "1.0.0"}
VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 40 * 1024 * 1024              # a request with file_base64 (about 30 MB of file); larger files: create_upload
REGISTRIES = ("maintenance", "spare_parts", "troubleshooting")
ROW_DROP = {"quality", "review_history", "pdf_order"}   # long or internal; not useful to apps
MAX_ROWS = 200
CACHE_RESULTS = 8

_ready = False
_memory = {}                             # if the database can't be used: job_id -> record (lost on restart)
_results = OrderedDict()                 # run_id -> result (a few, so paging rows doesn't fetch the extract again)


def internal_key() -> str:
    """VIRA's own key for this server (made from its signing key, so it is the same on every restart)."""
    import web_auth
    return hmac.new(web_auth.SIGNING_KEY, b"idp-mcp", hashlib.sha256).hexdigest()[:48]


def _caller(request):
    """'vira' / 'app' for a known key, else None."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    given = auth[7:].strip().encode()
    if hmac.compare_digest(given, internal_key().encode()):
        return "vira"
    outside = (os.getenv("IDP_MCP_KEY") or "").strip()
    if len(outside) >= 32 and hmac.compare_digest(given, outside.encode()):
        return "app"
    return None


# ---------------------------------------------------------------- who started what

def _db(sql, params=(), fetch=False):
    from config import bot_storage
    with bot_storage._get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            if fetch:
                cols = [c[0] for c in cursor.description]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
            conn.commit()


def _ensure():
    global _ready
    if not _ready:
        _db("""IF OBJECT_ID('IdpExtractions') IS NULL
               CREATE TABLE IdpExtractions (
                   JobId NVARCHAR(120) NOT NULL PRIMARY KEY,
                   RunId NVARCHAR(120) NULL,
                   OwnerId NVARCHAR(320) NOT NULL,          -- Entra object id or email of the person
                   App NVARCHAR(20) NOT NULL,               -- vira / app
                   FileName NVARCHAR(400) NULL,
                   DocType NVARCHAR(40) NOT NULL,
                   Status NVARCHAR(20) NOT NULL,
                   CreatedAt DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME())""")
        _db("""IF NOT EXISTS (SELECT * FROM sys.indexes WHERE name = 'IX_IdpExtractions_Owner')
               CREATE INDEX IX_IdpExtractions_Owner ON IdpExtractions (OwnerId, CreatedAt)""")
        _ready = True


def _remember(job_id, owner, app, filename, doc_type, status):
    try:
        _ensure()
        _db("INSERT INTO IdpExtractions (JobId, OwnerId, App, FileName, DocType, Status) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, owner, app, (filename or "")[:400], doc_type, status))
    except Exception as ex:
        print(f"[IDP MCP] Database unavailable, keeping job in memory: {type(ex).__name__}")
        _memory[job_id] = {"JobId": job_id, "RunId": None, "OwnerId": owner, "App": app, "FileName": filename or "",
                           "DocType": doc_type, "Status": status, "CreatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def _update(job_id, status, run_id=None):
    if job_id in _memory:
        _memory[job_id].update(Status=status, RunId=run_id or _memory[job_id]["RunId"])
        return
    try:
        _db("UPDATE IdpExtractions SET Status = ?, RunId = COALESCE(?, RunId) WHERE JobId = ?", (status, run_id, job_id))
    except Exception as ex:
        print(f"[IDP MCP] Couldn't update job {job_id}: {type(ex).__name__}")


def _record(owner, job_id=None, run_id=None):
    """This person's record of a job or run, or None (also when it is someone else's)."""
    for rec in _memory.values():
        if rec["OwnerId"] == owner and ((job_id and rec["JobId"] == job_id) or (run_id and rec["RunId"] == run_id)):
            return rec
    try:
        _ensure()
        column, value = ("JobId", job_id) if job_id else ("RunId", run_id)
        rows = _db(f"SELECT TOP 1 * FROM IdpExtractions WHERE {column} = ? AND OwnerId = ?", (value, owner), True)
    except Exception:
        return None
    return rows[0] if rows else None


def _list(owner, limit):
    rows = [dict(r) for r in _memory.values() if r["OwnerId"] == owner]
    try:
        _ensure()
        rows += _db(f"SELECT TOP {int(limit)} * FROM IdpExtractions WHERE OwnerId = ? ORDER BY CreatedAt DESC", (owner,), True)
    except Exception:
        pass
    rows.sort(key=lambda r: str(r["CreatedAt"]), reverse=True)
    return [{"job_id": r["JobId"], "run_id": r["RunId"], "filename": r["FileName"], "document_type": r["DocType"],
             "status": r["Status"], "started": str(r["CreatedAt"])[:19]} for r in rows[:limit]]


# ---------------------------------------------------------------- tools

def _summary(result: dict) -> dict:
    meta = result.get("meta") or {}
    return {"run_id": meta.get("run_id"), "filename": meta.get("filename"),
            "pages_total": meta.get("pages_total"), "pages_processed": meta.get("pages_processed"),
            "maintenance_count": len(result.get("maintenance") or []),
            "spare_parts_count": len(result.get("spare_parts") or []),
            "troubleshooting_count": len(result.get("troubleshooting") or []),
            "overall_score": meta.get("overall_score"), "warnings": (meta.get("warnings") or [])[:10],
            "document_status": meta.get("document_status"),
            "doc_title": (meta.get("doc_metadata") or {}).get("doc_title"),
            "oem_manufacturer": (meta.get("doc_metadata") or {}).get("oem_manufacturer"),
            "note": "AI output: rows start as Pending Review and need an engineer's review before use."}


def _keep(run_id, result):
    _results[run_id] = result
    _results.move_to_end(run_id)
    while len(_results) > CACHE_RESULTS:
        _results.popitem(last=False)


def _int(args, name, low, high, default=None):
    value = args.get(name, default)
    if value is None:
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise IdpError(f"{name} must be a whole number.", 400)
    if not low <= value <= high:
        raise IdpError(f"{name} must be between {low} and {high}.", 400)
    return value


def _doc_type(args):
    kind = str(args.get("document_type") or "")
    if kind not in DOCUMENT_TYPES:
        raise IdpError(f"document_type must be one of: {', '.join(DOCUMENT_TYPES)}.", 400)
    return kind


def _filename(args):
    name = os.path.basename(str(args.get("filename") or "document.pdf").replace("\\", "/"))[:200] or "document.pdf"
    if not name.lower().endswith((".pdf", ".docx")):
        raise IdpError("The IDP reads PDF and Word (.docx) files only.", 400)
    return name


async def t_list_document_types(args, owner, app):
    return {"document_types": [{"id": k, "label": v["label"], "returns": v["returns"]} for k, v in DOCUMENT_TYPES.items()]}


async def t_create_upload(args, owner, app):
    size = _int(args, "size", 1, idp_client.MAX_FILE_BYTES)
    if size is None:
        raise IdpError("size (in bytes) is required.", 400)
    upload = await idp_client.create_upload(_filename(args), size, owner=owner)
    return {**upload, "next": "PUT the file bytes to upload_url with header Content-Type: " + upload["content_type"]
                              + ", then call start_extraction with upload_key."}


async def t_start_extraction(args, owner, app):
    kind = _doc_type(args)
    item = str(args.get("sharepoint_item_id") or "").strip() or None
    name = _filename(args) if not item or args.get("filename") else "SharePoint file"
    content = None
    if item:
        pass
    elif args.get("file_base64"):
        try:
            content = base64.b64decode(str(args["file_base64"]), validate=True)
        except (binascii.Error, ValueError):
            raise IdpError("file_base64 isn't valid base64.", 400)
    elif not args.get("upload_key"):
        raise IdpError("Send file_base64, or upload_key from create_upload.", 400)
    start, end = _int(args, "page_start", 1, 100000), _int(args, "page_end", 1, 100000)
    if start and end and end < start:
        raise IdpError("page_end is before page_start.", 400)
    model_id = await _model(args, owner)
    job = await idp_client.start(kind, name, content=content, upload_key=None if item else args.get("upload_key"), page_start=start,
                                 page_end=end, model_id=model_id, owner=owner, sharepoint_item_id=item)
    await asyncio.to_thread(_remember, job["job_id"], owner, app, name, kind, job.get("status") or "queued")
    return {**job, "next": "Call get_extraction_status with job_id every 5 seconds or so. A typical manual takes 6-15 "
                           "seconds per page."}


async def _model(args, owner):
    """The model asked for, when the person's IDP account may use it (the IDP's allowed_models); None: the default."""
    wanted = str(args.get("model") or "").strip()
    if not wanted:                                        # the person's preferred model, as the IDP's page uses
        try:
            account = await idp_client.me(owner=owner)
        except Exception:
            return None
        allowed, preferred = account.get("allowed_models") or [], account.get("preferred_model")
        if preferred and (not allowed or preferred in allowed):
            return preferred
        return allowed[0] if allowed and idp_client.model() not in allowed else None
    account = await idp_client.me(owner=owner)
    allowed = account.get("allowed_models") or []
    if allowed and wanted not in allowed:
        raise IdpError(f"Model {wanted!r} isn't assigned to your IDP account. Yours: {', '.join(allowed)}.", 400)
    return wanted


async def t_list_models(args, owner, app):
    account = await idp_client.me(owner=owner)
    return {"models": account.get("allowed_models") or [idp_client.model()],
            "preferred": account.get("preferred_model") or idp_client.model()}


async def t_list_sharepoint_files(args, owner, app):
    return await idp_client.sharepoint_files(owner=owner, folder_id=str(args.get("folder_id") or "").strip() or None)


async def t_get_extraction_status(args, owner, app):
    job_id = str(args.get("job_id") or "")
    if not await asyncio.to_thread(_record, owner, job_id=job_id):
        raise IdpError("Job ID not found, expired, or not yours.", 404)
    data = await idp_client.job(job_id, owner=owner)
    status = str(data.get("status") or "")
    answer = {"job_id": job_id, "status": status, "progress": data.get("progress"), "message": data.get("message"),
              "filename": data.get("filename"), "error": data.get("error")}
    result = data.get("result")
    if result and (status == "done" or not status):
        summary = _summary(result)
        answer["status"] = "done"
        answer["summary"] = summary
        if summary["run_id"]:
            _keep(summary["run_id"], result)
        await asyncio.to_thread(_update, job_id, "done", summary["run_id"])
        answer["next"] = "Read the rows with get_extraction_rows (run_id, registry)."
    elif status == "error":
        await asyncio.to_thread(_update, job_id, "error")
    return answer


async def t_get_extraction_rows(args, owner, app):
    run_id = str(args.get("run_id") or "")
    registry = str(args.get("registry") or "")
    if registry not in REGISTRIES:
        raise IdpError(f"registry must be one of: {', '.join(REGISTRIES)}.", 400)
    import idp_auth
    # Signed in as the person, the IDP itself only shows what they may open (their own, or what waits for their sign-off).
    if not idp_auth.per_person() and not await asyncio.to_thread(_record, owner, run_id=run_id):
        raise IdpError("Extract not found, or not yours.", 404)
    offset = _int(args, "offset", 0, 10_000_000, 0)
    limit = _int(args, "limit", 1, MAX_ROWS, 50)
    result = _results.get(run_id)
    if result is None:
        result = await idp_client.extract(run_id, owner=owner)
        _keep(run_id, result)
    rows = result.get(registry) or []
    page = [{k: v for k, v in row.items() if k not in ROW_DROP} for row in rows[offset:offset + limit] if isinstance(row, dict)]
    return {"run_id": run_id, "registry": registry, "total": len(rows), "offset": offset, "rows": page,
            "more": offset + limit < len(rows)}


async def t_list_extractions(args, owner, app):
    return {"extractions": await asyncio.to_thread(_list, owner, _int(args, "limit", 1, 100, 20))}


_TYPE = {"type": "string", "enum": list(DOCUMENT_TYPES), "description": "om_manual (default O&M manual) or logbook"}
# ---------------------------------------------------------------- review and sign-off (idp_reviews.py)

async def t_list_reviews(args, owner, app):
    import idp_reviews
    return await idp_reviews.queue(owner)


async def t_get_review(args, owner, app):
    import idp_reviews
    return await idp_reviews.document(owner, str(args.get("run_id") or ""))


async def t_get_review_rows(args, owner, app):
    import idp_reviews
    return await idp_reviews.rows(owner, str(args.get("run_id") or ""), str(args.get("registry") or ""),
                                  status=args.get("status") or None, query=args.get("query") or None,
                                  offset=_int(args, "offset", 0, 10_000_000, 0), limit=_int(args, "limit", 1, MAX_ROWS, 50))


async def t_submit_for_signoff(args, owner, app):
    import idp_reviews
    return await idp_reviews.submit(owner, str(args.get("run_id") or ""))


async def t_sign_off(args, owner, app):
    import idp_reviews
    return await idp_reviews.decide(owner, str(args.get("run_id") or ""), str(args.get("decision") or ""), args.get("notes") or "")


async def t_review_rows(args, owner, app):
    import idp_reviews
    return await idp_reviews.review_rows(owner, str(args.get("run_id") or ""), str(args.get("registry") or ""),
                                         args.get("decisions"))


async def t_edit_rows(args, owner, app):
    import idp_reviews
    return await idp_reviews.edit_rows(owner, str(args.get("run_id") or ""), str(args.get("registry") or ""),
                                       args.get("edits"), args.get("deletes"))


_RUN = {"run_id": {"type": "string"}}
_REG = {"type": "string", "enum": list(REGISTRIES)}
_STATUS = {"type": "string", "enum": ["Pending Review", "Approved", "Rejected", "Needs Revision"]}

TOOLS = {
    "list_document_types": (t_list_document_types, "The kinds of document the IDP reads, and what each returns.",
                            {"type": "object", "properties": {}}),
    "start_extraction": (t_start_extraction,
                         "Start extracting a PDF or DOCX. Send the file as file_base64 (up to about 30 MB), or for a larger "
                         "file first call create_upload and send upload_key. Returns job_id; then poll get_extraction_status.",
                         {"type": "object", "required": ["document_type", "filename"], "properties": {
                             "document_type": _TYPE,
                             "filename": {"type": "string", "description": "The file's name, ending .pdf or .docx"},
                             "file_base64": {"type": "string", "description": "The file's bytes, base64"},
                             "upload_key": {"type": "string", "description": "From create_upload, instead of file_base64"},
                             "page_start": {"type": "integer", "minimum": 1, "description": "First page (1-based); leave out for all"},
                             "page_end": {"type": "integer", "minimum": 1, "description": "Last page; leave out for all"},
                             "model": {"type": "string", "description": "An AI model from list_models; leave out for the default"},
                             "sharepoint_item_id": {"type": "string", "description": "A file from list_sharepoint_files, instead of "
                                                                                     "sending the file"}}}),
    "list_models": (t_list_models, "The AI models this person's IDP account may extract with, and their preferred one.",
                    {"type": "object", "properties": {}}),
    "list_sharepoint_files": (t_list_sharepoint_files,
                              "A folder of the IDP's SharePoint library (the folder the person may use): folders and PDF files. "
                              "Leave folder_id out for the person's top folder.",
                              {"type": "object", "properties": {"folder_id": {"type": "string"}}}),
    "create_upload": (t_create_upload, "For a large file (over about 30 MB, up to 100 MB): a one-time upload address. PUT the "
                                       "file to upload_url, then call start_extraction with upload_key.",
                      {"type": "object", "required": ["filename", "size"], "properties": {
                          "filename": {"type": "string"}, "size": {"type": "integer", "minimum": 1, "description": "Bytes"}}}),
    "get_extraction_status": (t_get_extraction_status,
                              "How an extraction is going: status queued / running / done / error, progress 0-1, a message. "
                              "When done: a summary with run_id and the number of rows in each registry.",
                              {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
    "get_extraction_rows": (t_get_extraction_rows,
                            "Rows of a finished extract, a page at a time: maintenance, spare_parts or troubleshooting. "
                            "A field with no value is \"NA\". Rows are AI output pending an engineer's review.",
                            {"type": "object", "required": ["run_id", "registry"], "properties": {
                                "run_id": {"type": "string"}, "registry": {"type": "string", "enum": list(REGISTRIES)},
                                "offset": {"type": "integer", "minimum": 0, "default": 0},
                                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 50}}}),
    "list_extractions": (t_list_extractions, "This person's extractions, newest first (job_id, run_id, file, type, status).",
                         {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}}),
    # Review and sign-off: only when each person signs in to the IDP as themselves (IDP_JWT_SECRET); the IDP checks rights.
    "list_reviews": (t_list_reviews, "Review queue: documents waiting for this person's sign-off (approvers and admins), and "
                                     "their own documents with where each stands (Pending Review, Pending Sign-Off, In Review, "
                                     "Needs Revision, Rejected).", {"type": "object", "properties": {}}),
    "get_review": (t_get_review, "One document's review state: status, who submitted it, the assigned approver, notes, row "
                                 "counts by status for each registry, and what this person may do (can: submit, decide, rows).",
                   {"type": "object", "required": ["run_id"], "properties": _RUN}),
    "get_review_rows": (t_get_review_rows, "Rows of one registry with their review status and index (use index with "
                                           "review_rows). Filter by status or a search word.",
                        {"type": "object", "required": ["run_id", "registry"], "properties": {
                            **_RUN, "registry": _REG, "status": _STATUS, "query": {"type": "string"},
                            "offset": {"type": "integer", "minimum": 0, "default": 0},
                            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 50}}}),
    "submit_for_signoff": (t_submit_for_signoff, "The owner sends their document to their assigned approver (Pending "
                                                 "Sign-Off). The IDP emails the approver.",
                           {"type": "object", "required": ["run_id"], "properties": _RUN}),
    "sign_off": (t_sign_off, "The assigned approver or an IDP admin decides: approve (also approves every row not "
                             "rejected), reject, or revise (back to the owner). notes are required to reject or revise.",
                 {"type": "object", "required": ["run_id", "decision"], "properties": {
                     **_RUN, "decision": {"type": "string", "enum": ["approve", "reject", "revise"]},
                     "notes": {"type": "string", "maxLength": 2000}}}),
    "review_rows": (t_review_rows, "Approvers and admins: approve, reject (with a reason) or reset single rows. The "
                                   "document's status follows: all approved -> Approved, any rejected -> Needs Revision, "
                                   "else In Review.",
                    {"type": "object", "required": ["run_id", "registry", "decisions"], "properties": {
                        **_RUN, "registry": _REG,
                        "decisions": {"type": "array", "maxItems": 500, "items": {"type": "object", "required": ["index", "decision"],
                                      "properties": {"index": {"type": "integer", "minimum": 0}, "id": {"type": "integer"},
                                                     "decision": {"type": "string", "enum": ["approve", "reject", "reset"]},
                                                     "reason": {"type": "string", "maxLength": 2000}}}}}}),
    "edit_rows": (t_edit_rows, "Correct or delete rows of a document that isn't signed off (not viewers). As on the IDP: the "
                               "document goes to In Review (Needs Revision stays), and a rejected row an editor fixes goes back "
                               "to Pending Review. Fields are the column keys get_review_rows shows, plus page.",
                  {"type": "object", "required": ["run_id", "registry"], "properties": {
                      **_RUN, "registry": _REG,
                      "edits": {"type": "array", "maxItems": 500, "items": {"type": "object", "required": ["index", "values"],
                                "properties": {"index": {"type": "integer", "minimum": 0}, "id": {"type": "integer"},
                                               "values": {"type": "object", "additionalProperties": {"type": "string"}}}}},
                      "deletes": {"type": "array", "maxItems": 500, "items": {"type": "object", "required": ["index"],
                                  "properties": {"index": {"type": "integer", "minimum": 0}, "id": {"type": "integer"}}}}}}),
}
NO_PERSON = {"list_document_types"}


# ---------------------------------------------------------------- MCP over HTTP

def _reply(id_, result=None, error=None):
    body = {"jsonrpc": "2.0", "id": id_}
    body["error" if error else "result"] = error or result
    return web.json_response(body)


async def _call(message, owner, app):
    params = message.get("params") or {}
    name, args = params.get("name"), params.get("arguments") or {}
    if name not in TOOLS or not isinstance(args, dict):
        return {"code": -32602, "message": f"Unknown tool {str(name)[:60]!r}."}, None
    if name not in NO_PERSON and not owner:
        data, failed = {"error": "Say who this is for: the X-IDP-User header (their Entra object id or email)."}, True
    else:
        try:
            data, failed = await TOOLS[name][0](args, owner, app), False
        except IdpError as ex:
            data, failed = {"error": str(ex), "status": ex.status}, True
        except Exception as ex:
            print(f"[IDP MCP] {name} failed: {type(ex).__name__}: {ex}")
            data, failed = {"error": "The IDP tool failed unexpectedly. Please try again."}, True
    return None, {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, default=str)}],
                  "structuredContent": data, "isError": failed}


async def handle(request: web.Request) -> web.Response:
    origin = request.headers.get("Origin")
    if origin and origin.rstrip("/").split("//")[-1] != request.host:
        return web.json_response({"error": "Origin not allowed"}, status=403)     # no calls from other sites' pages
    if request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST"})
    app = _caller(request)
    if not app:
        return web.json_response({"error": "Unauthorized"}, status=401, headers={"WWW-Authenticate": "Bearer"})
    if (request.content_length or 0) > MAX_BODY:
        return web.json_response({"error": "Request too large: use create_upload for big files"}, status=413)
    chunks, size = [], 0                      # read to the end: a big body (a file in base64) arrives in many pieces
    while True:
        chunk = await request.content.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > MAX_BODY:
            return web.json_response({"error": "Request too large: use create_upload for big files"}, status=413)
        chunks.append(chunk)
    raw = b"".join(chunks)
    try:
        message = json.loads(raw)
    except ValueError:
        return _reply(None, error={"code": -32700, "message": "Parse error"})
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _reply(None, error={"code": -32600, "message": "Invalid request"})
    if "id" not in message:                               # notifications (e.g. notifications/initialized)
        return web.Response(status=202)
    method, id_ = message.get("method"), message.get("id")
    owner = (request.headers.get("X-IDP-User") or "").strip()[:320]
    if method == "initialize":
        asked = str((message.get("params") or {}).get("protocolVersion") or "")
        return _reply(id_, {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                            "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO,
                            "instructions": "Extract maintenance checks, spare parts and troubleshooting from O&M manuals "
                                            "and logbooks. start_extraction, then poll get_extraction_status, then "
                                            "get_extraction_rows. Results need an engineer's review."})
    if method == "ping":
        return _reply(id_, {})
    if method == "tools/list":
        return _reply(id_, {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (_, d, s) in TOOLS.items()]})
    if method == "tools/call":
        error, result = await _call(message, owner, app)
        return _reply(id_, result, error)
    return _reply(id_, error={"code": -32601, "message": "Method not found"})


def setup(app: web.Application) -> None:
    app.router.add_route("*", PATH, handle)
