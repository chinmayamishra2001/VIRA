"""The comparison report: checking the AI's findings against the documents, and laying out the Word, PDF, PowerPoint and
Excel files.

compare_module asks the AI for structured findings (one per topic, with what each document says, where, and an exact
quote that proves it) next to the written analysis. Before anything is shown in a file:
  - every quote must be found in the document it is attributed to, and every figure in a position must appear in that
    document; a finding with any position that fails is left out (and counted, so the report says so);
  - document dates and authors are kept only if they appear in the document as written;
  - the written sections go through the same evidence check as VIRA's Word reports (doc_module.verify_doc).
Every number VIRA adds itself (the counts on the "At a glance" cards, the "About this comparison" table) is counted
here from the checked findings, never taken from the AI.
"""
import copy
import io
import re

import doc_module
import ppt_module as pm

KINDS = ("changed", "added", "removed", "conflict", "only_in_some", "same")
LEVELS = ("high", "medium", "low")
MAX_FINDINGS = 40
DOCS_PER_TABLE = 4               # document columns in one side-by-side table (PDF and Word pages are narrow)
ROWS_PER_TABLE = 40
DECK_ROWS = 4                    # side-by-side rows per slide (cells wrap)
DECK_CELL = 110                  # characters per slide cell

LABELS = {
    "at_a_glance": "At a glance", "documents": "The documents compared", "side_by_side": "Side-by-side comparison",
    "matters": "What matters most", "conflicts": "Conflicts to resolve", "same_heading": "What stays the same",
    "open": "Questions the documents leave open", "evidence": "Evidence from the documents",
    "about": "About this comparison", "topic": "Topic", "impact": "Impact", "type": "Type", "document": "Document",
    "what": "What it is", "date": "Date / version", "by": "Prepared by / parties", "purpose": "Purpose", "where": "Where",
    "quote": "Exact wording", "why": "Why it matters", "high": "High", "medium": "Medium", "low": "Low",
    "changed": "Changed", "added": "Added", "removed": "Removed", "conflict": "Conflict", "only_in_some": "Only in some",
    "same": "Same", "not_mentioned": "Not mentioned", "kpi_docs": "Documents compared", "kpi_diffs": "Differences found",
    "kpi_high": "High impact", "kpi_conflicts": "Conflicts", "kpi_same": "Points in common",
    "checked": "Every difference in this report is backed by an exact quote from the documents, and each quote and figure "
               "was matched to the document text before this report was made. A dash (—) means a detail could not "
               "be confirmed in that document.",
    "checked_short": "each one matched to the exact wording of the documents",
    "check_item": "Check", "check_value": "Result", "c_docs": "Documents read", "c_reported": "Differences reported",
    "c_quotes": "Quotes matched to the documents", "c_left_out": "Points left out (wording or figures not found)",
    "c_partial": "Documents only partly read (too long)", "matched": "Matched", "continued": "continued",
}


# characters Word, PDF, PowerPoint and Excel files can't hold (control characters, e.g. page breaks in text taken from a
# PDF, and broken Unicode): a single one made the whole file fail
_UNSAFE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f￾￿\ud800-\udfff]")


def clean_text(text: str) -> str:
    return _UNSAFE.sub(" ", text.replace("\x0c", "\n")) if isinstance(text, str) else text


