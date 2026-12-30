import asyncio
import hashlib
import io
import json
import re

from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import doc_render
import knowledge_memory
import vira_data
import ppt_module as pm
from ld_module import FILE_CONSENT_CARD, _is_personal_chat

EXCEL_WORDS = r"(excel|xlsx|xls|spreadsheet|workbook)"
EXCEL_ROWS = 1_048_576 - 5    # Excel's row limit, less the title, date, gap and header rows above a table
EXCEL_RE = re.compile(r"\b(give|make|create|convert|export|send|put|turn|generate|build|prepare|need|want|save|download|get)\b"
                      r".{0,60}?\b" + EXCEL_WORDS + r"\b|\b(?:as|in|into|to)\s+(?:an?\s+)?" + EXCEL_WORDS + r"\b", re.I)
SOURCE_RE = re.compile(r"\b(?:from|of|using|with|in)\s+(?:(?:the|this|that|my|attached|uploaded|above)\s+)+"
                       + EXCEL_WORDS + r"\b(?:\s+(?:file|sheet))?", re.I)
BLOCK_RE = re.compile(r"\b(not\s+working|error|crash\w*|licen[cs]e|install\w*|ticket|issue|problem|slow|open(?:ing)?|formula)\b",
                      re.I)
QUESTION_RE = re.compile(r"\s*(how|what|why|where|when|which|can you explain|do you)\b", re.I)
CHART_TYPES = {"column": ("column", None), "clustered_column": ("column", None), "bar": ("bar", None), "clustered_bar": ("bar", None),
               "stacked_column": ("column", "stacked"), "stacked_bar": ("bar", "stacked"), "line": ("line", None),
               "area": ("area", None), "pie": ("pie", None), "doughnut": ("doughnut", None), "donut": ("doughnut", None)}

STRUCTURE_PROMPT = ("""Turn the sources (the user's message and/or VIRA's last answer) into spreadsheet tables. Return ONE JSON
object:
{
 "title": "<workbook title, max 60 characters>",
 "sheets": [{"name": "<sheet name, max 28 characters>", "header": ["<column>", ...],
             "rows": [["<cell value copied exactly from the sources>", ...]],
             "chart": null | {"type": "column | bar | line | pie | area | stacked_column", "category_column": 0,
                              "value_columns": [1, ...], "title": "<chart title>"}}],
 "message_to_user": "<one sentence: what the workbook contains, or what is missing>"
}
- Put every item, figure, date and attribute from the sources into rows; one row per item, one column per attribute.
- Copy every value exactly as written in the sources; numbers as plain numbers without units in the cell (put the unit in
  the column name). Leave a cell empty if the sources don't give it. Never invent, estimate or calculate values.
- Add a chart only if the user asks for one or the data is clearly numeric by category or over time.
- If the sources hold no information that fits rows and columns, return "sheets": [] and say so in message_to_user.
""" + pm.FAITHFULNESS_RULES)


def _wants_excel(text):
    text = text or ""
    if QUESTION_RE.match(text) or BLOCK_RE.search(" ".join(text.split()[:14])):
        return False
    cleaned = SOURCE_RE.sub(" ", pm.request_part(text))
    if not EXCEL_RE.search(cleaned):
        return False
    import doc_module
    other = pm.CREATE_RE.search(cleaned) or doc_module.CREATE_RE.search(doc_module.SOURCE_RE.sub(" ", cleaned))
    if not other:
        return True
    excel_word = re.search(r"\b" + EXCEL_WORDS + r"\b", cleaned, re.I)
    if excel_word.start() < other.end() and not re.match(r"\s*$", cleaned[excel_word.end():other.end()]):
        return True
    return bool(re.search(r"\b(and|also|plus|along\s+with|as\s+well\s+as)\s+(?:an?\s+|the\s+|in\s+)?" + EXCEL_WORDS + r"\b",
                          cleaned[other.start():], re.I))


