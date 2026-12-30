import asyncio
import json
import os
import re
import secrets
import time
from datetime import datetime
from decimal import Decimal
from urllib.parse import urlparse

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import ld_module
import ppt_module

PAGE_ACTION, GOTO_ACTION, EXCEL_ACTION = "kb_table_page", "kb_table_goto", "kb_table_excel"
ACTIONS = (PAGE_ACTION, GOTO_ACTION, EXCEL_ACTION)
TABLE_EXTENSIONS = (".xlsx", ".xlsm", ".csv")
MAX_FILES = 25
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_CSV_BYTES = 60 * 1024 * 1024
MAX_ROWS = 20000
MAX_COLUMNS = 6
PAGE_SIZE = 50
CARD_BUDGET = 24000
KEEP_SECONDS = 4 * 3600
OPERATORS = ("equals", "not_equals", "contains", "not_contains", "greater_than", "less_than", "at_least", "at_most",
             "is_empty", "not_empty", "in")

_deps = {}
_results = {}

PLAN_PROMPT = """You choose which spreadsheet data answers the user's question. You do NOT write any rows: the system copies
rows from the files itself. Return ONE JSON object:
{
 "title": "<short table title>",
 "columns": ["<output column name>", ...],
 "tables": [
   {"table": "<table id exactly as listed>",
    "columns": {"<output column name>": "<this table's column name exactly as listed>"},
    "filters": [{"column": "<this table's column name>", "op": "equals | not_equals | contains | not_contains | greater_than | less_than | at_least | at_most | is_empty | not_empty | in",
                 "value": <text, number, or a list of texts for "in">}]}
 ],
 "sort": {"column": "<output column name>", "descending": true} or null,
 "message": "<only if the files cannot answer the question: say what is missing; otherwise null>"
}
Rules:
- Use only tables that really hold the rows asked for (skip summary/pivot sheets when a detail sheet has the rows).
- Map every output column to a real column of each table; leave a table out if it lacks the key columns.
- Output at most 8 columns, most important first. Keep the files' own column names unless the user asked for others.
- Filters must express exactly the user's conditions; no conditions means no filters. Values are compared without case.
- If no table fits, return "tables": [] and explain in "message"."""


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)



async def find_files(keywords: str, question: str, user_object_id, index: str = None) -> list:
    endpoint = os.getenv("AZURE_SEARCH_SERVICE_ENDPOINT", "").rstrip("/")
    index = index or os.getenv("AZURE_SEARCH_INDEX_NAME", "sharepoint-knowledge-v2")
    security = await _deps["security_filter"](user_object_id)
    types_filter = " or ".join(f"metadata_spo_item_extension eq '{e}'" for e in TABLE_EXTENSIONS)
    payload = {"search": keywords or question or "*", "searchMode": "any", "top": 150,
               "filter": f"({security}) and ({types_filter})",
               "select": "title,metadata_spo_item_path,metadata_spo_item_weburi,metadata_spo_item_last_modified"}
    semantic = os.getenv("AZURE_SEARCH_SEMANTIC_CONFIG")
    if semantic and question:
        payload.update(queryType="semantic", semanticConfiguration=semantic, semanticQuery=question[:1000])
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{endpoint}/indexes/{index}/docs/search?api-version=2024-07-01", json=payload,
                                headers={"Content-Type": "application/json", "api-key": os.getenv("AZURE_SEARCH_API_KEY", "")},
                                timeout=aiohttp.ClientTimeout(total=60)) as resp:
            if resp.status != 200:
                raise ValueError(f"search failed: HTTP {resp.status}")
            docs = (await resp.json()).get("value", [])
    files, seen = [], {}
    for d in docs:
        path, url = d.get("metadata_spo_item_path"), d.get("metadata_spo_item_weburi") or ""
        if not path or path in (f["path"] for f in files):
            continue
        site = (re.search(r"/sites/([^/]+)/", url) or [None, ""])[1].lower()
        name_key = site + "|" + str(d.get("title") or "").strip().lower()
        modified = str(d.get("metadata_spo_item_last_modified") or "")
        if name_key in seen:
            if modified > seen[name_key]["modified"]:
                seen[name_key].update(path=path, url=url, modified=modified)
            continue
        seen[name_key] = {"title": d.get("title") or "file", "path": path, "url": url, "modified": modified}
        files.append(seen[name_key])
        if len(files) >= MAX_FILES:
            break
    return files


