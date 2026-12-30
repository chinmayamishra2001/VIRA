"""VIRA web app: "My documents" and the document previewer.

Documents a user has in the web app:
- files they attached in chat (webchat_files/uploads/<token>/),
- files VIRA made for them and they saved (presentations, LD and Excel exports: webchat_files/downloads/<token>/),
- their flipbooks (flipbook_module).
Each folder holds the file and meta.json ({oid, name, size, created, source}); only the owner can see it. They are kept
WEBCHAT_DOWNLOAD_DAYS days (webchat_module clean-up), flipbooks FLIPBOOK_RETENTION_DAYS.

Previews work on every device because nothing relies on the browser's own PDF viewer:
- PDF, Word, PowerPoint (and RTF): converted to PDF (Word/PowerPoint with flipbook_module's converter), then each page is
  served as an image, rendered on first view and cached in the document's preview/ folder;
- Excel and CSV: shown as tables (first PREVIEW_ROWS rows of each sheet);
- images and text files: shown as they are;
- a password-protected PDF, Word, PowerPoint or Excel file: a password box. The file is opened in memory for that one
  view (UNLOCKED_SECONDS); nothing unlocked is cached on disk and the password isn't kept (file_unlock.py);
- anything else: a message and a Download button.
"""
import asyncio
import csv
import io
import json
import re
import secrets
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

import web_auth
import webchat_module as wc

TEMPLATES = Path(__file__).resolve().parent / "templates"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")
PAGE_TYPES = {".pdf", ".docx", ".doc", ".rtf", ".pptx", ".ppt"}
OFFICE_TYPES = {".docx", ".doc", ".rtf", ".pptx", ".ppt"}
SHEET_TYPES = {".xlsx", ".xlsm", ".csv"}
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
TEXT_TYPES = {".txt", ".md", ".json", ".log", ".xml"}
PREVIEW_DPI = 110
PREVIEW_ROWS, PREVIEW_COLS, TEXT_LIMIT = 1000, 60, 300_000
UNLOCKED_SECONDS = 10 * 60
_locks = {}
_locks_guard = threading.Lock()
_unlocked = {}                         # key -> {token, oid, pdf, expires}: an unlocked preview, in memory only


# ---------------------------------------------------------------- finding a user's documents

def _find(token: str):
    """(folder, meta) for a document token, or (None, None)."""
    if not TOKEN_RE.match(token or ""):
        return None, None
    for kind in ("downloads", "uploads"):
        folder = wc.FILES / kind / token
        meta_path = folder / "meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta.setdefault("source", "created" if kind == "downloads" else "attached")
            return folder, meta
    return None, None


def _owned(request: web.Request, token: str):
    user = wc._user(request)
    folder, meta = _find(token)
    if not folder or meta.get("oid") != user["oid"] or not (folder / meta["name"]).is_file():
        raise web.HTTPNotFound(text="This document is no longer available.")
    return user, folder, meta


def _list_documents(object_id: str) -> list:
    items = []
    for kind in ("uploads", "downloads"):
        root = wc.FILES / kind
        if not root.exists():
            continue
        for folder in root.iterdir():
            meta_path = folder / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if meta.get("oid") != object_id or not (folder / meta.get("name", "")).is_file():
                continue
            created = meta.get("created") or folder.stat().st_mtime
            items.append({"id": folder.name, "kind": meta.get("source") or ("created" if kind == "downloads" else "attached"),
                          "name": meta["name"], "size": meta.get("size") or (folder / meta["name"]).stat().st_size,
                          "created": datetime.fromtimestamp(created, timezone.utc).isoformat(),
                          "type": Path(meta["name"]).suffix.lower().lstrip("."),
                          "onedrive": (meta.get("onedrive") or {}).get("url") or ""})
    try:
        import flipbook_module
        import onedrive_store
        for book in flipbook_module._recent_flipbooks(object_id, limit=50):
            items.append({"id": book["id"], "kind": "flipbook", "name": book["title"], "pages": book["pages"],
                          "created": (book["completed"].astimezone(timezone.utc).isoformat() if book["completed"] else None),
                          "expires": book["expires"].isoformat(), "type": "flipbook", "url": f"/flipbook/{book['id']}",
                          "onedrive": onedrive_store.flipbook_onedrive_url(book["id"])})
    except Exception as ex:
        print(f"[Documents] Could not list flipbooks: {type(ex).__name__}: {ex}")
    return sorted(items, key=lambda i: i.get("created") or "", reverse=True)


# ---------------------------------------------------------------- building previews

