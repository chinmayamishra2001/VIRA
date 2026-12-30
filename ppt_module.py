import asyncio
import chatlog_crypto                              # requests are stored encrypted (AES-128)
import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
import defusedxml.ElementTree as SafeET   # uploaded files: no entity tricks (billion laughs) or external references

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import calculator
import knowledge_memory

from ld_module import (FILE_CONSENT_CARD, FILE_DOWNLOAD_INFO, FILE_INFO_CARD, _download, _is_personal_chat,
                       trusted_file_url)
from bounded_cache import BoundedDict

AI_PICTURES = False          # Claude doesn't make pictures: no AI-made pictures in presentations (uploaded pictures still work)
DOCUMENT_TYPES = (".xlsx", ".xlsm", ".csv", ".docx", ".pptx", ".pdf", ".txt", ".md")
PICTURE_TYPES = (".png", ".jpg", ".jpeg")
ALLOWED_TYPES = DOCUMENT_TYPES + PICTURE_TYPES
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_PDF_FILE_BYTES = 14 * 1024 * 1024
MAX_PICTURE_BYTES = 15 * 1024 * 1024
MAX_FILES = 5
MAX_PICTURES = 5
MAX_SERIES = 6
MAX_SLIDES = 20
MAX_IMAGES = 8
MAX_IMAGES_IMAGE_BASED = 12
MAX_IMAGES_MIXED = 8
MAX_SOURCE_CHARS = 150000
CACHE_SECONDS = 3 * 3600

PPT_WORDS = r"(ppt|pptx|power\s?point|presentation|slide\s?deck|deck|slides)"
CREATE_RE = re.compile(r"\b(create|make|generate|build|prepare|produce|design|draft|convert|turn)\b\s+"
                       r"(?:(?!(?:for|about|on|before|after|during|at|with|to|of)\b)[\w-]+\s+){0,5}?" + PPT_WORDS + r"\b", re.I)
MENTION_RE = re.compile(r"\b" + PPT_WORDS + r"\b", re.I)
REVISE_RE = re.compile(r"\b(slide\s*\d+|the (ppt|deck|presentation|slides)|add (a |an )?slide|remove (the )?slide|change|replace|shorter|longer|more|less|instead"
                       r"|add|insert|put|include|generate|create|make|remove|delete|drop|update|edit|modify|rewrite|rename|move|swap"
                       r"|shorten|expand|fix|correct|use|show|convert|turn|split|merge|image|images|picture|pictures|photo|photos"
                       r"|chart|charts|graph|graphs|table|title|colou?r|font|pie|donut|doughnut|kpi|kpis|timeline|diagram"
                       r"|flow|flowchart|process|infographic|visual|visuals|stacked|trend)\b", re.I)
SLIDE_REF_RE = re.compile(r"\b(ppt|pptx|power\s?point|presentation|slide\s?deck|deck|slides?"
                          r"|\d+\s*(st|nd|rd|th)\s+slide|slide\s*(no\.?|number|#)?\s*\d+"
                          r"|(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|last|next|previous|cover|title|closing)\s+slide)\b", re.I)
FOLLOW_UP_RE = re.compile(r"\b(graph|graphs|chart|charts|visual|visuals|profile|profiles|plot|plots|diagram|kpi|kpis"
                          r"|timeline|picture|image|images|calculate|calculation|forecast|projection|scenario)\b", re.I)
FOLLOW_UP_SECONDS = 1800
UPDATE_RE = re.compile(r"\b(this|that|the|same|existing|previous|current|last|above|earlier|my)\s+(?:\w+\s+)?"
                       r"(ppt|pptx|power\s?point|presentation|slide\s?deck|deck|slides|document|doc|docx|word\s+document|pdf"
                       r"|report|file)\b|\bmore\s+slides?\b|\bslide\s*(no\.?|number|#)?\s*\d+\b|\bsection\s*\d+\b", re.I)
CHOICE_KEY = "vira_choice"
CHOICE_SECONDS = 1800
_choices = {}
NEW_DECK_RE = re.compile(r"\b(new|another|separate|fresh|second|different)\s+(ppt|pptx|power\s?point|presentation|slide\s?deck|deck|slides)\b", re.I)

CONTENT_TOP, CONTENT_TOP_NO_SUB, CONTENT_BOTTOM = 3.1, 2.4, 17.5
FULL_WIDTH = 31.9
TEXT_COL_WIDTH = 18.0
WIDE_TEXT_WIDTH = 10.4

VISUAL_SCHEMA = """     | {"type": "image", "prompt": "<what the picture shows, specific to this slide's topic>"}
     | {"type": "picture", "file": "<exact name of a picture listed under UPLOADED PICTURES>", "caption": "<short caption or null>"}
     | {"type": "chart", "table": "<table id>", "chart": "<chart type, see VISUALS>", "category": "<column name>",
        "value": "<numeric column name, or null to count rows>",
        "values": ["<numeric column>", ...] or null (several numeric columns as separate series, max 6),
        "split_by": "<column name or null>" (one series per value of this column, e.g. category Month split by Status),
        "aggregate": "sum | average | count | max | min", "order": "value | original",
        "top": <number of categories, max 12>, "title": "<chart title>"}
     | {"type": "summary_chart", "chart": "<chart type>", "title": "<chart title>", "categories": ["<label>", ...],
        "series": [{"name": "<series name>", "values": [<number copied exactly from the sources>, ...]}],
        "evidence": ["<exact quote(s) from the sources that contain these numbers>"]}
     | {"type": "kpis", "cards": [{"value": "<number with unit, exactly as in the sources or a Calculated figure>",
        "label": "<what it measures, max 6 words>", "evidence": ["<exact quote>"] or ["calculated"]}]}
     | {"type": "calculation", "title": "<chart title including the unit of the values>", "chart": "<chart type>",
        "inputs": [{"name": "<python_name>", "value": <number copied exactly from the user's message or files>,
                    "label": "<what it is, with unit>"}],
        "program": "<short program, see CALCULATIONS>"}
     | {"type": "flow", "style": "timeline | process", "steps": [{"label": "<date, phase or step name, max 4 words>",
        "text": "<max 12 words>", "evidence": ["<exact quote>"]}]}
     | {"type": "table", "table": "<table id>", "columns": ["<column>", ...], "sort_by": "<column or null>",
        "descending": true, "top": <rows, max 40>, "filter": {"<column>": "<exact value>"} or null, "title": "<table title>"}
     | {"type": "summary_table", "title": "<table title>", "header": ["<column>", ...],
        "rows": [["<value copied exactly from the sources>", ...]]}
"""

DETAIL_RULES = """COVERAGE AND DEPTH (as important as faithfulness)
- Use ALL the information in the sources that is relevant to the request. Every item, name, number, date, step, status,
  condition, owner, limit and exception should appear somewhere; never summarise items away or keep only "highlights".
- Length follows the amount of information: more information means more slides/sections and more points, not shorter
  points. Spread a long list over several slides/sections instead of cutting it.
- For each topic explain, as far as the sources say: what it is, what it is for, how it works or the steps, who is
  involved or responsible, where and when, the figures, and the conditions, limits or exceptions.
- When the sources are short, cover every detail they contain, but never pad with general knowledge or invented content;
  if the user asks for more depth than the sources allow, say in message_to_user what extra information would help.
- LANGUAGE: write every visible text (titles, points, paragraphs, notes, labels, captions, message_to_user) in the language
  the user asks for (e.g. "in French"); otherwise in English. "evidence" quotes always stay exactly as written in the
  sources, in their original language. Keep numbers, dates, codes and names exactly as in the sources.
"""

FAITHFULNESS_RULES = """FAITHFULNESS (most important)
- Use ONLY information in the sources. No general knowledge, no assumptions, no opinions.
- Never add recommendations, next steps, causes, conclusions, benefits or risks that the sources do not state, even if the user
  asks for them; say what is missing in message_to_user instead.
- Every item needs "evidence": exact quotes copied character for character from the sources. Points without real evidence are
  removed automatically. For a figure listed under "Calculated figures", use the evidence ["calculated"].
- Never invent or estimate numbers, and never calculate totals, averages or percentages yourself: use a chart or table visual
  (the system calculates them) or a figure listed under "Calculated figures".
- Charts and tables may only use the table ids and column names listed under "Tables", spelled exactly.
__IMAGE_RULE__
"""
FAITHFULNESS_RULES = FAITHFULNESS_RULES.replace("__IMAGE_RULE__", (
    "- Use \"image\" visuals ONLY if the user asks for images, pictures, photos or visuals; then max 8, where they help. Image prompts\n"
    "  describe a scene: no text, no logos, no brand names, no real or named people.") if AI_PICTURES else (
    "- Never use \"image\" visuals: VIRA can't make new pictures. Where the user asks for pictures, use their uploaded pictures\n"
    "  (\"picture\" visuals); otherwise use a chart, KPI cards, a flow or a table where the content calls for one."))

CHART_RULES = """- WHEN TO ADD A VISUAL (strict): add a visual ONLY if (a) the user asks for it (chart, graph, plot, pie, bar, KPIs,
  timeline, flow, diagram, table, visuals, pictures), or (b) the content itself is that kind of data:
  * a chart or KPI cards only for real numbers that compare categories, show shares or change over time;
  * a table only for several items that share the same attributes (rows and columns);
  * a timeline only for dated milestones, a process flow only for numbered or ordered steps the sources describe.
  Plain text, descriptions, policies and lists of capabilities without such numbers get NO chart and NO KPI cards:
  "visual": null. Never invent a chart just to decorate; most slides/sections of a text-only request have no visual.
- If the user asks for charts or graphs but the sources have no numbers to chart, do not invent any: use a table or
  process flow if the content fits one, and say in message_to_user that charts need numbers (e.g. counts, amounts,
  dates) and that you'll add them if the user provides the figures.
- If the user names a visual ("pie chart of X", "bar graph", "timeline", "KPIs", "flow"), use exactly that.
- Chart types: "column" compare categories; "bar" rankings or long labels; "line" or "area" trends over time (use
  "order": "original"); "pie" or "doughnut" shares of a whole with at most 6 categories; "stacked_column" or "stacked_bar"
  composition per category (needs split_by or several values); "clustered_column" several series side by side.
- Charts from TABLES ("chart") are calculated by the system and are preferred. Use "summary_chart" only for figures written
  in text (PDF, Word, slides) with no table; copy every number exactly, all from the same context, and give evidence.
- A bullet may quote a total or share that the chart on the same slide shows (evidence ["calculated"]); the system
  checks it against the chart and removes it if it doesn't match exactly.
- "kpis": 2-4 headline numbers (totals, counts, rates) on a slide; ideal for the Executive Summary or a results slide.
- "flow": "timeline" for dated events or milestones, "process" for steps of a procedure; 3-6 steps, all from the sources.
- "picture": place the user's uploaded pictures where they fit, or where the user asks; use each one at most once.
"""

CALCULATION_RULES = """- CALCULATIONS: when the request needs numbers worked out from the user's data (any forecast, profile, projection, growth,
  schedule, cash flow, NPV, totals over time, conversions, scenarios, comparisons of cases), use a "calculation" visual.
  You write the METHOD as a short program; the system runs it exactly and draws the chart, so you never type results.
  * "inputs": every data value the program uses, copied exactly from the user's message or files, in the units given.
  * Never invent data: volumes, rates, prices, costs, dates, durations, percentages or targets. If a data value the
    method needs was not given, do NOT add that calculation; add one line to "needs_from_user" (top level of the plan)
    saying exactly which value is needed and in which unit. The system asks the user and nothing is guessed.
  * There are NO assumptions or default values. Every value the method needs (rates, growth, decline, durations,
    horizons, shares, prices, start values) must be an input the user gave. If any is missing, put it in
    "needs_from_user" instead of adding the calculation, even if a "typical" value exists.
  * "program": Python subset only: assignments, + - * / ** // %, comparisons, if/elif/else, for loops over range() or
    lists, while loops, def with return, lists, indexing, list.append, min, max, abs, round, sum, len, sqrt, exp, log,
    f-strings. No imports, classes or other attributes. Number literals allowed only for unit conversion: 0, 1, 2, 12,
    24, 52, 60, 100, 365, 1000, 1000000, 1000000000. Every other number must come from inputs by name. The program must set labels = [...] (x-axis, max 60) and series = [[name, [values...]], ...] (one list per
    series, same length as labels, None for gaps), and may set notes = ["short line with key results", ...] (max 4).
  * Never tell the user something cannot be calculated or charted when the needed data is given.
"""