async def download(file: dict) -> bytes:
    token = await _deps["get_graph_token"]()
    if not token:
        raise ValueError("no Graph token")
    headers = {"Authorization": f"Bearer {token}"}
    async with aiohttp.ClientSession() as session:
        async with session.get("https://graph.microsoft.com/v1.0" + file["path"] + "?$select=id,size,parentReference",
                               headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                raise ValueError(f"file lookup HTTP {resp.status}")
            meta = await resp.json()
        limit = MAX_CSV_BYTES if file["title"].lower().endswith(".csv") else MAX_FILE_BYTES
        if int(meta.get("size") or 0) > limit:
            raise ValueError(f"file larger than {limit // (1024 * 1024)} MB")
        drive = (meta.get("parentReference") or {}).get("driveId")
        async with session.get(f"https://graph.microsoft.com/v1.0/drives/{drive}/items/{meta['id']}/content",
                               headers=headers, timeout=aiohttp.ClientTimeout(total=120)) as resp:
            if resp.status != 200:
                raise ValueError(f"download HTTP {resp.status}")
            return await resp.read()


async def read_tables(files: list) -> tuple:
    semaphore = asyncio.Semaphore(5)
    tables, file_of, problems = [], {}, []

    async def one(f):
        async with semaphore:
            try:
                data = await download(f)
                name = f["title"]
                found = (ppt_module.read_csv(name, data)[1] if name.lower().endswith(".csv")
                         else await asyncio.to_thread(lambda: ppt_module.read_xlsx(name, data)[1]))
                for t in found:
                    tables.append(t)
                    file_of[t.id] = f
            except Exception as ex:
                reason = "it isn't a valid Excel file (it may be damaged)" if "zip" in type(ex).__name__.lower() or "central directory" in str(ex) else str(ex)
                print(f"[Table Search] Could not read {f['title']}: {type(ex).__name__}: {ex}")
                problems.append(f"{f['title']}: {reason}")

    await asyncio.gather(*(one(f) for f in files))
    order = {f["path"]: i for i, f in enumerate(files)}
    tables.sort(key=lambda t: order.get(file_of[t.id]["path"], 999))
    return tables, file_of, problems


def describe(tables) -> str:
    lines = []
    for t in tables:
        lines.append(f'Table "{t.id}" ({len(t.rows)} rows). Columns: ' + ", ".join(f'"{h}"' for h in t.header[:40]))
        for r in t.rows[:3]:
            lines.append("   e.g. " + " | ".join(str(v)[:40] for v in r[:12]))
    return "\n".join(lines)[:120000]



def _date(value):
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%d %b %Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _compare(cell, op, value) -> bool:
    text = str(cell or "").strip()
    low = text.lower()
    if op == "is_empty":
        return not text
    if op == "not_empty":
        return bool(text)
    if op == "in":
        options = value if isinstance(value, list) else [value]
        return low in {str(v).strip().lower() for v in options}
    target = str(value if value is not None else "").strip()
    if op == "equals":
        return low == target.lower()
    if op == "not_equals":
        return low != target.lower()
    if op == "contains":
        return target.lower() in low
    if op == "not_contains":
        return target.lower() not in low
    a, b = ppt_module._number(text), ppt_module._number(target)
    if a is None or b is None:
        a, b = _date(text), _date(target)
        if a is None or b is None:
            return False
    return {"greater_than": a > b, "less_than": a < b, "at_least": a >= b, "at_most": a <= b}.get(op, False)


def apply_plan(plan: dict, tables: list, file_of: dict) -> tuple:
    by_id = {t.id: t for t in tables}
    columns = [str(c) for c in plan.get("columns") or []][:8]
    rows, notes, seen, counted = [], [], {}, set()
    for part in plan.get("tables") or []:
        t = by_id.get(part.get("table"))
        if t is None:
            notes.append(f"Skipped an unknown table: {part.get('table')}")
            continue
        mapping = part.get("columns") or {}
        idx = {out: t.column(mapping.get(out)) for out in columns}
        if all(i is None for i in idx.values()):
            notes.append(f"Skipped {t.id}: none of its columns match")
            continue
        filters = []
        for f in part.get("filters") or []:
            ci, op = t.column(f.get("column")), str(f.get("op") or "").lower()
            if ci is None or op not in OPERATORS:
                notes.append(f"Skipped {t.id}: it has no column '{f.get('column')}' to filter on")
                filters = None
                break
            filters.append((ci, op, f.get("value")))
        if filters is None:
            continue
        source = t.id
        for r in t.rows:
            if all(_compare(r[ci] if ci < len(r) else "", op, v) for ci, op, v in filters):
                values = [r[i] if i is not None and i < len(r) else "" for i in (idx[c] for c in columns)]
                key = tuple(v.strip().lower() for v in values)
                counted.add(key)
                if len(rows) >= MAX_ROWS:
                    continue
                if key in seen:
                    if source not in seen[key][-1]:
                        seen[key][-1] += f"; {source}"
                    continue
                row = values + [source]
                seen[key] = row
                rows.append(row)
    if len(counted) > len(rows):
        notes.append(f"Showing the first {len(rows):,} of {len(counted):,} matching rows; ask a narrower question to see the others")
    sort = plan.get("sort") or {}
    if sort.get("column") in columns:
        si = columns.index(sort["column"])
        def key(row):
            n, d = ppt_module._number(row[si]), _date(row[si])
            return (0, n, "") if n is not None else (1, 0, d.isoformat()) if d else (2, 0, row[si].lower())
        rows.sort(key=key, reverse=bool(sort.get("descending")))
    return columns + ["Source"], rows, notes



def _cell(text, header=False):
    text = ppt_module.readable(text or "")
    return {"type": "TableCell", "items": [{"type": "TextBlock", "text": (text[:117] + "...") if len(text) > 120 else text,
                                            "wrap": True, "size": "Small", **({"weight": "Bolder"} if header else {})}]}


def build_card(result_id: str, page: int) -> dict:
    res = _results[result_id]
    columns, rows = res["columns"], res["rows"]
    one_source = len({r[-1] for r in rows}) <= 1
    shown = list(range(min(MAX_COLUMNS, len(columns) - 1))) + ([] if one_source else [len(columns) - 1])
    hidden = (len(columns) - 1) - len([i for i in shown if i != len(columns) - 1])
    size = PAGE_SIZE
    while True:
        pages = max(1, -(-len(rows) // size))
        page = min(max(1, page), pages)
        chunk = rows[(page - 1) * size: page * size]
        table = {"type": "Table", "firstRowAsHeader": True, "showGridLines": True, "gridStyle": "accent",
                 "columns": [{"width": 1} for _ in shown],
                 "rows": [{"type": "TableRow", "cells": [_cell(columns[i], True) for i in shown]}]
                         + [{"type": "TableRow", "cells": [_cell(r[i]) for i in shown]} for r in chunk]}
        body = [{"type": "TextBlock", "text": res["title"], "weight": "Bolder", "size": "Medium", "wrap": True},
                {"type": "TextBlock", "wrap": True, "isSubtle": True, "spacing": "None", "size": "Small",
                 "text": f"{len(rows):,} rows from {res['file_count']} file(s) you can access"
                         + (f" · {hidden} more column(s) in the Excel download" if hidden > 0 else "")},
                table,
                {"type": "TextBlock", "text": f"Rows {(page - 1) * size + 1:,}–{(page - 1) * size + len(chunk):,} of {len(rows):,} · page {page} of {pages}",
                 "size": "Small", "isSubtle": True, "wrap": True}]
        actions = []
        if page > 1:
            actions.append({"type": "Action.Submit", "title": "◀ Previous", "data": {"action": PAGE_ACTION, "result_id": result_id, "page": page - 1}})
        if page < pages:
            actions.append({"type": "Action.Submit", "title": "Next ▶", "data": {"action": PAGE_ACTION, "result_id": result_id, "page": page + 1}})
        if pages > 2:
            body.append({"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "stretch", "items": [{"type": "Input.Number", "id": "page_number", "min": 1, "max": pages,
                                                                  "placeholder": f"Page (1-{pages})"}]},
                {"type": "Column", "width": "auto", "items": [{"type": "ActionSet", "actions": [
                    {"type": "Action.Submit", "title": "Go", "data": {"action": GOTO_ACTION, "result_id": result_id}}]}]}]})
        actions.append({"type": "Action.Submit", "title": "Download as Excel", "data": {"action": EXCEL_ACTION, "result_id": result_id}})
        card = {"type": "AdaptiveCard", "version": "1.5", "body": body, "actions": actions,
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"}
        if len(json.dumps(card, separators=(",", ":"), ensure_ascii=False)) <= CARD_BUDGET or size <= 10:
            res["page_size"] = size
            return card
        size -= 10


def _card_activity(card, activity_id=None):
    return Activity(type=ActivityTypes.message, attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)],
                    **({"id": activity_id} if activity_id else {}))


