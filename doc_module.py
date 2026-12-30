import asyncio
import chatlog_crypto                              # requests are stored encrypted (AES-128)
import base64
import hashlib
import json
import re
import time
from urllib.parse import urlparse

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import doc_render
import knowledge_memory
import ppt_module as pm
from ld_module import FILE_CONSENT_CARD, FILE_INFO_CARD, _is_personal_chat
from bounded_cache import BoundedDict

MAX_SECTIONS = 20
COMPLEX_SCRIPT = re.compile("[\u0590-\u08FF\u0900-\u0DFF\u0E00-\u0FFF\u1000-\u137F\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]")
CACHE_SECONDS = 3 * 3600
FOLLOW_UP_SECONDS = 1800
FORMAT_LABELS = {"docx": "Word document", "pdf": "PDF"}

DOC_WORDS = r"(word\s+document|word\s+doc|word\s+file|word|docx|doc|document|pdf|pdf\s+file|pdf\s+document)"
CREATE_RE = re.compile(r"\b(create|make|generate|build|prepare|produce|draft|write|give\s+me|send\s+me)\b\s+"
                       r"(?:(?!(?:for|about|on|before|after|during|at|with|to|of|from|in|using|into)\b)[\w-]+\s+){0,5}?"
                       + DOC_WORDS + r"\b", re.I)
CONVERT_RE = re.compile(r"\b(convert|turn|export|save|change|make|put|give|send)\b.{0,60}?\b(to|into|as|in)\s+(an?\s+)?"
                        r"(word|docx|pdf)\b", re.I)
TARGET_RE = re.compile(r"\b(?:to|into|as|in|an?)\s+(word|docx|pdf)\b|\b(word|docx|pdf)\s+(?:document|doc|file|version|format|copy)\b",
                       re.I)
SOURCE_RE = re.compile(r"\b(?:from|of|using|with)\s+(?:(?:the|this|that|my|attached|uploaded|above)\s+)*(?:word|docx|pdf)\b"
                       r"(?:\s+(?:document|doc|file))?|\bin\s+(?:the|this|that|my|attached|uploaded)\s+(?:word|docx|pdf)\b"
                       r"(?:\s+(?:document|doc|file))?", re.I)
BLOCK_RE = re.compile(r"\b(ticket|incident|password|install|installation|not\s+working|error|issue|problem|access|printer"
                      r"|scanner|licen[cs]e|reader|viewer)\b", re.I)
CHANGE_WORDS_RE = re.compile(r"\b(section|paragraph|heading|chart|graph|table|add|remove|delete|shorter|longer|rewrite|update)\b",
                             re.I)
BOTH_RE = re.compile(r"\b(word|docx)\b\s*(and|&|\+|plus)\s*(an?\s+)?pdf\b|\bpdf\b\s*(and|&|\+|plus)\s*(an?\s+)?(word|docx)\b"
                     r"|\bboth\s+formats?\b", re.I)
DOC_REF_RE = re.compile(r"\b(document|doc|docx|word|pdf|report|section\s*\d+|sections?|heading|paragraphs?|page|chapter|summary)\b",
                        re.I)
NEW_DOC_RE = re.compile(r"\b(new|another|separate|fresh|second|different)\s+(word\s+)?(document|doc|docx|pdf|report|file)\b", re.I)
QUESTION_RE = re.compile(r"\s*(how|what|why|where|when|which|can you explain)\b", re.I)

