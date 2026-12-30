"""VIRA IDP: O&M manual and logbook extraction (Intelligent Document Processing): VIRA sends an O&M manual or logbook (PDF or Word) to the Vira IDP
through VIRA's IDP MCP server (idp_mcp.py), shows the progress, and gives back the registries the IDP found
(maintenance checks, spare parts, troubleshooting; logbooks: dated maintenance entries): a short summary in the chat and
one card to pick a format (Excel, PDF report, Word report or flipbook) and Preview or Download it. A file is made only
when the person presses one of those (and kept, so pressing again doesn't make it twice).

After attaching a PDF or Word file, "What should VIRA do with it?" offers VIRA IDP to people with the module
(hidden for others, like every option); choosing it asks whether the files are O&M manuals or logbooks.

When: a PDF/DOCX is attached and the request asks to extract details from a manual or logbook ("VIRA IDP" in
the menu, or that choice after attaching a file). The kind comes only from the request: "logbook" /
"history card" makes it a logbook, "O&M" / "manual" / "spare parts" / "troubleshooting" an O&M manual. When the
request doesn't say, VIRA asks once for all the files (a card with the two choices) and never guesses from the file.
Other "extract ..." requests (a contract's dates) are left to VIRA's own AI.

Who: the "extract" module (Roles and permissions); like most modules it needs a role unless an administrator opens it
to everyone. People without it who ask for it get the "no access" card with a Request access button, so they know why
and how to get it. The IDP keeps each person's extractions apart (idp_mcp.py).
Long manuals take minutes (6-15 s a page): the work runs in the background and the person can keep chatting.
"""
import asyncio
import base64
import io
import os
import re
import time

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
from ld_module import FILE_CONSENT_CARD, FILE_DOWNLOAD_INFO, _download, _is_personal_chat

MODULE = "extract"
MAX_FILES = 3
MAX_FILE_BYTES = 100 * 1024 * 1024       # the IDP's limit
INLINE_BYTES = 25 * 1024 * 1024          # larger files go to the IDP's upload address, not through the MCP request
POLL_SECONDS = 5
MAX_HOURS = 6                            # the IDP keeps jobs for 6 hours
PREVIEW_ROWS = 5
PAGE = 200
CREATE_ACTION = "idp_outputs"
KIND_ACTION = "idp_kind"                 # the "O&M manual or logbook?" card
REVIEW_ACTION = "idp_review"             # review and sign-off buttons (idp_reviews.py)
REVIEWS_RE = re.compile(r"\b(?:idp|extractions?|o\s*&\s*m|log\s*-?\s*books?|manuals?)\b.{0,40}\b(?:approv\w*|sign[\s-]?offs?|pending\s+reviews?|review\s+queue)\b|"
                        r"\b(?:approv\w*|sign[\s-]?offs?|pending\s+reviews?|review\s+queue)\b.{0,40}\b(?:idp|extractions?|o\s*&\s*m|log\s*-?\s*books?|manuals?)\b", re.I)
ASK_SECONDS = 3600                       # how long that card's files are kept here
CARD_SECONDS = 6 * 3600                  # extractions kept here for the card; after that they are read again from the IDP
OUTPUTS = {"xlsx": "Excel (every row, with filters)", "pdf": "PDF report", "docx": "Word report", "fb": "Flipbook"}
REPORT_ROWS = 60                         # rows per table in the PDF/Word report (a longer list continues in the next table)
REPORT_MAX = 1500                        # rows in the report; every row is always in Excel
_entries = {}                            # extraction id -> {"id", "owner", "name", "kind", "summary", "data", "built", "at"}
_asks = {}                               # question id -> {"owner", "files", "skipped", "at"}: waiting for "O&M manual or logbook?"
KINDS = {"om_manual": "O&M manual", "logbook": "Logbook"}

EXTRACT_RE = re.compile(r"\bextract(?:ion|ing)?\b|\bpull\s+(?:out\s+)?(?:the\s+)?(?:key\s+)?(?:data|details)\b|"
                        r"\b(?:spare\s+parts?|maintenance)\s+(?:list|registry|register|schedule)s?\b", re.I)
IDP_DOC_RE = re.compile(r"\bextract\s+(?:the\s+)?details\b|\bmanuals?\b|\bo\s*&\s*m\b|\blog\s*-?\s*books?\b|\bhistory\s+cards?\b|"
                        r"\bspare\s+parts?\b|\bmaintenance\b|\btroubleshoot\w*\b|\bequipment\b|\bpart\s+numbers?\b|\bregistr(?:y|ies)\b", re.I)
NOT_IDP_RE = re.compile(r"\b(?:zip|archive|audio|text\s+only|images?|pictures?|photos?)\b", re.I)
LOGBOOK_RE = re.compile(r"\blog\s*-?\s*books?\b|\bhistory\s+cards?\b|\bfield\s+history\b", re.I)
PAGES_RE = re.compile(r"\bpages?\s+(\d{1,5})\s*(?:-|–|to|through|until)\s*(\d{1,5})\b", re.I)
OM_RE = re.compile(r"\bo\s*&\s*m\b|\bmanuals?\b|\bspare\s+parts?\b|\btroubleshoot\w*\b", re.I)
READABLE = (".pdf", ".docx")

