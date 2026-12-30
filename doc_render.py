import io
import os
import textwrap
from datetime import datetime
from xml.sax.saxutils import escape

COLOURS = ["#2F56A3", "#D8833A", "#1C3666", "#6F8FCB", "#EBB88C", "#7F7F7F", "#70AD47", "#A5A5A5"]
NAVY, BLUE, ORANGE, GREY = "1C3666", "2F56A3", "D8833A", "6B6B6B"
STRIPE, CARD = "EEF2FA", "F4F6FB"
TEMPLATE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")
COMPANY = "STERLING OIL EXPLORATION & ENERGY PRODUCTION COMPANY LIMITED"
TAGLINE = "Driving Excellence Through Governance, Delivery & Operational Excellence"
CLASSIFICATION = "Confidential — Internal Use Only"
LABELS = {"contents": "TABLE OF CONTENTS", "classification": "Document Classification", "classification_value": CLASSIFICATION,
          "issued_by": "Issued by", "version": "Version", "sources": "Sources"}


def _label(doc, key):
    return str((doc.get("labels") or {}).get(key) or LABELS[key])
CLOSING_TITLE = "TOGETHER WE DELIVER SUCCESS"
CLOSING_LINE = "Plan Effectively • Communicate Proactively • Escalate Early • Deliver Value"
KIND_ALIASES = {"donut": "doughnut", "clustered_column": "column", "clustered_bar": "bar"}


def _short(value, biggest):
    if biggest >= 1e6:
        return f"{value / 1e6:,.1f}M"
    if biggest >= 1e4:
        return f"{value / 1e3:,.0f}K"
    if float(value).is_integer():
        return f"{value:,.0f}"
    return f"{value:,.0f}" if biggest >= 100 else f"{value:,.2f}"


def _wrap(text, width):
    return "\n".join(textwrap.wrap(str(text), width)) or str(text)


def _figure(width, height):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 8})
    fig, ax = plt.subplots(figsize=(width, height), dpi=200)
    return plt, fig, ax


def _png(plt, fig):
    out = io.BytesIO()
    fig.tight_layout()
    fig.savefig(out, format="png", facecolor="white")
    plt.close(fig)
    return out.getvalue()