DOC_PLAN_PROMPT = ("""You write a clear, well-structured business document (report, summary, brief, procedure, memo, minutes)
the way an experienced analyst would, built strictly from the user's files or message. Return ONE JSON object:
{
 "title": "<document title, max 80 characters>",
 "subject": "<subject area for the page header, 1-3 words, e.g. HR Policy, Operations, Finance, Drilling>",
 "subtitle": "<optional one line under the title, or null>",
 "message_to_user": "<only if part of the request could not be done from the sources: say what and why; otherwise null>",
 "needs_from_user": ["<a value the user still has to give, with its unit>"],
 "sections": [
  {
   "heading": "<clear section heading, max 80 characters>",
   "paragraphs": [{"text": "<3-6 sentences of clear, detailed explanation>",
                   "evidence": ["<exact quote(s) copied from the sources, 4-30 words each, covering every fact in the text>"]}],
   "points": null | {"style": "bullets | numbers | ticks",
                     "items": [{"text": "<one specific point, max 40 words>", "highlight": <true for the 1-2 most critical>,
                                "evidence": ["<exact quote(s) from the sources>"]}]},
   "visual": null
""" + pm.VISUAL_SCHEMA.rstrip("\n") + """,
   "caption": "<one line under the visual saying what it shows, or null>"
  }
 ]
}
STRUCTURE
- Follow the user's request: type of document, audience, focus, length, and any sections or order they name.
- Without instructions, write as many sections as the information needs (usually 6-14): start with "Summary" (2
  paragraphs and 4-8 key points covering the most important facts), then one section per topic organised by theme (not
  file by file), each with 1-4 paragraphs and, where there are lists, steps or items, "points"; finish with conclusions,
  recommendations or next steps ONLY if the sources state them.
- Explain clearly and in detail, in full sentences: what, where, when, how much, who, and why it matters when the sources
  say so. Use paragraphs for explanation and "points" for lists of items, steps, findings or actions. Names, numbers,
  dates and units exactly as in the sources.
- WORKBOOKS WITH SEVERAL SHEETS (listed under "SHEETS"): cover every sheet that has data, unless the user asks otherwise.
- When several items share the same attributes, put them in one summary_table instead of repeating them in text.
- Wherever the rules below say "slide", read "section". Every section must have at least one paragraph or point.
""" + pm.DETAIL_RULES + pm.FAITHFULNESS_RULES + """VISUALS
- Follow WHEN TO ADD A VISUAL below. Never repeat the same visual.
""" + pm.CHART_RULES + pm.CALCULATION_RULES)

DOC_REVISE_PROMPT = """Here is the current document plan (JSON) and the user's change request. Return the COMPLETE updated plan as
one JSON object in the same format. Change only what the user asks; keep everything else exactly the same.
When the user names a section by number, it is the "section_number" in the current plan (the first section is 1). Do not
include "section_number" in your answer.
MISSING DATA: "needs_from_user" lists values the user still has to give. When the change request gives one, add the
calculation that needed it (in the section it belongs to, or a new section right after it), with the value exactly as
given, and remove that line from "needs_from_user".
ADDING VISUALS: when the user asks for a graph, chart, KPI cards, timeline, table or picture in a section, put it in
exactly that section. A section holds one visual: if it has none, set its "visual" and keep its text; if it already has
one and the user says replace, change, convert or instead, replace it; otherwise keep it and add a NEW section directly
after it with a heading, a short paragraph and the new visual. If the user names a topic instead of a number, use the
section about that topic; if none fits, add a new section after the most related one. Data the user gives in the change
request may be used exactly as written. If the data for a requested visual or text is not in the sources or the request,
do not make it up: leave the document as it is and say what is needed in message_to_user.
All the same rules apply, especially FAITHFULNESS."""

_cache = BoundedDict(100)
_tables_ready = False


def wanted_formats(text, default=None):
    text = SOURCE_RE.sub(" ", text or "")
    if BOTH_RE.search(text):
        return ["docx", "pdf"]
    targets = [(m.group(1) or m.group(2)).lower() for m in TARGET_RE.finditer(text)]
    match = CREATE_RE.search(text)
    if match:
        word = match.group(2).lower()
        if "pdf" in word:
            targets.insert(0, "pdf")
        elif "word" in word or "docx" in word or word == "doc":
            targets.insert(0, "docx")
    if targets:
        return ["pdf"] if targets[0] == "pdf" else ["docx"]
    return default or ["docx"]


def _to_slides(plan):
    slides = []
    for section in (plan.get("sections") or [])[:MAX_SECTIONS]:
        if not isinstance(section, dict):
            continue
        points = section.get("points") if isinstance(section.get("points"), dict) else None
        par = {"heading": None, "style": "paragraph", "items": [p for p in section.get("paragraphs") or [] if isinstance(p, dict)]}
        pts = {"heading": None, "style": (points or {}).get("style") or "bullets",
               "items": [p for p in (points or {}).get("items") or [] if isinstance(p, dict)]}
        slides.append({"title": section.get("heading") or "", "sections": [par, pts], "visual": section.get("visual"),
                       "caption": section.get("caption"), "_par": par, "_pts": pts})
    return {"title": plan.get("title"), "subtitle": plan.get("subtitle"), "needs_from_user": list(plan.get("needs_from_user") or []),
            "slides": slides}


def _from_slides(plan, temp):
    sections = []
    for slide in temp["slides"]:
        section = {"heading": slide.get("title") or "", "paragraphs": slide["_par"]["items"],
                   "points": {"style": slide["_pts"]["style"], "items": slide["_pts"]["items"]} if slide["_pts"]["items"] else None,
                   "visual": slide.get("visual"), "caption": slide.get("caption")}
        for key in ("_calc", "_image", "_warnings"):
            if key in slide:
                section[key] = slide[key]
        sections.append(section)
    plan["sections"] = sections
    plan["needs_from_user"] = temp.get("needs_from_user") or []
    return plan