def _purge():
    now = time.time()
    for rid in [k for k, v in _results.items() if now - v["at"] > KEEP_SECONDS]:
        _results.pop(rid, None)



async def run(chat, user: dict, question: str, keywords: str, index: str = None) -> None:
    started = time.time()
    lookup_id = None if user.get("public_only") else user.get("object_id")
    files = await find_files(keywords, question, lookup_id, index)
    if not files:
        await chat.send_activity("I couldn't find any Excel or CSV files you can access that match this. Try other keywords, or name the file.")
        return
    tables, file_of, problems = await read_tables(files)
    if not tables:
        await chat.send_activity("I found matching files but couldn't read any table rows from them."
                                 + (f" ({'; '.join(problems[:3])})" if problems else ""))
        return
    raw = await ppt_module._gemini([{"text": PLAN_PROMPT}, {"text": f"USER QUESTION:\n{question}\n\nTABLES:\n{describe(tables)}"}],
                                   _deps["gemini_key"], json_out=True, purpose="table_search")
    plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    columns, rows, notes = apply_plan(plan, tables, file_of)
    used_files = list({file_of[tid]["path"]: file_of[tid] for r in rows for tid in r[-1].split("; ") if tid in file_of}.values())
    await _deps["log_audit"](user.get("email"), user.get("object_id"), question,
                             {"table": True, "files_read": len(files), "rows": len(rows)}, used_files, int((time.time() - started) * 1000))
    if not rows:
        await chat.send_activity(plan.get("message") or "None of the rows in the matching files fit your question.")
        return
    _purge()
    result_id = secrets.token_urlsafe(9)
    _results[result_id] = {"owner": user.get("object_id"), "title": plan.get("title") or "Results", "columns": columns, "rows": rows,
                           "file_count": len(used_files), "sources": sorted(f["title"] for f in used_files), "at": time.time()}
    summary = f"**{len(rows):,} rows** from {_results[result_id]['file_count']} file(s): " + ", ".join(_results[result_id]["sources"][:8])
    if len(_results[result_id]["sources"]) > 8:
        summary += f" and {len(_results[result_id]['sources']) - 8} more"
    summary += ". The rows are copied from the files as they are."
    if notes or problems:
        summary += "\n\nNote: " + "; ".join((notes + [f"couldn't read {p}" for p in problems])[:5])
    await chat.send_activity(summary)
    await chat.send_activity(_card_activity(build_card(result_id, 1)))


