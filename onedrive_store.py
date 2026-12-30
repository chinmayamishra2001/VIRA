"""Every document a person uploads to VIRA or VIRA makes for them is also saved in their own OneDrive.

The files go to OneDrive > VIRA (VIRA_ONEDRIVE_FOLDER), in "Uploaded" (files they attached) or "Created by VIRA"
(presentations, documents, workbooks, exports) or "VIRA Sign" (documents signed with VIRA Sign). VIRA's own copy in webchat_files/ stays for previews and downloads and is
cleaned up after WEBCHAT_DOWNLOAD_DAYS days, as before; the OneDrive copy is the person's to keep.

How: the app's own Graph token (Sites.FullControl.All covers OneDrive) writes to /users/{oid}/drive, so nobody has to
sign in again. A file is saved in the background right after VIRA stores it; anything that failed (OneDrive busy, the
server offline) is retried by the sweep that runs at start-up and every SWEEP_SECONDS. The result goes into the file's
meta.json: "onedrive": {"id", "url"} once saved, "onedrive_error" while it isn't. People without a OneDrive (no
licence) are marked "no_drive" and not retried.

Files opened from SharePoint (source "sharepoint") are already in Microsoft 365 and are not copied.

Flipbooks go to OneDrive > VIRA > Flipbooks: the flipbook's PDF (not for password-protected files) and a link that opens
it as a flipbook in VIRA. Their state is kept in the flipbook's own onedrive.json.

A person whose OneDrive hasn't been created yet ("mysite not found": Microsoft creates it the first time they open
OneDrive) is checked again every NO_DRIVE_RETRY, and straight away (after RETRY_SOON) when they open My documents.
"""
import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp

FOLDER = os.getenv("VIRA_ONEDRIVE_FOLDER", "VIRA").strip("/") or "VIRA"
SUBFOLDER = {"attached": "Uploaded", "created": "Created by VIRA", "sign": "VIRA Sign"}   # sign: documents signed with VIRA Sign
FLIPBOOKS = "Flipbooks"
GRAPH = "https://graph.microsoft.com/v1.0"
SIMPLE_MAX = 4 * 1024 * 1024                 # larger files go through an upload session
CHUNK = 320 * 1024 * 16                      # 5 MiB, a multiple of 320 KiB as Graph asks
SWEEP_SECONDS = 3600
RETRY_AFTER = 600                            # a failed file waits this long before the sweep tries it again
NO_DRIVE_RETRY = 6 * 3600                    # no OneDrive yet: look again this often (it may have been created since)
RETRY_SOON = 300                             # ... or this soon when the person opens My documents
CONCURRENCY = 3

_loop = None
_busy = set()                                # folders being saved now
_gate = None
_folder_urls = {}                            # oid -> (web URL of OneDrive > VIRA, when looked up)


def _meta_path(folder: Path) -> Path:
    return Path(folder) / "meta.json"