COLUMNS = {
    "maintenance": [("equipment_title", "Equipment", 26), ("subsystem_component", "Subsystem / component", 24),
                    ("maintenance_routine", "Interval", 14), ("checks_instructions", "Checks / instructions", 60)],
    "logbook": [("date", "Date", 14), ("equipment_title", "Equipment", 24), ("subsystem_component", "Subsystem / component", 22),
                ("maintenance_work_description", "Work done", 50), ("parts_renewed", "Parts renewed", 28),
                ("attended_by", "Attended by", 20), ("remarks", "Remarks", 30)],
    "spare_parts": [("item_no", "Item", 8), ("part_name", "Part name", 34), ("part_number_code", "Part number", 20),
                    ("drawing_model_no", "Drawing / model", 16), ("oem_standard_body", "OEM / standard", 16),
                    ("part_categorization", "Category", 16), ("quantity", "Qty", 10),
                    ("recommended_stock_qty", "Recommended stock", 12), ("subsystem_location", "Location", 20),
                    ("equipment_title", "Equipment", 22), ("frequency_of_use", "Frequency of use", 16),
                    ("warranty_period", "Warranty", 14)],
    "troubleshooting": [("equipment_title", "Equipment", 24), ("subsystem_component", "Subsystem / component", 22),
                        ("problem", "Problem", 40), ("root_cause_solution", "Cause and solution", 60)],
}
TAIL = [("page", "Page", 7), ("confidence", "Confidence", 11), ("status", "Status", 15)]
SHEETS = {"maintenance": "Maintenance", "logbook": "Logbook", "spare_parts": "Spare parts", "troubleshooting": "Troubleshooting"}


def _wanted(activity):
    """(files, readable, kind) when this turn asks the IDP to extract from attached files, else None. kind is None when
    the request doesn't say whether they are O&M manuals or logbooks (then VIRA asks)."""
    text = (getattr(activity, "text", None) or "").strip()
    if not text or not EXTRACT_RE.search(text) or not IDP_DOC_RE.search(text) or NOT_IDP_RE.search(text):
        return None
    files = [a for a in (getattr(activity, "attachments", None) or []) if getattr(a, "content_type", "") == FILE_DOWNLOAD_INFO]
    if not files:
        return None
    readable = [a for a in files if str(getattr(a, "name", "") or "").lower().endswith(READABLE)]
    kind = "logbook" if LOGBOOK_RE.search(text) else "om_manual" if OM_RE.search(text) else None
    return files, readable, kind, _pages(text)


def _pages(text) -> dict:
    """{"page_start", "page_end"} from "pages 5-20" / "pages 5 to 20" in the request, else {}."""
    m = PAGES_RE.search(text or "")
    if not m:
        return {}
    a, b = int(m.group(1)), int(m.group(2))
    return {"page_start": a, "page_end": b} if 1 <= a <= b else {}


def _options(value) -> dict:
    """Page range and model from the choice card (all optional): {"page_start", "page_end", "model"}."""
    def number(key):
        try:
            return int(float(str(value.get(key) or "").strip() or 0))
        except ValueError:
            return 0
    out, a, b = {}, number("page_start"), number("page_end")
    if a >= 1 and (not b or b >= a):
        out["page_start"] = a
    if b >= 1 and (not a or b >= a):
        out["page_end"] = b
    model = str(value.get("model") or "").strip()
    if model:
        out["model"] = model[:100]
    return out


async def handle_idp_activity(context, get_user_email) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    if isinstance(value, dict) and value.get("action") == CREATE_ACTION:
        return await _handle_create(context, value, get_user_email)
    if isinstance(value, dict) and value.get("action") == KIND_ACTION:
        return await _handle_kind(context, value)
    if isinstance(value, dict) and value.get("action") == REVIEW_ACTION:
        return await _handle_review(context, value)
    if _wants_reviews(activity):
        return await _show_reviews(context)
    found = _wanted(activity)
    if not found:
        return False
    files, readable, kind, opts = found
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "IDP extraction"):
        return True                                          # the "no access" card, with Request access
    if not _is_personal_chat(activity):
        await context.send_activity("I can only extract details from documents in a 1:1 chat with VIRA.")
        return True
    if not readable:
        await context.send_activity("I can extract details from **PDF** and **Word (.docx)** files: O&M manuals and logbooks. "
                                    "Please attach one of those.")
        return True
    if len(readable) > MAX_FILES:
        await context.send_activity(f"Please send up to **{MAX_FILES} documents** at a time; you sent {len(readable)}.")
        return True
    user = _sender(activity)
    skipped = [getattr(a, "name", "file") for a in files if a not in readable]
    if kind is None:                                         # not said: ask once for all the files
        _purge_asks()
        ask = base64.urlsafe_b64encode(os.urandom(12)).decode()
        _asks[ask] = {"owner": str(user["object_id"] or ""), "files": readable, "skipped": skipped, "at": time.time()}
        models = await _models(str(user["object_id"] or ""))
        await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
            Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_kind_card(ask, readable, models, opts))]))
        return True
    await background.run(context, lambda chat: _extract_all(chat, readable, kind, user, skipped, opts), "IDP extraction")
    return True


def _sender(activity):
    sender = getattr(activity, "from_property", None)
    return {"object_id": getattr(sender, "aad_object_id", None) or getattr(sender, "id", None), "name": getattr(sender, "name", None)}


def _purge_asks():
    for key in [k for k, a in _asks.items() if time.time() - a["at"] > ASK_SECONDS]:
        _asks.pop(key, None)