def _lock(token: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(token, threading.Lock())


def _preview_pdf(folder: Path, meta: dict) -> Path:
    """The document as PDF (converted once, then cached). Raises ValueError with a message for the user."""
    source = folder / meta["name"]
    ext = source.suffix.lower()
    if ext == ".pdf":
        return source
    cached = folder / "preview" / "document.pdf"
    if cached.exists():
        return cached
    with _lock(folder.name):
        if cached.exists():
            return cached
        import flipbook_module
        work = folder / "preview"
        work.mkdir(exist_ok=True)
        if flipbook_module.is_protected(ext, source.read_bytes()):
            raise ValueError("This file is password-protected, so it can't be previewed. Download it to open it.")
        copy = work / ("source" + ext)                         # Office needs a plain file name
        copy.write_bytes(source.read_bytes())
        try:
            pdf_path, _ = flipbook_module._office_to_pdf(copy, work)
        except flipbook_module.FlipbookError as ex:
            raise ValueError(str(ex)) from ex
        finally:
            copy.unlink(missing_ok=True)
        pdf_path.replace(cached)
        return cached


def _page_info(pdf: Path) -> list:
    import pymupdf
    with pymupdf.open(pdf) as doc:
        if doc.needs_pass:
            raise ValueError("This PDF is password-protected, so it can't be previewed. Download it to open it.")
        return [{"w": round(p.rect.width), "h": round(p.rect.height)} for p in doc]


def _render_page(pdf: Path, folder: Path, number: int) -> Path:
    target = folder / "preview" / f"page-{number}.jpg"
    if target.exists():
        return target
    import pymupdf
    target.parent.mkdir(exist_ok=True)
    with pymupdf.open(pdf) as doc:
        if not 1 <= number <= doc.page_count:
            raise IndexError(number)
        doc[number - 1].get_pixmap(dpi=PREVIEW_DPI, alpha=False).save(target, jpg_quality=82)
    return target


def _sheets(path: Path) -> list:
    """[{name, rows, truncated}] for an Excel or CSV file."""
    return _sheets_from(path.name, path.read_bytes())


def _sheets_from(name: str, data: bytes) -> list:
    path = Path(name)
    ext = path.suffix.lower()
    if ext == ".csv":
        text = data.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|")
            rows = list(csv.reader(io.StringIO(text), dialect))
        except csv.Error:
            rows = list(csv.reader(io.StringIO(text)))
        sheets = [(path.stem, rows)]
    else:
        import ppt_module                                      # VIRA's own Excel reader
        text, _ = ppt_module.read_xlsx(path.name, data)
        sheets = []
        for block in text.split("[Sheet: ")[1:]:
            name, _, body = block.partition("]\n")
            sheets.append((name, [line.split("\t") for line in body.rstrip("\n").split("\n")]))
    return [{"name": name, "rows": [r[:PREVIEW_COLS] for r in rows[:PREVIEW_ROWS]], "truncated": len(rows) > PREVIEW_ROWS}
            for name, rows in sheets]


def _describe(folder: Path, meta: dict) -> dict:
    """What the previewer shows for this document."""
    path = folder / meta["name"]
    ext = path.suffix.lower()
    info = {"name": meta["name"], "size": meta.get("size") or path.stat().st_size, "type": ext.lstrip("."),
            "download": f"/api/web/documents/{folder.name}/download"}
    try:
        if ext in PAGE_TYPES | SHEET_TYPES and _is_locked(path):
            info.update(view="locked")
        elif ext in PAGE_TYPES:
            info.update(view="pages", pages=_page_info(_preview_pdf(folder, meta)))
        elif ext in SHEET_TYPES:
            info.update(view="table", sheets=_sheets(path))
        elif ext in IMAGE_TYPES:
            info.update(view="image", src=f"/api/web/documents/{folder.name}/file")
        elif ext in TEXT_TYPES:
            info.update(view="text", text=path.read_bytes()[:TEXT_LIMIT].decode("utf-8", errors="replace"),
                        truncated=path.stat().st_size > TEXT_LIMIT)
        else:
            info.update(view="none", message=f"Preview isn't available for .{ext.lstrip('.') or 'this'} files. "
                                             "Download it to open it.")
    except ValueError as ex:
        info.update(view="none", message=str(ex))
    except Exception as ex:
        print(f"[Documents] Preview of {meta['name']} failed: {type(ex).__name__}: {ex}")
        info.update(view="none", message="This document couldn't be previewed. Download it to open it.")
    return info


def _is_locked(path: Path) -> bool:
    import file_unlock
    return file_unlock.ext_of(path.name) in file_unlock.LOCKABLE and file_unlock.is_locked(path.name, path.read_bytes())


def _unlocked_view(folder: Path, meta: dict, oid: str, password: str) -> dict:
    """The preview of a password-protected document, made in memory. Raises file_unlock.NeedsPassword/CantUnlock."""
    import file_unlock
    import pymupdf
    path = folder / meta["name"]
    ext = path.suffix.lower()
    data, _ = file_unlock.check_upload(oid, meta["name"], path.read_bytes(), password)
    info = {"name": meta["name"], "size": meta.get("size") or path.stat().st_size, "type": ext.lstrip("."),
            "download": f"/api/web/documents/{folder.name}/download"}
    if ext in SHEET_TYPES:
        return {**info, "view": "table", "sheets": _sheets_from(meta["name"], data)}
    if ext == ".pdf":
        pdf = data
    else:
        import flipbook_module
        with tempfile.TemporaryDirectory() as tmp:          # Office needs a file; it is gone when this returns
            source = Path(tmp) / ("source" + ext)
            source.write_bytes(data)
            try:
                pdf_path, _ = flipbook_module._office_to_pdf(source, Path(tmp))
            except flipbook_module.FlipbookError as ex:
                raise file_unlock.CantUnlock(str(ex)) from ex
            pdf = pdf_path.read_bytes()
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        pages = [{"w": round(p.rect.width), "h": round(p.rect.height)} for p in doc]
    now = time.time()
    for k in [k for k, v in _unlocked.items() if v["expires"] < now]:
        _unlocked.pop(k, None)
    key = secrets.token_urlsafe(18)
    _unlocked[key] = {"token": folder.name, "oid": oid, "pdf": pdf, "expires": now + UNLOCKED_SECONDS}
    return {**info, "view": "pages", "pages": pages, "key": key}


def _render_unlocked(key: str, token: str, oid: str, number: int) -> bytes:
    import pymupdf
    entry = _unlocked.get(key or "")
    if not entry or entry["token"] != token or entry["oid"] != oid or entry["expires"] < time.time():
        raise ValueError("expired")
    with pymupdf.open(stream=entry["pdf"], filetype="pdf") as doc:
        if not 1 <= number <= doc.page_count:
            raise IndexError(number)
        return doc[number - 1].get_pixmap(dpi=PREVIEW_DPI, alpha=False).tobytes("jpeg", jpg_quality=82)


async def unlock_preview(request: web.Request) -> web.Response:
    """POST {password}: the preview of a password-protected document."""
    import file_unlock
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user, folder, meta = _owned(request, request.match_info["token"])
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        info = await asyncio.to_thread(_unlocked_view, folder, meta, user["oid"], str(body.get("password") or "")[:256])
    except file_unlock.NeedsPassword as ex:
        return web.json_response(ex.as_json(), status=429 if ex.blocked else 200)
    except file_unlock.CantUnlock as ex:
        return web.json_response({"error": str(ex)}, status=400)
    except Exception as ex:
        print(f"[Documents] Unlocked preview of {meta['name']} failed: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "This document couldn't be previewed. Download it to open it."}, status=500)
    return web.json_response(info, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- routes

def _page(template: str) -> str:
    return (TEMPLATES / template).read_text(encoding="utf-8").replace(
        "__ICONS__", (wc.STATIC / "vendor" / "lucide-icons.svg").read_text(encoding="utf-8"))


async def documents_page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    import access_module
    if not await access_module.page_allowed(request, "documents"):
        return access_module.forbidden_response("documents")
    return web.Response(text=_page("documents.html"), content_type="text/html", headers={"Cache-Control": "no-cache"})


async def documents_api(request: web.Request) -> web.Response:
    user = wc._user(request)
    import access_module
    if not await access_module.can(user["oid"], "documents"):
        return web.json_response({"error": "You don't have access to My documents."}, status=403)
    import onedrive_store
    asyncio.create_task(onedrive_store.sweep(user["oid"], eager=True))   # anything of theirs not in OneDrive yet (their
                                                                           # OneDrive may have been created since last time)
    return web.json_response(await asyncio.to_thread(_list_documents, user["oid"]))


async def onedrive_api(request: web.Request) -> web.Response:
    """Where this person's VIRA documents are kept in OneDrive."""
    user = wc._user(request)
    import onedrive_store
    url = await onedrive_store.folder_url(user["oid"])
    no_drive = not url and await onedrive_store.has_drive(user["oid"]) is False   # their OneDrive hasn't been created yet
    return web.json_response({"url": url, "folder": onedrive_store.FOLDER, "no_drive": no_drive})


async def preview_page(request: web.Request) -> web.Response:
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    _, folder, meta = _owned(request, request.match_info["token"])
    info = await asyncio.to_thread(_describe, folder, meta)
    data = json.dumps(info).replace("<", "\\u003c")
    html = _page("preview.html").replace("__DOC__", data)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def preview_image(request: web.Request) -> web.StreamResponse:
    user, folder, meta = _owned(request, request.match_info["token"])
    if request.query.get("k"):                                 # a password-protected document opened for this view
        try:
            jpg = await asyncio.to_thread(_render_unlocked, request.query["k"], folder.name, user["oid"],
                                          int(request.match_info["page"]))
        except (ValueError, IndexError):
            raise web.HTTPNotFound()
        return web.Response(body=jpg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})
    try:
        pdf = await asyncio.to_thread(_preview_pdf, folder, meta)
        image = await asyncio.to_thread(_render_page, pdf, folder, int(request.match_info["page"]))
    except (ValueError, IndexError):
        raise web.HTTPNotFound()
    return web.FileResponse(image, headers={"Cache-Control": "private, max-age=86400"})


async def document_file(request: web.Request) -> web.StreamResponse:
    """The document itself: inline (images in the previewer) or as a download."""
    _, folder, meta = _owned(request, request.match_info["token"])
    safe = re.sub(r"[^\w .()-]+", "_", meta["name"])
    disposition = "attachment" if request.match_info.get("how") == "download" else "inline"
    return web.FileResponse(folder / meta["name"], headers={"Content-Disposition": f'{disposition}; filename="{safe}"',
                                                            "Cache-Control": "private, max-age=3600"})


FLIPBOOK_TYPES = {".pdf", ".docx", ".doc", ".rtf", ".pptx", ".ppt"}


def _flipbook_result(result: dict) -> web.Response:
    if result.get("password_required"):
        return web.json_response({k: result.get(k) for k in ("password_required", "pending", "name", "wrong", "attempts_left",
                                                              "message")})
    m = result["manifest"]
    return web.json_response({"url": f"/flipbook/{m['id']}", "title": m["title"], "pages": len(m["pages"])})


async def make_flipbook(request: web.Request) -> web.Response:
    """Convert to flipbook: turns one of the user's documents into a flipbook, with an optional logo."""
    import flipbook_module as fm
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user, folder, meta = _owned(request, request.match_info["token"])
    if Path(meta["name"]).suffix.lower() not in FLIPBOOK_TYPES:
        return web.json_response({"error": "Only PDF, Word and PowerPoint documents can become flipbooks."}, status=400)
    logo = None
    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        while (part := await reader.next()) is not None:
            if part.name == "logo":
                logo = await part.read(decode=False)
                if len(logo) > fm.MAX_LOGO_BYTES:
                    return web.json_response({"error": "The logo is larger than 2 MB. Please use a smaller picture."}, status=400)
    owner = {"object_id": user["oid"], "name": user.get("name"), "email": user.get("email")}
    data = await asyncio.to_thread((folder / meta["name"]).read_bytes)
    try:
        result = await fm.submit_file(meta["name"], data, owner, fm.CHANNEL_WEB, logo=logo,
                                      extra={"ClientIp": (request.remote or "")[:64] or None,
                                             "UserAgent": request.headers.get("User-Agent", "")[:400] or None})
    except fm.FlipbookError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    return _flipbook_result(result)


async def make_flipbook_password(request: web.Request) -> web.Response:
    import flipbook_module as fm
    if not wc._same_origin(request):
        raise web.HTTPForbidden()
    user = wc._user(request)
    body = await request.json()
    pending_id = str(body.get("pending") or "")
    waiting = fm._pending.get(pending_id)
    if not waiting or (waiting.get("owner") or {}).get("object_id") != user["oid"]:   # only the person who started it
        return web.json_response({"error": "This request has expired. Please try again."}, status=400)
    try:
        result = await fm.submit_password(pending_id, str(body.get("password") or ""))
    except fm.FlipbookError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    return _flipbook_result(result)


def add_routes(app: web.Application) -> None:
    app.router.add_post(r"/api/web/documents/{token}/flipbook", make_flipbook)
    app.router.add_post("/api/web/documents/flipbook-password", make_flipbook_password)
    app.router.add_post(r"/api/web/documents/{token}/unlock", unlock_preview)
    app.router.add_get("/documents", documents_page)
    app.router.add_get("/api/web/documents", documents_api)
    app.router.add_get("/api/web/documents/onedrive", onedrive_api)
    app.router.add_get(r"/preview/{token}", preview_page)
    app.router.add_get(r"/api/web/documents/{token}/page/{page:\d{1,4}}.jpg", preview_image)
    app.router.add_get(r"/api/web/documents/{token}/{how:file|download}", document_file)