def _read(folder: Path) -> dict:
    try:
        return json.loads(_meta_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(folder: Path, changes: dict) -> None:
    meta = _read(folder)
    if not meta:
        return
    meta.update(changes)
    for key in [k for k, v in changes.items() if v is None]:
        meta.pop(key, None)
    tmp = _meta_path(folder).with_suffix(".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    os.replace(tmp, _meta_path(folder))


def _due(err: dict, eager: bool = False) -> bool:
    """Whether to try again after this error (none yet: yes)."""
    if not err:
        return True
    wait = (RETRY_SOON if eager else NO_DRIVE_RETRY) if err.get("code") == "no_drive" else RETRY_AFTER
    return time.time() - (err.get("at") or 0) > wait


def _wanted(meta: dict, eager: bool = False) -> bool:
    if not meta.get("oid") or not meta.get("name") or meta.get("onedrive"):
        return False
    if (meta.get("source") or "created") not in SUBFOLDER:
        return False                         # e.g. opened from SharePoint: already in Microsoft 365
    return _due(meta.get("onedrive_error") or {}, eager)


def schedule(folder) -> None:
    """Save this My documents folder to its owner's OneDrive soon. Safe to call from any thread; never raises."""
    try:
        loop = _loop or asyncio.get_running_loop()
    except RuntimeError:
        return                               # no event loop yet: the start-up sweep picks it up
    try:
        loop.call_soon_threadsafe(lambda: loop.create_task(save(Path(folder))))
    except Exception as ex:
        print(f"[OneDrive] Could not schedule {folder}: {type(ex).__name__}: {ex}")


async def save(folder: Path, eager: bool = False) -> bool:
    """Upload one My documents folder's file; True when it is in OneDrive."""
    global _gate
    folder = Path(folder)
    if folder in _busy:
        return False
    meta = _read(folder)
    if not _wanted(meta, eager) or not (folder / meta["name"]).is_file():
        return bool(meta.get("onedrive"))
    _gate = _gate or asyncio.Semaphore(CONCURRENCY)
    _busy.add(folder)
    try:
        async with _gate:
            from clients import get_graph_token
            token = await get_graph_token()
            if not token:
                raise RuntimeError("no Graph token")
            path = f"{FOLDER}/{SUBFOLDER[meta.get('source') or 'created']}/{meta['name']}"
            item = await _upload(token, meta["oid"], path, folder / meta["name"])
        await asyncio.to_thread(_write, folder, {"onedrive": {"id": item.get("id"), "url": item.get("webUrl")},
                                                 "onedrive_error": None})
        print(f"[OneDrive] Saved {meta['name']} to {path}")
        return True
    except _NoDrive:
        await asyncio.to_thread(_write, folder, {"onedrive_error": {"code": "no_drive", "at": time.time()}})
        print(f"[OneDrive] {meta.get('oid')} has no OneDrive: {meta['name']} stays in VIRA only")
    except Exception as ex:
        await asyncio.to_thread(_write, folder, {"onedrive_error": {"code": "failed", "at": time.time(), "detail": str(ex)[:200]}})
        print(f"[OneDrive] Could not save {meta.get('name')}: {type(ex).__name__}: {ex}")
    finally:
        _busy.discard(folder)
    return False


class _NoDrive(Exception):
    pass


# ---------------------------------------------------------------- flipbooks

def _flip_state_path(book_dir: Path) -> Path:
    return Path(book_dir) / "onedrive.json"


def _flip_state(book_dir: Path) -> dict:
    try:
        return json.loads(_flip_state_path(book_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _flip_write(book_dir: Path, state: dict) -> None:
    tmp = _flip_state_path(book_dir).with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, _flip_state_path(book_dir))


def _flip_manifest(book_dir: Path) -> dict:
    try:
        return json.loads((Path(book_dir) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _flip_wanted(book_dir: Path, eager: bool = False) -> bool:
    manifest = _flip_manifest(book_dir)
    if not manifest.get("owner_oid") or not manifest.get("id"):
        return False
    state = _flip_state(book_dir)
    return not state.get("onedrive") and _due(state.get("onedrive_error") or {}, eager)


def _safe_name(title: str) -> str:
    """A OneDrive-safe file name (no \\ / : * ? " < > | and no trailing dots or spaces)."""
    import re
    name = re.sub(r'[\\/:*?"<>|#%]+', " ", title or "Flipbook").strip().rstrip(". ") or "Flipbook"
    return re.sub(r"\s{2,}", " ", name)[:120]


def schedule_flipbook(book_id: str) -> None:
    """Save this flipbook to its owner's OneDrive > VIRA > Flipbooks soon. Never raises."""
    try:
        import flipbook_module
        book_dir = flipbook_module.STORAGE / book_id
        loop = _loop or asyncio.get_running_loop()
        loop.call_soon_threadsafe(lambda: loop.create_task(save_flipbook(book_dir)))
    except Exception as ex:
        print(f"[OneDrive] Could not schedule flipbook {book_id}: {type(ex).__name__}: {ex}")


async def save_flipbook(book_dir: Path, eager: bool = False) -> bool:
    """Put a flipbook's PDF and a link that opens it into OneDrive > VIRA > Flipbooks; True when done."""
    global _gate
    book_dir = Path(book_dir)
    if book_dir in _busy or not _flip_wanted(book_dir, eager):
        return bool(_flip_state(book_dir).get("onedrive"))
    manifest = _flip_manifest(book_dir)
    oid, name = manifest["owner_oid"], _safe_name(manifest.get("title"))
    _gate = _gate or asyncio.Semaphore(CONCURRENCY)
    _busy.add(book_dir)
    state = _flip_state(book_dir)
    try:
        async with _gate:
            from clients import get_graph_token
            import flipbook_module
            token = await get_graph_token()
            if not token:
                raise RuntimeError("no Graph token")
            base = f"{FOLDER}/{FLIPBOOKS}/{name}"
            link = flipbook_module.viewer_url(manifest["id"])
            shortcut = book_dir / "flipbook.url"                       # opens the flipbook in the browser from OneDrive
            await asyncio.to_thread(shortcut.write_bytes, f"[InternetShortcut]\r\nURL={link}\r\n".encode())
            item = await _upload(token, oid, f"{base} - flipbook.url", shortcut)
            pdf = book_dir / "document.pdf"                            # none for password-protected files, on purpose
            if pdf.is_file():
                item = await _upload(token, oid, f"{base}.pdf", pdf)
        state.update({"onedrive": {"id": item.get("id"), "url": item.get("webUrl")}})
        state.pop("onedrive_error", None)
        await asyncio.to_thread(_flip_write, book_dir, state)
        print(f"[OneDrive] Saved flipbook {name} to {FOLDER}/{FLIPBOOKS}")
        return True
    except _NoDrive:
        state["onedrive_error"] = {"code": "no_drive", "at": time.time()}
        await asyncio.to_thread(_flip_write, book_dir, state)
        print(f"[OneDrive] {oid} has no OneDrive yet: flipbook {name} stays in VIRA for now")
    except Exception as ex:
        state["onedrive_error"] = {"code": "failed", "at": time.time(), "detail": str(ex)[:200]}
        await asyncio.to_thread(_flip_write, book_dir, state)
        print(f"[OneDrive] Could not save flipbook {name}: {type(ex).__name__}: {ex}")
    finally:
        _busy.discard(book_dir)
    return False


def flipbook_onedrive_url(book_id: str) -> str:
    """Where the flipbook's copy is in OneDrive ("" when it isn't there yet)."""
    try:
        import flipbook_module
        return ((_flip_state(flipbook_module.STORAGE / book_id).get("onedrive") or {}).get("url")) or ""
    except Exception:
        return ""


async def _check(resp) -> dict:
    if resp.status in (200, 201, 202):
        return await resp.json(content_type=None) if resp.content_length != 0 else {}
    text = (await resp.text())[:300]
    if resp.status == 404 or "ResourceNotFound" in text or "mysite not found" in text.lower():
        raise _NoDrive()
    raise RuntimeError(f"Graph {resp.status}: {text}")


async def _upload(token: str, oid: str, path: str, file: Path) -> dict:
    """Put the file at OneDrive:/path (a new name if one is already there); the driveItem."""
    from net_tls import tls_context
    headers = {"Authorization": f"Bearer {token}"}
    base = f"{GRAPH}/users/{quote(oid)}/drive/root:/{quote(path)}:"
    size = file.stat().st_size
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                     timeout=aiohttp.ClientTimeout(total=600)) as http:
        if size <= SIMPLE_MAX:
            async with http.put(f"{base}/content?@microsoft.graph.conflictBehavior=rename", data=file.read_bytes(),
                                headers={**headers, "Content-Type": "application/octet-stream"}) as resp:
                return await _check(resp)
        async with http.post(f"{base}/createUploadSession", headers=headers,
                             json={"item": {"@microsoft.graph.conflictBehavior": "rename"}}) as resp:
            url = (await _check(resp))["uploadUrl"]
        item = {}
        with open(file, "rb") as src:            # the upload URL is pre-authorised: no Authorization header
            start = 0
            while start < size:
                chunk = src.read(CHUNK)
                end = start + len(chunk) - 1
                async with http.put(url, data=chunk, headers={"Content-Length": str(len(chunk)),
                                                              "Content-Range": f"bytes {start}-{end}/{size}"}) as resp:
                    item = await _check(resp)
                start = end + 1
        return item


async def folder_url(oid: str) -> str:
    """The web address of OneDrive > VIRA for this person ("" until VIRA has saved something there)."""
    hit = _folder_urls.get(oid)
    if hit and time.time() - hit[1] < 3600:
        return hit[0]
    url = ""
    try:
        from clients import get_graph_token
        from net_tls import tls_context
        token = await get_graph_token()
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                         timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.get(f"{GRAPH}/users/{quote(oid)}/drive/root:/{quote(FOLDER)}?$select=webUrl",
                                headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status == 200:
                    url = (await resp.json()).get("webUrl") or ""
    except Exception as ex:
        print(f"[OneDrive] Could not find the VIRA folder: {type(ex).__name__}: {ex}")
    _folder_urls[oid] = (url, time.time() if url else time.time() - 3300)   # look again in 5 minutes when not there yet
    return url


_drive_ok = {}                               # oid -> (True / False, when looked up)


async def has_drive(oid: str) -> bool | None:
    """Whether this person's OneDrive exists (Microsoft creates it the first time they open OneDrive); None if unknown."""
    hit = _drive_ok.get(oid)
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    try:
        from clients import get_graph_token
        from net_tls import tls_context
        token = await get_graph_token()
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                         timeout=aiohttp.ClientTimeout(total=20)) as http:
            async with http.get(f"{GRAPH}/users/{quote(oid)}/drive?$select=id", headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status == 200:
                    ok = True
                elif resp.status == 404:
                    ok = False
                else:
                    return None
    except Exception as ex:
        print(f"[OneDrive] Could not check {oid}'s OneDrive: {type(ex).__name__}: {ex}")
        return None
    _drive_ok[oid] = (ok, time.time())
    return ok


def _pending(files_root: Path, oid: str = None, eager: bool = False) -> list:
    out = []
    for kind in ("uploads", "downloads"):
        root = files_root / kind
        if not root.exists():
            continue
        for folder in root.iterdir():
            meta = _read(folder) if folder.is_dir() else {}
            if meta and (oid is None or meta.get("oid") == oid) and _wanted(meta, eager) and (folder / meta["name"]).is_file():
                out.append(folder)
    return out


def _pending_flipbooks(oid: str = None, eager: bool = False) -> list:
    try:
        import flipbook_module
        root = flipbook_module.STORAGE
    except Exception:
        return []
    if not root.exists():
        return []
    return [d for d in root.iterdir() if d.is_dir() and (oid is None or _flip_manifest(d).get("owner_oid") == oid)
            and _flip_wanted(d, eager)]


async def sweep(oid: str = None, eager: bool = False) -> int:
    """Save every My documents file and flipbook not yet in OneDrive (one person's, or everyone's); how many were saved.
    eager: the person is looking at My documents, so check again soon even if they had no OneDrive last time."""
    import webchat_module as wc
    folders = await asyncio.to_thread(_pending, wc.FILES, oid, eager)
    books = await asyncio.to_thread(_pending_flipbooks, oid, eager)
    done = sum(await asyncio.gather(*(save(f, eager) for f in folders), *(save_flipbook(b, eager) for b in books)))
    if folders or books:
        print(f"[OneDrive] Sweep: {done} of {len(folders) + len(books)} files and flipbooks saved")
    return done


def add_routes(app) -> None:
    async def start(app_):
        global _loop
        _loop = asyncio.get_running_loop()

        async def run():
            await asyncio.sleep(30)          # let the server finish starting
            while True:
                try:
                    await sweep()
                except Exception as ex:
                    print(f"[OneDrive] Sweep failed: {type(ex).__name__}: {ex}")
                await asyncio.sleep(SWEEP_SECONDS)
        app_["onedrive_sweep"] = asyncio.create_task(run())
    app.on_startup.append(start)