def _sheet_name(name, used):
    base = re.sub(r"[\[\]:*?/\\]", " ", str(name or "Sheet")).strip()[:28] or "Sheet"
    candidate, n = base, 2
    while candidate.lower() in used:
        candidate = f"{base[:25]} {n}"
        n += 1
    used.add(candidate.lower())
    return candidate


def _value(v):
    if v is None:
        return ""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    text = str(v).strip()
    n = pm._number(text)
    if n is not None and re.fullmatch(r"-?[\d,]*\.?\d+%?", text):
        return n / 100 if text.endswith("%") else n
    return text


def _plan_tables(plan, kind, tables):
    contents, sheets = [], []
    items = plan.get("slides" if kind == "ppt" else "sections") or []
    for number, item in enumerate(items, 2 if kind == "ppt" else 1):
        title = item.get("title") or item.get("heading") or ""
        for section in item.get("sections") or []:
            for point in section.get("items") or []:
                contents.append([number, title, "Point", point.get("text") or ""])
        for paragraph in item.get("paragraphs") or []:
            contents.append([number, title, "Paragraph", paragraph.get("text") or ""])
        for point in ((item.get("points") or {}).get("items") or []) if isinstance(item.get("points"), dict) else []:
            contents.append([number, title, "Point", point.get("text") or ""])
        visual = item.get("visual") if isinstance(item.get("visual"), dict) else {}
        vtype = visual.get("type")
        name = visual.get("title") or title
        try:
            if vtype == "chart":
                cats, series, label, _ = pm.chart_data(tables, visual)
                sheets.append(_series_sheet(name, cats, series, visual.get("chart")))
            elif vtype == "summary_chart":
                cats = [str(c) for c in visual.get("categories") or []]
                series = [(str(s.get("name") or "Value"), [pm._number(v) for v in s.get("values") or []]) for s in visual.get("series") or []]
                sheets.append(_series_sheet(name, cats, series, visual.get("chart")))
            elif vtype == "calculation":
                result = item.get("_calc") or pm.run_calculation(visual)
                sheet = _series_sheet(name, result["labels"], result["series"], visual.get("chart") or "line")
                sheet["notes"] = [f"{i.get('label') or i.get('name')}: {pm._fmt(pm._number(i.get('value')))}" for i in visual.get("inputs") or []]
                sheet["notes"] = ["Calculated by VIRA only from your data:"] + sheet["notes"] + result.get("notes", [])
                sheets.append(sheet)
            elif vtype == "table":
                header, rows, _ = pm.table_rows(tables, {**visual, "top": EXCEL_ROWS}, exact=True, most=None)
                sheets.append({"name": name, "header": header, "rows": rows, "chart": None})
            elif vtype == "summary_table":
                sheets.append({"name": name, "header": visual.get("header") or [], "rows": visual.get("rows") or [], "chart": None})
            elif vtype == "kpis":
                sheets.append({"name": name, "header": ["Measure", "Value"],
                               "rows": [[c.get("label") or "", c.get("value") or ""] for c in visual.get("cards") or []], "chart": None})
            elif vtype == "flow":
                sheets.append({"name": name, "header": ["Step", "Label", "Description"],
                               "rows": [[i, s.get("label") or "", s.get("text") or ""] for i, s in enumerate(visual.get("steps") or [], 1)],
                               "chart": None})
        except Exception as ex:
            print(f"[EXCEL] Visual skipped: {type(ex).__name__}: {ex}")
    column = "Slide" if kind == "ppt" else "Section"
    contents_sheet = {"name": "Contents", "header": [column, "Title", "Type", "Text"], "rows": contents, "chart": None,
                      "widths": [9, 40, 11, 100]}
    return [contents_sheet] + sheets


def _series_sheet(name, categories, series, chart_type):
    header = [""] + [str(n) for n, _ in series]
    rows = [[str(c)] + [vals[i] if i < len(vals) else None for _, vals in series] for i, c in enumerate(categories)]
    return {"name": name, "header": header, "rows": rows,
            "chart": {"type": chart_type or "column", "category_column": 0, "value_columns": list(range(1, len(header))),
                      "title": name}}