async def make_doc_plan(request, sources, tables, gemini_key, previous_plan=None, pictures=None):
    table_text, figures = pm.describe_tables(tables)
    sheets = pm._sheet_list(sources)
    context = (f"USER REQUEST:\n{request or '(no instructions: write a clear summary document)'}\n\n"
               + (f"SHEETS (cover every one):\n{sheets}\n\n" if sheets else "")
               + f"TABLES (for charts and tables):\n{table_text or '(none)'}\n\n"
               f"Calculated figures above may be quoted.\n\nSOURCES:\n{pm._source_block(sources)}")
    parts = [{"text": DOC_PLAN_PROMPT}]
    if previous_plan:
        public = {**{k: v for k, v in previous_plan.items() if not k.startswith("_")},
                  "sections": [{"section_number": n, **{k: v for k, v in s.items() if not k.startswith("_") and k != "section_number"}}
                               for n, s in enumerate(previous_plan["sections"], 1)]}
        parts += [{"text": DOC_REVISE_PROMPT}, {"text": "CURRENT PLAN:\n" + json.dumps(public)}]
    parts.append({"text": context})
    for name, data in list((pictures or {}).items())[:pm.MAX_PICTURES]:
        parts += [{"text": f"UPLOADED PICTURE: {name}"},
                  {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(pm._thumbnail(data)).decode()}}]
    if pictures:
        parts.append({"text": "UPLOADED PICTURES (use with visual type \"picture\"): " + "; ".join(pictures)})
    raw = await pm._gemini(parts, gemini_key, json_out=True)
    plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    if not isinstance(plan, dict) or not isinstance(plan.get("sections"), list) or not plan["sections"]:
        raise ValueError("The document plan was empty")
    for section in plan["sections"]:
        if isinstance(section, dict):
            section.pop("section_number", None)
    return plan, figures


def verify_doc(plan, sources, tables, figures, pictures):
    temp = _to_slides(plan)
    warnings = pm.verify_plan(temp, sources, tables, figures, pictures, unit="Section", offset=0)
    plan["title"], plan["subtitle"] = temp.get("title"), temp.get("subtitle")
    _from_slides(plan, temp)
    return warnings


async def make_doc_images(plan, gemini_key, conversation_id):
    temp = {"slides": [{"title": s.get("heading"), "sections": [{}] if s.get("paragraphs") else [], "visual": s.get("visual"),
                        "_src": s} for s in plan["sections"]]}
    warnings = await pm.make_images(temp, gemini_key, conversation_id)
    for slide in temp["slides"]:
        slide["_src"]["visual"] = slide.get("visual")
        if "_image" in slide:
            slide["_src"]["_image"] = slide["_image"]
    return warnings


def _cell(value, header=False):
    number = pm._number(value)
    if not header and number is not None and re.fullmatch(r"-?[\d,]*\.?\d+", str(value).strip()):
        return pm._fmt(number), True
    return str(value), False


