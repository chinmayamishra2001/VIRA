import asyncio
import base64
import csv
import io
import os
import time
from datetime import datetime

import aiohttp

DEFAULT_EXPORT_ID = "14a4d948-3054-43bc-b074-de9b210229f8"
REFRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 15 * 60
MAX_BYTES = 200 * 1024 * 1024
_state = {"at": 0, "failed_at": 0, "tickets": None, "downloaded": None}
_lock = asyncio.Lock()


def _when(text: str):
    for fmt in ("%Y-%m-%d %I:%M:%S %p", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%d-%m-%Y %H:%M:%S", "%m/%d/%Y %I:%M:%S %p"):
        try:
            return datetime.strptime(str(text).strip(), fmt).replace(tzinfo=None)
        except ValueError:
            continue
    return None


def _int(text):
    try:
        return int(float(str(text).strip()))
    except ValueError:
        return None


def parse(text: str) -> list:
    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [str(f or "").strip() for f in reader.fieldnames or []]
    tickets = {}
    for row in reader:
        tid = str(row.get("Associated Ticket ID") or "").strip()
        if not tid:
            continue
        t = tickets.get(tid)
        if t is None:
            group = str(row.get("Associated Agent Group Name") or "").strip() or str(row.get("Associated Ticket Agent Group Name") or "").strip()
            t = tickets[tid] = {
                "id": tid, "group": group, "when": _when(row.get("Response Time") or row.get("Associated Ticket Survey Response Time")),
                "got": _int(row.get("Associated Ticket Survey Score")), "max": _int(row.get("Associated Ticket Maximum Survey Score")),
                "subject": str(row.get("Associated Ticket Subject") or "").strip()[:120], "answers": []}
        question, choice = str(row.get("Question") or "").strip(), str(row.get("Choice") or row.get("Short Text Response") or "").strip()
        if question and choice:
            t["answers"].append((question, choice))
    return [t for t in tickets.values() if t["when"]]


async def _download(api_key: str, domain: str, export_id: str) -> str:
    auth = "Basic " + base64.b64encode(f"{api_key}:X".encode()).decode()
    timeout = aiohttp.ClientTimeout(total=180)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(f"https://{domain}/api/v2/analytics/export?id={export_id}",
                               headers={"Authorization": auth}, allow_redirects=False) as r:
            if r.status in (301, 302, 303, 307, 308):
                link = r.headers.get("Location")
            else:
                body = await r.text()
                raise RuntimeError(f"export not available (HTTP {r.status}: {body[:120]})")
        async with session.get(link) as r:
            if r.status != 200:
                raise RuntimeError(f"download failed (HTTP {r.status})")
            chunks, size = [], 0
            async for chunk in r.content.iter_chunked(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise RuntimeError("export file is larger than expected")
                chunks.append(chunk)
            data = b"".join(chunks)
            expected = r.headers.get("Content-Length")
            if expected and expected.isdigit() and int(expected) != len(data):
                raise RuntimeError(f"download incomplete ({len(data)} of {expected} bytes)")
    return data.decode("utf-8-sig", errors="replace")


async def responses(api_key: str, domain: str):
    export_id = (os.getenv("FRESHSERVICE_CSAT_EXPORT_ID") or DEFAULT_EXPORT_ID).strip()
    if not export_id or not api_key or not domain:
        return None, "CSAT export not configured"
    async with _lock:
        now = time.time()
        if _state["tickets"] is not None and now - _state["at"] < REFRESH_SECONDS:
            return _state["tickets"], _state["downloaded"]
        if now - _state["failed_at"] < RETRY_SECONDS:
            return (_state["tickets"], _state["downloaded"]) if _state["tickets"] is not None else (None, "CSAT export unavailable")
        try:
            text = await _download(api_key, domain, export_id)
            tickets = await asyncio.to_thread(parse, text)
        except Exception as e:
            _state["failed_at"] = now
            print(f"[CSAT Export] {type(e).__name__}: {e}")
            if _state["tickets"] is not None:
                return _state["tickets"], _state["downloaded"]
            return None, str(e)
        _state.update(at=now, tickets=tickets, downloaded=datetime.now().strftime("%d %b %Y %H:%M"))
        print(f"[CSAT Export] Loaded {len(tickets)} surveyed tickets")
        return tickets, _state["downloaded"]


def for_groups(tickets: list, group_names: list, since) -> list:
    wanted = {str(n).strip().lower() for n in group_names}
    out = []
    for t in tickets:
        if t["group"].lower() not in wanted or t["when"].date() < since:
            continue
        got, top = t["got"], t["max"]
        out.append({"ticket": {"display": t["id"], "subject": t["subject"], "group": t["group"]},
                    "percent": 100 * got / top if got is not None and top else 0,
                    "score": f"{got}/{top}" if top else "-", "answers": t["answers"], "when": t["when"]})
    return out