def chart_png(kind, categories, series, title):
    from matplotlib.ticker import FuncFormatter
    kind = str(kind or "column").lower().replace(" ", "_").replace("-", "_")
    kind = KIND_ALIASES.get(kind, kind)
    if kind not in ("column", "bar", "stacked_column", "stacked_bar", "line", "area", "pie", "doughnut"):
        kind = "column"
    values = [v for _, vals in series for v in vals if v is not None]
    biggest = max((abs(v) for v in values), default=0)
    n = len(categories)
    plt, fig, ax = _figure(6.6, 3.4 if kind not in ("pie", "doughnut") else 3.2)
    labels = [_wrap(c, 14) for c in categories]
    if kind in ("pie", "doughnut"):
        name, vals = series[0]
        pairs = [(c, v) for c, v in zip(categories, vals) if v and v > 0]
        wedges, _, autotexts = ax.pie([v for _, v in pairs], colors=COLOURS[:len(pairs)] * 3, startangle=90, counterclock=False,
                                      autopct="%1.0f%%", pctdistance=0.78 if kind == "doughnut" else 0.62,
                                      wedgeprops={"width": 0.42, "edgecolor": "white"} if kind == "doughnut" else {"edgecolor": "white"})
        for t in autotexts:
            t.set_color("white")
            t.set_fontweight("bold")
        ax.legend(wedges, [_wrap(c, 24) for c, _ in pairs], loc="center left", bbox_to_anchor=(1.0, 0.5), frameon=False)
        ax.axis("equal")
    else:
        positions = list(range(n))
        clean = [(name, [v if v is not None else float("nan") for v in vals]) for name, vals in series]
        show_labels = n * len(series) <= 36
        if kind in ("line", "area"):
            for i, (name, vals) in enumerate(clean):
                colour = COLOURS[i % len(COLOURS)]
                ax.plot(positions, vals, color=colour, linewidth=2.2, marker="o" if n <= 24 else None, markersize=4, label=name)
                if kind == "area":
                    ax.fill_between(positions, vals, color=colour, alpha=0.25 if len(clean) > 1 else 0.55)
                if show_labels and n <= 15:
                    for x, v in zip(positions, vals):
                        if v == v:
                            ax.annotate(_short(v, biggest), (x, v), textcoords="offset points", xytext=(0, 5), ha="center", fontsize=7)
            ax.grid(axis="y", color="#D9D9D9", linewidth=0.6)
        else:
            stacked = kind.startswith("stacked")
            horizontal = kind.endswith("bar")
            width = 0.7 if stacked or len(clean) == 1 else 0.8 / len(clean)
            base = [0.0] * n
            for i, (name, vals) in enumerate(clean):
                colour = COLOURS[i % len(COLOURS)]
                heights = [0.0 if v != v else v for v in vals]
                offset = 0 if stacked or len(clean) == 1 else (i - (len(clean) - 1) / 2) * width
                spots = [p + offset for p in positions]
                if horizontal:
                    bars = ax.barh(spots, heights, width, left=base if stacked else None, color=colour, label=name)
                else:
                    bars = ax.bar(spots, heights, width, bottom=base if stacked else None, color=colour, label=name)
                if show_labels:
                    ax.bar_label(bars, labels=[_short(h, biggest) if h else "" for h in heights], fontsize=7,
                                 label_type="center" if stacked else "edge", padding=0 if stacked else 2,
                                 color="white" if stacked else "#262626")
                if stacked:
                    base = [b + h for b, h in zip(base, heights)]
            if horizontal:
                ax.set_yticks(positions, labels)
                ax.invert_yaxis()
                ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: _short(v, biggest)))
            else:
                ax.set_xticks(positions, labels)
        from matplotlib.ticker import MaxNLocator
        whole = all(float(v).is_integer() for v in values)
        value_axis = ax.xaxis if kind.endswith("bar") and kind not in ("line", "area") else ax.yaxis
        if whole:
            value_axis.set_major_locator(MaxNLocator(integer=True))
        if kind in ("line", "area") or not kind.endswith("bar"):
            ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: _short(v, biggest)))
            if kind in ("line", "area"):
                ax.set_xticks(positions, labels)
        if n > 8 and not kind.endswith("bar"):
            step = max(1, n // 20)
            ax.set_xticks(positions[::step], labels[::step], rotation=45, ha="right")
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        if len(series) > 1:
            ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.16 if n <= 8 else -0.3), ncol=min(len(series), 4), frameon=False)
    if title:
        ax.set_title(title, loc="left", color="#" + NAVY, fontsize=10, fontweight="bold")
    return _png(plt, fig)


def flow_png(style, steps):
    from matplotlib.patches import Polygon
    n = len(steps)
    timeline = style == "timeline"
    plt, fig, ax = _figure(6.6, 2.3)
    ax.set_xlim(0, n)
    ax.set_ylim(0, 1)
    ax.axis("off")
    if timeline:
        ax.plot([0.5, n - 0.5], [0.62, 0.62], color="#BFBFBF", linewidth=3, zorder=1)
    for i, step in enumerate(steps):
        colour = COLOURS[i % 3]
        label, text = str(step.get("label") or ""), str(step.get("text") or "")
        if timeline:
            ax.scatter([i + 0.5], [0.62], s=160, color=colour, zorder=3)
            ax.text(i + 0.5, 0.78, _wrap(label, 16), ha="center", va="bottom", fontsize=8.5, fontweight="bold", color=colour)
            ax.text(i + 0.5, 0.48, _wrap(text, 22), ha="center", va="top", fontsize=7.5, color="#262626")
        else:
            left = i + 0.02
            points = [(left, 0.55), (i + 0.86, 0.55), (i + 0.99, 0.73), (i + 0.86, 0.91), (left, 0.91)]
            if i:
                points.append((left + 0.13, 0.73))
            ax.add_patch(Polygon(points, closed=True, color=colour))
            ax.text(i + 0.5, 0.73, _wrap(label, 14), ha="center", va="center", fontsize=8, fontweight="bold", color="white")
            ax.text(i + 0.5, 0.48, _wrap(text, 22), ha="center", va="top", fontsize=7.5, color="#262626")
    return _png(plt, fig)


def _image_size(data):
    from PIL import Image
    return Image.open(io.BytesIO(data)).size


def _template_image(name):
    return os.path.join(TEMPLATE_DIR, name)