PLAN_PROMPT = ("""You prepare a presentation the way Microsoft Copilot does: a consolidated, executive-quality storyline,
built strictly from the user's files. Return ONE JSON object:
{
 "title": "<deck title, max 60 characters>",
 "subtitle": "<optional short line under the title, or null>",
 "message_to_user": "<only if part of the request could not be done from the files: say what and why; otherwise null>",
 "slides": [
  {
   "title": "<headline that states this slide's main takeaway, max 70 characters>",
   "subtitle": "<optional one-line key message, or null>",
   "subtitle_evidence": ["<exact quote from the sources that supports the subtitle>"],
   "sections": [
     {"heading": "<optional short section heading, or null>",
      "style": "numbers | roman | ticks | bullets",
      "items": [{"text": "<one consolidated point, max 20 words>",
                 "highlight": <true only for the 1-2 most critical points on the slide>,
                 "evidence": ["<exact quote(s) copied from the sources, 4-20 words each, that prove this point>"]}]}
   ],
   "visual": null
""" + VISUAL_SCHEMA.rstrip("\n") + """,
   "notes": "<4-7 sentences for the presenter explaining the slide, its details and its visual, using only facts from the
             sources, ending with 'Source: <file name(s)>'>"
  }
 ]
}
STORYLINE
- Follow the user's request (audience, focus, number of slides, tone). Without instructions, use as many content slides as
  the information needs (usually 6-14), one slide per distinct topic, splitting big topics over several slides.
- Do NOT add a cover slide or a Thank You slide; both are added automatically. The deck title goes on the cover.
- Unless the user asks otherwise, the first slide is "Executive Summary": the 4-6 most important takeaways across ALL files.
- Then organise by THEME, not file by file or page by page: merge related facts from different places into one point, remove
  duplicates and repetition (but keep every distinct fact), and order the slides logically (e.g. situation, findings, impact, causes,
  actions), as fits the content.
- WORKBOOKS WITH SEVERAL SHEETS (listed under "SHEETS", and marked [Sheet: name] in the sources): cover EVERY sheet that
  has data, unless the user asks to focus on part of it. Each sheet gets at least one point, and its own slide, chart or
  table when it has substantial content. Name the sheet in the notes ("Source: <file>, sheet <name>").
- When several items share the same attributes (incidents, wells, vendors, projects, sites), consolidate them into one
  summary_table instead of repeating bullets. Copy every value exactly; leave a cell empty if the sources don't give it.
- Finish with the conclusions, recommendations or actions the sources state, ONLY if they state them.
WRITING
- Titles are takeaways, not labels: "Plug failures cost 3.5 days each at UTA-37 and IKWEGBU-3", not "Plug Failures".
- Explain clearly and in detail: each bullet is a complete, specific statement (what, where, how much, and why it matters
  when the sources say so), max 35 words, with names, numbers and units exactly as in the sources. 4-7 bullets per slide;
  a slide with a visual has at most 4. At most 3 sections per slide. No filler such as "This slide shows".
- Detail comes only from the sources: never fill gaps with typical, industry or estimated values, never invent names,
  dates, numbers, causes or critical data. If something the user asked for is missing, say exactly what in message_to_user.
- Styles: "numbers" for summaries or sequences, "roman" for issues and actions, "ticks" for recommendations, "bullets" otherwise.
""" + DETAIL_RULES + FAITHFULNESS_RULES + """VISUALS
- Follow WHEN TO ADD A VISUAL below. Never put the same chart twice.
""" + CHART_RULES + CALCULATION_RULES + """  * Use the full slide for a calculation ("sections" empty or 1-2 bullets explaining the method), and only quote results
    that appear in "notes".
- Bullets next to "kpis" or "flow" must add something new (cause, comparison, implication from the sources), never repeat
  the same facts; if there is nothing new, leave "sections" empty so the visual uses the full slide.
""")

REVISE_PROMPT = """Here is the current slide plan (JSON) and the user's change request. Return the COMPLETE updated plan as one JSON
object in the same format. Change only what the user asks; keep everything else, including image prompts, exactly the same.
When the user names a slide by number, it is the "slide_number" in the current plan: the page number printed on that slide
(the cover is slide 1 and an agenda may follow it, so the first content slide can be slide 2 or 3; a long slide can run
over several pages, so numbers may skip). Do not include "slide_number" in your answer.
MISSING DATA: "needs_from_user" lists values the user still has to give. When the change request gives one, add the
calculation that needed it (on the slide it belongs to, or a new slide right after it), with the value exactly as given,
and remove that line from "needs_from_user".
ADDING VISUALS: when the user asks for a graph, chart, profile, KPI cards, timeline, table or picture on a slide, put it
on exactly that slide. A slide holds one visual: if that slide has no visual, set its "visual" and keep its bullets; if it
already has one and the user says replace, change, convert or instead, replace it; otherwise (add, include, also, give)
keep the existing visual untouched and put the new visual on a NEW slide directly after that slide, with a title and 1-3
bullets about the new visual, so the user still sees it right after the slide they named. If the user names a topic
instead of a number, use the slide about that topic; if no slide fits, add a new slide right after the most related one. Data the user gives in the change request may be used, exactly as written. If the data for the requested visual is
not in the sources or the request, do not make it up: leave the slide as it is and say what data is needed in
message_to_user.
All the same rules apply, especially FAITHFULNESS: if the user asks for content the sources do not contain (for example
recommendations or next steps that are not in the files), do not invent it; explain in message_to_user."""

_cache = BoundedDict(100)
_image_cache = BoundedDict(300)
_tables_ready = False


class Table:
    def __init__(self, table_id, header, rows):
        self.id, self.header, self.rows = table_id, header, rows

    def column(self, name):
        lookup = {h.strip().lower(): i for i, h in enumerate(self.header)}
        return lookup.get(str(name or "").strip().lower())


def _number(value):
    text = str(value or "").strip().replace(",", "").replace("$", "").replace("₦", "").replace("€", "").replace("£", "")
    if text.endswith("%"):
        text = text[:-1]
    if re.fullmatch(r"\(\d+(\.\d+)?\)", text):
        text = "-" + text[1:-1]
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _exact(value):
    """A number as Excel stores it, in plain digits: all 15 digits Excel keeps, without binary noise (0.30000000000000004)
    or exponents (1.5E-5), so totals and exports are right."""
    return format(Decimal(f"{float(value):.15g}"), "f")


def readable(value):
    """The same cell for people (and the AI) to read: long decimals shortened (33.3333333333333 -> 33.3333), whole part untouched."""
    text = str(value if value is not None else "")
    if not re.fullmatch(r"-?\d+\.\d{5,}", text):
        return text
    number = float(text)
    short = f"{number:.4f}" if abs(number) >= 1 else format(Decimal(f"{number:.6g}"), "f")
    return short.rstrip("0").rstrip(".") if "." in short else short


def _table_from_grid(table_id, grid):
    rows = [[str(c).strip() for c in row] for row in grid]
    start = next((i for i, row in enumerate(rows) if sum(1 for c in row if c) >= 2), None)
    if start is None:
        return None
    header = rows[start]
    width = max(len(header), max((len(r) for r in rows[start + 1:]), default=0))
    header = [h or f"Column {i + 1}" for i, h in enumerate(header + [""] * (width - len(header)))]
    data = [r + [""] * (width - len(r)) for r in rows[start + 1:] if any(r)]
    return Table(table_id, header, data) if data else None


def _xml(zf, name):
    try:
        return SafeET.fromstring(zf.read(name))
    except KeyError:
        return None


def _cells(root, ns):
    """(row number, column number, cell) for every cell of a sheet. A cell's position ("B7") and a row's number are
    optional in the file format, and exports from banking and other systems often leave them out: then the cell
    follows the one before it in its row, and the row follows the one before it."""
    row_number = 0
    for row in root.iter("{%s}row" % ns["m"]):
        given = row.get("r")
        row_number = int(given) if given and given.isdigit() else row_number + 1
        col = 0
        for c in row.findall("m:c", ns):
            m = re.match(r"([A-Z]+)(\d+)$", c.get("r", ""))
            if m:
                col = 0
                for ch in m.group(1):
                    col = col * 26 + ord(ch) - 64
            else:
                col += 1
            yield (int(m.group(2)) if m else row_number), col, c


def read_xlsx(name, data):
    """(text to read, tables). The tables hold exact values for totals, charts and exports; the text has readable() ones."""
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
          "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
    zf = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    sst = _xml(zf, "xl/sharedStrings.xml")
    if sst is not None:
        for si in sst.findall("m:si", ns):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["m"])))
    date_styles = set()
    styles = _xml(zf, "xl/styles.xml")
    if styles is not None:
        custom = {nf.get("numFmtId"): nf.get("formatCode", "") for nf in styles.iter("{%s}numFmt" % ns["m"])}
        xfs = styles.find("m:cellXfs", ns)
        for i, xf in enumerate(xfs.findall("m:xf", ns) if xfs is not None else []):
            fid = xf.get("numFmtId", "0")
            code = custom.get(fid, "")
            if fid.isdigit() and (14 <= int(fid) <= 22 or 45 <= int(fid) <= 47) or (
                    code and re.search(r"[dy]", re.sub(r'"[^"]*"|\[[^\]]*\]', "", code.lower()))):
                date_styles.add(i)
    rels = {r.get("Id"): r.get("Target") for r in (_xml(zf, "xl/_rels/workbook.xml.rels") or [])}
    book = _xml(zf, "xl/workbook.xml")
    tables, texts = [], []
    for sheet in book.find("m:sheets", ns).findall("m:sheet", ns) if book is not None else []:
        target = rels.get(sheet.get("{%s}id" % ns["r"]), "")
        path = "xl/" + target.lstrip("/").replace("xl/", "", 1) if not target.startswith("/xl/") else target.lstrip("/")
        root = _xml(zf, path)
        if root is None:
            continue
        grid = {}
        for row_number, col, c in _cells(root, ns):
            kind, v = c.get("t"), c.find("m:v", ns)
            if kind == "s" and v is not None:
                value = shared[int(v.text)] if v.text and int(v.text) < len(shared) else ""
            elif kind == "inlineStr":
                value = "".join(t.text or "" for t in c.iter("{%s}t" % ns["m"]))
            elif kind == "b":
                value = "TRUE" if v is not None and v.text == "1" else "FALSE"
            else:
                value = v.text if v is not None and v.text is not None else ""
                if value and int(c.get("s", "0") or 0) in date_styles and _number(value) is not None and 1 <= float(value) <= 2958465:
                    value = (datetime(1899, 12, 30) + timedelta(days=float(value))).strftime("%d-%b-%Y")
                elif kind != "str" and ("." in value or "e" in value.lower()) and _number(value) is not None:
                    value = _exact(value)
            grid.setdefault(row_number, {})[col] = value
        if not grid:
            continue
        width = max(max(cols) for cols in grid.values())
        rows = [[grid[r].get(c, "") for c in range(1, width + 1)] for r in sorted(grid)]
        table = _table_from_grid(f"{name} / {sheet.get('name')}", rows)
        if table:
            tables.append(table)
        texts.append(f"[Sheet: {sheet.get('name')}]\n" + "\n".join("\t".join(map(readable, r)) for r in rows[:3000]))
    return "\n\n".join(texts), tables


def read_csv(name, data):
    text = data.decode("utf-8-sig", errors="replace")
    try:
        delimiter = csv.Sniffer().sniff(text[:5000], delimiters=",;\t|").delimiter
    except csv.Error:
        delimiter = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter, doublequote=True, quotechar='"'))
    table = _table_from_grid(name, rows)
    return "\n".join("\t".join(r) for r in rows[:400]), [table] if table else []


def read_docx(name, data):
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    root = SafeET.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    lines, tables = [], []
    for block in root.find(w + "body"):
        if block.tag == w + "p":
            style = block.find(f"{w}pPr/{w}pStyle")
            text = "".join(t.text or "" for t in block.iter(w + "t")).strip()
            if text:
                heading = style is not None and "heading" in (style.get(w + "val") or "").lower()
                lines.append(("## " if heading else "") + text)
        elif block.tag == w + "tbl":
            grid = [["".join(t.text or "" for t in cell.iter(w + "t")).strip() for cell in row.findall(w + "tc")]
                    for row in block.findall(w + "tr")]
            lines.append("\n".join("\t".join(r) for r in grid))
            table = _table_from_grid(f"{name} / table {len(tables) + 1}", grid)
            if table:
                tables.append(table)
    return "\n".join(lines), tables


def read_pptx(name, data):
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    lines, tables = [], []
    for n, slide in enumerate(prs.slides, 1):
        lines.append(f"[Slide {n}]")
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                lines.append(shape.text_frame.text.strip())
            if getattr(shape, "has_table", False) and shape.has_table:
                grid = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
                lines.append("\n".join("\t".join(r) for r in grid))
                table = _table_from_grid(f"{name} / slide {n} table", grid)
                if table:
                    tables.append(table)
    return "\n".join(lines), tables