def build_workbook(title, sheets, footer):
    import xlsxwriter
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True, "strings_to_numbers": False, "strings_to_formulas": False,
                                     "strings_to_urls": False})
    title_fmt = book.add_format({"bold": True, "font_size": 14, "font_color": "#" + doc_render.NAVY, "font_name": "Calibri"})
    meta_fmt = book.add_format({"italic": True, "font_size": 9, "font_color": "#" + doc_render.GREY, "font_name": "Calibri"})
    head_fmt = book.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": "#" + doc_render.BLUE, "border": 1,
                                "border_color": "#C9D3E6", "text_wrap": True, "valign": "top", "font_name": "Calibri"})
    cell_fmt = book.add_format({"border": 1, "border_color": "#C9D3E6", "text_wrap": True, "valign": "top", "font_name": "Calibri"})
    stripe_fmt = book.add_format({"border": 1, "border_color": "#C9D3E6", "text_wrap": True, "valign": "top", "font_name": "Calibri",
                                  "bg_color": "#" + doc_render.STRIPE})
    numbers = {}
    for digits, pattern in ((0, "#,##0"), (2, "#,##0.00")):
        for striped in (False, True):
            spec = {"border": 1, "border_color": "#C9D3E6", "num_format": pattern, "font_name": "Calibri", "valign": "top"}
            if striped:
                spec["bg_color"] = "#" + doc_render.STRIPE
            numbers[(digits, striped)] = book.add_format(spec)
    note_fmt = book.add_format({"font_size": 9, "font_color": "#" + doc_render.GREY, "font_name": "Calibri"})
    used = set()
    for sheet in sheets:
        header = [str(h) for h in sheet.get("header") or []]
        rows = [list(r) + [""] * (len(header) - len(r)) for r in sheet.get("rows") or []]
        if not header:
            continue
        ws = book.add_worksheet(_sheet_name(sheet.get("name"), used))
        ws.write(0, 0, title, title_fmt)
        ws.write(1, 0, f"{footer} • {doc_render.today()}", meta_fmt)
        top = 3
        for c, h in enumerate(header):
            ws.write(top, c, h, head_fmt)
        for r, row in enumerate(rows, 1):
            for c, raw in enumerate(row[:len(header)]):
                value = str(raw) if c in sheet.get("text_columns", ()) else _value(raw)    # e.g. years: 2026, not 2,026
                striped = r % 2 == 0
                if isinstance(value, (int, float)):
                    ws.write_number(top + r, c, value, numbers[(0 if float(value).is_integer() else 2, striped)])
                else:
                    ws.write_string(top + r, c, str(value), stripe_fmt if striped else cell_fmt)
        widths = sheet.get("widths") or [min(60, max(10, max([len(str(h))] + [len(str(r[c])) for r in rows if c < len(r)] or [10]) + 2))
                                         for c, h in enumerate(header)]
        for c, w in enumerate(widths[:len(header)]):
            ws.set_column(c, c, w)
        ws.freeze_panes(top + 1, 0)
        if rows:
            ws.autofilter(top, 0, top + len(rows), len(header) - 1)
        line = top + len(rows) + 2
        for note in sheet.get("notes") or []:
            ws.write_string(line, 0, str(note), note_fmt)
            line += 1
        chart_spec = sheet.get("chart")
        if chart_spec and rows:
            kind, subtype = CHART_TYPES.get(str(chart_spec.get("type") or "column").lower().replace(" ", "_"), ("column", None))
            chart = book.add_chart({"type": kind, **({"subtype": subtype} if subtype else {})})
            cat = int(chart_spec.get("category_column") or 0)
            value_columns = [int(v) for v in chart_spec.get("value_columns") or [] if 0 <= int(v) < len(header) and int(v) != cat]
            if kind in ("pie", "doughnut"):
                value_columns = value_columns[:1]
            first, last = top + 1, top + len(rows)
            for i, vc in enumerate(value_columns):
                spec = {"name": header[vc], "categories": [ws.get_name(), first, cat, last, cat],
                        "values": [ws.get_name(), first, vc, last, vc]}
                if kind not in ("pie", "doughnut"):
                    colour = doc_render.COLOURS[i % len(doc_render.COLOURS)]
                    spec["fill"], spec["line"] = {"color": colour}, {"color": colour}
                chart.add_series(spec)
            if value_columns:
                chart.set_title({"name": str(chart_spec.get("title") or sheet.get("name") or "")[:80]})
                chart.set_legend({"position": "bottom" if len(value_columns) > 1 or kind in ("pie", "doughnut") else "none"})
                chart.set_size({"width": 640, "height": 360})
                ws.insert_chart(top, len(header) + 1, chart)
    if not used:
        raise ValueError("Nothing to put in the workbook")
    book.close()
    return out.getvalue()