def build_docx(doc):
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT, WD_TAB_LEADER
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    def rgb(hex_colour):
        return RGBColor.from_string(hex_colour)

    def shade(cell, fill):
        props = cell._tc.get_or_add_tcPr()
        shd = OxmlElement("w:shd")
        shd.set(qn("w:val"), "clear")
        shd.set(qn("w:color"), "auto")
        shd.set(qn("w:fill"), fill)
        props.append(shd)

    def border(paragraph, side, colour, size, space=4):
        props = paragraph._p.get_or_add_pPr()
        borders = props.find(qn("w:pBdr"))
        if borders is None:
            borders = OxmlElement("w:pBdr")
            props.append(borders)
        line = OxmlElement(f"w:{side}")
        for key, value in (("w:val", "single"), ("w:sz", str(size)), ("w:space", str(space)), ("w:color", colour)):
            line.set(qn(key), value)
        borders.append(line)

    def no_borders(table):
        props = table._tbl.tblPr
        borders = OxmlElement("w:tblBorders")
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            el = OxmlElement(f"w:{side}")
            el.set(qn("w:val"), "nil")
            borders.append(el)
        props.append(borders)

    def run(paragraph, text, size=None, bold=False, italic=False, colour=None):
        r = paragraph.add_run(text)
        r.bold, r.italic = bold, italic
        if size:
            r.font.size = Pt(size)
        if colour:
            r.font.color.rgb = rgb(colour)
        return r

    def para(container, align=None, before=0, after=0):
        p = container.add_paragraph()
        p.paragraph_format.space_before, p.paragraph_format.space_after = Pt(before), Pt(after)
        if align:
            p.alignment = align
        return p

    def field(paragraph, code, size, colour):
        r = paragraph.add_run()
        for kind, text in (("begin", None), (None, code), ("separate", None), (None, None), ("end", None)):
            if kind:
                el = OxmlElement("w:fldChar")
                el.set(qn("w:fldCharType"), kind)
            elif text:
                el = OxmlElement("w:instrText")
                el.set(qn("xml:space"), "preserve")
                el.text = text
            else:
                el = OxmlElement("w:t")
                el.text = "1"
            r._r.append(el)
        r.font.size = Pt(size)
        r.font.color.rgb = rgb(colour)

    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.left_margin = section.right_margin = Inches(0.75)
    section.top_margin, section.bottom_margin = Inches(1.2), Inches(1.0)
    section.header_distance, section.footer_distance = Inches(0.5), Inches(0.55)
    section.different_first_page_header_footer = True
    usable = Inches(7.0)

    normal = document.styles["Normal"]
    normal.font.name, normal.font.size = "Calibri", Pt(11)
    normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "Calibri")
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.12
    if doc.get("rtl"):
        for style_name in ("Normal", "Heading 1"):
            element = document.styles[style_name].element
            element.get_or_add_pPr().append(OxmlElement("w:bidi"))
            element.get_or_add_rPr().append(OxmlElement("w:rtl"))
    heading = document.styles["Heading 1"]
    heading.font.name, heading.font.size, heading.font.bold = "Calibri", Pt(15), True
    heading.font.color.rgb = rgb(NAVY)
    fonts = heading.element.get_or_add_rPr().get_or_add_rFonts()
    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        fonts.attrib.pop(qn(attr), None)
    for attr in ("w:ascii", "w:hAnsi"):
        fonts.set(qn(attr), "Calibri")
    heading.paragraph_format.space_before, heading.paragraph_format.space_after = Pt(18), Pt(8)

    header = section.header
    table = header.add_table(rows=1, cols=2, width=usable)
    no_borders(table)
    left, right = table.cell(0, 0), table.cell(0, 1)
    left.width, right.width = Inches(3.6), Inches(3.4)
    left.paragraphs[0].add_run().add_picture(_template_image("doc_header_logo.jpg"), width=Inches(2.41))
    top = right.paragraphs[0]
    top.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    top.paragraph_format.space_after = Pt(0)
    run(top, f"{doc.get('subject') or 'Document'} | ", size=9.5, bold=True, colour=BLUE)
    run(top, doc["title"][:70], size=9.5, bold=True, colour=ORANGE)
    version = right.add_paragraph()
    version.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    version.paragraph_format.space_after = Pt(0)
    run(version, f"{_label(doc, 'version')} {doc.get('version') or '1.0'}", size=9.5, bold=True, colour=ORANGE)
    line = header.paragraphs[0]
    line.paragraph_format.space_after = Pt(0)
    header._element.remove(line._p)
    header._element.append(line._p)
    border(line, "bottom", BLUE, 18, 1)

    footer = section.footer.paragraphs[0]
    border(footer, "top", "D8D8D8", 6, 6)
    for stop in (Inches(3.25), Inches(6.5)):
        footer.paragraph_format.tab_stops.add_tab_stop(stop, WD_TAB_ALIGNMENT.CLEAR)
    footer.paragraph_format.tab_stops.add_tab_stop(usable, WD_TAB_ALIGNMENT.RIGHT)
    run(footer, doc.get("generated_by") or "Generated by VIRA", size=8.5, colour=GREY)
    run(footer, "\t")
    field(footer, "PAGE", 10, "000000")

    para(document, before=6)
    logo = para(document, WD_ALIGN_PARAGRAPH.CENTER)
    logo.add_run().add_picture(_template_image("doc_cover_logo.jpg"), width=Inches(2.44))
    run(para(document, WD_ALIGN_PARAGRAPH.CENTER, 0, 0), COMPANY, size=15.5, bold=True, colour=ORANGE)
    run(para(document, WD_ALIGN_PARAGRAPH.CENTER, 84, 0), doc["title"], size=20, bold=True, colour=NAVY)
    run(para(document, WD_ALIGN_PARAGRAPH.CENTER, 66 if doc.get("subtitle") else 80, 0), doc.get("subtitle") or TAGLINE,
        size=11.5, italic=True, colour=GREY)
    lines = [f"{_label(doc, 'classification')}: {_label(doc, 'classification_value')}",
             f"{_label(doc, 'issued_by')}: {doc.get('issued_by') or ''}", f"{_label(doc, 'version')} {doc.get('version') or '1.0'}",
             doc["date"]]
    for i, text in enumerate(lines):
        p = para(document, WD_ALIGN_PARAGRAPH.CENTER, 52 if i == 0 else 0, 2)
        run(p, text, size=9.5, colour=GREY)
    p.add_run().add_break(WD_BREAK.PAGE)

    toc = para(document, before=0, after=10)
    run(toc, _label(doc, "contents"), size=16, bold=True, colour=NAVY)
    border(toc, "bottom", ORANGE, 12, 4)
    pages = doc.get("toc_pages") or {}
    for chapter in doc["chapters"]:
        p = para(document, after=5)
        p.paragraph_format.tab_stops.add_tab_stop(usable, WD_TAB_ALIGNMENT.RIGHT, WD_TAB_LEADER.DOTS)
        run(p, f"{chapter['number']}.  {chapter['heading']}", size=11, colour="262626")
        run(p, f"\t{pages.get(chapter['number'], '')}", size=11, colour="262626")
    p.add_run().add_break(WD_BREAK.PAGE)

    first = True
    for chapter in doc["chapters"]:
        start = len(document.paragraphs)
        h = document.add_heading(f"{chapter['number']}. {chapter['heading']}", level=1)
        if first:
            h.paragraph_format.space_before = Pt(0)
            first = False
        border(h, "bottom", ORANGE, 8, 3)
        for text in chapter["paragraphs"]:
            document.add_paragraph(text)
        points = chapter.get("points") or {}
        for i, item in enumerate(points.get("items") or [], 1):
            style = points.get("style") or "bullets"
            mark = f"{i}." if style == "numbers" else "\u2713" if style == "ticks" else "\u2022"
            p = para(document, after=3)
            p.paragraph_format.left_indent, p.paragraph_format.first_line_indent = Inches(0.35), Inches(-0.25)
            p.paragraph_format.tab_stops.add_tab_stop(Inches(0.35))
            run(p, mark + "\t", colour=ORANGE if style != "ticks" else "70AD47", bold=True)
            run(p, item["text"], bold=item.get("highlight", False), colour=NAVY if item.get("highlight") else None)
        visual = chapter.get("visual")
        if not visual:
            continue
        for p in document.paragraphs[start:]:
            p.paragraph_format.keep_with_next = True
        if visual["kind"] in ("image", "chart"):
            w, h_px = _image_size(visual["png"])
            width = Inches(6.6) if visual["kind"] == "chart" or w >= h_px else Inches(min(6.6, 4.4 * w / h_px))
            document.add_picture(io.BytesIO(visual["png"]), width=width)
            document.paragraphs[-1].alignment = WD_ALIGN_PARAGRAPH.CENTER
            document.paragraphs[-1].paragraph_format.keep_with_next = bool(visual.get("caption") or visual.get("note"))
        elif visual["kind"] == "table":
            if visual.get("title"):
                title = para(document, after=3)
                title.paragraph_format.keep_with_next = True
                run(title, visual["title"], size=10.5, bold=True, colour=NAVY)
            rows = [visual["header"]] + visual["rows"]
            table = document.add_table(rows=len(rows), cols=len(visual["header"]))
            table.style = "Table Grid"
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            for r, values in enumerate(rows):
                for c, value in enumerate(values):
                    cell = table.cell(r, c)
                    cell.text = ""
                    p = cell.paragraphs[0]
                    p.paragraph_format.space_after = Pt(0)
                    run(p, str(value), size=9, bold=r == 0, colour="FFFFFF" if r == 0 else None)
                    if r and visual.get("numeric", [False] * len(values))[c]:
                        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
                    shade(cell, BLUE if r == 0 else (STRIPE if r % 2 == 0 else "FFFFFF"))
                    p.paragraph_format.keep_with_next = r < len(rows) - 1 and len(rows) <= 30
                row_props = table.rows[r]._tr.get_or_add_trPr()
                cant = OxmlElement("w:cantSplit")
                row_props.append(cant)
                if r == 0:
                    repeat = OxmlElement("w:tblHeader")
                    row_props.append(repeat)
        elif visual["kind"] == "kpis":
            cards = visual["cards"]
            table = document.add_table(rows=1, cols=len(cards))
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            for i, card in enumerate(cards):
                cell = table.cell(0, i)
                shade(cell, CARD)
                value = cell.paragraphs[0]
                value.alignment = WD_ALIGN_PARAGRAPH.CENTER
                value.paragraph_format.space_before = Pt(6)
                text = str(card.get("value") or "")
                run(value, text, size=18 if len(text) <= 10 else 14, bold=True, colour=COLOURS[i % 3].lstrip("#"))
                label = cell.add_paragraph()
                label.alignment = WD_ALIGN_PARAGRAPH.CENTER
                run(label, str(card.get("label") or ""), size=9, bold=True, colour=GREY)
        if visual.get("caption"):
            run(para(document, WD_ALIGN_PARAGRAPH.CENTER, 2, 6), visual["caption"], size=9, italic=True, colour=GREY)
        if visual.get("note"):
            for text in visual["note"].split("\n"):
                run(para(document), text, size=8.5, colour=GREY)

    if doc.get("sources"):
        p = para(document, before=14, after=0)
        run(p, f"{_label(doc, 'sources')}: " + "; ".join(doc["sources"]), size=8.5, italic=True, colour=GREY)
    closing = para(document, WD_ALIGN_PARAGRAPH.CENTER, 30, 4)
    border(closing, "top", ORANGE, 6, 14)
    closing.paragraph_format.keep_with_next = True
    run(closing, CLOSING_TITLE, size=13, bold=True, colour=NAVY)
    run(para(document, WD_ALIGN_PARAGRAPH.CENTER), CLOSING_LINE, size=12, italic=True, colour=ORANGE)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _pdf_fonts():
    from reportlab.lib.fonts import addMapping
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    folder = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
    for family, files in (("Calibri", ("calibri.ttf", "calibrib.ttf", "calibrii.ttf", "calibriz.ttf")),
                          ("Arial", ("arial.ttf", "arialbd.ttf", "ariali.ttf", "arialbi.ttf"))):
        paths = [os.path.join(folder, f) for f in files]
        if all(os.path.exists(p) for p in paths):
            try:
                names = [family, family + "-Bold", family + "-Italic", family + "-BoldItalic"]
                for name, path in zip(names, paths):
                    if name not in pdfmetrics.getRegisteredFontNames():
                        pdfmetrics.registerFont(TTFont(name, path))
                addMapping(family, 0, 0, names[0])
                addMapping(family, 1, 0, names[1])
                addMapping(family, 0, 1, names[2])
                addMapping(family, 1, 1, names[3])
                return family, names[1], names[2]
            except Exception:
                continue
    return "Helvetica", "Helvetica-Bold", "Helvetica-Oblique"