async def _models(owner) -> tuple:
    """(models the person's IDP account may use, their preferred one); ([], None) when the IDP can't say."""
    try:
        import idp_client
        account = await idp_client.me(owner=owner)
        return list(account.get("allowed_models") or []), account.get("preferred_model")
    except Exception:
        return [], None


def _kind_card(ask, files, models=([], None), opts=None) -> dict:
    opts = opts or {}
    allowed, preferred = models
    more = [{"type": "ColumnSet", "spacing": "Medium", "columns": [
                {"type": "Column", "width": "stretch", "items": [{"type": "Input.Number", "id": "page_start", "label": "From page",
                                                                  "placeholder": "1", "min": 1, "value": opts.get("page_start")}]},
                {"type": "Column", "width": "stretch", "items": [{"type": "Input.Number", "id": "page_end", "label": "To page",
                                                                  "placeholder": "Last", "min": 1, "value": opts.get("page_end")}]}]},
            {"type": "TextBlock", "text": "Leave the pages empty to read the whole document.", "isSubtle": True, "size": "Small",
             "wrap": True, "spacing": "Small"}]
    for item in more[0]["columns"]:
        if item["items"][0]["value"] is None:
            item["items"][0].pop("value")
    if len(allowed) > 1:
        more.append({"type": "Input.ChoiceSet", "id": "model", "label": "AI model", "style": "compact",
                     "value": preferred if preferred in allowed else allowed[0],
                     "choices": [{"title": m, "value": m} for m in allowed]})
    many = len(files) > 1
    names = ", ".join(str(getattr(a, "name", "") or "file") for a in files)
    return {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
        "body": [
            {"type": "TextBlock", "text": "Are these O&M manuals or logbooks?" if many else "Is this an O&M manual or a logbook?",
             "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "TextBlock", "text": names, "isSubtle": True, "wrap": True, "spacing": "Small"},
            {"type": "FactSet", "facts": [{"title": "O&M manual", "value": "Maintenance, spare parts and troubleshooting"},
                                          {"title": "Logbook", "value": "Dated maintenance entries"}]},
            *more,
        ],
        "actions": [{"type": "Action.Submit", "title": title, "data": {"action": KIND_ACTION, "ask": ask, "kind": kind}}
                    for kind, title in KINDS.items()],
    }


async def _handle_kind(context, value) -> bool:
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "IDP extraction"):
        return True
    user = _sender(context.activity)
    _purge_asks()
    ask = _asks.get(str(value.get("ask") or ""))
    kind = value.get("kind")
    if not ask or ask["owner"] != str(user["object_id"] or "") or kind not in KINDS:
        await context.send_activity("That choice has expired. Please attach the file again and choose **VIRA IDP**.")
        return True
    _asks.pop(str(value.get("ask")), None)                  # one press starts it once
    files, skipped, opts = ask["files"], ask["skipped"], _options(value)
    await background.run(context, lambda chat: _extract_all(chat, files, kind, user, skipped, opts), "IDP extraction")
    return True


# ---------------------------------------------------------------- talking to VIRA's IDP MCP server

class _Idp:
    def __init__(self, http, owner):
        import idp_mcp
        import plugins_module
        import webchat_module
        self.mcp = plugins_module._Mcp(http, f"{webchat_module.INTERNAL}{idp_mcp.PATH}",
                                       {"Authorization": f"Bearer {idp_mcp.internal_key()}", "X-IDP-User": owner})

    async def call(self, tool, args):
        result = await self.mcp.request("tools/call", {"name": tool, "arguments": args})
        data = result.get("structuredContent") or {}
        if result.get("isError"):
            raise _Failed(data.get("error") or "The IDP tool failed.", data.get("status"))
        return data


class _Failed(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


async def _start(idp, name, content, kind, opts=None):
    args = {"document_type": kind, "filename": name, **(opts or {})}
    if len(content) <= INLINE_BYTES:
        args["file_base64"] = base64.b64encode(content).decode()
    else:                                                   # large: straight to the IDP's storage, then start
        upload = await idp.call("create_upload", {"filename": name, "size": len(content)})
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1800)) as http:
            async with http.put(upload["upload_url"], data=content, headers={"Content-Type": upload["content_type"]}) as resp:
                if resp.status >= 300:
                    raise _Failed(f"The file couldn't be uploaded for the IDP (HTTP {resp.status}).")
        args["upload_key"] = upload["upload_key"]
    return await idp.call("start_extraction", args)


async def _rows(idp, run_id, registry):
    rows, offset = [], 0
    while True:
        page = await idp.call("get_extraction_rows", {"run_id": run_id, "registry": registry, "offset": offset, "limit": PAGE})
        rows += page.get("rows") or []
        if not page.get("more"):
            return rows
        offset += PAGE


# ---------------------------------------------------------------- the work

async def _extract_all(chat, files, kind, user, skipped, opts=None):
    if skipped:
        await chat.send_activity(f"I skipped {', '.join(skipped)}: the IDP reads PDF and Word (.docx) files only.")
    for attachment in files:
        await _extract_one(chat, attachment, kind, user, opts)


def _when(secs):
    secs = int(secs)
    return f"{secs} s" if secs < 60 else f"{secs // 60} min {secs % 60:02d} s"