async def handle_excel_activity(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not text or not _wants_excel(text):
        return False
    import chart_module
    files = pm._attachments(activity)
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    sender = getattr(activity, "from_property", None)
    owner = getattr(sender, "aad_object_id", None)
    if not _is_personal_chat(activity) or not owner:
        await context.send_activity("Excel files can only be created in a 1:1 chat with VIRA.")
        return True
    user = {"email": await get_user_email(context, []), "object_id": owner, "name": getattr(sender, "name", None),
            "conversation_id": conversation_id}
    pm.remember_request(activity, "excel", text, files)
    latest = None if files else chart_module._latest(conversation_id, owner)
    words = len(re.findall(r"\w+", text))
    own_data = words >= 25 or len(pm._numbers_in(text)) >= 2
    if files:
        await background.run(context, lambda chat: _from_upload(chat, text, files, user, connect, gemini_key), "Excel")
    elif vira_data.wanted(text) and not own_data:      # "an Excel of my tickets": VIRA looks the data up itself
        await background.run(context, lambda chat: _from_vira_data(chat, text, user, connect, gemini_key), "Excel")
    elif latest and latest[0] in ("ppt", "doc") and not own_data:
        await background.run(context, lambda chat: _from_plan(chat, text, latest, user, connect), "Excel")
    elif own_data or latest:
        sources = []
        if own_data:
            sources.append({"name": "your message", "text": text, "size": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()})
        if latest and latest[0] == "reply" and not own_data:
            sources += knowledge_memory.as_sources(latest[2])
        await background.run(context, lambda chat: _from_sources(chat, text, sources, [], user, connect, gemini_key), "Excel")
    else:
        await context.send_activity("Please give me the content for the Excel file: attach a file, type the data in your message, "
                                    "or ask right after VIRA shows the information, e.g. *\"Give me this as an Excel file\"*.")
    return True


async def _from_vira_data(chat, request, user, connect, gemini_key):
    await background.status(chat, "Looking up your data.")
    sources = await vira_data.sources_for(request, user.get("email"))
    if not sources:
        await chat.send_activity("I couldn't look up that information just now. Please try again in a moment.")
        return
    await _from_sources(chat, request, sources, [], user, connect, gemini_key)


async def _from_plan(chat, request, latest, user, connect):
    kind, _, cached = latest
    await background.status(chat, "Creating your Excel file.")
    try:
        sheets = _plan_tables(cached["plan"], kind, cached.get("tables") or [])
        title = cached["plan"].get("title") or "Workbook"
        content = await asyncio.to_thread(build_workbook, title, sheets, pm.generated_by(user))
    except Exception as ex:
        print(f"[EXCEL] Plan failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't create the Excel file this time. Please try again.")
        return True
    data_sheets = len(sheets) - 1
    summary = (f"Here is your {'presentation' if kind == 'ppt' else 'document'} as an Excel file: a **Contents** sheet with all the "
               "text" + (f", plus **{data_sheets}** sheet(s) with the tables and chart data" if data_sheets else "") + ".")
    return await _send(chat, request, cached.get("sources") or [], title, content, [], summary, user, connect)


async def _from_upload(chat, request, files, user, connect, gemini_key):
    read = await pm.read_uploads(chat, files, gemini_key, None, "Creating your Excel file. This can take a minute.", "Excel file")
    if read is None:
        return True
    sources, tables, _ = read
    return await _from_sources(chat, request, sources, tables, user, connect, gemini_key, announced=True)


async def _from_sources(chat, request, sources, tables, user, connect, gemini_key, announced=False):
    if not announced:
        await background.status(chat, "Creating your Excel file.")
    warnings = []
    try:
        sheets = []
        for t in tables[:20]:
            sheets.append({"name": t.id, "header": t.header, "rows": t.rows, "chart": None})
        text_sources = [s for s in sources if s.get("text", "").strip()]
        title = None
        message = ""
        if not sheets or any(not str(s["name"]).lower().endswith((".csv", ".xlsx", ".xlsm")) for s in text_sources):
            parts = [{"text": STRUCTURE_PROMPT}, {"text": f"USER REQUEST:\n{request}\n\nSOURCES:\n{pm._source_block(text_sources)}"}]
            raw = await pm._gemini(parts, gemini_key, json_out=True)
            answer = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            title, message = answer.get("title"), str(answer.get("message_to_user") or "").strip()
            allowed = pm._allowed_variants(pm._numbers_in("\n".join(s["text"] for s in sources) + "\n" + request))
            removed = 0
            for sheet in answer.get("sheets") or []:
                header = [str(h) for h in sheet.get("header") or []]
                if not header:
                    continue
                rows = []
                for row in sheet.get("rows") or []:
                    numbers = pm._numbers_in(" ".join(str(c) for c in row))
                    if all(round(n, 4) in allowed or round(n) in allowed for n in numbers):
                        rows.append(row)
                    else:
                        removed += 1
                if rows:
                    sheets.append({"name": sheet.get("name"), "header": header, "rows": rows, "chart": sheet.get("chart")})
            if removed:
                warnings.append(f"Left out {removed} row(s) with figures I couldn't find in your data.")
        if not sheets:
            await chat.send_activity(message or "I couldn't find information that fits rows and columns, so there's nothing to "
                                     "put in an Excel file. Please include the data in your message or attach a file.")
            return True
        title = str(title or (sources[0]["name"] if sources else "Workbook"))[:60]
        content = await asyncio.to_thread(build_workbook, title, sheets, pm.generated_by(user))
    except Exception as ex:
        print(f"[EXCEL] Failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't create the Excel file this time. Please try again.")
        return True
    summary = (message or "Here is your Excel file.") + f" It has **{len(sheets)}** sheet(s)."
    if warnings:
        summary += "\n\nPlease note:\n" + "\n".join(f"- {w}" for w in warnings)
    return await _send(chat, request, sources, title, content, warnings, summary, user, connect)


async def _send(chat, request, sources, title, content, warnings, summary, user, connect):
    import doc_module as dm
    name = re.sub(r"[^A-Za-z0-9 _-]+", "", title or "Workbook").strip()[:60] or "Workbook"
    try:
        doc_id = await asyncio.to_thread(dm._save, connect, user, request, sources, {"title": title, "sections": []}, "xlsx",
                                         warnings, f"{name}.xlsx", content, None)
    except Exception as ex:
        print(f"[EXCEL] Saving failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't save the Excel file record, so I stopped. Please try again or contact IT.")
        return True
    await chat.send_activity(summary)
    card = Attachment(content_type=FILE_CONSENT_CARD, name=f"{name}.xlsx", content={
        "description": f"Excel: {(title or '')[:100]}", "sizeInBytes": len(content),
        "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}})
    await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    import validation_module          # checks the file after it is sent (VIRA web)
    await validation_module.check_created(chat, f"{name}.xlsx", content, sources, request=request)
    return True