def build_pdf(doc, pages_out=None):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import (BaseDocTemplate, Flowable, Frame, KeepTogether, NextPageTemplate, PageBreak, PageTemplate,
                                    Paragraph, Spacer)
    from reportlab.platypus.flowables import HRFlowable
    from reportlab.platypus.tableofcontents import TableOfContents

    font, bold, italic = _pdf_fonts()
    page_w, page_h = letter
    left, right = 54, page_w - 52

    def c(hex_colour):
        return colors.HexColor("#" + hex_colour.lstrip("#"))

    def text(value):
        return escape(str(value)).replace("\n", "<br/>")

    body = ParagraphStyle("body", fontName=font, fontSize=10.5, leading=14.5, spaceAfter=6)
    styles = {
        "h1": ParagraphStyle("h1", fontName=bold, fontSize=15, leading=19, textColor=c(NAVY), spaceBefore=16, spaceAfter=2),
        "point": ParagraphStyle("point", parent=body, leftIndent=18, bulletIndent=4, spaceAfter=3, bulletColor=c(ORANGE),
                                bulletFontName=bold),
        "tick": ParagraphStyle("tick", parent=body, leftIndent=18, bulletIndent=4, spaceAfter=3, bulletColor=c("70AD47"),
                               bulletFontName=bold),
        "caption": ParagraphStyle("caption", fontName=italic, fontSize=8.5, leading=11, textColor=c(GREY), alignment=TA_CENTER,
                                  spaceAfter=6),
        "note": ParagraphStyle("note", fontName=font, fontSize=8, leading=10, textColor=c(GREY)),
        "cell": ParagraphStyle("cell", fontName=font, fontSize=8.5, leading=10.5),
        "head": ParagraphStyle("head", fontName=bold, fontSize=8.5, leading=10.5, textColor=colors.white),
        "kpi_label": ParagraphStyle("kpi_label", fontName=bold, fontSize=8.5, leading=11, textColor=c(GREY), alignment=TA_CENTER),
        "toc_title": ParagraphStyle("toc_title", fontName=bold, fontSize=16, leading=20, textColor=c(NAVY), spaceAfter=2),
        "toc": ParagraphStyle("toc", fontName=font, fontSize=11, leading=15, textColor=c("262626"), spaceBefore=3),
    }
    width = right - left

    class Heading(Paragraph):
        def __init__(self, number, value):
            super().__init__(text(f"{number}. {value}"), styles["h1"])
            self.toc_number, self.toc_text = number, f"{number}.  {value}"

    class Bottom(Flowable):
        def __init__(self, parts):
            super().__init__()
            self.parts = parts
            self.need = sum(p.wrap(width, page_h)[1] for p in parts) + 66

        def wrap(self, avail_w, avail_h):
            self.avail = avail_h
            return avail_w, max(self.need, avail_h if avail_h >= self.need else self.need)

        def draw(self):
            y = self.need - 30
            for p in self.parts:
                _, h = p.wrap(width, page_h)
                y -= h
                p.drawOn(self.canv, 0, y)

    def cover(canvas, _):
        canvas.saveState()
        canvas.drawImage(_template_image("doc_cover_logo.jpg"), 218.2, page_h - 344.9, 175.6, 228.0)
        canvas.setFillColor(c(ORANGE))
        canvas.setFont(bold, 15.9)
        canvas.drawCentredString(page_w / 2, page_h - 361, COMPANY)
        title = Paragraph(text(doc["title"]), ParagraphStyle("ct", fontName=bold, fontSize=20, leading=25, textColor=c(NAVY),
                                                             alignment=TA_CENTER))
        _, h = title.wrap(width - 40, 200)
        title.drawOn(canvas, left + 20, page_h - 466 - h + 18)
        sub = Paragraph(text(doc.get("subtitle") or TAGLINE),
                        ParagraphStyle("cs", fontName=italic, fontSize=11.5, leading=15, textColor=c(GREY), alignment=TA_CENTER))
        _, h = sub.wrap(width - 60, 100)
        sub.drawOn(canvas, left + 30, page_h - 565 - h + 12)
        canvas.setFont(font, 9.5)
        canvas.setFillColor(c(GREY))
        for i, line in enumerate([f"{_label(doc, 'classification')}: {_label(doc, 'classification_value')}",
                                  f"{_label(doc, 'issued_by')}: {doc.get('issued_by') or ''}",
                                  f"{_label(doc, 'version')} {doc.get('version') or '1.0'}", doc["date"]]):
            canvas.drawCentredString(page_w / 2, page_h - 646 - i * 15.3, line)
        canvas.restoreState()

    def page(canvas, document):
        canvas.saveState()
        canvas.drawImage(_template_image("doc_header_logo.jpg"), 54.2, page_h - 68.4, 173.8, 31.4)
        first = [(f"{doc.get('subject') or 'Document'} | ", BLUE), (doc["title"][:70], ORANGE)]
        while canvas.stringWidth("".join(t for t, _ in first), bold, 9.5) > right - 250 and len(first[1][0]) > 10:
            first[1] = (first[1][0][:-4].rstrip() + "\u2026", ORANGE)
        line_w = canvas.stringWidth("".join(t for t, _ in first), bold, 9.5)
        centre = min(496, right - line_w / 2)
        x = centre - line_w / 2
        canvas.setFont(bold, 9.5)
        for value, colour in first:
            canvas.setFillColor(c(colour))
            canvas.drawString(x, page_h - 52.5, value)
            x += canvas.stringWidth(value, bold, 9.5)
        canvas.setFillColor(c(ORANGE))
        canvas.drawCentredString(centre, page_h - 64, f"{_label(doc, 'version')} {doc.get('version') or '1.0'}")
        canvas.setFillColor(c(BLUE))
        canvas.rect(54, page_h - 79, right - 54, 2, stroke=0, fill=1)
        canvas.setStrokeColor(c("D8D8D8"))
        canvas.setLineWidth(0.75)
        canvas.line(53, page_h - 728, right - 1, page_h - 728)
        canvas.setFillColor(c(GREY))
        canvas.setFont(font, 8.5)
        canvas.drawString(54, page_h - 740, doc.get("generated_by") or "Generated by VIRA")
        canvas.setFillColor(colors.black)
        canvas.setFont(font, 9.9)
        canvas.drawRightString(right, page_h - 740, str(document.page))
        canvas.restoreState()

    class Template(BaseDocTemplate):
        def afterFlowable(self, flowable):
            if isinstance(flowable, Heading):
                self.notify("TOCEntry", (0, text(flowable.toc_text), self.page))
                if pages_out is not None:
                    pages_out[flowable.toc_number] = self.page

    out = io.BytesIO()
    template = Template(out, pagesize=letter, title=doc["title"], author="VIRA", subject=doc.get("subject") or "")
    template.addPageTemplates([
        PageTemplate("cover", [Frame(left, 72, width, page_h - 162, id="c")], onPage=cover),
        PageTemplate("body", [Frame(left, 72, width, page_h - 162, leftPadding=0, rightPadding=0, id="b")], onPage=page),
    ])
    toc = TableOfContents(dotsMinLevel=0)
    toc.levelStyles = [styles["toc"]]
    story = [Spacer(1, 1), NextPageTemplate("body"), PageBreak(),
             Paragraph(text(_label(doc, "contents")), styles["toc_title"]),
             HRFlowable(width="100%", thickness=2, color=c(ORANGE), spaceBefore=4, spaceAfter=10), toc, PageBreak()]
    rule = lambda: HRFlowable(width="100%", thickness=1, color=c(ORANGE), spaceBefore=2, spaceAfter=8)
    for chapter in doc["chapters"]:
        flow = [Heading(chapter["number"], chapter["heading"]), rule()]
        flow += [Paragraph(text(p), body) for p in chapter["paragraphs"]]
        points = chapter.get("points") or {}
        for i, item in enumerate(points.get("items") or [], 1):
            style = points.get("style") or "bullets"
            mark = f"{i}." if style == "numbers" else "\u2713" if style == "ticks" else "\u2022"
            content = text(item["text"])
            if item.get("highlight"):
                content = f'<font color="#{NAVY}"><b>{content}</b></font>'
            flow.append(Paragraph(content, styles["tick" if style == "ticks" else "point"], bulletText=mark))
        visual = chapter.get("visual")
        if not visual:
            story.append(KeepTogether(flow[:3]))
            story += flow[3:]
            continue
        story.append(KeepTogether(flow + _pdf_visual(visual, width, styles, body, text, c, font, bold)))
    if doc.get("sources"):
        story += [Spacer(1, 10), Paragraph(text(f"{_label(doc, 'sources')}: " + "; ".join(doc["sources"])),
                                           ParagraphStyle("src", parent=styles["note"], fontName=italic))]
    story.append(Bottom([HRFlowable(width="100%", thickness=1, color=c(ORANGE), spaceAfter=18),
                         Paragraph(CLOSING_TITLE, ParagraphStyle("ct2", fontName=bold, fontSize=12.9, leading=16,
                                                                 textColor=c(NAVY), alignment=TA_CENTER, spaceAfter=6)),
                         Paragraph(CLOSING_LINE, ParagraphStyle("cl", fontName=italic, fontSize=12, leading=15,
                                                                textColor=c(ORANGE), alignment=TA_CENTER))]))
    template.multiBuild(story)
    return out.getvalue()


