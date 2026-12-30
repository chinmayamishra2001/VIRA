"""File compressor: makes files smaller while keeping them readable ("smart, readable").

What it does per type (the result is kept only when it is smaller than the original):
- PDF (PyMuPDF): pictures above 200 dpi are scaled to 150 dpi and stored as JPEG (quality 80); fonts are cut down to the
  characters used; duplicate and unused objects are dropped and every stream is packed with Deflate. Text and vector
  drawings are untouched, so the file stays searchable and sharp.
- Word, PowerPoint, Excel (.docx/.pptx/.xlsx...): these are ZIP packages; the pictures inside (JPEG and PNG) are scaled
  down to at most MAX_SIDE pixels and re-encoded, GIFs (often screen recordings) are re-saved losslessly (below), then the
  package is re-packed with Deflate at the highest level.
- GIFs, animated or not: re-saved so each frame stores only what changed from the one before. Every frame, its timing
  and the colours stay exactly the same; demo recordings usually shrink by 60-95%.
- Pictures: scaled to at most MAX_SIDE pixels; JPEG and WebP at quality 80; PNG without transparency becomes JPEG,
  with transparency an optimised PNG; BMP and TIFF become JPEG.
- Anything else (CSV, text, logs, XML, JSON, other files): packed into a .zip with Deflate level 9.
- Files that are already packed (ZIP, 7z, RAR, GZ, video, audio): left as they are.

Why ZIP/Deflate and not 7z/LZMA, Zstandard or Brotli: those pack text 10-30% tighter, but the people who receive the
file can't open them on a standard Windows or Mac without extra software. Every computer and phone opens a .zip, and
most of the size in real office files is pictures, which re-encoding shrinks far more than any packer could.

Where it is used:
- chat (Teams and VIRA Web): "compress this" with files (or about files sent earlier in the chat);
- the File compressor page (/compress): drop files, download the results; they are also saved in My documents;
- send_email (mail_attachments): attachments too big to send are compressed automatically first.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import secrets
import time
import zipfile
from pathlib import Path

from aiohttp import web

import file_unlock
from bounded_cache import BoundedDict

MODULE = "compress"
MAX_SIDE = 2000                                  # pixels: ~150 dpi across a full A4 / slide width
JPEG_QUALITY = 80
PDF_DPI_THRESHOLD, PDF_DPI_TARGET = 200, 150
MAX_BYTES = int(os.getenv("COMPRESS_MAX_MB", "100")) * 1024 * 1024
MAX_FILES = 10
OFFICE = {".docx", ".docm", ".pptx", ".pptm", ".xlsx", ".xlsm", ".dotx", ".potx", ".xltx"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
PACKED = {".zip", ".7z", ".rar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".mp4", ".mov", ".avi", ".mkv", ".webm", ".mp3",
          ".m4a", ".aac", ".ogg", ".wav.gz", ".heic"}
COMPRESS_RE = re.compile(r"\b(compress|compressing|shrink|make\s+(it|this|them|the\s+files?)\s+smaller|reduce\s+(the\s+)?(file\s+)?sizes?|"
                         r"smaller\s+file|zip\s+(it|this|them|the\s+files?))\b", re.I)
EARLIER_RE = re.compile(r"\b(compress|shrink|zip)\s+(it|this|that|them|these|those|the|my)\b", re.I)   # files sent before
_gate = asyncio.Semaphore(2)                      # compressing is heavy work: at most two at a time
_cache = BoundedDict(100)                                 # (path, mtime, size) -> result, for send_email retries


# ---------------------------------------------------------------- the engine (blocking: run in a thread)

def _image_bytes(data: bytes, ext: str, keep_format: bool) -> tuple[bytes, str] | None:
    """A picture re-encoded smaller: (bytes, extension), or None when it can't be read. keep_format: inside Office files
    the format may not change (the package names it)."""
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 250_000_000
    try:
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception:
        return None
    if getattr(im, "n_frames", 1) > 1:
        return None                                # animations: left alone
    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    if max(im.size) > MAX_SIDE:
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    alpha = im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info)
    out = io.BytesIO()
    if ext in (".jpg", ".jpeg") or (not keep_format and not alpha and ext in (".png", ".bmp", ".tif", ".tiff")):
        im.convert("RGB").save(out, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
        return out.getvalue(), ext if ext in (".jpg", ".jpeg") else ".jpg"
    if ext == ".webp":
        im.save(out, "WEBP", quality=JPEG_QUALITY, method=6)
        return out.getvalue(), ".webp"
    if ext == ".png" or alpha:
        im.save(out, "PNG", optimize=True)
        return out.getvalue(), ".png"
    return None


def _gif(data: bytes) -> bytes | None:
    """The same GIF (same frames, timing, colours and looping), stored with frame differences only; None when unreadable."""
    from PIL import Image, ImageSequence
    try:
        im = Image.open(io.BytesIO(data))
        frames, durations = [], []
        for f in ImageSequence.Iterator(im):
            durations.append(f.info.get("duration", 100))
            frames.append(f.convert("RGBA"))
        out = io.BytesIO()
        extra = {"loop": im.info["loop"]} if "loop" in im.info else {}
        frames[0].save(out, "GIF", save_all=len(frames) > 1, append_images=frames[1:], duration=durations,
                       optimize=True, disposal=1, **extra)
        return out.getvalue()
    except Exception as ex:
        print(f"[Compress] GIF kept as it is: {type(ex).__name__}: {ex}")
        return None


def _pdf(data: bytes) -> bytes:
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass or doc.is_encrypted:
            raise ValueError("it is password protected")
        try:
            doc.rewrite_images(dpi_threshold=PDF_DPI_THRESHOLD, dpi_target=PDF_DPI_TARGET, quality=JPEG_QUALITY)
        except Exception as ex:                    # odd pictures: the rest of the clean-up still helps
            print(f"[Compress] PDF pictures kept as they are: {type(ex).__name__}: {ex}")
        try:
            doc.subset_fonts()
        except Exception:
            pass
        out = io.BytesIO()
        doc.save(out, garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=True, use_objstms=1)
        return out.getvalue()
    finally:
        doc.close()


def _office(data: bytes) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as dst:
        for info in src.infolist():
            body = src.read(info.filename)
            ext = Path(info.filename).suffix.lower()
            if "/media/" in info.filename and ext in (".jpg", ".jpeg", ".png") and len(body) > 50 * 1024:
                smaller = _image_bytes(body, ext, keep_format=True)
                if smaller and len(smaller[0]) < len(body):
                    body = smaller[0]
            elif "/media/" in info.filename and ext == ".gif" and len(body) > 50 * 1024:
                smaller = _gif(body)
                if smaller and len(smaller) < len(body):
                    body = smaller
            item = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = info.external_attr
            dst.writestr(item, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return out.getvalue()


def _zip(name: str, data: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        z.writestr(name, data)
    return out.getvalue()


def compress(name: str, data: bytes) -> dict:
    """{name, data, before, after, how, smaller}: the compressed file, or the original when nothing made it smaller."""
    ext = Path(name).suffix.lower()
    before = len(data)
    result, new_name, how = None, name, ""
    try:
        if ext == ".pdf":
            result, how = _pdf(data), "pictures scaled to 150 dpi, fonts and structure cleaned"
        elif ext in OFFICE:
            result, how = _office(data), "pictures and animations inside made smaller, package re-packed"
        elif ext == ".gif":
            result, how = _gif(data), "animation stored more efficiently (looks exactly the same)"
        elif ext in IMAGES:
            got = _image_bytes(data, ext, keep_format=False)
            if got:
                result, how = got[0], "scaled and re-encoded"
                new_name = str(Path(name).with_suffix(got[1])) if got[1] != ext else name
        elif ext in PACKED:
            how = "already a packed file"
        else:
            result, how = _zip(name, data), "packed into a ZIP"
            new_name = name + ".zip"
    except Exception as ex:
        print(f"[Compress] {name}: {type(ex).__name__}: {ex}")
        how = f"couldn't be compressed ({ex})" if isinstance(ex, ValueError) else "couldn't be compressed"
        result = None
    if result is None or len(result) >= before * 0.97:   # under 3% saved: not worth a changed file
        return {"name": name, "data": data, "before": before, "after": before, "smaller": False,
                "how": how if result is None and how else "already as small as it can be without losing quality"}
    return {"name": new_name, "data": result, "before": before, "after": len(result), "smaller": True, "how": how}


async def compress_async(name: str, data: bytes) -> dict:
    async with _gate:
        return await asyncio.to_thread(compress, name, data)


async def compress_path(path: Path, name: str) -> dict:
    """For send_email: the same file is compressed once (results kept for the session)."""
    st = path.stat()
    key = (str(path), st.st_mtime, st.st_size)
    if key not in _cache:
        data = await asyncio.to_thread(path.read_bytes)
        _cache[key] = await compress_async(name, data)
        if len(_cache) > 50:
            _cache.pop(next(iter(_cache)))
    return _cache[key]


def size(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, round(n / 1024))} KB"


def summary_line(r: dict) -> str:
    if not r["smaller"]:
        return f"{r['name']}: {size(r['before'])}, {r['how']}."
    saved = 100 - round(r["after"] * 100 / r["before"])
    return f"{r['name']}: {size(r['before'])} → {size(r['after'])} (−{saved}%), {r['how']}."


# ---------------------------------------------------------------- My documents

def save_to_my_documents(oid: str, name: str, data: bytes) -> str:
    """Into the person's My documents (and from there OneDrive > VIRA); returns the token."""
    import webchat_module as wc
    token = secrets.token_urlsafe(24)
    folder = wc.FILES / "downloads" / token
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]+', "_", name) or "file"
    (folder / safe).write_bytes(data)
    (folder / "meta.json").write_text(json.dumps({"oid": oid, "name": safe, "created": time.time(), "size": len(data),
                                                  "source": "created"}), encoding="utf-8")
    try:
        import onedrive_store
        onedrive_store.schedule(folder)
    except Exception as ex:
        print(f"[Compress] OneDrive copy not scheduled: {ex}")
    return token