class _WebProgress:
    """VIRA Web: the progress on VIRA's own "working" card (held up while this runs, background.run), with an overall
    percentage, instead of a second progress card in the chat. Same calls as compare_module._Progress."""
    STEPS = ("Sending it to the IDP", "Reading the document", "Collecting the results")
    SPAN = ((0, 5), (5, 95), (95, 99))                     # each step's share of the overall percentage

    def __init__(self, chat, name):
        self.chat, self.name, self.index, self.last = chat, (name if len(name) <= 40 else name[:37] + "..."), 0, None

    async def _say(self, pct):
        text = f"{self.STEPS[self.index]}: {self.name} · {max(0, min(99, int(pct)))}%"
        if text != self.last:
            self.last = text
            try:
                await self.chat.send_activity(Activity(type=ActivityTypes.typing, text=text))
            except Exception:
                pass

    async def start(self, note=None):
        await self._say(self.SPAN[0][0])

    async def step(self, index, note=None):
        self.index = index
        await self._say(self.SPAN[index][0])

    async def _show(self, note=None, fraction=None):
        lo, hi = self.SPAN[self.index]
        await self._say(lo + (hi - lo) * (fraction or 0))

    async def finish(self, ok=True, title=None):
        pass                                               # the card goes when the work ends; the results follow in the chat


async def _extract_one(chat, attachment, kind, user, opts=None):
    from compare_module import _Progress
    name = getattr(attachment, "name", None) or "document.pdf"
    label = "logbook" if kind == "logbook" else "O&M manual"
    if getattr(chat.activity, "channel_id", None) == "webchat":
        progress = _WebProgress(chat, name)
    else:                                                  # Teams: a progress card in the chat
        progress = _Progress(chat, f"Extracting details from {name}", ["Sending it to the IDP", "Reading the document",
                                                                       "Collecting the results"],
                             subtitle=f"As an {label}" if kind != "logbook" else "As a logbook",
                             done_text="Extraction finished",
                             lines={0: ["Sending the document to the IDP..."], 1: ["The IDP is reading the pages..."],
                                    2: ["Collecting the rows..."]})
    await progress.start(note="Long manuals take a while (about 6-15 seconds a page). You can keep chatting; I'll post the "
                              "results here.")
    try:
        _, content = await _download(attachment, MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            raise _Failed("The file is larger than the IDP's 100 MB limit.")
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as http:
            idp = _Idp(http, str(user["object_id"] or ""))
            await idp.mcp.start()
            job = await _start(idp, name, content, kind, opts)
            await progress.step(1, note="Queued at the IDP" + (f" (position {job['position']})" if job.get("position") else "")
                                + ". You can keep chatting.")
            status = await _wait(idp, job["job_id"], progress)
            await progress.step(2)
            summary = status["summary"]
            registries = ("maintenance",) if kind == "logbook" else ("maintenance", "spare_parts", "troubleshooting")
            data = {r: await _rows(idp, summary["run_id"], r) for r in registries}
        await progress.finish()
    except _Failed as ex:
        await progress.finish(ok=False)
        await chat.send_activity(f"I couldn't extract details from **{name}**: {ex}")
        return
    except Exception as ex:
        print(f"[IDP] {name}: {type(ex).__name__}: {ex}")
        await progress.finish(ok=False)
        await chat.send_activity(f"Sorry, I couldn't extract details from **{name}** this time. Please try again.")
        return
    _purge()
    entry = {"id": summary["run_id"], "owner": str(user["object_id"] or ""), "name": name, "kind": kind, "summary": summary,
             "data": data, "built": {}, "at": time.time()}
    _entries[entry["id"]] = entry
    await chat.send_activity(_summary_text(name, kind, summary, data))
    web = getattr(chat.activity, "channel_id", None) == "webchat"
    await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_choices_card(entry, web))]))


async def _wait(idp, job_id, progress):
    started, misses, last = time.time(), 0, None
    while time.time() - started < MAX_HOURS * 3600:
        await asyncio.sleep(POLL_SECONDS)
        try:
            status = await idp.call("get_extraction_status", {"job_id": job_id})
            misses = 0
        except _Failed as ex:
            if ex.status in (404, 401, 403):
                raise
            misses += 1
            if misses >= 12:                                 # about a minute of failed checks in a row
                raise _Failed("the IDP stopped answering. Please try again later.")
            continue
        if status.get("status") == "done":
            return status
        if status.get("status") == "error":
            raise _Failed(status.get("error") or "the IDP couldn't read it.")
        fraction = max(0.0, min(1.0, float(status.get("progress") or 0)))
        note = f"{(status.get('message') or 'Working').rstrip('.…')}: {round(fraction * 100)}% after {_when(time.time() - started)}"
        if note != last:
            last = note
            if isinstance(progress, _WebProgress):
                await progress._show(fraction=fraction)
            else:
                await progress._show(note=note)
    raise _Failed(f"it took longer than {MAX_HOURS} hours.")


def _summary_text(name, kind, summary, data):
    pages = summary.get("pages_processed") or summary.get("pages_total")
    if kind == "logbook":
        found = f"**{len(data['maintenance'])} logbook entries**"
    else:
        found = (f"**{len(data['maintenance'])} maintenance checks**, **{len(data.get('spare_parts') or [])} spare parts** and "
                 f"**{len(data.get('troubleshooting') or [])} troubleshooting items**")
    lines = [f"✅ From **{name}**" + (f" ({pages} page{'s' if pages != 1 else ''})" if pages else "") + f": {found}."]
    extra = [f"Equipment maker: {summary['oem_manufacturer']}" if summary.get("oem_manufacturer") else "",
             f"Quality score: {summary['overall_score']:.0f}/100" if isinstance(summary.get("overall_score"), (int, float)) else ""]
    if any(extra):
        lines.append(" · ".join(e for e in extra if e))
    for warning in (summary.get("warnings") or [])[:3]:
        lines.append(f"⚠️ {warning}")
    first = "logbook" if kind == "logbook" else "maintenance"
    rows = data["maintenance"][:PREVIEW_ROWS]
    if rows:
        cols = COLUMNS[first][:4]
        lines.append("")
        lines.append("| " + " | ".join(h for _, h, _ in cols) + " |")
        lines.append("|" + "---|" * len(cols))
        for row in rows:
            lines.append("| " + " | ".join(_cell(row.get(k))[:80] for k, _, _ in cols) + " |")
        more = len(data["maintenance"]) - len(rows)
        if more > 0:
            lines.append(f"\n…and {more} more. Choose a file below to get every row.")
    lines.append("\nThese rows are AI output and start as **Pending Review**: please have an engineer check them before use.")
    return "\n".join(lines)