def _pdf_widths(visual, lengths, width, font, bold):
    """Column widths in proportion to their text, widened where a column would split its longest word ("Med-ium")."""
    from reportlab.pdfbase.pdfmetrics import stringWidth
    widths = [width * l / sum(lengths) for l in lengths]
    try:
        need = [max([stringWidth(w, bold, 8.5) for w in str(visual["header"][i]).split()]
                    + [stringWidth(w, font, 8.5) for r in visual["rows"] for w in str(r[i]).split()] + [0]) + 13
                for i in range(len(widths))]
    except Exception:
        return widths
    short = [i for i, (w, n) in enumerate(zip(widths, need)) if w < n]
    if not short or sum(need) > width:
        return widths
    fixed = sum(need[i] for i in short)
    rest = sum(lengths[i] for i in range(len(widths)) if i not in short)
    if not rest:
        return widths
    return [need[i] if i in short else (width - fixed) * lengths[i] / rest for i in range(len(widths))]


def _pdf_visual(visual, width, styles, body, text, c, font, bold):
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Image, Paragraph, Spacer, Table, TableStyle
    parts = [Spacer(1, 6)]
    if visual["kind"] in ("image", "chart"):
        w, h = _image_size(visual["png"])
        target = width if visual["kind"] == "chart" or w >= h else min(width, 11 * cm * w / h)
        parts.append(Image(io.BytesIO(visual["png"]), width=target, height=target * h / w))
    elif visual["kind"] == "table":
        if visual.get("title"):
            parts.append(Paragraph(f"<b>{text(visual['title'])}</b>", ParagraphStyle("tt", parent=body, textColor=c(NAVY),
                                                                                      spaceAfter=3)))
        header = [Paragraph(text(h), styles["head"]) for h in visual["header"]]
        rows = [[Paragraph(text(v), styles["cell"]) for v in r] for r in visual["rows"]]
        lengths = [max(len(str(visual["header"][i])), *(len(str(r[i])) for r in visual["rows"]), 4) ** 0.7
                   for i in range(len(visual["header"]))]
        table = Table([header] + rows, colWidths=_pdf_widths(visual, lengths, width, font, bold), repeatRows=1)
        commands = [("BACKGROUND", (0, 0), (-1, 0), c(BLUE)), ("GRID", (0, 0), (-1, -1), 0.4, c("C9D3E6")),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        commands += [("BACKGROUND", (0, r), (-1, r), c(STRIPE)) for r in range(2, len(rows) + 1, 2)]
        table.setStyle(TableStyle(commands))
        parts.append(table)
    elif visual["kind"] == "kpis":
        cards = visual["cards"]
        cells = []
        for i, card in enumerate(cards):
            value = str(card.get("value") or "")
            size = 18 if len(value) <= 10 else 13
            cells.append([Paragraph(f'<font color="{COLOURS[i % 3]}">{text(value)}</font>',
                                    ParagraphStyle("kv", fontName=bold, fontSize=size, leading=size + 4, alignment=TA_CENTER)),
                          Paragraph(text(card.get("label") or ""), styles["kpi_label"])])
        table = Table([cells], colWidths=[width / len(cards)] * len(cards))
        table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), c(CARD)), ("BOX", (0, 0), (-1, -1), 0.6, c("D3DCEC")),
                                   ("INNERGRID", (0, 0), (-1, -1), 6, colors.white), ("TOPPADDING", (0, 0), (-1, -1), 10),
                                   ("BOTTOMPADDING", (0, 0), (-1, -1), 10)]))
        parts.append(table)
    if visual.get("caption"):
        parts.append(Paragraph(text(visual["caption"]), styles["caption"]))
    if visual.get("note"):
        parts.append(Paragraph(text(visual["note"]), styles["note"]))
    parts.append(Spacer(1, 6))
    return parts


def today():
    return datetime.now().strftime("%d %B %Y")