PDF_PAGES_PER_CALL = 6
PDF_MAX_PAGES = 150
PDF_PARALLEL = 4
PDF_TEXT_PAGE_CHARS = 200
NL = chr(10)
PAGE_GAP = NL * 2
PDF_PROMPT = ("Transcribe all text and tables in this document. Write tables as tab-separated rows with their header row first. "
              "Keep every number exactly. Do not summarise or add anything.")


def _pdf_pages(data):
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(io.BytesIO(data))
    pages = list(reader.pages)[:PDF_MAX_PAGES]
    texts = []
    for page in pages:
        try:
            texts.append((page.extract_text() or "").strip())
        except Exception:
            texts.append("")
    chunks = []
    for start in range(0, len(pages), PDF_PAGES_PER_CALL):
        writer = PdfWriter()
        for page in pages[start:start + PDF_PAGES_PER_CALL]:
            writer.add_page(page)
        out = io.BytesIO()
        writer.write(out)
        chunks.append((start + 1, min(start + PDF_PAGES_PER_CALL, len(pages)), out.getvalue()))
    return len(reader.pages), texts, chunks


async def _read_pdf_whole(data, gemini_key):
    return await _gemini([{"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(data).decode()}},
                          {"text": PDF_PROMPT}], gemini_key)


async def read_pdf(name, data, gemini_key):
    try:
        total, texts, chunks = await asyncio.to_thread(_pdf_pages, data)
    except Exception as ex:
        print(f"[PPT] Splitting {name} failed, reading it whole: {type(ex).__name__}: {ex}")
        return await _read_pdf_whole(data, gemini_key), []
    if total > PDF_MAX_PAGES:
        print(f"[PPT] {name} has {total} pages; reading the first {PDF_MAX_PAGES}")
    gate = asyncio.Semaphore(PDF_PARALLEL)

    async def one(first, last, part):
        layer = NL.join(t for t in texts[first - 1:last] if t)
        try:
            async with gate:
                text = await _read_pdf_whole(part if len(chunks) > 1 else data, gemini_key)
        except Exception as ex:
            if len(layer) < PDF_TEXT_PAGE_CHARS:
                raise
            print(f"[PPT] {name} pages {first}-{last}: using the PDF text layer ({type(ex).__name__}: {ex})")
            text = layer
        return f"[Pages {first}-{last}]{NL}{text.strip()}" if len(chunks) > 1 else text

    parts = await asyncio.gather(*(one(*c) for c in chunks))
    return PAGE_GAP.join(parts), []


PDF_TEXT_MOST_PAGES = 2000
PDF_THIN_LETTERS = 40                 # a page with fewer letters in its text layer is a scan or a picture: the AI reads it
SCAN_NOTICE_PAGES = 4                 # this many scanned pages to read: people are told it takes longer
SCAN_KEEP_SECONDS = 7 * 24 * 3600     # what the AI read on scanned pages is kept this long, for the same file
SCAN_KEEP_MOST = 2000                 # runs of pages kept, the oldest dropped first
SCAN_PROMPT = "These are the pages of a scanned document, in order, each after its page number. " + PDF_PROMPT
_scanned = {}                         # (file's SHA-256, first page, last page, cleaned) -> (when, text)


def _pdf_text_pages(data, most_chars):
    """(pages read, number of pages, [(page number, its text layer)], [(first, last, PDF of pages with no text)], scanned pages
    left out because there are more than PDF_MAX_PAGES). Reading stops once most_chars of text are in."""
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(io.BytesIO(data))
    total, pages, thin, size = len(reader.pages), [], [], 0
    for n, page in enumerate(reader.pages[:PDF_TEXT_MOST_PAGES], 1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if sum(ch.isalpha() for ch in text) < PDF_THIN_LETTERS:
            thin.append(n)
            text = ""
        pages.append((n, text))
        size += len(text) + 20
        if size > most_chars:
            break
    thin, skipped = thin[:PDF_MAX_PAGES], thin[PDF_MAX_PAGES:]
    runs = []                                             # the pages with no text, a few at a time, each run of pages in order
    for n in thin:
        if runs and n == runs[-1][-1] + 1 and len(runs[-1]) < PDF_PAGES_PER_CALL:
            runs[-1].append(n)
        else:
            runs.append([n])
    chunks = []
    for run in runs:
        writer = PdfWriter()
        for n in run:
            writer.add_page(reader.pages[n - 1])
        out = io.BytesIO()
        writer.write(out)
        chunks.append((run[0], run[-1], out.getvalue()))
    return len(pages), total, pages, chunks, skipped


def _kept(key):
    now = time.time()
    for old in [k for k, (at, _) in _scanned.items() if now - at > SCAN_KEEP_SECONDS]:
        _scanned.pop(old, None)
    got = _scanned.get(key)
    return got[1] if got else None


def _keep(key, text):
    while len(_scanned) >= SCAN_KEEP_MOST:
        _scanned.pop(next(iter(_scanned)))
    _scanned[key] = (time.time(), text)


async def _read_scans(name, data, first, last, part, gemini_key):
    """What the AI reads on scanned pages first-last (part: those pages as a PDF). With SCAN_ENHANCE on, pages that need it are
    cleaned up first (scan_enhance.py); when the cleaned pages read badly, the pages as they are."""
    import scan_enhance
    if scan_enhance.enabled():
        try:
            images = await asyncio.to_thread(scan_enhance.pages, data, range(first, last + 1), True)
            if any(done for _, _, done in images):
                print(f"[PPT] {name}: " + "; ".join(f"page {n} {', '.join(done)}" for n, _, done in images if done))
                parts = [p for n, jpeg, _ in images for p in ({"text": f"[Page {n}]"},
                         {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(jpeg).decode()}})]
                text = await _gemini(parts + [{"text": SCAN_PROMPT}], gemini_key)
                if sum(ch.isalpha() for ch in text) >= PDF_THIN_LETTERS * (last - first + 1) / 2:
                    return text, True
                print(f"[PPT] {name} pages {first}-{last}: the cleaned pages read badly; reading them as they are")
        except Exception as ex:
            print(f"[PPT] {name} pages {first}-{last}: cleaning up failed, reading them as they are ({type(ex).__name__}: {ex})")
    return await _read_pdf_whole(part, gemini_key), False


async def read_pdf_text(name, data, gemini_key, most_chars=300_000, on_scan=None):
    """(a PDF's text for questions about it, marked [Page n], {"unclear": [pages], "not_read": [pages]}). Each page's own text,
    which takes seconds; only pages without any (scans, pictures of text) are read by the AI, and what it read is kept for a week
    for the same file, so the next question doesn't wait again. unclear: scanned pages the AI couldn't read; not_read: pages
    past the length limit, or scanned pages past PDF_MAX_PAGES. on_scan(pages): awaited first when SCAN_NOTICE_PAGES or more
    scanned pages have to be read, so people can be told it takes longer. read_pdf has the AI type out every page instead,
    which keeps tables exact for dashboards and comparisons but takes minutes for a long PDF."""
    import scan_enhance
    try:
        read, total, pages, chunks, skipped = await asyncio.to_thread(_pdf_text_pages, data, most_chars)
    except Exception as ex:
        print(f"[PPT] Reading the text of {name} failed, reading it with the AI: {type(ex).__name__}: {ex}")
        return (await read_pdf(name, data, gemini_key))[0], {"unclear": [], "not_read": []}
    digest, cleaned = hashlib.sha256(data).hexdigest(), scan_enhance.enabled()
    typed, unclear = {}, []
    for first, last, _ in chunks:
        text = _kept((digest, first, last, cleaned))
        if text is not None:
            typed[first] = text
    waiting = [c for c in chunks if c[0] not in typed]
    count = sum(b - a + 1 for a, b, _ in waiting)
    print(f"[PPT] {name}: {read} of {total} pages read, {sum(b - a + 1 for a, b, _ in chunks)} of them by the AI (no text in the file)"
          + (f", {count} not read before" if count else ""))
    if on_scan and count >= SCAN_NOTICE_PAGES:
        await on_scan(count)
    gate = asyncio.Semaphore(PDF_PARALLEL)

    async def one(first, last, part):
        try:
            async with gate:
                text, _ = await _read_scans(name, data, first, last, part, gemini_key)
                if not any(ch.isalnum() for ch in text):          # the AI sometimes answers with nothing: once more
                    text, _ = await _read_scans(name, data, first, last, part, gemini_key)
            if not any(ch.isalnum() for ch in text):
                raise ValueError("no text came back")
        except Exception as ex:
            print(f"[PPT] {name} pages {first}-{last}: the AI couldn't read them ({type(ex).__name__}: {ex})")
            unclear.extend(range(first, last + 1))
            return
        typed[first] = f"[Pages {first}-{last}]{NL}{text.strip()}" if last > first else f"[Page {first}]{NL}{text.strip()}"
        _keep((digest, first, last, cleaned), typed[first])

    await asyncio.gather(*(one(*c) for c in waiting))
    covered = {n for a, b, _ in chunks for n in range(a, b + 1)}
    parts = []
    for n, text in pages:
        if n in typed:
            parts.append(typed[n])
        elif text and n not in covered:
            parts.append(f"[Page {n}]{NL}{text}")
    out = PAGE_GAP.join(parts)
    if read < total:
        out += f"{PAGE_GAP}[... pages {read + 1}-{total} were not read]"
    return out, {"unclear": sorted(unclear), "not_read": sorted(set(skipped) | set(range(read + 1, total + 1)))}


def file_limit(name: str) -> int:
    return MAX_PDF_FILE_BYTES if str(name or "").lower().endswith(".pdf") else MAX_FILE_BYTES


async def read_source(name, data, gemini_key):
    ext = os.path.splitext(name.lower())[1]
    readers = {".xlsx": read_xlsx, ".xlsm": read_xlsx, ".csv": read_csv, ".docx": read_docx, ".pptx": read_pptx}
    if ext in readers:
        return await asyncio.to_thread(readers[ext], name, data)
    if ext == ".pdf":
        return await read_pdf(name, data, gemini_key)
    return data.decode("utf-8-sig", errors="replace"), []


SCALE_WORDS = {"thousand": 1e3, "k": 1e3, "million": 1e6, "mn": 1e6, "billion": 1e9, "bn": 1e9,
               "trillion": 1e12, "tn": 1e12}


def _numbers_in(text):
    found = set()
    for raw, word in re.findall(r"(?<![\w.])(-?\d[\d,]*(?:\.\d+)?)(?:\s*([A-Za-z]+))?", text or ""):
        value = _number(raw)
        if value is not None:
            found.add(round(value, 4))
            scale = SCALE_WORDS.get(word.lower()) if word else None
            if scale:
                found.add(round(value * scale, 4))
    return found


def _allowed_variants(values):
    allowed = set()
    for v in values:
        for x in (v, v / 1000, v / 1e6, v / 1e9, v * 100):
            for digits in (0, 1, 2, 4):
                allowed.add(round(x, digits))
    return allowed


def describe_tables(tables):
    lines, figures = [], []
    for t in tables:
        lines.append(f'Table id "{t.id}": {len(t.rows)} rows. Columns:')
        for i, h in enumerate(t.header):
            values = [r[i] for r in t.rows if i < len(r) and r[i]]
            nums = [n for n in (_number(v) for v in values) if n is not None]
            if values and len(nums) >= 0.8 * len(values):
                lines.append(f'  - "{h}" (numeric): sum {_fmt(sum(nums))}, average {_fmt(sum(nums) / len(nums))}, '
                             f'min {_fmt(min(nums))}, max {_fmt(max(nums))}')
                figures += [sum(nums), sum(nums) / len(nums), min(nums), max(nums)]
            else:
                counts = {}
                for v in values:
                    counts[v] = counts.get(v, 0) + 1
                top = sorted(counts.items(), key=lambda kv: -kv[1])[:8]
                distinct = f"{len(counts)} distinct values"
                if 1 < len(counts) <= 30:
                    shares = ", ".join(f"{k}: {c} ({_fmt(100 * c / len(values))}%)" for k, c in top)
                    lines.append(f'  - "{h}" (text, {distinct}): {shares}')
                    figures += [c for _, c in top] + [100 * c / len(values) for _, c in top]
                else:
                    lines.append(f'  - "{h}" (text, {distinct}), e.g. ' + "; ".join(k for k, _ in top[:3]))
            figures.append(len(values))
        figures.append(len(t.rows))
    return "\n".join(lines), figures


def _fmt(value):
    value = float(value)
    if value.is_integer():
        return f"{int(value):,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _aggregate(nums, aggregate):
    if aggregate == "count":
        return len(nums)
    if not nums:
        return None
    if aggregate == "average":
        return sum(nums) / len(nums)
    if aggregate == "max":
        return max(nums)
    if aggregate == "min":
        return min(nums)
    return sum(nums)


def chart_data(tables, visual):
    table = next((t for t in tables if t.id == visual.get("table")), None)
    if table is None:
        raise ValueError(f"Unknown table {visual.get('table')!r}")
    ci = table.column(visual.get("category"))
    if ci is None:
        raise ValueError(f"Unknown column {visual.get('category')!r}")
    names = [v for v in (visual.get("values") or []) if v] or ([visual["value"]] if visual.get("value") else [])
    value_cols = []
    for name in names[:MAX_SERIES]:
        vi = table.column(name)
        if vi is None:
            raise ValueError(f"Unknown column {name!r}")
        value_cols.append(vi)
    si = table.column(visual.get("split_by")) if visual.get("split_by") else None
    if visual.get("split_by") and si is None:
        raise ValueError(f"Unknown column {visual.get('split_by')!r}")
    aggregate = (visual.get("aggregate") or ("sum" if value_cols else "count")).lower()
    if not value_cols:
        aggregate = "count"
    cells, order, split_order = {}, [], []
    for row in table.rows:
        key = row[ci].strip() if ci < len(row) else ""
        if not key:
            continue
        if key not in order:
            order.append(key)
        if si is not None:
            split = (row[si].strip() if si < len(row) else "") or "(blank)"
            if split not in split_order:
                split_order.append(split)
            vi = value_cols[0] if value_cols else None
            n = (_number(row[vi]) if vi < len(row) else None) if vi is not None else 1
            if n is not None:
                cells.setdefault((key, split), []).append(n)
        elif value_cols:
            for vi in value_cols:
                n = _number(row[vi]) if vi < len(row) else None
                if n is not None:
                    cells.setdefault((key, table.header[vi]), []).append(n)
        else:
            cells.setdefault((key, "count"), []).append(1)
    if si is not None:
        series_names = split_order
    elif value_cols:
        series_names = [table.header[vi] for vi in value_cols]
    else:
        series_names = ["count"]
    values = {k: _aggregate(v, aggregate) for k, v in cells.items()}
    totals = {k: sum(values.get((k, s)) or 0 for s in series_names) for k in order}
    keys = [k for k in order if any(values.get((k, s)) is not None for s in series_names)]
    kind = (visual.get("chart") or "column").lower()
    if (visual.get("order") or ("original" if kind in ("line", "area") else "value")) != "original":
        keys.sort(key=lambda k: -totals[k])
    top = max(1, min(int(visual.get("top") or 12), 12))
    shown = keys[:top]
    if len(series_names) > MAX_SERIES:
        series_totals = {s: sum(values.get((k, s)) or 0 for k in shown) for s in series_names}
        series_names = sorted(series_names, key=lambda s: -series_totals[s])[:MAX_SERIES]
    series = [(str(s), [round(values.get((k, s)) or 0, 2) for k in shown]) for s in series_names]
    if len(value_cols) == 1 and si is None:
        label = f"{aggregate} of {table.header[value_cols[0]]}" if aggregate != "count" else "count of rows"
    elif si is not None:
        measure = f"{aggregate} of {table.header[value_cols[0]]}" if value_cols and aggregate != "count" else "count"
        label = f"{measure} by {table.header[si]}"
    else:
        label = aggregate if value_cols else "count of rows"
    return shown, series, label, len(keys)


def table_rows(tables, visual, exact=False, most=40):
    """(header, rows, how many rows matched). exact: the full values, for an Excel export; otherwise as they read best.
    most: the most rows to give (a slide fits 40); None for every matching row."""
    table = next((t for t in tables if t.id == visual.get("table")), None)
    if table is None:
        raise ValueError(f"Unknown table {visual.get('table')!r}")
    columns = [c for c in (visual.get("columns") or table.header[:6]) if table.column(c) is not None][:7]
    if not columns:
        raise ValueError("No known columns")
    idx = [table.column(c) for c in columns]
    rows = table.rows
    for col, wanted in (visual.get("filter") or {}).items():
        ci = table.column(col)
        if ci is not None:
            rows = [r for r in rows if ci < len(r) and r[ci].strip().lower() == str(wanted).strip().lower()]
    si = table.column(visual.get("sort_by")) if visual.get("sort_by") else None
    if si is not None:
        def key(r):
            n = _number(r[si]) if si < len(r) else None
            return (0, n) if n is not None else (1, str(r[si] if si < len(r) else "").lower())
        rows = sorted(rows, key=key, reverse=bool(visual.get("descending", True)))
        if visual.get("descending", True):
            rows = [r for r in rows if _number(r[si] if si < len(r) else "") is not None] + \
                   [r for r in rows if _number(r[si] if si < len(r) else "") is None]
    top = max(1, int(visual.get("top") or 15))
    if most is not None:
        top = min(top, most)
    picked = [[(r[i] if exact else readable(r[i])) if i < len(r) else "" for i in idx] for r in rows[:top]]
    return [table.header[i] for i in idx], picked, len(rows)


class PicturesOff(ValueError):
    """VIRA's AI is Claude, which doesn't make pictures (AI_PICTURES)."""


async def _gemini(parts, gemini_key=None, *, json_out=False, image_aspect=None, model=None, text_fallback=False, purpose="presentation"):
    """One request to VIRA's AI, which is now Claude (claude_ai.py). The name and arguments are kept so every caller, including
    other people's branches, works unchanged: gemini_key, text_fallback and purpose are ignored, model only counts when it
    names a Claude model."""
    if image_aspect:
        raise PicturesOff("AI-made pictures are switched off")
    import claude_ai
    return await claude_ai.ask(parts, json_out=json_out, model=model if str(model or "").startswith("claude-") else None)


def _sections(text):
    parts = re.split(r"(?m)^(?=\[Sheet: )", text or "")
    return [p for p in parts if p.strip()] or [""]


def _source_block(sources):
    parts = [(i, sec) for i, s in enumerate(sources) for sec in _sections(s["text"])]
    budget, sizes = MAX_SOURCE_CHARS, {}
    pending = sorted(range(len(parts)), key=lambda k: len(parts[k][1]))
    while pending:
        share = max(1500, budget // len(pending))
        k = pending.pop(0)
        sizes[k] = min(len(parts[k][1]), share)
        budget -= sizes[k]
    blocks = {}
    for k, (i, sec) in enumerate(parts):
        if len(sec) > sizes[k]:
            kept = sec[:sizes[k]].rsplit("\n", 1)[0]
            hidden = sec[len(kept):].count("\n")
            sec = kept + f"\n(... {hidden:,} more rows/lines not shown here; totals and counts for this sheet are under TABLES)"
        blocks.setdefault(i, []).append(sec)
    return "\n\n".join(f'=== File: {s["name"]} ===\n' + "\n".join(blocks.get(i, [])) for i, s in enumerate(sources))


def _sheet_list(sources):
    lines = []
    for s in sources:
        sheets = re.findall(r"(?m)^\[Sheet: (.+)\]$", s["text"] or "")
        if len(sheets) > 1:
            lines.append(f'{s["name"]}: {len(sheets)} sheets: ' + "; ".join(sheets))
    return "\n".join(lines)


async def make_plan(request, sources, tables, gemini_key, previous_plan=None, pictures=None, choices=None):
    table_text, figures = describe_tables(tables)
    context = (f"USER REQUEST:\n{request or '(no instructions: make a clear summary deck)'}\n\n"
               + (f"SHEETS (cover every one):\n{_sheet_list(sources)}\n\n" if _sheet_list(sources) else "")
               + f"TABLES (for charts and tables):\n{table_text or '(none)'}\n\n"
               f"Calculated figures above may be quoted on slides.\n\nSOURCES:\n{_source_block(sources)}")
    parts = [{"text": PLAN_PROMPT}]
    if previous_plan:
        public = {**{k: v for k, v in previous_plan.items() if not k.startswith("_")},
                  "slides": [{"slide_number": s.get("_page") or n, **{k: v for k, v in s.items() if not k.startswith("_") and k != "slide_number"}}
                             for n, s in enumerate(previous_plan["slides"], 2)]}
        parts += [{"text": REVISE_PROMPT}, {"text": "CURRENT PLAN:\n" + json.dumps(public)}]
    parts.append({"text": context})
    if choices:
        parts.append({"text": "PRESENTATION CHOICES (the user picked these; they come before the defaults above):\n" + choices})
    for name, data in list((pictures or {}).items())[:MAX_PICTURES]:
        parts += [{"text": f"UPLOADED PICTURE: {name}"},
                  {"inlineData": {"mimeType": "image/jpeg", "data": base64.b64encode(_thumbnail(data)).decode()}}]
    if pictures:
        parts.append({"text": "UPLOADED PICTURES (use with visual type \"picture\"): " + "; ".join(pictures)})
    raw = await _gemini(parts, gemini_key, json_out=True, text_fallback=True)
    plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    if not isinstance(plan, dict) or not isinstance(plan.get("slides"), list) or not plan["slides"]:
        raise ValueError("The slide plan was empty")
    plan["slides"] = plan["slides"][:MAX_SLIDES]
    return plan, figures


def _norm(text):
    text = str(text or "").lower().replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


class Evidence:

    def __init__(self, sources, tables, calculated_text=""):
        lines = []
        for s in sources:
            lines += [l for l in s["text"].splitlines() if l.strip()]
        for t in tables:
            lines += ["\t".join(t.header)] + ["\t".join(map(readable, r)) for r in t.rows]
        lines += [l for l in re.split(r"[\n:;,]\s*", calculated_text or "") if l.strip()]
        self.lines = [_norm(l) for l in lines]
        self.whole = " ".join(self.lines)
        self.windows = [set(re.findall(r"[a-z0-9]+", " ".join(self.lines[i:i + 3]))) for i in range(len(self.lines))]

    def found(self, quote):
        quote = _norm(quote).strip(' ."\'')
        if len(quote) < 3:
            return False
        if quote in self.whole:
            return True
        words = [w for w in re.findall(r"[a-z0-9]+", quote) if len(w) > 2 or w.isdigit()]
        if len(set(words)) < 5:
            return False
        need = 0.9 * len(set(words))
        return any(len(set(words) & window) >= need for window in self.windows)

    def supports(self, evidence, text, figures_allowed):
        quotes = [q for q in (evidence or []) if isinstance(q, str) and q.strip()]
        if any(q.strip().lower() == "calculated" for q in quotes):
            return figures_allowed(text)
        return bool(quotes) and all(self.found(q) for q in quotes)


CALC_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")


def run_calculation(visual):
    values = {}
    for item in visual.get("inputs") or []:
        name, value = str(item.get("name") or ""), _number(item.get("value"))
        if not CALC_NAME_RE.match(name) or value is None:
            raise ValueError(f"Unusable input {item.get('name')!r}")
        values[name] = int(value) if float(value).is_integer() else value
    program = str(visual.get("program") or "")
    stray = sorted({n for n in calculator.literal_numbers(program) if abs(n) not in calculator.FREE_NUMBERS})
    if stray:
        raise ValueError("the method used numbers that are not in your data: " + ", ".join(_fmt(n) for n in stray[:5]))
    scope = calculator.run(program, values)
    labels, series = scope.get("labels"), scope.get("series")
    if not isinstance(labels, (list, tuple)) or not labels or len(labels) > 60:
        raise ValueError("the calculation gave no usable x-axis")
    if not isinstance(series, (list, tuple)) or not series:
        raise ValueError("the calculation gave no results")
    clean = []
    for entry in list(series)[:MAX_SERIES]:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2 or len(entry[1]) != len(labels):
            raise ValueError("a result series doesn't match the x-axis")
        numbers = []
        for v in entry[1]:
            if v is None:
                numbers.append(None)
            elif isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                numbers.append(round(float(v), 4))
            else:
                raise ValueError("a result is not a number")
        clean.append((str(entry[0])[:60], numbers))
    notes = [str(n)[:160] for n in (scope.get("notes") or [])[:4]] if isinstance(scope.get("notes"), (list, tuple)) else []
    figures = [v for _, vals in clean for v in vals if v is not None]
    figures += [n for line in notes for n in _numbers_in(line)]
    return {"labels": [str(l)[:20] for l in labels], "series": clean, "notes": notes, "figures": figures}


def _calc_note(visual, result, prefix=None):
    given = "; ".join(f"{i.get('label') or i.get('name')}: {_fmt(_number(i.get('value')))}" for i in visual.get("inputs") or [])
    prefix = prefix or "Calculated by VIRA only from your data"
    lines = [f"{prefix}: {given}." if given else f"{prefix}."]
    return "\n".join(lines + result["notes"])


def _needs_message(plan):
    needs = [str(n).strip() for n in plan.get("needs_from_user") or [] if str(n).strip()]
    if not needs:
        return ""
    return ("To complete the calculation(s) I need the following from you, as I don't make up figures:\n"
            + "\n".join(f"- {n[:200]}" for n in needs[:6]) + "\nReply with the value(s) and I'll add them.")


def _check_calculations(plan, allowed, warnings, unit="Slide", offset=1):
    def given(value):
        n = _number(value)
        return n is not None and any(round(n, d) in allowed for d in (0, 1, 2, 4))

    figures = []
    for n, slide in enumerate(plan.get("slides") or [], 1):
        visual = slide.get("visual") or {}
        if visual.get("type") != "calculation":
            continue
        guessed = [str(a.get("label") or a.get("name")) for a in visual.get("assumptions") or [] if isinstance(a, dict)]
        if guessed:
            slide["visual"] = None
            plan.setdefault("needs_from_user", [])
            plan["needs_from_user"] += [g for g in guessed if g not in plan["needs_from_user"]]
            continue
        missing = [str(i.get("label") or i.get("name")) for i in visual.get("inputs") or [] if not given(i.get("value"))]
        if missing:
            slide["visual"] = None
            warnings.append(f"{unit} {n + offset}: removed a calculation that used values not in your message or files "
                            f"({'; '.join(missing[:3])}).")
            continue
        try:
            result = run_calculation(visual)
        except Exception as ex:
            print(f"[PPT] Calculation skipped: {type(ex).__name__}: {ex}")
            slide["visual"] = None
            warnings.append(f"{unit} {n + offset}: the calculation couldn't be completed ({ex}).")
            continue
        slide["_calc"] = result
        figures += result["figures"]
    return figures


def _chart_figures(plan, tables):
    found = []
    for slide in plan.get("slides") or []:
        visual = slide.get("visual") or {}
        if visual.get("type") != "chart":
            continue
        try:
            _, series, _, _ = chart_data(tables, visual)
        except Exception:
            continue
        for _, values in series:
            whole = sum(v for v in values if v)
            found += [v for v in values if v] + ([whole] + [100 * v / whole for v in values if v] if whole else [])
    return found


def verify_plan(plan, sources, tables, figures, pictures=None, unit="Slide", offset=1):
    pictures, used_pictures = pictures or {}, set()
    allowed = _allowed_variants(_numbers_in("\n".join(s["text"] for s in sources) + "\n" + " ".join(s["name"] for s in sources))
                                | {round(f, 4) for f in list(figures) + _chart_figures(plan, tables)}
                                | _numbers_in("\n".join("\t".join(t.header) + "\n" + "\n".join("\t".join(r) for r in t.rows) for t in tables)))

    def unknown(text):
        return sorted({n for n in _numbers_in(text) if abs(n) > 10 and round(n, 4) not in allowed and round(n) not in allowed})

    evidence = Evidence(sources, tables, describe_tables(tables)[0])
    figures_allowed = lambda text: not unknown(text)
    warnings, unsupported = [], 0
    allowed |= _allowed_variants(_check_calculations(plan, allowed, warnings, unit, offset))
    for n, slide in enumerate(plan["slides"], 1):
        if unknown(slide.get("title") or ""):
            visual = slide.get("visual") or {}
            heading = next((s.get("heading") for s in slide.get("sections") or [] if s.get("heading")), None)
            slide["title"] = (visual.get("title") if not unknown(visual.get("title") or "") else None) or heading or "Key findings"
            unsupported += 1
        if slide.get("subtitle") and (unknown(slide["subtitle"]) or
                                      not evidence.supports(slide.get("subtitle_evidence"), slide["subtitle"], figures_allowed)):
            slide["subtitle"] = None
            unsupported += 1
        for section in slide.get("sections") or []:
            kept = []
            for item in section.get("items") or []:
                item = item if isinstance(item, dict) else {"text": str(item), "highlight": False}
                bad = unknown(item.get("text"))
                if bad:
                    warnings.append(f"{unit} {n + offset}: removed a point with {', '.join(_fmt(b) for b in bad)}, which isn't in your files.")
                elif not evidence.supports(item.get("evidence"), item.get("text"), figures_allowed):
                    unsupported += 1
                    print("[PPT] An unsupported point was removed")              # never the slide text
                else:
                    kept.append(item)
            section["items"] = kept
        slide["sections"] = [s for s in slide.get("sections") or [] if s.get("items")]
        visual = slide.get("visual") or {}
        if visual.get("type") == "summary_table":
            cells = " ".join(str(c) for row in visual.get("rows") or [] for c in row)
            if unknown(cells) or not visual.get("rows"):
                slide["visual"] = None
                warnings.append(f"{unit} {n + offset}: removed a summary table with figures I couldn't find in your files.")
        elif visual.get("type") == "summary_chart":
            categories = [str(c) for c in visual.get("categories") or []]
            series = [s for s in visual.get("series") or [] if isinstance(s, dict)]
            numbers = [str(v) for s in series for v in (s.get("values") or [])]
            shaped = bool(categories) and bool(series) and all(len(s.get("values") or []) == len(categories) for s in series) \
                and all(_number(v) is not None for v in numbers)
            labels = " ".join(categories + [str(s.get("name") or "") for s in series])
            if not shaped or unknown(" ".join(numbers)) or unknown(labels) or \
                    not evidence.supports(visual.get("evidence"), " ".join(numbers), figures_allowed):
                slide["visual"] = None
                warnings.append(f"{unit} {n + offset}: removed a chart whose figures I couldn't find in your files.")
        elif visual.get("type") == "kpis":
            cards = [c for c in visual.get("cards") or [] if isinstance(c, dict) and str(c.get("value") or "").strip()]
            kept = [c for c in cards[:4] if not unknown(f"{c.get('value')} {c.get('label') or ''}")
                    and evidence.supports(c.get("evidence"), f"{c.get('value')} {c.get('label') or ''}", figures_allowed)]
            if len(kept) < len(cards[:4]):
                warnings.append(f"{unit} {n + offset}: removed {len(cards[:4]) - len(kept)} KPI figure(s) I couldn't find in your files.")
            visual["cards"] = kept
            if not kept:
                slide["visual"] = None
        elif visual.get("type") == "flow":
            steps = [s for s in visual.get("steps") or [] if isinstance(s, dict) and (s.get("label") or s.get("text"))]
            kept = [s for s in steps[:6] if not unknown(f"{s.get('label') or ''} {s.get('text') or ''}")
                    and evidence.supports(s.get("evidence"), f"{s.get('label') or ''} {s.get('text') or ''}", figures_allowed)]
            unsupported += len(steps[:6]) - len(kept)
            visual["steps"] = kept
            if len(kept) < 2:
                slide["visual"] = None
        elif visual.get("type") == "picture":
            if visual.get("file") not in pictures:
                slide["visual"] = None
            elif visual["file"] in used_pictures:
                slide["visual"] = None
            else:
                used_pictures.add(visual["file"])
                if visual.get("caption") and unknown(visual["caption"]):
                    visual["caption"] = None
        if slide.get("notes") and unknown(slide["notes"]):
            slide["notes"] = " ".join(s for s in re.split(r"(?<=[.!?])\s+", slide["notes"]) if not unknown(s))
    plan["slides"] = [s for s in plan["slides"] if s.get("sections") or s.get("visual")]
    if unsupported:
        warnings.append(f"Removed {unsupported} point(s) I couldn't trace back to your files, so everything left is from them.")
    for key in ("title", "subtitle"):
        if unknown(plan.get(key) or ""):
            warnings.append(f"Please check the deck {key}, it has a number I couldn't find in your files.")
    if not plan["slides"]:
        raise ValueError("Nothing in the plan could be traced to the files")
    return warnings


IMAGE_STYLE = ("Modern professional photograph for a corporate presentation, natural light, clean composition, "
               "blue and orange tones where natural. No text, no letters, no logos, no brand names, no identifiable real people. ")


async def make_images(plan, gemini_key, conversation_id, limit=MAX_IMAGES):
    if not AI_PICTURES:                                   # an "image" visual the plan still asked for: that slide has no picture
        for slide in plan["slides"]:
            if (slide.get("visual") or {}).get("type") == "image":
                slide["visual"] = None
        return []
    jobs = []
    for slide in plan["slides"]:
        visual = slide.get("visual") or {}
        if visual.get("type") == "image" and visual.get("prompt") and len(jobs) < limit:
            aspect = "1:1" if slide.get("sections") else "16:9"
            jobs.append((slide, visual["prompt"], aspect))
    semaphore = asyncio.Semaphore(4)

    async def one(slide, prompt, aspect):
        key = (conversation_id, prompt, aspect)
        if key in _image_cache:
            slide["_image"] = _image_cache[key]
            return None
        async with semaphore:
            try:
                raw = await _gemini([{"text": IMAGE_STYLE + prompt}], gemini_key, image_aspect=aspect)
                slide["_image"] = _image_cache[key] = _compress(raw)
                return None
            except Exception as ex:
                print(f"[PPT] Image failed: {type(ex).__name__}: {ex}")
                return f"Couldn't create the image for \"{slide.get('title', '')[:40]}\", so that slide has no picture."

    results = await asyncio.gather(*(one(*job) for job in jobs))
    for slide in plan["slides"]:
        if (slide.get("visual") or {}).get("type") == "image" and "_image" not in slide:
            slide["visual"] = None
    return [r for r in results if r]


def design_choices(design):
    """The user's presentation choices (ppt_wizard) as instructions for the slide plan, or None."""
    if not design:
        return None
    lines = []
    if design.get("slides"):
        lines.append(f"- SLIDE COUNT: exactly {design['slides']} content slides in \"slides\" (the cover, agenda and closing "
                     "slides are added automatically and do not count). Spread or merge topics to reach that number.")
    if design.get("style") in ("image", "mixed") and not AI_PICTURES:
        lines.append("- STYLE: " + ("image-based" if design["style"] == "image" else "text and images") + ", but VIRA can't make "
                     "new pictures: use the uploaded pictures where they fit (fewer words on those slides), and never \"image\" "
                     "visuals. The other slides are normal text slides, with charts, KPI cards, flows or tables where the data "
                     "calls for them.")
    elif design.get("style") == "image":
        lines.append(f"- STYLE: image-based. Give about two out of three slides (at most {MAX_IMAGES_IMAGE_BASED}) a picture: an "
                     "uploaded picture where one fits, otherwise an \"image\" visual with a specific prompt for that slide. "
                     "Fewer words: a picture slide has ONE section with 2-3 short bullets (max 12 words each, no sub-points), "
                     "or no bullets at all so the picture fills the slide behind the title. Keep text-only slides to 3-4 "
                     "short points too. Charts, KPI cards, flows and tables still go where the data calls for them.")
    elif design.get("style") == "mixed":
        lines.append(f"- STYLE: text and images (both). Give about half of the slides (at most {MAX_IMAGES_MIXED}) a picture: an "
                     "uploaded picture where one fits, otherwise an \"image\" visual with a specific prompt for that slide; spread "
                     "them through the deck rather than bunching them. A picture slide has ONE section with 2-4 short bullets "
                     "(max 14 words each). The other slides are full text slides: normal sections and points, with charts, KPI "
                     "cards, flows or tables where the data calls for them.")
    elif design.get("style") == "text":
        lines.append("- STYLE: text-based. Do not use \"image\" visuals (uploaded pictures only if the user asks for them). "
                     "Use charts, KPI cards, flows or tables only where the content calls for them.")
    return "\n".join(lines) or None


async def cover_image(plan, gemini_key, conversation_id):
    """A picture for the cover of an image-based deck (None if it can't be made)."""
    if not AI_PICTURES:
        return None
    prompt = (f"A striking, uncluttered cover picture for a presentation titled \"{plan.get('title') or ''}\""
              + (f" ({plan['subtitle']})" if plan.get("subtitle") else "") + ". Leave calm space, no text.")
    key = (conversation_id, prompt, "3:4")
    if key in _image_cache:
        return _image_cache[key]
    try:
        raw = await _gemini([{"text": IMAGE_STYLE + prompt}], gemini_key, image_aspect="3:4")
        _image_cache[key] = _compress(raw)
        return _image_cache[key]
    except Exception as ex:
        print(f"[PPT] Cover image failed: {type(ex).__name__}: {ex}")
        return None


def _thumbnail(data):
    from PIL import Image
    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.thumbnail((768, 768))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=75)
    return out.getvalue()


def _compress(raw):
    from PIL import Image
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    image.thumbnail((1600, 1600))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


def generated_by(user):
    who = str((user or {}).get("name") or (user or {}).get("email") or "").strip()
    return f"Generated by VIRA for {who}" if who else "Generated by VIRA"


def build_deck(plan, tables, pictures=None, footer=None):
    """The .pptx for a slide plan, in the design chosen for it (plan["_design"]: look, logo, style; see ppt_design)."""
    import ppt_design
    return ppt_design.build(plan, tables, pictures, footer, plan.get("_design"))


def _pages(slide_plan, tables, pictures=None, geometry=None):
    """The slide's pages: text split to fit, its visual rendered (tables split over pages). geometry (ppt_design) gives the
    text widths and heights of the layout; the defaults suit a full 16:9 slide."""
    g = geometry or {"text": TEXT_COL_WIDTH, "wide_text": WIDE_TEXT_WIDTH, "full": FULL_WIDTH,
                     "height_sub": CONTENT_BOTTOM - CONTENT_TOP, "height": CONTENT_BOTTOM - CONTENT_TOP_NO_SUB}
    pictures = pictures or {}
    visual = slide_plan.get("visual") or None
    sections = slide_plan.get("sections") or []
    has_sub = bool(slide_plan.get("subtitle"))
    height = g["height_sub"] if has_sub else g["height"]
    rendered_visual = None
    if visual:
        try:
            if visual.get("type") == "chart":
                cats, series, label, total = chart_data(tables, visual)
                rendered_visual = {"type": "chart", "kind": visual.get("chart") or "column", "categories": cats, "series": series,
                                   "title": visual.get("title") or label,
                                   "note": f"Top {len(cats)} of {total}" if total > len(cats) else ""}
            elif visual.get("type") == "summary_chart":
                cats = [str(c) for c in visual["categories"]][:12]
                series = [(str(s.get("name") or visual.get("title") or "Value"), [_number(v) for v in s["values"]][:len(cats)])
                          for s in visual["series"][:MAX_SERIES]]
                rendered_visual = {"type": "chart", "kind": visual.get("chart") or "column", "categories": cats, "series": series,
                                   "title": visual.get("title") or "", "note": ""}
            elif visual.get("type") == "calculation":
                result = slide_plan.get("_calc") or run_calculation(visual)
                note = _calc_note(visual, result, slide_plan.get("_calc_label"))
                kind = visual.get("chart") or ("line" if len(result["series"]) > 1 else "area")
                rendered_visual = {"type": "chart", "kind": kind, "categories": result["labels"], "series": result["series"],
                                   "title": visual.get("title") or "", "note": note,
                                   "note_height": min(3.2, 0.45 * (note.count("\n") + 1) + 0.4),
                                   "labels": len(result["labels"]) <= 15}
            elif visual.get("type") == "kpis":
                rendered_visual = {"type": "kpis", "cards": visual["cards"]}
            elif visual.get("type") == "flow":
                rendered_visual = {"type": "flow", "style": visual.get("style") or "process", "steps": visual["steps"]}
            elif visual.get("type") == "picture" and visual.get("file") in pictures:
                rendered_visual = {"type": "image", "data": pictures[visual["file"]], "caption": visual.get("caption")}
            elif visual.get("type") == "table":
                header, rows, total = table_rows(tables, visual)
                rendered_visual = {"type": "table", "header": header, "rows": rows, "title": visual.get("title") or "",
                                   "note": f"Showing {len(rows)} of {total} rows" if total > len(rows) else ""}
            elif visual.get("type") == "summary_table":
                header = [str(h) for h in visual.get("header") or []][:7]
                rows = [[str(c) for c in (r + [""] * len(header))[:len(header)]] for r in visual.get("rows") or []][:40]
                if header and rows:
                    rendered_visual = {"type": "table", "header": header, "rows": rows, "title": visual.get("title") or "", "note": ""}
            elif visual.get("type") == "image" and slide_plan.get("_image"):
                rendered_visual = {"type": "image", "data": slide_plan["_image"]}
        except Exception as ex:
            print(f"[PPT] Visual skipped: {type(ex).__name__}: {ex}")
            slide_plan.setdefault("_warnings", []).append(f"\"{slide_plan.get('title', '')[:40]}\": the chart/table couldn't be built ({ex}).")
    if rendered_visual and visual.get("type") == "calculation":
        rendered_visual["wide"] = True
    width = (g["wide_text"] if rendered_visual.get("wide") else g["text"]) if (rendered_visual and sections) else g["full"]
    size, chunks = _fit_text(sections, width, height, g.get("sizes"))
    pages = []
    table_pages = [rendered_visual]
    if rendered_visual and rendered_visual["type"] == "table":
        row_h = 0.62 if not sections else 0.56
        per_page = max(5, int((height - 0.8 - 0.7) / row_h) - 1)
        rows = rendered_visual["rows"]
        table_pages = [dict(rendered_visual, rows=rows[i:i + per_page]) for i in range(0, max(len(rows), 1), per_page)]
    for i in range(max(len(chunks), len(table_pages))):
        title = slide_plan.get("title") or ""
        pages.append({"title": title + (" (cont.)" if i else ""), "subtitle": slide_plan.get("subtitle") if i == 0 else None,
                      "sections": chunks[i] if i < len(chunks) else [], "size": size,
                      "visual": table_pages[i] if i < len(table_pages) else None,
                      "notes": slide_plan.get("notes") if i == 0 else None})
    return pages


def _estimate_height(sections, width_cm, size):
    char_cm = size * 0.0205
    line_cm = size * 0.0353 * 1.18
    per_line = max(10, int(width_cm / char_cm) - 4)
    total = 0.0
    for s in sections:
        if s.get("heading"):
            total += line_cm * 1.15 + 0.15
        for item in s.get("items") or []:
            total += math.ceil(max(1, len(item.get("text", ""))) / per_line) * line_cm + _item_spacing(size) * 0.0353
        total += 0.35
    return total


def _item_spacing(size):
    return 10 if size >= 20 else 7 if size >= 18 else 3


def _fit_text(sections, width, height, sizes=None):
    if not sections:
        return 16, [[]]
    sizes = sizes or ((20, 18, 16, 14, 13, 12) if width >= FULL_WIDTH else (18, 16, 14, 13, 12))
    for size in sizes:
        if _estimate_height(sections, width, size) <= height:
            return size, [sections]
    size, pages, current = 12, [], []
    for s in sections:
        for item in s.get("items") or [None]:
            candidate = current + [{"heading": s.get("heading") if not any(c.get("_of") is s for c in current) else None,
                                    "style": s.get("style"), "items": [item] if item else [], "_of": s}]
            if current and _estimate_height(_merge(candidate), width, size) > height:
                pages.append(_merge(current))
                current = [{"heading": s.get("heading"), "style": s.get("style"), "items": [item] if item else [], "_of": s}]
            else:
                current = candidate
    if current:
        pages.append(_merge(current))
    return size, pages


def _merge(parts):
    merged = []
    for p in parts:
        if merged and merged[-1]["_of"] is p["_of"]:
            merged[-1]["items"] += p["items"]
        else:
            merged.append({"heading": p["heading"], "style": p["style"], "items": list(p["items"]), "_of": p["_of"]})
    return merged


CHART_KINDS = {"column": "COLUMN_CLUSTERED", "clustered_column": "COLUMN_CLUSTERED", "bar": "BAR_CLUSTERED",
               "clustered_bar": "BAR_CLUSTERED", "stacked_column": "COLUMN_STACKED", "stacked_bar": "BAR_STACKED",
               "line": "LINE_MARKERS", "area": "AREA", "pie": "PIE", "doughnut": "DOUGHNUT", "donut": "DOUGHNUT"}


def _ensure_tables(connect):
    global _tables_ready
    if _tables_ready:
        return
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='PptDecks' AND xtype='U')
            CREATE TABLE PptDecks (
                DeckId INT IDENTITY(1,1) PRIMARY KEY,
                CreatedAt DATETIME2 DEFAULT GETDATE(),
                UserEmail NVARCHAR(320) NULL,
                UserObjectId NVARCHAR(64) NULL,
                ConversationId NVARCHAR(400) NULL,
                Request NVARCHAR(MAX) NULL,
                SourcesJson NVARCHAR(MAX) NULL,
                PlanJson NVARCHAR(MAX) NULL,
                SlideCount INT NULL,
                ImageCount INT NULL,
                WarningsJson NVARCHAR(MAX) NULL,
                FileName NVARCHAR(400) NULL,
                Content VARBINARY(MAX) NULL,
                RevisionOf INT NULL,
                ExportedAt DATETIME2 NULL
            )""")
    _tables_ready = True


def _save_deck(connect, user, request, sources, plan, slide_count, image_count, warnings, file_name, content, revision_of):
    _ensure_tables(connect)
    clean_plan = {k: v for k, v in plan.items() if not k.startswith("_")}         # no picture bytes (_cover_image) in the record
    clean_plan["slides"] = [{k: v for k, v in s.items() if not k.startswith("_")} for s in plan["slides"]]
    if plan.get("_design"):
        clean_plan["design"] = {k: v for k, v in plan["_design"].items() if k not in ("logo_data", "template_data")}
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
            INSERT INTO PptDecks (UserEmail, UserObjectId, ConversationId, Request, SourcesJson, PlanJson, SlideCount, ImageCount,
                                  WarningsJson, FileName, Content, RevisionOf)
            OUTPUT INSERTED.DeckId VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (user["email"], user["object_id"], user["conversation_id"],
                            chatlog_crypto.encrypt((request or "")[:4000], "Request", "PptDecks"),
                            json.dumps([{k: s[k] for k in ("name", "size", "sha256")} for s in sources]),
                            json.dumps(clean_plan, default=lambda o: None), slide_count, image_count, json.dumps(warnings), file_name[:400], content,
                            revision_of))
            return int(cursor.fetchone()[0])


def _recent_deck_in_chat(connect, conversation_id):
    _ensure_tables(connect)
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT TOP 1 DeckId FROM PptDecks WHERE ConversationId = ? AND CreatedAt > DATEADD(second, ?, GETDATE())",
                           (conversation_id, -CACHE_SECONDS))
            return cursor.fetchone() is not None


def _load_deck(connect, deck_id, object_id):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT FileName, Content FROM PptDecks WHERE DeckId = ? AND UserObjectId = ?", (deck_id, object_id))
            row = cursor.fetchone()
    return (row[0], bytes(row[1])) if row else None


def _mark_exported(connect, deck_id):
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE PptDecks SET ExportedAt = GETDATE() WHERE DeckId = ?", (deck_id,))


def _clip(text, limit):
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\u2026"


async def ask_new_or_update(context, kind, label, previous_title, payload):
    for key in [k for k, v in _choices.items() if time.time() - v["at"] > CHOICE_SECONDS]:
        _choices.pop(key, None)
    token = uuid.uuid4().hex
    owner = getattr(getattr(context.activity, "from_property", None), "aad_object_id", None)
    _choices[token] = {"kind": kind, "payload": payload, "owner": owner, "at": time.time()}
    title = _clip(previous_title or f"your last {label}", 60)
    card = {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
        "body": [
            {"type": "TextBlock", "text": f"Update the last {label} or create a new one?", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "wrap": True, "spacing": "Small",
             "text": f"You already have **{title}** from earlier in this chat. Should I add this to it, or make a separate new {label}?"},
        ],
        "actions": [
            {"type": "Action.Submit", "title": f"Update \"{_clip(previous_title or 'last ' + label, 30)}\"",
             "data": {CHOICE_KEY: kind, "mode": "update", "id": token}},
            {"type": "Action.Submit", "title": f"Create a new {label}", "style": "positive",
             "data": {CHOICE_KEY: kind, "mode": "new", "id": token}},
        ],
    }
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)]))


async def take_choice(context, kind):
    value = getattr(context.activity, "value", None)
    if not isinstance(value, dict) or value.get(CHOICE_KEY) != kind:
        return None
    entry = _choices.pop(str(value.get("id") or ""), None)
    owner = getattr(getattr(context.activity, "from_property", None), "aad_object_id", None)
    if not entry or time.time() - entry["at"] > CHOICE_SECONDS or (entry["owner"] and entry["owner"] != owner):
        await context.send_activity("That choice has expired. Please send your request again.")
        return False
    return value.get("mode"), entry["payload"]


REQUEST_SECONDS = 1800
PENDING_SECONDS = 900
SWITCH_RE = re.compile(r"\b(ppt|pptx|power\s?point|presentation|slide\s?deck|slides)\b", re.I)
_requests = BoundedDict(500)


# ---------------------------------------------------------------- a first draft from a topic only
# "Create a presentation about cyber security awareness" gives a topic but no content. VIRA then writes briefing notes
# on the topic from general knowledge and builds the deck or document from those notes, like from any other source (so
# every point still needs evidence from them). The user is told it is a draft from general knowledge, to be checked.
TOPIC_RE = re.compile(r"\b(?:about|on|regarding|covering|titled|called|explaining|introducing|for)\s+(.+)", re.I | re.S)
NO_TOPIC_RE = re.compile(r"^(this|that|these|those|it|them|the above|above|my|the)(\s+(file|files|document|documents|doc|"
                         r"data|information|info|answer|result|results|deck|presentation|pdf|attachment))?\W*$", re.I)
REFERS_BACK_RE = re.compile(r"\b(this|that|these|those|above|same|previous|earlier|last answer)\b", re.I)
DRAFT_SOURCE = "VIRA draft (general knowledge)"
DRAFT_NOTE = ("You gave me a topic only, so I'm writing a first draft from general knowledge, not from company documents. "
              "Please check it before sharing. To use your own content instead, upload the file(s) or paste the points with "
              "your request.")
DRAFT_PROMPT = """Write detailed briefing notes that a {kind} will be built from.
Topic and request: {request}