def _is_personal(activity) -> bool:
    conv = getattr(activity, "conversation", None)
    return not conv or (not getattr(conv, "is_group", False) and getattr(conv, "conversation_type", "personal") in (None, "personal"))


async def handle_activity(context) -> bool:
    value = getattr(context.activity, "value", None)
    if not isinstance(value, dict) or value.get("action") not in ACTIONS:
        return False
    import access_module
    if not await access_module.allowed_in_turn(context, "table", value.get("action")):
        return True
    res = _results.get(str(value.get("result_id") or ""))
    oid = getattr(getattr(context.activity, "from_property", None), "aad_object_id", None)
    if not res:
        await context.send_activity("These results have expired. Please ask the question again.")
        return True
    if res["owner"] and res["owner"] != oid:
        await context.send_activity("These results belong to someone else. Please ask the question yourself.")
        return True
    if value["action"] == EXCEL_ACTION:
        data = _workbook(res)
        name = re.sub(r"[^A-Za-z0-9 _-]+", "", res["title"]).strip()[:60] or "Results"
        card = Attachment(content_type=ld_module.FILE_CONSENT_CARD, name=f"{name}.xlsx", content={
            "description": f"{len(res['rows']):,} rows", "sizeInBytes": len(data),
            "acceptContext": {"kb_table": value["result_id"]}, "declineContext": {"kb_table": value["result_id"]}})
        await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
        import validation_module      # checks the file after it is sent (VIRA web)
        await validation_module.check_created(context, f"{name}.xlsx", data, layout=False)
        return True
    try:
        page = int(value.get("page_number") if value["action"] == GOTO_ACTION else value.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    activity = _card_activity(build_card(str(value["result_id"]), page), context.activity.reply_to_id)
    try:
        await context.update_activity(activity)
    except Exception:
        await context.send_activity(_card_activity(build_card(str(value["result_id"]), page)))
    return True


def _workbook(res) -> bytes:
    def cell(v):
        n = ppt_module._number(v)
        return Decimal(str(v).replace(",", "")) if n is not None and re.fullmatch(r"-?[\d,]*\.?\d+", str(v).strip()) else v
    rows = [tuple(res["columns"])] + [[cell(v) for v in r] for r in res["rows"]]
    return ld_module._xlsx([("Results", rows, [24] * len(res["columns"]))])


async def handle_invoke(context) -> bool:
    value = getattr(context.activity, "value", None)
    rid = (value.get("context") or {}).get("kb_table") if isinstance(value, dict) else None
    if getattr(context.activity, "name", None) != "fileConsent/invoke" or not rid:
        return False
    import access_module
    if not await access_module.allowed_in_turn(context, "table", "Excel export"):
        return True
    if value.get("action") != "accept":
        return True
    res = _results.get(rid)
    oid = getattr(getattr(context.activity, "from_property", None), "aad_object_id", None)
    if not res or (res["owner"] and res["owner"] != oid):
        await context.send_activity("These results have expired. Please ask the question again.")
        return True
    upload = value.get("uploadInfo") or {}
    try:
        if not ld_module.trusted_file_url(upload.get("uploadUrl")):
            raise ValueError("unexpected upload location")
        data = _workbook(res)
        import file_unlock
        data, _ = await file_unlock.protect_upload(upload.get("name") or "results.xlsx", data, context)
        async with aiohttp.ClientSession() as session:
            async with session.put(upload["uploadUrl"], data=data, timeout=aiohttp.ClientTimeout(total=120),
                                   headers={"Content-Length": str(len(data)), "Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"}) as resp:
                if resp.status not in (200, 201):
                    raise ValueError(f"upload HTTP {resp.status}")
    except Exception as ex:
        print(f"[Table Search] Excel upload failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't save the Excel file to your OneDrive. Please try again.")
        return True
    card = Attachment(content_type=ld_module.FILE_INFO_CARD, name=upload.get("name"), content_url=upload.get("contentUrl"),
                      content={"uniqueId": upload.get("uniqueId"), "fileType": "xlsx"})
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    return True