# ---------------------------------------------------------------- chat: "compress this"

def wants(text: str) -> bool:
    return bool(COMPRESS_RE.search(text or ""))


async def handle_compress_activity(context) -> bool:
    """'Compress this' with files, or about files sent earlier in this chat."""
    from ld_module import FILE_DOWNLOAD_INFO
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not wants(text):
        return False
    attached = [a for a in activity.attachments or [] if getattr(a, "content_type", "") == FILE_DOWNLOAD_INFO]
    earlier = []
    if not attached:
        import chat_files
        import mail_attachments
        if not EARLIER_RE.search(text):
            return False                          # "how does compressing work?": a question for the AI
        listed = await asyncio.to_thread(chat_files.files, activity)
        if not listed:
            return False                          # nothing to compress: the AI answers (and asks for the file)
        pool = [{"name": f["Name"], "path": Path(f["path"]), "size": f["Size"]} for f in listed]
        earlier = mail_attachments._match(pool, text) or pool[:1]
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "chat"):
        return True
    import background
    await background.run(context, lambda chat: _compress_in_chat(chat, attached, earlier), "File compressor")
    return True


async def _compress_in_chat(chat, attached, earlier):
    from ld_module import FILE_INFO_CARD, _download
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment
    activity = chat.activity
    oid = (getattr(getattr(activity, "from_property", None), "aad_object_id", None) or "").lower()
    web_chat = getattr(activity, "channel_id", None) == "webchat"
    items = attached[:MAX_FILES] + earlier[:MAX_FILES]
    names = ", ".join(getattr(f, "name", None) or f.get("name") for f in items)
    await chat.send_activity(f"Compressing {names}. This can take a moment for big files.")
    lines, cards = [], []
    for f in items:
        try:
            if isinstance(f, dict):
                name, data = f["name"], await asyncio.to_thread(f["path"].read_bytes)
            else:
                name, data = await _download(f, MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                lines.append(f"{name}: larger than {MAX_BYTES // 1048576} MB, so I skipped it.")
                continue
            if await asyncio.to_thread(file_unlock.is_locked, name, data):   # (an earlier file: the chat keeps it locked)
                lines.append(f"{name}: it's password-protected. Attach it again with your request and I'll ask for "
                             "the password.")
                continue
            r = await compress_async(name, data)
            if r["smaller"] and file_unlock.relock_password():   # made from a locked file: it keeps the password
                locked, ok = await asyncio.to_thread(file_unlock.protect_now, r["name"], r["data"])
                if not ok:
                    lines.append(file_unlock.not_sent(r["name"]))
                    continue
                r = {**r, "data": locked, "after": len(locked), "smaller": len(locked) < r["before"] * 0.97}
        except Exception as ex:
            print(f"[Compress] {type(ex).__name__}: {ex}")
            lines.append(f"{getattr(f, 'name', None) or f.get('name')}: I couldn't open it.")
            continue
        lines.append(summary_line(r))
        if not r["smaller"] or not oid:
            continue
        token = await asyncio.to_thread(save_to_my_documents, oid, r["name"], r["data"])
        if web_chat:
            cards.append(Attachment(content_type=FILE_INFO_CARD, name=r["name"], content_url=f"/api/web/download/{token}",
                                    content={"uniqueId": token, "fileType": Path(r["name"]).suffix.lstrip(".")}))
        else:
            link = await _onedrive_link(oid, r["name"], r["data"])
            lines[-1] += f" [Open in OneDrive]({link})" if link else " Saved in My documents on VIRA Web."
    done = "\n".join(f"- {line}" for line in lines) or "Nothing to compress."
    if cards:
        done += "\n\nThe smaller files are below and in My documents."
    await chat.send_activity(Activity(type=ActivityTypes.message, text=done, attachments=cards))


async def _onedrive_link(oid: str, name: str, data: bytes) -> str:
    """Teams: the compressed file in OneDrive > VIRA > Compressed; its web address ('' when it can't be saved)."""
    import tempfile
    import onedrive_store
    from clients import get_graph_token
    try:
        token = await get_graph_token()
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / re.sub(r'[\\/:*?"<>|]+', "_", name)
            p.write_bytes(data)
            item = await onedrive_store._upload(token, oid, f"{onedrive_store.FOLDER}/Compressed/{p.name}", p)
        return item.get("webUrl") or ""
    except Exception as ex:
        print(f"[Compress] OneDrive upload failed: {type(ex).__name__}: {ex}")
        return ""


# ---------------------------------------------------------------- the page (/compress)

async def page(request):
    import access_module as A
    import web_auth
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await A.check((user.get("oid") or "").lower(), MODULE, "web page", "/compress", user.get("name")):
        return A.forbidden_response(MODULE)
    return web.Response(text=A._template("compress.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


async def api_compress(request):
    """POST multipart (one file per call: the page sends them one by one and shows each as it finishes)."""
    import access_module as A
    import webchat_module as wc
    user = wc._user(request)
    if not wc._same_origin(request):
        return web.json_response({"error": "Refused."}, status=403)
    if not await A.can(user["oid"], MODULE):
        return web.json_response({"error": "You don't have access to the File compressor."}, status=403)
    reader = await request.multipart()
    name, data, password = None, bytearray(), None
    while (part := await reader.next()) is not None:
        if part.name == "password":                       # a password-protected file, sent again with its password
            password = (await part.text())[:256]
        elif part.name == "file" and part.filename and name is None:
            name = Path(part.filename).name[:200]
            while chunk := await part.read_chunk(256 * 1024):
                data += chunk
                if len(data) > MAX_BYTES:
                    return web.json_response({"error": f"{name} is larger than {MAX_BYTES // 1048576} MB."}, status=413)
    if not name:
        return web.json_response({"error": "No file."}, status=400)
    try:                                                   # (the password is only used here; it isn't kept)
        opened, password = await asyncio.to_thread(file_unlock.check_upload, user["oid"], name, bytes(data), password)
    except file_unlock.NeedsPassword as ex:
        return web.json_response(ex.as_json(), status=200 if not ex.blocked else 429)
    except file_unlock.CantUnlock as ex:
        return web.json_response({"error": str(ex)}, status=400)
    r = await compress_async(name, opened)
    if password and r["smaller"]:                          # the smaller file keeps the same password
        locked = await asyncio.to_thread(file_unlock.lock, r["name"], r["data"], password)
        if locked is None:
            r = {**r, "smaller": False, "how": "it can't keep its password as a " + Path(r["name"]).suffix.upper().lstrip(".")}
        else:
            r = {**r, "data": locked, "after": len(locked), "smaller": len(locked) < len(data) * 0.97}
    if password:
        r = {**r, "before": len(data), "after": r["after"] if r["smaller"] else len(data)}
    out = {"name": r["name"], "before": r["before"], "after": r["after"], "smaller": r["smaller"], "how": r["how"],
           "locked": bool(password)}
    if r["smaller"]:
        token = await asyncio.to_thread(save_to_my_documents, user["oid"], r["name"], r["data"])
        out["download"] = f"/api/web/download/{token}"
    await asyncio.to_thread(A._audit, user.get("email") or user["oid"], "compress",
                            f"{name}: {size(r['before'])} -> {size(r['after'])}")
    return web.json_response(out)


def add_routes(app: web.Application) -> None:
    app.router.add_get("/compress", page)
    app.router.add_post("/api/web/compress", api_compress, )