- Plain text with short headings and bullet points, 700 to 1100 words, for a professional workplace audience.
- Cover: what it is and why it matters; the key ideas explained clearly; practical steps, good practices and common
  mistakes; roles and responsibilities in general terms; and a short closing summary.
- Use well-established general knowledge only. Do NOT invent statistics, figures, dates, studies, laws, quotes, company
  names, product names or named people. Where company-specific details belong (policies, contacts, systems, dates, numbers),
  write a placeholder in square brackets, e.g. [Add your company's reporting contact].
- If the request asks for a number of slides or pages, an audience or a tone, plan the notes for that.
- Write in English unless the request names another language; then write in that language."""


def topic_of(text):
    """The topic of a create request ("... about X"), or "" when it names none or points at earlier content."""
    match = TOPIC_RE.search(request_part(text or ""))
    topic = " ".join((match.group(1) if match else "").split()).strip(" .?!\"'")
    if len(re.findall(r"\w+", topic)) < 1 or NO_TOPIC_RE.match(topic):
        return ""
    return topic[:200]


def refers_back(text):
    """The request points at something earlier in the chat ("make slides of this", "put that in a document")."""
    return bool(REFERS_BACK_RE.search(text or "") or re.search(r"\bit\b", text or ""))   # lower-case "it" only, not "IT"


async def general_draft(request, kind, gemini_key):
    """A source with briefing notes on the requested topic, written from general knowledge; None when it fails."""
    try:
        notes = (await _gemini([{"text": DRAFT_PROMPT.format(kind=kind, request=request)}], gemini_key) or "").strip()
    except Exception as ex:
        print(f"[Draft] Writing the general-knowledge draft failed: {type(ex).__name__}: {ex}")
        return None
    if len(re.findall(r"\w+", notes)) < 80:
        return None
    return {"name": DRAFT_SOURCE, "text": notes, "size": len(notes), "sha256": hashlib.sha256(notes.encode()).hexdigest()}


def remember_request(activity, kind, text, files=None):
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    if conversation_id and owner and _is_personal_chat(activity):
        _requests[conversation_id] = {"owner": owner, "kind": kind, "text": text or "", "files": list(files or []), "at": time.time()}


def _recent_request(activity, kinds, seconds):
    entry = _requests.get(getattr(getattr(activity, "conversation", None), "id", None))
    owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    if not entry or entry["owner"] != owner or entry["kind"] not in kinds or time.time() - entry["at"] > seconds:
        return None
    return entry


COMMAND_RE = re.compile(r"^\s*(show|list|check|send|reply|schedule|book|cancel|delete|create|make|raise|open|find|search|"
                        r"get|give|what|how|why|where|when|which|who|can|could|do|does|is|are|hi|hello|hey|thanks?|thank you|"
                        r"ok|okay|no|yes|stop|never ?mind|forget it|approve|reject|translate|summari[sz]e)\b", re.I)


def _looks_like_topic(text):
    """A short topic sent on its own ("phishing awareness", "about our Q3 results"), not a new command or a question."""
    words = len(re.findall(r"\w+", text or ""))
    return 1 <= words <= 12 and "\n" not in (text or "").strip() and not COMMAND_RE.match(text or "") \
        and not (text or "").strip().endswith("?")


async def handle_pending(context, get_user_email, connect, gemini_key) -> bool:
    """The topic sent after "What should the Word document be about?" gets a first draft (presentations ask their questions
    in ppt_wizard)."""
    activity = context.activity
    if isinstance(getattr(activity, "value", None), dict):
        return False
    pending = _recent_request(activity, ("doc_pending",), PENDING_SECONDS)
    if not pending:
        return False
    text = (getattr(activity, "text", None) or "").strip()
    if _attachments(activity) or not _looks_like_topic(text):
        return False
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    _requests.pop(conversation_id, None)
    import doc_module
    user = await doc_module._doc_user(context, get_user_email, conversation_id)
    if user is None:
        return True
    return await doc_module._doc_start(context, "new", f"{pending['text']} about {re.sub(r'^(about|on)\s+', '', text, flags=re.I)}",
                                       [], None, None, False, user, connect, gemini_key)

def request_part(text):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if len(lines) <= 1:
        return (text or "").strip()
    intro = lines[:2] if len(re.findall(r"\w+", lines[0])) <= 3 else lines[:1]
    last = lines[-1:] if not re.match(r"([-*•·▪●]|\d+[.)]|[^:]{1,40}:\s)", lines[-1]) else []
    return "\n".join(dict.fromkeys([line.split(":", 1)[0] for line in intro] + last))


def _attachments(activity):
    return [a for a in activity.attachments or [] if getattr(a, "content_type", "") == FILE_DOWNLOAD_INFO]


def _deck_file_name(plan):
    return (re.sub(r"[^A-Za-z0-9 _-]+", "", plan.get("title") or "Presentation").strip()[:60] or "Presentation") + ".pptx"


async def handle_ppt_activity(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    chosen = await take_choice(context, "ppt")
    if chosen is False:
        return True
    if chosen:
        mode, payload = chosen
        cached = _cache.get(conversation_id)
        if mode == "update" and cached is None:
            await context.send_activity("I no longer have your last presentation (it expired or VIRA was restarted), so I'll "
                                        "create a new one.")
            mode = "new"
        user = await _ppt_user(context, get_user_email, conversation_id)
        if user is None:
            return True
        return await _start(context, mode, payload["text"], payload["files"], cached, user, connect, gemini_key)
    text = (getattr(activity, "text", None) or "").strip()
    import doc_module
    targeted = doc_module.SOURCE_RE.sub(" ", text)
    if not CREATE_RE.search(text) and (doc_module.CREATE_RE.search(targeted) or doc_module.CONVERT_RE.search(targeted)):
        return False
    files = _attachments(activity)
    cached = _cache.get(conversation_id)
    if cached and time.time() - cached["at"] > CACHE_SECONDS:
        _cache.pop(conversation_id, None)
        cached = None
    explicit = bool(CREATE_RE.search(text))
    refers_back = not explicit or bool(re.search(r"\b(it|this|that|same|instead|output|not)\b", text, re.I))
    previous = None if files or not refers_back else _recent_request(activity, ("excel", "doc"), REQUEST_SECONDS)
    if previous and SWITCH_RE.search(text) and len(re.findall(r"\w+", text)) <= 15 \
            and not re.match(r"\s*(how|what|why|where|when|which|who|do|does|is|are)\b", text, re.I) \
            and (cached is None or previous["at"] > cached["at"]):
        user = await _ppt_user(context, get_user_email, conversation_id)
        if user is None:
            return True
        _requests.pop(conversation_id, None)
        request = "Create a PowerPoint presentation from this request: " + previous["text"]
        import ppt_wizard                                  # the user still picks logo, look, style and slide count
        return await ppt_wizard.begin(context, request, previous["files"], user, connect, gemini_key,
                                      pasted=previous["text"] or None)
    is_create = explicit or (bool(files) and bool(MENTION_RE.search(text)))
    pictures_only = bool(files) and all(_is_picture(getattr(f, "name", "")) for f in files)
    looks_like_change = (not files or (pictures_only and cached is not None)) and bool(SLIDE_REF_RE.search(text)) \
        and bool(REVISE_RE.search(text)) and not NEW_DECK_RE.search(text)
    reply_newer = cached is not None and knowledge_memory.newer_than(
        knowledge_memory.recall(conversation_id, getattr(getattr(activity, "from_property", None), "aad_object_id", None)),
        cached["at"])
    follow_up = not files and cached is not None and time.time() - cached["at"] < FOLLOW_UP_SECONDS and not reply_newer \
        and bool(FOLLOW_UP_RE.search(text)) and not NEW_DECK_RE.search(text) \
        and not re.match(r"\s*(how|what|why|where|when|which|can you explain)\b", text, re.I)
    answers_need = not files and cached is not None and not reply_newer \
        and bool(cached["plan"].get("needs_from_user") or cached["plan"].get("message_to_user")) \
        and bool(_numbers_in(text)) and time.time() - cached["at"] < FOLLOW_UP_SECONDS
    is_revision = (looks_like_change or follow_up or answers_need) and cached is not None
    if looks_like_change and cached is None and not explicit and conversation_id:
        try:
            recent = await asyncio.to_thread(_recent_deck_in_chat, connect, conversation_id)
        except Exception as ex:
            print(f"[PPT] Recent deck check failed: {type(ex).__name__}: {ex}")
            recent = False
        if recent:
            await context.send_activity("I no longer have the files for your last presentation (VIRA was restarted), so I can't "
                                        "change it. Please upload the file(s) again with your change in the same message, e.g. "
                                        "*\"Make a 6-slide summary of this, with an image on slide 3\"*.")
            return True
    if explicit and cached is not None and not pictures_only:
        mode = "new" if NEW_DECK_RE.search(text) else "update" if UPDATE_RE.search(text) else "ask"
        owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
        knowledge = knowledge_memory.recall(conversation_id, owner)
        if mode == "ask" and not files and knowledge_memory.newer_than(knowledge, cached["at"]) \
                and knowledge_memory.is_short_request(text):
            mode = "new"
    elif is_revision:
        mode = "update"
    elif is_create:
        mode = "new"
    else:
        return False
    import access_module                                   # roles and permissions
    if not await access_module.allowed_in_turn(context, "presentation", "revise" if is_revision and not is_create else "create"):
        return True
    user = await _ppt_user(context, get_user_email, conversation_id)
    if user is None:
        return True
    if mode == "ask":
        await ask_new_or_update(context, "ppt", "presentation", cached["plan"].get("title"), {"text": text, "files": files})
        return True
    return await _start(context, mode, text, files, cached, user, connect, gemini_key)


async def _ppt_user(context, get_user_email, conversation_id):
    activity = context.activity
    sender = getattr(activity, "from_property", None)
    object_id = getattr(sender, "aad_object_id", None)
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("Presentations can only be created in a 1:1 chat with VIRA.")
        return None
    return {"email": await get_user_email(context, []), "object_id": object_id, "name": getattr(sender, "name", None),
            "conversation_id": conversation_id}


def known_content(text, files, user):
    """What a new presentation request already gives to build from: "files", "pasted" (the content is in the message),
    "answer" (VIRA's last answer in this chat), "document" (the last document made here), "topic" (a topic for a first
    draft) or None (the content still has to be asked for)."""
    if files:
        return "files"
    request_words = len(re.findall(r"\w+", text or ""))
    if request_words >= 60 or (request_words >= 12 and len(_numbers_in(text)) >= 2):
        return "pasted"
    topic = topic_of(text)
    if not topic or refers_back(text):          # a new topic: an earlier answer or document in this chat is not its content
        import doc_module
        document = doc_module._cache.get(user["conversation_id"])
        if document and time.time() - document["at"] >= CACHE_SECONDS:
            document = None
        knowledge = knowledge_memory.recall(user["conversation_id"], user["object_id"])
        if knowledge and (not document or knowledge["at"] > document["at"]):
            return "answer"
        if document:
            return "document"
    return "topic" if topic else None


async def _start(context, mode, text, files, cached, user, connect, gemini_key, design=None, pasted=None):
    """A new deck starts with the user's choices (ppt_wizard: logo, look, text or image based, number of slides, content);
    with design given it is built: from the files, the pasted content, the last answer or document, or a first draft."""
    if mode == "update" and cached is not None:
        await background.run(context, lambda chat: _revise(chat, text, cached, user, connect, gemini_key, files),
                             "Presentation change")
        return True
    if design is None:
        import ppt_wizard
        return await ppt_wizard.begin(context, text, files, user, connect, gemini_key)
    if files or pasted:
        await background.run(context, lambda chat: _create(chat, text, files, user, connect, gemini_key, pasted=pasted,
                                                           design=design), "Presentation")
        return True
    kind = known_content(text, files, user)
    if kind == "pasted":
        await background.run(context, lambda chat: _create(chat, text, [], user, connect, gemini_key, pasted=text, design=design),
                             "Presentation")
        return True
    if kind == "answer":
        knowledge = knowledge_memory.recall(user["conversation_id"], user["object_id"])

        async def from_knowledge(chat):
            await background.status(chat, f"Creating your presentation from {knowledge_memory.label(knowledge)}. This can take a minute or two.")
            return await _plan_build_send(chat, text, knowledge_memory.as_sources(knowledge), [], user, connect, gemini_key,
                                          previous=None, pictures={}, design=design)
        await background.run(context, from_knowledge, "Presentation")
        return True
    if kind == "document":
        import doc_module
        document = doc_module._cache.get(user["conversation_id"])

        async def from_document(chat):
            await background.status(chat, "Creating your presentation from your last document. This can take a minute or two.")
            return await _plan_build_send(chat, text, document["sources"], document["tables"], user, connect, gemini_key,
                                          previous=None, pictures=document.get("pictures") or {}, design=design)
        await background.run(context, from_document, "Presentation")
        return True
    if kind == "topic":
        async def from_draft(chat):
            await chat.send_activity(DRAFT_NOTE)
            await background.status(chat, "Writing the content and creating your presentation. This can take a minute or two.")
            draft = await general_draft(text, "presentation", gemini_key)
            if draft is None:
                await chat.send_activity("I couldn't write a draft on that topic just now. Please try again, or send me the "
                                         "content to use.")
                return True
            return await _plan_build_send(chat, text, [draft], [], user, connect, gemini_key, previous=None, pictures={},
                                          design=design)
        await background.run(context, from_draft, "Presentation draft")
        return True
    await context.send_activity("I still need the content for the presentation: paste it, upload the file(s), or tell me the "
                                "topic and I'll write a first draft.")
    return True


def _is_picture(name):
    return str(name or "").lower().endswith(PICTURE_TYPES)


async def read_uploads(context, files, gemini_key, pasted=None, starting="Creating your presentation. This can take a minute or two.",
                       what="slides"):
    documents = [f for f in files if not _is_picture(getattr(f, "name", ""))]
    photos = [f for f in files if _is_picture(getattr(f, "name", ""))]
    if len(documents) > MAX_FILES or len(photos) > MAX_PICTURES:
        await context.send_activity(f"Please upload at most {MAX_FILES} documents and {MAX_PICTURES} pictures at a time.")
        return None
    bad = [getattr(f, "name", "file") for f in files if not str(getattr(f, "name", "")).lower().endswith(ALLOWED_TYPES)]
    if bad:
        await context.send_activity(f"I can't read {', '.join(bad)}. Please upload Excel, CSV, Word, PowerPoint, PDF or text "
                                    "files, and PNG or JPG pictures.")
        return None
    await background.status(context, starting)
    sources, tables, pictures = [], [], {}
    try:
        for f in photos:
            name, data = await _download(f, MAX_PICTURE_BYTES)
            if len(data) > MAX_PICTURE_BYTES:
                await context.send_activity(f"{name} is larger than {MAX_PICTURE_BYTES // (1024 * 1024)} MB. Please upload a smaller picture.")
                return None
            pictures[name] = await asyncio.to_thread(_compress, data)
        for f in documents:
            limit = file_limit(getattr(f, "name", ""))
            name, data = await _download(f, limit)
            if len(data) > limit:
                await context.send_activity(f"{name} is larger than {limit // (1024 * 1024)} MB. Please upload a smaller file.")
                return None
            text, found = await read_source(name, data, gemini_key)
            sources.append({"name": name, "text": text or "", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
            tables += found
        if pasted:
            sources.append({"name": "your message", "text": pasted, "size": len(pasted), "sha256": hashlib.sha256(pasted.encode()).hexdigest()})
    except Exception as ex:
        print(f"[PPT] Reading files failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't read one of the files. Please check it opens normally and upload it again.")
        return None
    if not any(s["text"].strip() for s in sources):
        await context.send_activity(f"I couldn't find any text or data in the file(s), so there's nothing to build the {what} from."
                                    + (f" Pictures alone aren't enough: please also upload the document or data the {what} should "
                                       "be about." if pictures else ""))
        return None
    return sources, tables, pictures


async def _create(context, request, files, user, connect, gemini_key, pasted=None, design=None):
    read = await read_uploads(context, files, gemini_key, pasted)
    if read is None:
        return True
    sources, tables, pictures = read
    return await _plan_build_send(context, request, sources, tables, user, connect, gemini_key, previous=None, pictures=pictures,
                                  design=design)


async def _revise(context, request, cached, user, connect, gemini_key, files=None):
    pictures = dict(cached.get("pictures") or {})
    if files:
        if len(pictures) + len(files) > MAX_PICTURES:
            await context.send_activity(f"A presentation can use at most {MAX_PICTURES} uploaded pictures.")
            return True
        try:
            for f in files:
                name, data = await _download(f, MAX_PICTURE_BYTES)
                if len(data) > MAX_PICTURE_BYTES:
                    await context.send_activity(f"{name} is larger than {MAX_PICTURE_BYTES // (1024 * 1024)} MB. Please upload a smaller picture.")
                    return True
                pictures[name] = await asyncio.to_thread(_compress, data)
        except Exception as ex:
            print(f"[PPT] Reading pictures failed: {type(ex).__name__}: {ex}")
            await context.send_activity("I couldn't read the picture. Please check it opens normally and upload it again.")
            return True
    await background.status(context, "Updating your presentation.")
    sources = list(cached["sources"])
    knowledge = knowledge_memory.recall(user["conversation_id"], user["object_id"])
    if knowledge_memory.newer_than(knowledge, cached["at"]) and knowledge_memory.REFERS_RE.search(request or ""):
        names = {s["name"] for s in sources}
        sources += [s for s in knowledge_memory.as_sources(knowledge) if s["name"] not in names]
    if _numbers_in(request) or len(re.findall(r"\w+", request or "")) >= 25:
        sources.append({"name": "your message", "text": request, "size": len(request),
                        "sha256": hashlib.sha256(request.encode()).hexdigest()})
    return await _plan_build_send(context, request, sources, cached["tables"], user, connect, gemini_key,
                                  previous=cached, pictures=pictures)


async def _plan_build_send(context, request, sources, tables, user, connect, gemini_key, previous, pictures=None, design=None):
    conversation_id = user["conversation_id"]
    pictures = pictures or {}
    try:
        design = design or (previous or {}).get("design") or (previous or {}).get("plan", {}).get("_design")
        plan, figures = await make_plan(request, sources, tables, gemini_key, previous["plan"] if previous else None, pictures,
                                        design_choices(design))
        if design and design.get("slides") and not previous:
            plan["slides"] = plan["slides"][:design["slides"]]
        plan["_design"] = design
        stated = sources + ([{"name": "your request", "text": request}] if request else [])
        warnings = verify_plan(plan, stated, tables, figures, pictures)
        style = (design or {}).get("style")
        image_based = style in ("image", "mixed")                      # both get the cover picture and large-picture slides
        warnings += await make_images(plan, gemini_key, conversation_id,
                                      MAX_IMAGES_IMAGE_BASED if style == "image" else MAX_IMAGES_MIXED if style == "mixed" else MAX_IMAGES)
        if image_based:
            plan["_cover_image"] = (previous or {}).get("plan", {}).get("_cover_image") or await cover_image(plan, gemini_key, conversation_id)
        import translate_module
        labels = await translate_module.labels_for(translate_module.requested_language(request), gemini_key)
        footer = generated_by(user)
        if labels:
            footer = f"{labels['generated_by']} {user.get('name') or user.get('email') or ''}".strip()
            for slide in plan["slides"]:
                if (slide.get("visual") or {}).get("type") == "calculation":
                    slide["_calc_label"] = labels.get("calculated")
        content, slide_count = await asyncio.to_thread(build_deck, plan, tables, pictures, footer)
        warnings += [w for s in plan["slides"] for w in s.get("_warnings", [])]
    except Exception as ex:
        print(f"[PPT] Building failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't create the presentation this time. Please try again, or simplify the request.")
        return True
    return await save_and_send_deck(context, request, sources, tables, pictures, plan, content, slide_count, warnings, user, connect,
                                    previous)


async def save_and_send_deck(context, request, sources, tables, pictures, plan, content, slide_count, warnings, user, connect,
                             previous, summary=None):
    import validation_module          # checks the file after it is sent (VIRA web)
    conversation_id = user["conversation_id"]
    file_name = _deck_file_name(plan)
    image_count = sum(1 for s in plan["slides"] if (s.get("visual") or {}).get("type") == "image")
    try:
        deck_id = await asyncio.to_thread(_save_deck, connect, user, request, sources, plan, slide_count, image_count, warnings,
                                          file_name, content, previous["deck_id"] if previous else None)
    except Exception as ex:
        print(f"[PPT] Saving failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I couldn't save the presentation record, so I stopped. Please try again or contact IT.")
        return True
    _cache[conversation_id] = {"sources": sources, "tables": tables, "plan": plan, "request": request, "deck_id": deck_id,
                               "design": plan.get("_design"),
                               "pictures": pictures, "at": time.time()}
    if summary is not None:
        await _send_with_edit_button(context, summary)
        card = Attachment(content_type=FILE_CONSENT_CARD, name=file_name, content={
            "description": f"Presentation: {plan.get('title', '')[:100]}", "sizeInBytes": len(content),
            "acceptContext": {"ppt_deck": deck_id}, "declineContext": {"ppt_deck": deck_id}})
        await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
        await validation_module.check_created(context, file_name, content, sources, tables, plan, request)
        return True
    summary = f"Your presentation is ready: **{slide_count} slides**" + (f", {image_count} generated images" if image_count else "") + "."
    import ppt_design
    summary += " " + ppt_design.describe(plan.get("_design")) + "."
    summary += " Everything in it is taken from your file(s) or message."
    if any((s.get("visual") or {}).get("type") == "calculation" for s in plan["slides"]):
        summary += " Calculated charts are worked out by VIRA only from the values you gave, which are printed under each chart."
    needs = _needs_message(plan)
    if needs:
        summary += "\n\n" + needs
    if warnings:
        summary += "\n\nPlease note:\n" + "\n".join(f"- {w}" for w in warnings[:8])
    summary += ("\n\nTo change it, just tell me, e.g. *\"make slide 3 a chart\"*, *\"add a slide on risks\"*, "
                "*\"use the dark look\"* or *\"remove the logo\"*. To correct the text slide by slide, tap **Edit slide text**.")
    await _send_with_edit_button(context, summary)
    card = Attachment(content_type=FILE_CONSENT_CARD, name=file_name, content={
        "description": f"Presentation: {plan.get('title', '')[:100]}", "sizeInBytes": len(content),
        "acceptContext": {"ppt_deck": deck_id}, "declineContext": {"ppt_deck": deck_id}})
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    await validation_module.check_created(context, file_name, content, sources, tables, plan, request)
    return True


async def _send_with_edit_button(context, text):
    """The deck summary, with a button that shows the slides' text for editing (ppt_edit)."""
    import ppt_edit
    import ppt_wizard
    await ppt_wizard._say(context, text, [ppt_edit.EDIT_BUTTON])


async def handle_ppt_invoke(context, connect) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    deck = (value.get("context") or {}).get("ppt_deck") if isinstance(value, dict) else None
    if getattr(activity, "name", None) != "fileConsent/invoke" or not deck:
        return False
    if value.get("action") != "accept":
        await context.send_activity("Okay, I didn't save the presentation.")
        return True
    import access_module
    if not await access_module.allowed_in_turn(context, "presentation", "save"):
        return True
    object_id = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    if not _is_personal_chat(activity) or not object_id:
        await context.send_activity("Presentations can only be created in a 1:1 chat with VIRA.")
        return True
    upload = value.get("uploadInfo") or {}

    async def work(chat):
        try:
            if not trusted_file_url(upload.get("uploadUrl")):
                raise ValueError("Unexpected upload location")
            found = await asyncio.to_thread(_load_deck, connect, int(deck), object_id)
            if not found:
                await chat.send_activity("I couldn't find that presentation among yours.")
                return
            _, content = found
            import file_unlock                       # made from a password-protected file: same password
            content, ok = await file_unlock.protect_upload(upload.get("name") or "deck.pptx", content, context)
            headers = {"Content-Length": str(len(content)), "Content-Range": f"bytes 0-{len(content) - 1}/{len(content)}"}
            async with aiohttp.ClientSession() as session:
                async with session.put(upload["uploadUrl"], data=content, headers=headers,
                                       timeout=aiohttp.ClientTimeout(total=120)) as resp:
                    if resp.status not in (200, 201):
                        raise ValueError(f"Upload failed with HTTP {resp.status}")
            await asyncio.to_thread(_mark_exported, connect, int(deck))
        except Exception as ex:
            print(f"[PPT] Upload failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("I couldn't save the presentation to your OneDrive. Please try again or contact IT.")
            return
        card = Attachment(content_type=FILE_INFO_CARD, name=upload.get("name"), content_url=upload.get("contentUrl"),
                          content={"uniqueId": upload.get("uniqueId"), "fileType": upload.get("fileType") or "pptx"})
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))

    await background.run(context, work, "Presentation upload")
    return True