def _cell(value):
    text = "" if value is None else str(value)
    return text.replace("|", "/").replace("\n", " ").strip()


def _excel(name, kind, summary, data) -> bytes:
    import xlsxwriter
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False})
    head = book.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#6D28D9", "border": 1, "text_wrap": True, "valign": "top"})
    wrap = book.add_format({"text_wrap": True, "valign": "top", "border": 1, "border_color": "#E5E7EB"})
    low = book.add_format({"text_wrap": True, "valign": "top", "border": 1, "border_color": "#E5E7EB", "bg_color": "#FEF3C7"})
    title = book.add_format({"bold": True, "font_size": 14})
    muted = book.add_format({"font_color": "#6B7280", "text_wrap": True})

    info = book.add_worksheet("Summary")
    info.set_column(0, 0, 26)
    info.set_column(1, 1, 70)
    info.write_string(0, 0, "Extracted details", title)
    facts = [("Document", name), ("Read as", "Logbook" if kind == "logbook" else "O&M manual"),
             ("Pages read", str(summary.get("pages_processed") or "")), ("Equipment maker", summary.get("oem_manufacturer") or ""),
             ("Quality score", str(summary.get("overall_score") or "")), ("IDP run ID", summary.get("run_id") or ""),
             ("Extracted", time.strftime("%Y-%m-%d %H:%M"))]
    facts += [(SHEETS["logbook" if (kind == "logbook" and r == "maintenance") else r] + " rows", str(len(rows))) for r, rows in data.items()]
    for i, (k, v) in enumerate(facts, start=2):
        info.write_string(i, 0, k)
        info.write_string(i, 1, str(v))
    row = len(facts) + 3
    info.write_string(row, 0, "Please note", book.add_format({"bold": True}))
    info.write_string(row, 1, "These rows are AI output from the Vira IDP and start as Pending Review. Have an engineer check "
                              "them before use. Rows with low confidence (under 0.7) are highlighted.", muted)
    for i, warning in enumerate(summary.get("warnings") or []):
        info.write_string(row + 1 + i, 1, f"Warning: {warning}", muted)

    for registry, rows in data.items():
        key = "logbook" if (kind == "logbook" and registry == "maintenance") else registry
        cols = COLUMNS[key] + TAIL
        sheet = book.add_worksheet(SHEETS[key])
        for c, (_, header, width) in enumerate(cols):
            sheet.set_column(c, c, width)
            sheet.write_string(0, c, header, head)
        for r, item in enumerate(rows, start=1):
            try:
                weak = float(item.get("confidence")) < 0.7
            except (TypeError, ValueError):
                weak = False
            for c, (field, _, _) in enumerate(cols):
                value = item.get(field)
                if field == "confidence" and isinstance(value, (int, float)):
                    sheet.write_number(r, c, round(float(value), 2), low if weak else wrap)
                elif field == "page" and isinstance(value, int):
                    sheet.write_number(r, c, value, low if weak else wrap)
                else:
                    sheet.write_string(r, c, _cell(value), low if weak else wrap)   # never a formula
        sheet.freeze_panes(1, 0)
        sheet.autofilter(0, 0, max(len(rows), 1), len(cols) - 1)
    book.close()
    return out.getvalue()


# ---------------------------------------------------------------- the files people choose (the card after an extraction)

def _purge():
    for key in [k for k, e in _entries.items() if time.time() - e["at"] > CARD_SECONDS]:
        _entries.pop(key, None)


def _choices_card(entry, web=True) -> dict:
    """One format at a time; Preview opens it here, Download saves it. Teams (no previewer): Download only."""
    data = {"action": CREATE_ACTION, "eid": entry["id"], "name": entry["name"], "kind": entry["kind"]}
    actions = [{"type": "Action.Submit", "title": "Preview", "data": {**data, "mode": "preview", "quiet": True}},
               {"type": "Action.Submit", "title": "Download", "style": "positive", "data": {**data, "mode": "download", "quiet": True}}] \
        if web else [{"type": "Action.Submit", "title": "Download", "style": "positive", "data": {**data, "mode": "download"}}]
    import idp_reviews
    if idp_reviews.enabled() and entry.get("id"):           # the owner sends it to their approver from here
        actions.append({"type": "Action.Submit", "title": "Submit for sign-off",
                        "data": {"action": REVIEW_ACTION, "op": "submit", "run_id": entry["id"]}})
    return {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
        "body": [
            {"type": "TextBlock", "text": "Get the results", "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "TextBlock", "text": "Pick a format, then preview or download it." if web else "Pick a format, then download it.",
             "isSubtle": True, "wrap": True, "spacing": "Small"},
            {"type": "Input.ChoiceSet", "id": "fmt", "style": "expanded", "isMultiSelect": False, "value": "xlsx",
             "choices": [{"title": t, "value": k} for k, t in OUTPUTS.items()]},
        ],
        "actions": actions,
    }