def _resolve(section, tables, pictures):
    visual = section.get("visual") or {}
    kind = visual.get("type")
    caption = section.get("caption")
    if kind in ("chart", "summary_chart", "calculation"):
        note = ""
        if kind == "chart":
            cats, series, label, total = pm.chart_data(tables, visual)
            title = visual.get("title") or label
            note = f"Top {len(cats)} of {total}" if total > len(cats) else ""
        elif kind == "summary_chart":
            cats = [str(c) for c in visual["categories"]][:12]
            series = [(str(s.get("name") or visual.get("title") or "Value"), [pm._number(v) for v in s["values"]][:len(cats)])
                      for s in visual["series"][:pm.MAX_SERIES]]
            title = visual.get("title") or ""
        else:
            result = section.get("_calc") or pm.run_calculation(visual)
            cats, series, title = result["labels"], result["series"], visual.get("title") or ""
            note = pm._calc_note(visual, result, section.get("_calc_label"))
        chart = visual.get("chart") or ("line" if kind == "calculation" and len(series) > 1 else
                                        "area" if kind == "calculation" else "column")
        if COMPLEX_SCRIPT.search(" ".join([str(title)] + [str(c) for c in cats] + [str(n) for n, _ in series])):
            rows = [[str(c)] + ["" if v is None else pm._fmt(v) for v in (vals[i] for _, vals in series)] for i, c in enumerate(cats)]
            return {"kind": "table", "header": [""] + [str(n) for n, _ in series], "rows": rows,
                    "numeric": [False] + [True] * len(series), "title": title, "note": note, "caption": caption}
        return {"kind": "chart", "png": doc_render.chart_png(chart, cats, series, title), "note": note, "caption": caption}
    if kind in ("table", "summary_table"):
        if kind == "table":
            header, rows, total = pm.table_rows(tables, {**visual, "top": min(int(visual.get("top") or 40), 60)}, most=60)
            note = f"Showing {len(rows)} of {total} rows" if total > len(rows) else ""
        else:
            header = [str(h) for h in visual.get("header") or []][:8]
            rows = [[str(c) for c in (list(r) + [""] * len(header))[:len(header)]] for r in visual.get("rows") or []][:60]
            note = ""
        if not header or not rows:
            return None
        cells = [[_cell(v) for v in r] for r in rows]
        numeric = [all(row[i][1] or not row[i][0] for row in cells) for i in range(len(header))]
        return {"kind": "table", "header": header, "rows": [[v for v, _ in r] for r in cells], "numeric": numeric,
                "title": visual.get("title") or "", "note": note, "caption": caption}
    if kind == "kpis" and visual.get("cards"):
        return {"kind": "kpis", "cards": visual["cards"][:4], "caption": caption}
    if kind == "flow" and len(visual.get("steps") or []) >= 2:
        steps = visual["steps"][:6]
        if COMPLEX_SCRIPT.search(" ".join(f"{s.get('label') or ''} {s.get('text') or ''}" for s in steps)):
            return {"kind": "table", "header": ["#", "", ""], "numeric": [False, False, False], "title": "", "note": "",
                    "rows": [[str(i), str(s.get("label") or ""), str(s.get("text") or "")] for i, s in enumerate(steps, 1)],
                    "caption": caption}
        return {"kind": "chart", "png": doc_render.flow_png(visual.get("style") or "process", steps), "caption": caption}
    if kind == "image" and section.get("_image"):
        return {"kind": "image", "png": section["_image"], "caption": caption}
    if kind == "picture" and visual.get("file") in pictures:
        return {"kind": "image", "png": pictures[visual["file"]], "caption": visual.get("caption") or caption}
    return None


def next_version(previous):
    try:
        major, minor = str((previous or {}).get("version") or "").split(".")
        return f"{int(major)}.{int(minor) + 1}"
    except ValueError:
        return "1.0"


def build_files(plan, tables, pictures, sources, formats, user=None, version="1.0", labels=None):
    chapters, warnings = [], []
    for number, section in enumerate(plan["sections"], 1):
        rendered = None
        if section.get("visual"):
            try:
                rendered = _resolve(section, tables, pictures)
            except Exception as ex:
                print(f"[DOC] Visual skipped: {type(ex).__name__}: {ex}")
                warnings.append(f"Section {number}: the chart/table couldn't be built ({ex}).")
        chapters.append({"number": number, "heading": section.get("heading") or "",
                         "paragraphs": [str(p.get("text") or "").strip() for p in section.get("paragraphs") or [] if p.get("text")],
                         "points": section.get("points"), "visual": rendered})
    issued = str((user or {}).get("name") or (user or {}).get("email") or "").strip()
    doc = {"title": plan.get("title") or "Document", "subtitle": plan.get("subtitle"),
           "date": (labels or {}).get("date") or doc_render.today(),
           "generated_by": (f"{labels['generated_by']} {issued}".strip() if labels and labels.get("generated_by") else pm.generated_by(user)),
           "issued_by": issued, "version": version, "labels": labels or {}, "rtl": bool((labels or {}).get("rtl")),
           "subject": str(plan.get("subject") or "Document").strip()[:30],
           "chapters": chapters, "sources": [s["name"] for s in sources if s["name"] not in ("your message", "your request")]
           + (["your message"] if any(s["name"] == "your message" for s in sources) else [])}
    files, pages = {}, {}
    pdf = doc_render.build_pdf(doc, pages)
    doc["toc_pages"] = pages
    for fmt in formats:
        files[fmt] = pdf if fmt == "pdf" else doc_render.build_docx(doc)
    return files, warnings