def clean(value):
    """A copy of a plan (or any JSON-like value) with those characters replaced by spaces."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, tuple):
        return tuple(clean(v) for v in value)
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    return value


def labels_for(plan) -> dict:
    given = plan.get("labels") if isinstance(plan.get("labels"), dict) else {}
    return {k: (str(given[k]).strip() if isinstance(given.get(k), str) and given[k].strip() else v) for k, v in LABELS.items()}


# ---------------------------------------------------------------- checking

def _allowed(text):
    return pm._allowed_variants(pm._numbers_in(text))


def _unknown(text, allowed):
    return [n for n in pm._numbers_in(text) if round(n, 4) not in allowed and round(n) not in allowed]


def _count_items(sections):
    return sum(len(s.get("paragraphs") or []) + len(((s.get("points") or {}) if isinstance(s.get("points"), dict) else {})
                                                    .get("items") or []) for s in sections)


def verify(plan, sources, budget=None) -> dict:
    """Keep only what the documents support. Changes plan in place and stores the counts in plan["_check"]."""
    n = len(sources)
    evidence = [pm.Evidence([s], []) for s in sources]
    allowed = [_allowed(s["text"] + "\n" + s["name"]) for s in sources]
    # explanations and open questions: figures must be written in a document as they are (no scaled or percentage forms,
    # so a difference or percentage the AI worked out itself doesn't pass)
    everything = set().union(*(pm._numbers_in(s["text"] + "\n" + s["name"]) for s in sources)) if sources else set()

    def doc_number(value):
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            return None
        return number if 1 <= number <= n else None

    # the documents' own details
    shorts = {}
    profiles = {}
    for item in plan.get("documents") or []:
        if not isinstance(item, dict) or not doc_number(item.get("doc")):
            continue
        d = doc_number(item["doc"])
        source_ev, ok_numbers = evidence[d - 1], allowed[d - 1]
        profile = {k: str(item.get(k) or "").strip() or None for k in ("short", "kind", "date", "by", "purpose")}
        for key in ("date", "by"):                     # facts: must be written in the document
            if profile[key] and not source_ev.found(profile[key]):
                profile[key] = None
        for key in ("kind", "purpose"):                # descriptions: no figures that aren't in the document
            if profile[key] and _unknown(profile[key], ok_numbers):
                profile[key] = None
        profiles[d] = profile
        if profile["short"]:
            shorts[d] = profile["short"][:30]
    used = set()
    for d in range(1, n + 1):                          # short names: unique, falling back to the file name
        name = shorts.get(d) or re.sub(r"\.[A-Za-z0-9]{2,5}$", "", sources[d - 1]["name"])[:30]
        while name.lower() in used:
            name += f" ({d})"
        used.add(name.lower())
        shorts[d] = name
    plan["documents"] = [{"doc": d, "name": sources[d - 1]["name"], **(profiles.get(d) or {}), "short": shorts[d]}
                         for d in range(1, n + 1)]

    # the findings
    raw = [f for f in plan.get("findings") or [] if isinstance(f, dict) and str(f.get("topic") or "").strip()]
    kept, left_out, quotes = [], 0, 0
    for finding in raw[:MAX_FINDINGS * 2]:
        positions, bad, proven = {}, False, 0
        for p in finding.get("positions") or []:
            d = doc_number(p.get("doc")) if isinstance(p, dict) else None
            if not d or d in positions:
                continue
            quote = str(p.get("quote") or "").strip()
            says = str(p.get("says") or "").strip()
            where = str(p.get("where") or "").strip() or None
            if not quote:
                positions[d] = {"says": None, "where": None, "quote": None}      # not mentioned
                continue
            if not says or not evidence[d - 1].found(quote) or _unknown(says, allowed[d - 1]):
                print(f"[Compare] Finding left out ({finding.get('topic')!r}, document {d}): "
                      f"quote found={evidence[d - 1].found(quote)}, figures={_unknown(says, allowed[d - 1])}")
                bad = True
                break
            if where and _unknown(where, allowed[d - 1]):
                where = None
            positions[d] = {"says": says, "where": where, "quote": quote}
            proven += 1
        if bad or not proven:
            left_out += 1
            continue
        kind = str(finding.get("type") or "").lower().strip()
        level = str(finding.get("significance") or "").lower().strip()
        why = str(finding.get("why_it_matters") or "").strip() or None
        if why and _unknown(why, everything):
            why = " ".join(s for s in re.split(r"(?<=[.!?])\s+", why) if not _unknown(s, everything)) or None
        kept.append({"topic": str(finding["topic"]).strip()[:120], "type": kind if kind in KINDS else "changed",
                     "significance": level if level in LEVELS else "medium", "why": why, "positions": positions})
        quotes += proven
    kept.sort(key=lambda f: (f["type"] == "same", LEVELS.index(f["significance"])))
    plan["findings"] = kept[:MAX_FINDINGS]
    for number, finding in enumerate(plan["findings"], 1):
        finding["ref"] = number

    plan["open_questions"] = [str(q).strip() for q in plan.get("open_questions") or []
                              if isinstance(q, str) and q.strip() and not _unknown(q, everything)][:10]

    # the written analysis: the same evidence check as VIRA's Word reports
    before = _count_items(plan.get("sections") or [])
    if plan.get("sections"):
        try:
            warnings = doc_module.verify_doc(plan, sources, [], [], {})
            if warnings:
                print(f"[Compare] Report check: {warnings}")
        except ValueError as ex:                       # nothing in the written part could be traced to the documents
            print(f"[Compare] Report check: {ex}")
            plan["sections"] = []
    plan["sections"] = [s for s in plan.get("sections") or [] if s.get("paragraphs") or s.get("points") or s.get("visual")]
    removed = max(0, before - _count_items(plan["sections"]))

    partial = [s["name"] for s in sources if budget and len(s["text"]) > budget]
    plan["_check"] = {"documents": n, "reported": len([f for f in plan["findings"] if f["type"] != "same"]),
                      "kept": len(plan["findings"]), "left_out": left_out + removed, "quotes": quotes, "partial": partial}
    return plan["_check"]


def has_report(plan) -> bool:
    return bool((plan or {}).get("sections") or (plan or {}).get("findings"))


# ---------------------------------------------------------------- the report's sections (Word, PDF, PowerPoint)

def _position_text(finding, d, L, limit=None):
    p = finding["positions"].get(d)
    if not p:
        return "—"
    text = p["says"] or L["not_mentioned"]
    if limit and len(text) > limit:
        text = text[:limit - 1].rsplit(" ", 1)[0] + "…"
    return text


def _groups(documents):
    return [documents[i:i + DOCS_PER_TABLE] for i in range(0, len(documents), DOCS_PER_TABLE)]


def _part(title, i, total, L):
    return title if total == 1 else f"{title} ({i}/{total})"


def report_sections(plan, deck=False) -> list:
    """The full report: VIRA's checked tables and lists around the AI's written analysis."""
    L = labels_for(plan)
    docs = plan.get("documents") or []
    findings = plan.get("findings") or []
    check = plan.get("_check") or {}
    differences = [f for f in findings if f["type"] != "same"]
    written = copy.deepcopy(plan.get("sections") or [])
    sections = []

    # 1. summary + the headline counts
    cards = [{"value": str(len(docs)), "label": L["kpi_docs"]}]
    if findings:
        cards.append({"value": str(len(differences)), "label": L["kpi_diffs"]})
        cards.append({"value": str(sum(f["significance"] == "high" for f in differences)), "label": L["kpi_high"]})
        conflicts = sum(f["type"] == "conflict" for f in differences)
        same = sum(f["type"] == "same" for f in findings)
        cards.append({"value": str(conflicts), "label": L["kpi_conflicts"]} if conflicts or not same
                     else {"value": str(same), "label": L["kpi_same"]})
    summary = written.pop(0) if written else None
    if summary and not summary.get("visual"):
        summary["visual"] = {"type": "kpis", "cards": cards}
        sections.append(summary)
    else:
        if summary:
            sections.append(summary)
        sections.append({"heading": L["at_a_glance"], "paragraphs": [], "points": None, "visual": {"type": "kpis", "cards": cards}})

    # 2. the documents
    rows = [[d["short"] + ("" if d["short"] == d["name"] else f" ({d['name']})"), d.get("kind") or "—",
             d.get("date") or "—", d.get("by") or "—"] + ([] if deck else [d.get("purpose") or "—"]) for d in docs]
    sections.append({"heading": L["documents"], "paragraphs": [], "points": None,
                     "visual": {"type": "summary_table", "title": "", "rows": rows,
                                "header": [L["document"], L["what"], L["date"], L["by"]] + ([] if deck else [L["purpose"]])}})

    # 3. side by side
    if findings:
        groups = _groups(docs)
        size = DECK_ROWS if deck else ROWS_PER_TABLE
        chunks = [findings[i:i + size] for i in range(0, len(findings), size)]
        total = len(groups) * len(chunks)
        part = 0
        for group in groups:
            for chunk in chunks:
                part += 1
                header = ([] if deck else ["#"]) + [L["topic"]] + [d["short"] for d in group] + [L["impact"]]
                rows = [([] if deck else [str(f["ref"])]) + [f["topic"]]
                        + [_position_text(f, d["doc"], L, DECK_CELL if deck else None) for d in group]
                        + [L[f["significance"]] if f["type"] != "same" else L["same"]] for f in chunk]
                sections.append({"heading": _part(L["side_by_side"], part, total, L), "paragraphs": [], "points": None,
                                 "visual": {"type": "summary_table", "title": "", "header": header, "rows": rows}})

    # 4. what matters most, conflicts, what stays the same
    def point(f):
        said = "; ".join(f"{d['short']} — {_position_text(f, d['doc'], L).rstrip('. ')}" for d in docs if d["doc"] in f["positions"])
        text = f"{f['topic']} ({L[f['significance']]} · {L[f['type']]}): {said}."
        if f.get("why"):
            text += f" {L['why']}: {f['why']}"
        return {"text": text, "highlight": f["significance"] == "high"}

    important = [f for f in differences if f["significance"] in ("high", "medium") and f["type"] != "conflict"][:8 if deck else 20]
    if important:
        sections.append({"heading": L["matters"], "paragraphs": [], "visual": None,
                         "points": {"style": "numbers", "items": [point(f) for f in important]}})
    conflicts = [f for f in differences if f["type"] == "conflict"]
    if conflicts:
        sections.append({"heading": L["conflicts"], "paragraphs": [], "visual": None,
                         "points": {"style": "bullets", "items": [point(f) for f in conflicts[:8 if deck else 20]]}})

    # 5. the written analysis, theme by theme
    sections += written

    same = [f for f in findings if f["type"] == "same"]
    if same:
        sections.append({"heading": L["same_heading"], "paragraphs": [], "visual": None, "points": {"style": "ticks", "items": [
            {"text": f"{f['topic']}: " + next(p["says"] for p in f["positions"].values() if p["says"])} for f in same]}})
    if plan.get("open_questions"):
        sections.append({"heading": L["open"], "paragraphs": [], "visual": None,
                         "points": {"style": "bullets", "items": [{"text": q} for q in plan["open_questions"]]}})

    # 6. the evidence and how the report was checked (not on slides)
    if not deck:
        quotes = [[str(f["ref"]), f["topic"], next(d["short"] for d in docs if d["doc"] == n), p.get("where") or "—",
                   f"“{p['quote']}”"] for f in findings for n, p in sorted(f["positions"].items()) if p.get("quote")]
        chunks = [quotes[i:i + ROWS_PER_TABLE] for i in range(0, len(quotes), ROWS_PER_TABLE)]
        for i, chunk in enumerate(chunks, 1):
            sections.append({"heading": _part(L["evidence"], i, len(chunks), L), "paragraphs": [], "points": None,
                             "visual": {"type": "summary_table", "title": "", "rows": chunk,
                                        "header": ["#", L["topic"], L["document"], L["where"], L["quote"]]}})
        sections.append({"heading": L["about"], "paragraphs": [{"text": L["checked"]}], "points": None,
                         "visual": {"type": "summary_table", "title": "", "header": [L["check_item"], L["check_value"]],
                                    "rows": _check_rows(check, L)}})
    return sections


def _check_rows(check, L):
    rows = [[L["c_docs"], str(check.get("documents", 0))], [L["c_reported"], str(check.get("reported", 0))],
            [L["c_quotes"], str(check.get("quotes", 0))], [L["c_left_out"], str(check.get("left_out", 0))]]
    if check.get("partial"):
        rows.append([L["c_partial"], ", ".join(check["partial"])])
    return rows


def report_plan(plan, deck=False) -> dict:
    return {**{k: v for k, v in plan.items() if k != "sections"}, "sections": report_sections(plan, deck=deck)}


# ---------------------------------------------------------------- Excel

def _unique(names):
    seen, out = set(), []
    for name in names:
        base, n, name = name, 2, name or "Column"
        while name.lower() in seen:
            name, n = f"{base} {n}", n + 1
        seen.add(name.lower())
        out.append(name)
    return out


def _height(values, widths, minimum=15):
    """Row height (points) so wrapped text shows in full: Excel doesn't resize rows when the file is opened."""
    lines = max([1] + [sum(max(1, -(-len(part) // max(4, int(w * 1.1) - 1))) for part in str(v).split("\n"))
                       for v, w in zip(values, widths)])
    return max(minimum, min(15 * lines + 3, 400))


def build_excel(plan, sources, sheet_name, generated_by="", date="") -> bytes:
    """Overview (cards, documents, summary, open questions, checks), Differences (one filterable row per topic, colour
    coded by impact), Evidence (every quote), the AI's own tables, and the written analysis."""
    import xlsxwriter
    L = labels_for(plan)
    docs, findings, check = plan.get("documents") or [], plan.get("findings") or [], plan.get("_check") or {}
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True, "strings_to_numbers": False, "strings_to_formulas": False,
                                     "strings_to_urls": False})
    navy, blue, orange, grey = "#1F3864", "#2F5597", "#ED7D31", "#595959"
    f = {
        "title": book.add_format({"bold": True, "font_size": 18, "font_color": navy}),
        "subtitle": book.add_format({"italic": True, "font_size": 11, "font_color": grey, "text_wrap": True, "valign": "top"}),
        "meta": book.add_format({"font_size": 9, "font_color": grey}),
        "h": book.add_format({"bold": True, "font_size": 13, "font_color": navy, "bottom": 2, "bottom_color": orange}),
        "kv": book.add_format({"bold": True, "font_size": 22, "font_color": blue, "align": "center", "valign": "vcenter",
                               "bg_color": "#EEF3FA", "top": 1, "left": 1, "right": 1, "border_color": "#D3DCEC"}),
        "kl": book.add_format({"font_size": 9, "font_color": grey, "align": "center", "valign": "top", "text_wrap": True,
                               "bg_color": "#EEF3FA", "bottom": 1, "left": 1, "right": 1, "border_color": "#D3DCEC"}),
        "text": book.add_format({"text_wrap": True, "valign": "top"}),
        "point": book.add_format({"text_wrap": True, "valign": "top", "indent": 1}),
        "strong": book.add_format({"text_wrap": True, "valign": "top", "bold": True, "font_color": navy, "indent": 1}),
        "cell": book.add_format({"text_wrap": True, "valign": "top", "border": 1, "border_color": "#C9D3E6"}),
        "quote": book.add_format({"text_wrap": True, "valign": "top", "italic": True, "border": 1, "border_color": "#C9D3E6"}),
        "high": book.add_format({"bg_color": "#F8D7DA", "font_color": "#9C0006", "bold": True}),
        "medium": book.add_format({"bg_color": "#FFEBCC", "font_color": "#9C5700", "bold": True}),
        "low": book.add_format({"bg_color": "#E2EFDA", "font_color": "#375623"}),
        "conflict": book.add_format({"font_color": "#C00000", "bold": True}),
        "dash": book.add_format({"font_color": "#A6A6A6"}),
        "head": book.add_format({"bold": True, "font_color": "#FFFFFF", "bg_color": blue, "border": 1, "text_wrap": True,
                                 "valign": "top"}),
    }
    used = set()

    # ---- Overview
    sheet = book.add_worksheet(sheet_name(L["at_a_glance"], used))
    sheet.hide_gridlines(2)
    sheet.set_column(0, 0, 2)
    sheet.set_column(1, 8, 17)
    sheet.write(0, 1, plan.get("title") or "Document comparison", f["title"])
    row = 1
    if plan.get("subtitle"):
        sheet.merge_range(row, 1, row, 8, plan["subtitle"], f["subtitle"])
        row += 1
    sheet.write(row, 1, " · ".join(x for x in (date, generated_by) if x), f["meta"])
    row += 2
    differences = [x for x in findings if x["type"] != "same"]
    cards = [(len(docs), L["kpi_docs"])]
    if findings:
        cards += [(len(differences), L["kpi_diffs"]), (sum(x["significance"] == "high" for x in differences), L["kpi_high"]),
                  (sum(x["type"] == "conflict" for x in differences), L["kpi_conflicts"])]
    for i, (value, label) in enumerate(cards):
        col = 1 + i * 2
        sheet.merge_range(row, col, row, col + 1, value, f["kv"])
        sheet.merge_range(row + 1, col, row + 1, col + 1, label, f["kl"])
    sheet.set_row(row, 38)
    row += 3

    def heading(text):
        nonlocal row
        row += 1
        sheet.merge_range(row, 1, row, 8, text, f["h"])
        row += 1

    def para(text, fmt="text", height=None):
        nonlocal row
        sheet.merge_range(row, 1, row, 8, text, f[fmt])
        sheet.set_row(row, height or max(15, 15 * (len(text) // 120 + 1)))
        row += 1

    def cells(values, fmt):
        for (a, b), v in zip(((1, 2), (3, 4), (5, 5), (6, 6), (7, 8)), values):
            if a == b:
                sheet.write(row, a, v, fmt)
            else:
                sheet.merge_range(row, a, row, b, v, fmt)

    heading(L["documents"])
    cells([L["document"], L["what"], L["date"], L["by"], L["purpose"]], f["head"])
    row += 1
    for d in docs:
        values = [f"{d['short']}\n{d['name']}" if d["short"] != d["name"] else d["name"], d.get("kind") or "—",
                  d.get("date") or "—", d.get("by") or "—", d.get("purpose") or "—"]
        cells(values, f["cell"])
        sheet.set_row(row, _height(values, (34, 34, 17, 17, 34)))
        row += 1

    summary = (plan.get("sections") or [None])[0]
    if summary:
        heading(summary.get("heading") or "Summary")
        for p in summary.get("paragraphs") or []:
            if p.get("text"):
                para(str(p["text"]))
        points = summary.get("points") if isinstance(summary.get("points"), dict) else {}
        for item in points.get("items") or []:
            if item.get("text"):
                para("• " + str(item["text"]), "strong" if item.get("highlight") else "point")
    if plan.get("open_questions"):
        heading(L["open"])
        for q in plan["open_questions"]:
            para("• " + q, "point")
    heading(L["about"])
    para(L["checked"], height=45)
    for label, value in _check_rows(check, L):
        sheet.merge_range(row, 1, row, 5, label, f["cell"])
        sheet.merge_range(row, 6, row, 8, value, f["cell"])
        row += 1

    # ---- Differences: one row per topic, filterable, colour coded
    if findings:
        sheet = book.add_worksheet(sheet_name(L["side_by_side"], used))
        columns = ["#", L["topic"], L["type"], L["impact"]]
        for d in docs:
            columns += [d["short"], f"{d['short']} · {L['where']}"]
        columns.append(L["why"])
        columns = _unique(columns)
        data = []
        for x in findings:
            line = [x["ref"], x["topic"], L[x["type"]], L[x["significance"]] if x["type"] != "same" else L["same"]]
            for d in docs:
                p = x["positions"].get(d["doc"])
                line += [(p["says"] or L["not_mentioned"]) if p else "—", (p or {}).get("where") or ""]
            line.append(x.get("why") or "")
            data.append(line)
        last = len(data)
        sheet.add_table(0, 0, last, len(columns) - 1, {"data": data, "style": "Table Style Medium 2", "autofilter": True,
                                                       "columns": [{"header": c, "format": f["cell"]} for c in columns]})
        sheet.set_column(0, 0, 5)
        sheet.set_column(1, 1, 26)
        sheet.set_column(2, 3, 12)
        for i in range(len(docs)):
            sheet.set_column(4 + 2 * i, 4 + 2 * i, 42)
            sheet.set_column(5 + 2 * i, 5 + 2 * i, 16)
        sheet.set_column(len(columns) - 1, len(columns) - 1, 50)
        widths = [5, 26, 12, 12] + [42, 16] * len(docs) + [50]
        sheet.set_row(0, _height(columns, widths, minimum=30))
        for r, line in enumerate(data, 1):
            sheet.set_row(r, _height([str(v) for v in line], widths))
        sheet.freeze_panes(1, 2)
        for key in LEVELS:
            sheet.conditional_format(1, 3, last, 3, {"type": "cell", "criteria": "==", "value": f'"{L[key]}"', "format": f[key]})
        sheet.conditional_format(1, 2, last, 2, {"type": "cell", "criteria": "==", "value": f'"{L["conflict"]}"',
                                                 "format": f["conflict"]})
        sheet.conditional_format(1, 4, last, len(columns) - 2, {"type": "text", "criteria": "begins with",
                                                                "value": L["not_mentioned"], "format": f["dash"]})

        # ---- Evidence: every quote, with where it is
        sheet = book.add_worksheet(sheet_name(L["evidence"], used))
        rows = [[x["ref"], x["topic"], next(d["short"] for d in docs if d["doc"] == n), p.get("where") or "", p["quote"],
                 L["matched"]] for x in findings for n, p in sorted(x["positions"].items()) if p.get("quote")]
        if rows:
            names = _unique(["#", L["topic"], L["document"], L["where"], L["quote"], L["check_item"]])
            sheet.add_table(0, 0, len(rows), 5, {"data": rows, "style": "Table Style Light 9", "autofilter": True, "columns": [
                {"header": h, "format": f["quote"] if i == 4 else f["cell"]} for i, h in enumerate(names)]})
            for col, width in enumerate((5, 26, 18, 18, 80, 11)):
                sheet.set_column(col, col, width)
            for r, line in enumerate(rows, 1):
                sheet.set_row(r, _height([str(v) for v in line], (5, 26, 18, 18, 80, 11)))
            sheet.freeze_panes(1, 0)

    # ---- the AI's own tables (price lists, schedules ...), one sheet each
    head = f["head"]
    for section in plan.get("sections") or []:
        visual = section.get("visual") or {}
        if visual.get("type") != "summary_table" or not visual.get("header"):
            continue
        header = [str(h) for h in visual["header"]]
        rows = [[str(c) for c in (list(r) + [""] * len(header))[:len(header)]] for r in visual.get("rows") or []]
        sheet = book.add_worksheet(sheet_name(visual.get("title") or section.get("heading"), used))
        sheet.write(0, 0, visual.get("title") or section.get("heading") or "", f["h"])
        for c, h in enumerate(header):
            sheet.write(2, c, h, head)
            sheet.set_column(c, c, min(max([len(h)] + [len(r[c]) for r in rows] + [10]) + 2, 60))
        for r, values in enumerate(rows, 3):
            for c, v in enumerate(values):
                number = pm._number(v)
                if number is not None and re.fullmatch(r"-?[\d,]*\.?\d+", v.strip()):
                    sheet.write_number(r, c, number, f["cell"])    # a plain number from the document: sortable
                else:
                    sheet.write(r, c, v, f["cell"])
        sheet.freeze_panes(3, 1)

    # ---- the written analysis
    sections = (plan.get("sections") or [])[1:]
    if sections:
        sheet = book.add_worksheet(sheet_name("Analysis", used))
        sheet.hide_gridlines(2)
        sheet.set_column(0, 0, 120)
        r = 0
        for section in sections:
            sheet.write(r, 0, section.get("heading") or "", f["h"])
            r += 1
            for p in section.get("paragraphs") or []:
                if p.get("text"):
                    sheet.write(r, 0, str(p["text"]), f["text"])
                    r += 1
            points = section.get("points") if isinstance(section.get("points"), dict) else {}
            for item in points.get("items") or []:
                if item.get("text"):
                    sheet.write(r, 0, "• " + str(item["text"]), f["strong"] if item.get("highlight") else f["point"])
                    r += 1
            r += 1
    for sheet in book.worksheets():                    # printing: landscape, one page wide
        sheet.set_landscape()
        sheet.set_paper(9)
        sheet.fit_to_pages(1, 0)
    book.close()
    return out.getvalue()