async def _handle_create(context, value, get_user_email) -> bool:
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "IDP extraction files"):
        return True
    fmt = str(value.get("fmt") or "xlsx")
    fmt = fmt if fmt in OUTPUTS else "xlsx"
    mode = "preview" if value.get("mode") == "preview" else "download"
    activity = context.activity
    sender = getattr(activity, "from_property", None)
    user = {"object_id": getattr(sender, "aad_object_id", None) or getattr(sender, "id", None), "name": getattr(sender, "name", None),
            "email": await get_user_email(context, []), "conversation_id": getattr(getattr(activity, "conversation", None), "id", None)}
    _purge()
    eid = str(value.get("eid") or "")
    entry = _entries.get(eid)
    if entry and entry["owner"] != str(user["object_id"] or ""):
        entry = None
    kind = value.get("kind") if value.get("kind") in ("om_manual", "logbook") else "om_manual"
    name = str(value.get("name") or "document")[:200]
    await background.run(context, lambda chat: _produce(chat, entry, eid, name, kind, fmt, mode, user), "IDP extraction files")
    return True


async def _again(eid, name, kind, owner):
    """An extraction no longer kept here (older than CARD_SECONDS, or VIRA restarted): its rows again from the IDP."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as http:
        idp = _Idp(http, owner)
        await idp.mcp.start()
        registries = ("maintenance",) if kind == "logbook" else ("maintenance", "spare_parts", "troubleshooting")
        data = {r: await _rows(idp, eid, r) for r in registries}
    summary = {"run_id": eid, "pages_processed": None, "warnings": []}
    entry = {"id": eid, "owner": owner, "name": name, "kind": kind, "summary": summary, "data": data, "built": {}, "at": time.time()}
    _entries[eid] = entry
    return entry


def _build(entry, fmt, user) -> bytes:
    built = entry["built"]
    if fmt not in built:
        if fmt == "xlsx":
            built[fmt] = _excel(entry["name"], entry["kind"], entry["summary"], entry["data"])
        else:
            import doc_module
            files, warnings = doc_module.build_files(_report_plan(entry), [], {}, [{"name": entry["name"]}], [fmt],
                                                     user={"name": user.get("name"), "email": user.get("email")})
            if warnings:
                print(f"[IDP] Report warnings: {warnings}")
            built[fmt] = files[fmt]
    return built[fmt]


def _out_name(entry, fmt):
    base = re.sub(r"\.(pdf|docx)$", "", entry["name"], flags=re.I)
    base = re.sub(r'[\\/:*?"<>|]+', " ", base).strip()[:80] or "document"
    return f"{base} - extracted details.{fmt}"


def _saved(entry, fmt, user, content):
    """The file in My documents (made once per format; made again only if the person deleted it)."""
    import webchat_module as wc
    from compare_module import _save_to_my_documents
    saved = entry.setdefault("saved", {})
    token = saved.get(fmt)
    if not token or not (wc.FILES / "downloads" / token / "meta.json").exists():
        token = saved[fmt] = _save_to_my_documents(user["object_id"], _out_name(entry, fmt), content)
    return token


async def _produce(chat, entry, eid, name, kind, fmt, mode, user):
    """What the person pressed on the card: preview or download one format."""
    owner = str(user["object_id"] or "")
    if entry is None:
        try:
            entry = await _again(eid, name, kind, owner)
        except Exception as ex:
            print(f"[IDP] Reading extraction {eid} again failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("That extraction is no longer available. Please attach the document and extract it again.")
            return
    entry["at"] = time.time()
    from compare_module import _flipbook_owner, _submit
    import doc_module
    from config import bot_storage
    web = getattr(chat.activity, "channel_id", None) == "webchat"
    flip = fmt == "fb"
    file_fmt = "pdf" if flip else fmt                     # a flipbook is made from the PDF report
    labels = {"xlsx": "Excel", "pdf": "PDF", "docx": "Word"}
    try:
        content = await asyncio.to_thread(_build, entry, file_fmt, user)
    except Exception as ex:
        print(f"[IDP] Making {file_fmt} failed: {type(ex).__name__}: {ex}")
        await chat.send_activity(f"I couldn't make the {'flipbook' if flip else labels[fmt] + ' file'}. Please try again.")
        return
    if flip and (mode == "download" or not web):          # Download on a flipbook: a flipbook link to open and share
        await _submit(chat, _out_name(entry, "pdf"), content, _flipbook_owner(chat, user))
        return
    if web:                                               # the page opens the preview or starts the download itself
        token = await asyncio.to_thread(_saved, entry, file_fmt, user, content)
        action = {"viraOpen": f"/preview/{token}" + ("?flipbook=1" if flip else "")} if mode == "preview" \
            else {"viraDownload": f"/api/web/download/{token}"}
        await chat.send_activity(Activity(type=ActivityTypes.message, channel_data=action))
        return
    file_name = _out_name(entry, fmt)                     # Teams: saved to OneDrive when the person presses Allow
    doc_id = await asyncio.to_thread(doc_module._save, bot_storage._get_connection, user,
                                     f"VIRA IDP: {entry['name']}", [{"name": entry["name"]}],
                                     {"title": file_name, "sections": []}, fmt, [], file_name, content, None)
    await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[Attachment(content_type=FILE_CONSENT_CARD, name=file_name, content={
        "description": f"Extracted details ({labels[fmt]}): {entry['name'][:100]}", "sizeInBytes": len(content),
        "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}})]))


def _table(heading, cols, rows, intro=None):
    """Report sections for one list: a table of up to REPORT_ROWS rows each (continued in the next section)."""
    header = [h for _, h, _ in cols]
    out = []
    for start in range(0, len(rows), REPORT_ROWS):
        part = rows[start:start + REPORT_ROWS]
        out.append({"heading": heading if not start else f"{heading} (continued)",
                    "paragraphs": [{"text": intro}] if intro and not start else [], "points": None,
                    "visual": {"type": "summary_table", "header": header,
                               "rows": [[_cell(r.get(k))[:400] or "—" for k, _, _ in cols] for r in part]}})
    return out


def _report_plan(entry) -> dict:
    kind, data, summary = entry["kind"], entry["data"], entry["summary"]
    maintenance = data.get("maintenance") or []
    spares, trouble = data.get("spare_parts") or [], data.get("troubleshooting") or []
    total = len(maintenance) + len(spares) + len(trouble)
    cards = ([{"value": str(len(maintenance)), "label": "Logbook entries"}] if kind == "logbook" else
             [{"value": str(len(maintenance)), "label": "Maintenance checks"}, {"value": str(len(spares)), "label": "Spare parts"},
              {"value": str(len(trouble)), "label": "Troubleshooting items"}])
    if isinstance(summary.get("overall_score"), (int, float)):
        cards.append({"value": f"{summary['overall_score']:.0f}", "label": "Quality score"})
    facts = [f"Document: {entry['name']}", "Read as: " + ("logbook" if kind == "logbook" else "O&M manual")]
    if summary.get("pages_processed"):
        facts.append(f"Pages read: {summary['pages_processed']}")
    if summary.get("oem_manufacturer"):
        facts.append(f"Equipment maker: {summary['oem_manufacturer']}")
    sections = [{"heading": "Summary", "paragraphs": [{"text": ". ".join(f.rstrip(".") for f in facts) + "."}], "points": None,
                 "visual": {"type": "kpis", "cards": cards[:4]}}]
    budget = REPORT_MAX
    if kind == "logbook":
        rows = sorted(maintenance, key=lambda r: str(r.get("date") or ""))[:budget]
        sections += _table("Logbook entries", [c for c in COLUMNS["logbook"] if c[0] != "subsystem_component"] + [TAIL[0]], rows)
    else:
        groups = {}
        for row in maintenance:
            groups.setdefault(_cell(row.get("maintenance_routine")) or "NA", []).append(row)
        cols = [c for c in COLUMNS["maintenance"] if c[0] != "maintenance_routine"] + [TAIL[0]]
        for interval, rows in groups.items():
            rows = rows[:max(0, budget)]
            budget -= len(rows)
            if rows:
                title = "Maintenance: no interval given" if interval == "NA" else f"Maintenance: {interval}"
                sections += _table(title, cols, rows)
        if spares and budget > 0:
            spare_cols = [c for c in COLUMNS["spare_parts"] if c[0] in ("part_name", "part_number_code", "quantity",
                                                                       "recommended_stock_qty", "oem_standard_body",
                                                                       "part_categorization")] + [TAIL[0]]
            sections += _table("Spare parts", spare_cols, spares[:budget])
            budget -= len(spares)
        if trouble and budget > 0:
            trouble_cols = [c for c in COLUMNS["troubleshooting"] if c[0] != "equipment_title"] + [TAIL[0]]
            sections += _table("Troubleshooting", trouble_cols, trouble[:budget])
    notes = ["These rows are AI output from the Vira IDP and start as Pending Review. Have an engineer check them before use."]
    if total > REPORT_MAX:
        notes.append(f"This report shows the first {REPORT_MAX} of {total} rows; the Excel file has every row.")
    notes += [f"Warning from the IDP: {w}" for w in (summary.get("warnings") or [])[:5]]
    sections.append({"heading": "Before you use these results", "paragraphs": [{"text": n} for n in notes], "points": None})
    return {"title": f"Extracted details: {re.sub(r'[.](pdf|docx)$', '', entry['name'], flags=re.I)}",
            "subtitle": "Logbook entries read by the Vira IDP" if kind == "logbook" else
                        "Maintenance checks, spare parts and troubleshooting read by the Vira IDP",
            "subject": "Extraction", "sections": sections}


# ---------------------------------------------------------------- review and sign-off in the chat (idp_reviews.py)

def _wants_reviews(activity) -> bool:
    import idp_reviews
    text = (getattr(activity, "text", None) or "").strip()
    if not text or len(text) > 200 or getattr(activity, "attachments", None) and _wanted(activity):
        return False
    return idp_reviews.enabled() and bool(REVIEWS_RE.search(text))


def _page_link(run_id=None) -> str:
    import web_auth
    return f"{web_auth.public_url()}/idp-reviews" + (f"#{run_id}" if run_id else "")


def _who(email) -> str:
    name = str(email or "").split("@")[0].replace(".", " ").replace("_", " ").strip()
    return name.title() if name else "someone"


def _reviews_card(q: dict) -> dict:
    """What waits for this person's sign-off (a few, with buttons), and where their own documents stand."""
    waiting, mine = q.get("waiting") or [], q.get("mine") or []
    body = [{"type": "TextBlock", "text": "VIRA IDP approvals", "weight": "Bolder", "size": "Medium", "wrap": True}]
    if not waiting and not mine:
        body.append({"type": "TextBlock", "text": "Nothing is waiting for your sign-off, and you have no extractions in review.",
                     "isSubtle": True, "wrap": True})
    if waiting:
        body.append({"type": "TextBlock", "text": f"Waiting for your sign-off: {len(waiting)}", "weight": "Bolder", "spacing": "Medium", "wrap": True})
    for d in waiting[:5]:
        run = d["run_id"]
        data = {"action": REVIEW_ACTION, "run_id": run}
        body.append({"type": "Container", "separator": True, "spacing": "Medium", "items": [
            {"type": "TextBlock", "text": str(d.get("title") or d.get("filename") or "Document"), "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": f"{d.get('status')} · from {_who(d.get('submitted_by'))} · {d.get('rows', 0)} rows",
             "isSubtle": True, "spacing": "None", "wrap": True},
            {"type": "ActionSet", "actions": [
                {"type": "Action.ShowCard", "title": "Approve", "card": {"type": "AdaptiveCard", "body": [
                    {"type": "TextBlock", "text": "Approve the document? Every row not rejected is approved with it.", "wrap": True}],
                    "actions": [{"type": "Action.Submit", "title": "Approve", "style": "positive", "data": {**data, "op": "approve"}}]}},
                {"type": "Action.ShowCard", "title": "Send back or reject", "card": {"type": "AdaptiveCard", "body": [
                    {"type": "Input.Text", "id": "notes", "isMultiline": True, "maxLength": 2000, "label": "Why?",
                     "placeholder": "What needs to change, or why it's rejected", "isRequired": True,
                     "errorMessage": "Please say why."}],
                    "actions": [{"type": "Action.Submit", "title": "Send back for revision", "data": {**data, "op": "revise"}},
                                {"type": "Action.Submit", "title": "Reject", "style": "destructive", "data": {**data, "op": "reject"}}]}},
                {"type": "Action.OpenUrl", "title": "Review rows", "url": _page_link(run)}]}]})
    if len(waiting) > 5:
        body.append({"type": "TextBlock", "text": f"And {len(waiting) - 5} more on the VIRA IDP page.", "isSubtle": True, "wrap": True})
    if mine:
        body.append({"type": "TextBlock", "text": "Your documents", "weight": "Bolder", "spacing": "Large", "wrap": True})
        body.append({"type": "FactSet", "facts": [{"title": str(d.get("title") or d.get("filename") or "Document")[:60],
                                                   "value": str(d.get("status") or "")} for d in mine[:8]]})
        for d in [d for d in mine[:8] if d.get("status") in ("Pending Review", "In Review", "Needs Revision", "Draft")][:3]:
            body.append({"type": "ActionSet", "actions": [{"type": "Action.Submit", "title": f"Submit {str(d.get('title') or d.get('filename'))[:40]} for sign-off",
                                                           "data": {"action": REVIEW_ACTION, "op": "submit", "run_id": d["run_id"]}}]})
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5", "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": "Open VIRA IDP", "url": _page_link()}]}