def _ensure_tables(connect):
    global _tables_ready
    if _tables_ready:
        return
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='DocFiles' AND xtype='U')
            CREATE TABLE DocFiles (
                DocId INT IDENTITY(1,1) PRIMARY KEY,
                CreatedAt DATETIME2 DEFAULT GETDATE(),
                UserEmail NVARCHAR(320) NULL,
                UserObjectId NVARCHAR(64) NULL,
                ConversationId NVARCHAR(400) NULL,
                Request NVARCHAR(MAX) NULL,
                SourcesJson NVARCHAR(MAX) NULL,
                PlanJson NVARCHAR(MAX) NULL,
                Format NVARCHAR(10) NULL,
                SectionCount INT NULL,
                WarningsJson NVARCHAR(MAX) NULL,
                FileName NVARCHAR(400) NULL,
                Content VARBINARY(MAX) NULL,
                RevisionOf INT NULL,
                ExportedAt DATETIME2 NULL
            )""")
    _tables_ready = True


def _clean_plan(plan):
    return {**{k: v for k, v in plan.items() if not k.startswith("_")},
            "sections": [{k: v for k, v in s.items() if not k.startswith("_")} for s in plan["sections"]]}


def _save(connect, user, request, sources, plan, fmt, warnings, file_name, content, revision_of):
    _ensure_tables(connect)
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            INSERT INTO DocFiles (UserEmail, UserObjectId, ConversationId, Request, SourcesJson, PlanJson, Format, SectionCount,
                                  WarningsJson, FileName, Content, RevisionOf)
            OUTPUT INSERTED.DocId VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (user["email"], user["object_id"], user["conversation_id"],
                            chatlog_crypto.encrypt((request or "")[:4000], "Request", "DocFiles"),
                            json.dumps([{k: s.get(k) for k in ("name", "size", "sha256")} for s in sources]),
                            json.dumps(_clean_plan(plan)), fmt, len(plan["sections"]), json.dumps(warnings), file_name[:400],
                            content, revision_of))
            return int(cursor.fetchone()[0])


def _load(connect, doc_id, object_id):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT FileName, Content, Format FROM DocFiles WHERE DocId = ? AND UserObjectId = ?", (doc_id, object_id))
            row = cursor.fetchone()
    return (row[0], bytes(row[1]), row[2]) if row else None


def _mark_exported(connect, doc_id):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE DocFiles SET ExportedAt = GETDATE() WHERE DocId = ?", (doc_id,))


def _file_name(plan, fmt):
    base = re.sub(r"[^A-Za-z0-9 _-]+", "", plan.get("title") or "Document").strip()[:60] or "Document"
    return f"{base}.{fmt}"


def _enough_text(text):
    words = len(re.findall(r"\w+", text or ""))
    return words >= 25 or (words >= 12 and len(pm._numbers_in(text)) >= 2)


async def handle_doc_activity(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    chosen = await pm.take_choice(context, "doc")
    if chosen is False:
        return True
    if chosen:
        mode, payload = chosen
        cached = _cache.get(conversation_id)
        if mode == "update" and cached is None:
            await context.send_activity("I no longer have your last document (it expired or VIRA was restarted), so I'll "
                                        "create a new one.")
            mode = "new"
        user = await _doc_user(context, get_user_email, conversation_id)
        if user is None:
            return True
        return await _doc_start(context, mode, payload["text"], payload["files"], cached, None, False, user, connect, gemini_key)
    text = (getattr(activity, "text", None) or "").strip()
    if not text:
        return False
    files = pm._attachments(activity)
    cached = _cache.get(conversation_id)
    if cached and time.time() - cached["at"] > CACHE_SECONDS:
        _cache.pop(conversation_id, None)
        cached = None
    targeted = SOURCE_RE.sub(" ", text)
    converting = bool(CONVERT_RE.search(targeted))
    if pm.CREATE_RE.search(text) and not converting:
        return False
    head = " ".join(re.split(r"[:\n]", text, maxsplit=1)[0].split()[:12])
    ppt_cached = pm._cache.get(conversation_id)
    if ppt_cached and time.time() - ppt_cached["at"] > pm.CACHE_SECONDS:
        ppt_cached = None
    ppt_newer = bool(ppt_cached) and (not cached or ppt_cached["at"] > cached["at"])
    explicit = bool(CREATE_RE.search(targeted)) and not converting and not BLOCK_RE.search(head)
    asks_doc = bool(CREATE_RE.search(targeted) or converting) and not BLOCK_RE.search(head)
    words = len(re.findall(r"\w+", text))
    last_reply = knowledge_memory.recall(conversation_id, getattr(getattr(activity, "from_property", None), "aad_object_id", None))
    last_newer = knowledge_memory.newer_than(last_reply, max(cached["at"] if cached else 0, ppt_cached["at"] if ppt_cached else 0))
    recent = bool(cached) and time.time() - cached["at"] < FOLLOW_UP_SECONDS and not last_newer
    change = False
    if cached and not files and not ppt_newer and not NEW_DOC_RE.search(text):
        refers = bool(DOC_REF_RE.search(text)) and bool(pm.REVISE_RE.search(text))
        visual_follow = recent and bool(pm.FOLLOW_UP_RE.search(text)) and not QUESTION_RE.match(text)
        answers = recent and bool(cached["plan"].get("needs_from_user") or cached["plan"].get("message_to_user")) \
            and bool(pm._numbers_in(text))
        change = refers or visual_follow or answers
    format_only = bool(cached) and not files and not ppt_newer and not last_newer \
        and bool(converting or TARGET_RE.search(targeted)) and words <= 12 and not pm.FOLLOW_UP_RE.search(text) and not CHANGE_WORDS_RE.search(text) and not BLOCK_RE.search(head)
    if not (asks_doc or change or format_only):
        return False
    if format_only:
        mode = "format"
    elif explicit and cached is not None and not ppt_newer:
        mode = "new" if NEW_DOC_RE.search(text) else "update" if pm.UPDATE_RE.search(text) else "ask"
        owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
        knowledge = knowledge_memory.recall(conversation_id, owner)
        if mode == "ask" and not files and knowledge_memory.newer_than(knowledge, cached["at"]) \
                and knowledge_memory.is_short_request(text):
            mode = "new"
    elif change and not (asks_doc and files):
        mode = "update"
    else:
        mode = "new"
    user = await _doc_user(context, get_user_email, conversation_id)
    if user is None:
        return True
    if mode == "ask":
        await pm.ask_new_or_update(context, "doc", "document", cached["plan"].get("title"), {"text": text, "files": files})
        return True
    return await _doc_start(context, mode, text, files, cached, ppt_cached, ppt_newer, user, connect, gemini_key)


async def _doc_user(context, get_user_email, conversation_id):
    activity = context.activity
    sender = getattr(activity, "from_property", None)
    object_id = getattr(sender, "aad_object_id", None)
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("Word and PDF documents can only be created in a 1:1 chat with VIRA.")
        return None
    return {"email": await get_user_email(context, []), "object_id": object_id, "name": getattr(sender, "name", None),
            "conversation_id": conversation_id}


async def _doc_start(context, mode, text, files, cached, ppt_cached, ppt_newer, user, connect, gemini_key):
    if mode == "format":
        formats = wanted_formats(text, cached["formats"])
        await background.run(context, lambda chat: _rebuild(chat, text, cached, user, connect, formats), "Document")
        return True
    if mode == "update" and cached is not None:
        formats = wanted_formats(text, cached["formats"]) if TARGET_RE.search(SOURCE_RE.sub(" ", text)) else cached["formats"]
        await background.run(context, lambda chat: _revise(chat, text, cached, user, connect, gemini_key, formats), "Document change")
        return True
    formats = wanted_formats(text)
    pm.remember_request(context.activity, "doc", text, files)
    if files:
        await background.run(context, lambda chat: _create_from_files(chat, text, files, user, connect, gemini_key, formats),
                             "Document")
        return True
    if _enough_text(text):
        source = [{"name": "your message", "text": text, "size": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}]
        await background.run(context, lambda chat: _create(chat, text, source, [], {}, user, connect, gemini_key, formats),
                             "Document")
        return True
    reuse = ppt_cached if ppt_newer else (cached or ppt_cached)
    knowledge = knowledge_memory.recall(user["conversation_id"], user["object_id"])
    topic = pm.topic_of(text)
    if topic and not pm.refers_back(text):   # a new topic: an earlier answer, deck or document is not its content
        knowledge = reuse = None
    if knowledge and (not reuse or knowledge["at"] > reuse["at"]):
        label = " and ".join(FORMAT_LABELS[f] for f in formats)

        async def from_knowledge(chat):
            await background.status(chat, f"Creating your {label} from {knowledge_memory.label(knowledge)}. This can take a minute or two.")
            return await _plan_build_send(chat, text, knowledge_memory.as_sources(knowledge), [], {}, user, connect, gemini_key,
                                          formats, None, announced=True)
        await background.run(context, from_knowledge, "Document")
        return True
    if reuse:
        await background.run(context, lambda chat: _create(chat, text, reuse["sources"], reuse["tables"], reuse.get("pictures") or {},
                                                          user, connect, gemini_key, formats), "Document")
        return True
    label = " and ".join(FORMAT_LABELS[f] for f in formats)
    if topic:
        async def from_draft(chat):
            await chat.send_activity(pm.DRAFT_NOTE)
            await background.status(chat, f"Writing the content and creating your {label}. This can take a minute or two.")
            draft = await pm.general_draft(text, "document", gemini_key)
            if draft is None:
                await chat.send_activity("I couldn't write a draft on that topic just now. Please try again, or send me the "
                                         "content to use.")
                return True
            return await _plan_build_send(chat, text, [draft], [], {}, user, connect, gemini_key, formats, None, announced=True)
        await background.run(context, from_draft, "Document draft")
        return True
    pm.remember_request(context.activity, "doc_pending", text)     # a topic sent next gets a first draft (ppt_module.handle_pending)
    await context.send_activity(f"What should the {label} be about? Tell me the topic (e.g. *\"a Word document about our "
                                "visitor policy\"*) and I'll write a first draft, or upload the file(s) in this chat with your "
                                "instructions in the same message, or type the information in your message. I can read "
                                "Excel, CSV, Word, PowerPoint, PDF and text files (up to 3), plus up to 5 PNG/JPG pictures.")
    return True


async def _create_from_files(context, request, files, user, connect, gemini_key, formats):
    label = " and ".join(FORMAT_LABELS[f] for f in formats)
    read = await pm.read_uploads(context, files, gemini_key, None, f"Creating your {label}. This can take a minute or two.",
                                 "document")
    if read is None:
        return True
    sources, tables, pictures = read
    return await _plan_build_send(context, request, sources, tables, pictures, user, connect, gemini_key, formats, None,
                                  announced=True)


async def _create(context, request, sources, tables, pictures, user, connect, gemini_key, formats):
    return await _plan_build_send(context, request, sources, tables, pictures, user, connect, gemini_key, formats, None)


async def _revise(context, request, cached, user, connect, gemini_key, formats):
    sources = list(cached["sources"])
    knowledge = knowledge_memory.recall(user["conversation_id"], user["object_id"])
    if knowledge_memory.newer_than(knowledge, cached["at"]) and knowledge_memory.REFERS_RE.search(request or ""):
        names = {s["name"] for s in sources}
        sources += [s for s in knowledge_memory.as_sources(knowledge) if s["name"] not in names]
    if pm._numbers_in(request) or len(re.findall(r"\w+", request or "")) >= 25:
        sources.append({"name": "your message", "text": request, "size": len(request),
                        "sha256": hashlib.sha256(request.encode()).hexdigest()})
    await background.status(context, "Updating your document.")
    return await _plan_build_send(context, request, sources, cached["tables"], cached.get("pictures") or {}, user, connect,
                                  gemini_key, formats, cached, announced=True)


async def _plan_build_send(context, request, sources, tables, pictures, user, connect, gemini_key, formats, previous,
                           announced=False):
    label = " and ".join(FORMAT_LABELS[f] for f in formats)
    if not announced:
        await background.status(context, f"Creating your {label}. This can take a minute or two.")
    try:
        plan, figures = await make_doc_plan(request, sources, tables, gemini_key, previous["plan"] if previous else None, pictures)
        stated = sources + ([{"name": "your request", "text": request}] if request else [])
        warnings = verify_doc(plan, stated, tables, figures, pictures)
        warnings += await make_doc_images(plan, gemini_key, user["conversation_id"])
        version = next_version(previous) if previous else "1.0"
        import translate_module
        labels = await translate_module.labels_for(translate_module.requested_language(request), gemini_key)
        for section in plan["sections"]:
            if labels and (section.get("visual") or {}).get("type") == "calculation":
                section["_calc_label"] = labels.get("calculated")
        files, build_warnings = await asyncio.to_thread(build_files, plan, tables, pictures, sources, formats, user, version, labels)
        warnings += build_warnings
    except Exception as ex:
        print(f"[DOC] Building failed: {type(ex).__name__}: {ex}")
        await context.send_activity(f"I couldn't create the {label} this time. Please try again, or simplify the request.")
        return True
    return await _save_and_send(context, request, sources, tables, pictures, plan, files, warnings, user, connect, previous,
                                version=version)


async def _rebuild(context, request, cached, user, connect, formats):
    label = " and ".join(FORMAT_LABELS[f] for f in formats)
    await background.status(context, f"Creating the {label} version.")
    try:
        files, warnings = await asyncio.to_thread(build_files, cached["plan"], cached["tables"], cached.get("pictures") or {},
                                                  cached["sources"], formats, user, cached.get("version") or "1.0")
    except Exception as ex:
        print(f"[DOC] Rebuild failed: {type(ex).__name__}: {ex}")
        await context.send_activity(f"I couldn't create the {label} this time. Please try again.")
        return True
    return await _save_and_send(context, request, cached["sources"], cached["tables"], cached.get("pictures") or {},
                                cached["plan"], files, warnings, user, connect, cached, same_content=True,
                                version=cached.get("version") or "1.0")


async def _save_and_send(context, request, sources, tables, pictures, plan, files, warnings, user, connect, previous,
                         same_content=False, version="1.0", summary=None):
    saved = {}
    try:
        for fmt, content in files.items():
            name = _file_name(plan, fmt)
            saved[fmt] = (await asyncio.to_thread(_save, connect, user, request, sources, plan, fmt, warnings, name, content,
                                                  (previous or {}).get("doc_ids", {}).get(fmt)), name, content)
    except Exception as ex:
        print(f"[DOC] Saving failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't save the document record, so I stopped. Please try again or contact IT.")
        return True
    formats = list(files)
    _cache[user["conversation_id"]] = {"sources": sources, "tables": tables, "pictures": pictures, "plan": plan, "request": request,
                                       "doc_ids": {f: saved[f][0] for f in saved}, "formats": formats, "version": version,
                                       "at": time.time()}
    label = " and ".join(FORMAT_LABELS[f] for f in formats)
    charts = sum(1 for s in plan["sections"] if s.get("visual"))
    if summary is not None:
        pass
    elif same_content:
        summary = f"Here is the {label} version of your document, with the same content."
    else:
        summary = (f"Your {label} {'is' if len(formats) == 1 else 'are'} ready: **{len(plan['sections'])} sections**"
                   + (f" with {charts} visual{'s' if charts != 1 else ''}" if charts else "") + ". "
                   "Everything in it is taken from your file(s) or message.")
        if any((s.get("visual") or {}).get("type") == "calculation" for s in plan["sections"]):
            summary += " Calculated charts are worked out by VIRA only from the values you gave, which are printed under each chart."
        if plan.get("message_to_user"):
            summary += f"\n\n{str(plan['message_to_user'])[:600]}"
        needs = pm._needs_message(plan)
        if needs:
            summary += "\n\n" + needs
        if warnings:
            summary += "\n\nPlease note:\n" + "\n".join(f"- {w}" for w in warnings[:8])
        summary += ("\n\nTo change it, just tell me, e.g. *\"add a chart to section 3\"*, *\"make section 2 shorter\"* or "
                    "*\"give me this as a PDF\"*.")
    await context.send_activity(summary)
    for fmt, (doc_id, name, content) in saved.items():
        card = Attachment(content_type=FILE_CONSENT_CARD, name=name, content={
            "description": f"{FORMAT_LABELS[fmt]}: {(plan.get('title') or '')[:100]}", "sizeInBytes": len(content),
            "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}})
        await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    import validation_module          # checks the file after it is sent (VIRA web)
    for _, name, content in saved.values():
        await validation_module.check_created(context, name, content, sources, tables, plan, request)
    return True


async def handle_doc_invoke(context, connect) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    doc_id = (value.get("context") or {}).get("doc_file") if isinstance(value, dict) else None
    if getattr(activity, "name", None) != "fileConsent/invoke" or not doc_id:
        return False
    if value.get("action") != "accept":
        await context.send_activity("Okay, I didn't save the document.")
        return True
    object_id = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("Documents can only be created in a 1:1 chat with VIRA.")
        return True
    upload = value.get("uploadInfo") or {}

    async def work(chat):
        try:
            from ld_module import trusted_file_url   # SharePoint (Teams) or VIRA's own web app (its Download button)
            if not trusted_file_url(upload.get("uploadUrl")):
                raise ValueError("Unexpected upload location")
            found = await asyncio.to_thread(_load, connect, int(doc_id), object_id)
            if not found:
                await chat.send_activity("I couldn't find that document among yours.")
                return
            _, content, fmt = found
            import file_unlock                       # made from a password-protected file: same password
            content, ok = await file_unlock.protect_upload(upload.get("name"), content, context)
            if not ok:
                await chat.send_activity(file_unlock.not_sent(upload.get("name")))
                return
            headers = {"Content-Length": str(len(content)), "Content-Range": f"bytes 0-{len(content) - 1}/{len(content)}"}
            async with aiohttp.ClientSession() as session:
                async with session.put(upload["uploadUrl"], data=content, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=120)) as resp:
                    if resp.status not in (200, 201):
                        raise ValueError(f"Upload failed with HTTP {resp.status}")
            await asyncio.to_thread(_mark_exported, connect, int(doc_id))
        except Exception as ex:
            print(f"[DOC] Upload failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("I couldn't save the document to your OneDrive. Please try again or contact IT.")
            return
        card = Attachment(content_type=FILE_INFO_CARD, name=upload.get("name"), content_url=upload.get("contentUrl"),
                          content={"uniqueId": upload.get("uniqueId"), "fileType": upload.get("fileType") or fmt or "docx"})
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))

    await background.run(context, work, "Document upload")
    return True