async def _review_gate(context):
    """The person's object id when they may review here, else None (and they've been told why)."""
    import access_module
    import idp_reviews
    if not await access_module.allowed_in_turn(context, MODULE, "VIRA IDP"):
        return None
    if not idp_reviews.enabled():
        await context.send_activity("Review and sign-off from VIRA isn't switched on yet. Please use the IDP's own site for now.")
        return None
    return str(_sender(context.activity)["object_id"] or "").lower() or None


async def _show_reviews(context) -> bool:
    import idp_reviews
    oid = await _review_gate(context)
    if not oid:
        return True
    try:
        q = await idp_reviews.queue(oid)
    except Exception as ex:
        await context.send_activity(_review_error(ex))
        return True
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_reviews_card(q))]))
    return True


def _review_error(ex) -> str:
    import idp_client
    if isinstance(ex, idp_client.IdpError):
        return f"The IDP didn't accept that: {ex}"
    print(f"[IDP reviews] {type(ex).__name__}: {ex}")
    return "Sorry, I couldn't reach the IDP just now. Please try again in a moment."


async def _handle_review(context, value) -> bool:
    import idp_reviews
    oid = await _review_gate(context)
    if not oid:
        return True
    op, run = str(value.get("op") or ""), str(value.get("run_id") or "")[:100]
    if op not in ("submit", "approve", "revise", "reject") or not run:
        await context.send_activity("That button has expired. Ask me for your IDP approvals again.")
        return True
    try:
        if op == "submit":
            x = await idp_reviews.submit(oid, run)
            who = f" {_who(x['assigned_approver'])}" if x.get("assigned_approver") else ""
            text = (f"Submitted for sign-off. Your approver{who} has been emailed." if x.get("notified")
                    else "Submitted for sign-off.") + f" You can follow it on [VIRA IDP]({_page_link(run)})."
        else:
            x = await idp_reviews.decide(oid, run, op, str(value.get("notes") or ""))
            text = {"approve": "Approved. Every row that wasn't rejected is approved too.",
                    "revise": "Sent back for revision. The owner is notified with your notes.",
                    "reject": "Rejected. The owner is notified with your notes."}[op]
    except Exception as ex:
        await context.send_activity(_review_error(ex))
        return True
    await context.send_activity(text)
    return True
