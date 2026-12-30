import datetime
import io
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = os.path.join(HERE, "templates", "org_logo.png")
PHOTO = os.path.join(HERE, "templates", "org_photo.png")
PAGE_W, PAGE_H = 1190.52, 841.92
BOX_W, BOX_H = 133.0, 57.0
COL_W = 180.0
STACK_STEP = 64.0
INDENT = 18.0
STACK_MAX = 8
BODY_LEFT, BODY_RIGHT = 40.0, 1150.0
BODY_BOTTOM = 655.0
LEFT_BOTTOM = 738.0
LEGEND_LEFT = 652.0
MAX_PAGES = 40
FONT, FONT_BOLD = "Helvetica", "Helvetica-Bold"
TITLE_COLOR = "1F4E79"
LINE_COLOR = "1F3864"
ORANGE_RULE = "F07F2D"
BAND_BLUE = "0070C0"
CATEGORIES = {
    "expat": {"fill": "FF7F00", "border": "C55A11", "label": "Expat Position in Nigeria", "vacant": "Expats Position in Nigeria TBH"},
    "national": {"fill": "1E7B3A", "border": "2E7D32", "label": "Nationals", "vacant": "Nationals TBH"},
    "baroda": {"fill": "0070C0", "border": "0070C0", "label": "Current Position in Baroda", "vacant": "Positions In Baroda TBH"},
    "other": {"fill": "6B7B8C", "border": "6B7B8C", "label": "Not specified", "vacant": "Not specified TBH"},
}
COLUMNS = ["Position Key", "Employee ID", "Name", "Role", "Reports To", "Category", "Status", "Department", "Team", "Notes"]


def category_of(value):
    text = str(value or "").strip().lower()
    if not text:
        return "other"
    if "baroda" in text or "india" in text or "vadodara" in text:
        return "baroda"
    if "national" in text or "local" in text:
        return "national"
    if "expat" in text:
        return "expat"
    return "other"


def is_vacant(position):
    name = str(position.get("name") or "").strip().upper()
    if not name:
        return bool(position.get("vacant")) or not position.get("employee_id")
    return bool(position.get("vacant")) or name in ("TBH", "VACANT", "TBD", "TO BE HIRED")


def build_tree(positions):
    by_key = {p["key"]: p for p in positions}
    children = {p["key"]: [] for p in positions}
    for p in positions:
        parent = p.get("parent")
        if parent in by_key and parent != p["key"]:
            children[parent].append(p["key"])
    return by_key, children


def subtree(key, children):
    seen, stack = [], [key]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.append(current)
        stack.extend(reversed(children.get(current, [])))
    return seen


def counts(keys, by_key):
    filled = {c: 0 for c in CATEGORIES}
    vacant = {c: 0 for c in CATEGORIES}
    for key in keys:
        p = by_key[key]
        bucket = vacant if is_vacant(p) else filled
        bucket[p.get("category") or "other"] += 1
    return filled, vacant


def _width(text, font, size):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    return stringWidth(text, font, size)


def _wrap(text, font, size, width, max_lines):
    words, lines, line = str(text or "").split(), [], ""
    for word in words:
        trial = (line + " " + word).strip()
        if line and _width(trial, font, size) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    if line:
        lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and _width(lines[-1] + "…", font, size) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] += "…"
    return lines


def _fit_line(text, font, size, width, minimum=4.5):
    text = str(text or "")
    while size > minimum and _width(text, font, size) > width:
        size -= 0.25
    return size


class Page:

    def __init__(self, title, subtitle, footer=""):
        self.ops = []
        self.title = title
        self.subtitle = subtitle
        self.footer = footer

    def rect(self, x, y, w, h, fill=None, stroke=None, width=1.0, radius=0.0, dash=None):
        self.ops.append(("rect", x, y, w, h, fill, stroke, width, radius, dash))

    def line(self, x1, y1, x2, y2, color=LINE_COLOR, width=1.6, arrow=False, dash=None):
        self.ops.append(("line", x1, y1, x2, y2, color, width, arrow, dash))

    def text(self, x, y, w, text, size, bold=False, color="000000", align="left"):
        self.ops.append(("text", x, y, w, text, size, bold, color, align))

    def image(self, path, x, y, w, h):
        self.ops.append(("image", path, x, y, w, h))


def _box(page, position, x, y):
    cat = CATEGORIES[position.get("category") or "other"]
    vacant = is_vacant(position)
    if vacant:
        page.rect(x, y, BOX_W, BOX_H, fill="FFFFFF", stroke=cat["border"], width=2.0)
    else:
        page.rect(x, y, BOX_W, BOX_H, fill=cat["fill"], stroke=None)
    page.image(PHOTO, x + 4, y + 3, 40, 39)
    text_x, text_w = x + 47, BOX_W - 50
    color = "1F2D3D" if vacant else "FFFFFF"
    lines = []
    if position.get("employee_id"):
        lines.append((str(position["employee_id"]), 6.5, False))
    elif vacant:
        lines.append(("MEMBER ID", 6.0, True))
    for part in _wrap(str(position.get("role") or "").upper(), FONT_BOLD, 6.6, text_w, 4 - len(lines)):
        lines.append((part, 6.6, True))
    top = y + 4 + max(0, (38 - len(lines) * 8.2) / 2)
    for text, size, bold in lines:
        page.text(text_x, top, text_w, text, size, bold, color, "center")
        top += 8.2
    bar_y = y + 42
    page.rect(x - 6, bar_y, BOX_W + 12, 12, fill="FFFFFF", stroke="1F4E79", width=1.4)
    name = "TBH" if vacant else str(position.get("name") or "").upper()
    size = _fit_line(name, FONT_BOLD, 6.8, BOX_W + 6)
    page.text(x - 3, bar_y + 2.6, BOX_W + 6, name, size, True, "000000", "center")


def _frame(page, legend, headcount):
    page.rect(18, 20, PAGE_W - 36, PAGE_H - 34, fill="FFFFFF", stroke=BAND_BLUE, width=1.6, radius=26)
    page.rect(18, PAGE_H - 58, PAGE_W - 36, 44, fill=BAND_BLUE, stroke=None, radius=20)
    page.rect(18, PAGE_H - 58, PAGE_W - 36, 20, fill=BAND_BLUE, stroke=None)
    page.line(18, PAGE_H - 60, PAGE_W - 18, PAGE_H - 60, ORANGE_RULE, 2.4)
    page.text(60, 34, 330, page.title, 13, True, TITLE_COLOR, "left")
    page.line(55, 54, 345, 54, ORANGE_RULE, 1.0)
    page.text(70, 62, 300, page.subtitle, 9.5, False, TITLE_COLOR, "left")
    if os.path.exists(LOGO):
        page.image(LOGO, PAGE_W - 108, 30, 60, 70)
    page.text(PAGE_W - 140, 102, 124, "STERLING OIL", 7, True, BAND_BLUE, "center")
    if page.footer:
        page.text(60, PAGE_H - 36, 600, page.footer, 8, False, "FFFFFF", "left")
    order = ["expat", "national", "baroda"]
    lx, ly = 660.0, 672.0
    for column, cat in enumerate(order):
        for row, kind in enumerate(("filled", "vacant")):
            x, y = lx + column * 165, ly + row * 34
            style = CATEGORIES[cat]
            if kind == "filled":
                page.rect(x, y, 26, 28, fill=style["fill"], stroke=None)
                label = style["label"]
            else:
                page.rect(x + 1, y + 1, 24, 26, fill="FFFFFF", stroke=style["border"], width=1.6)
                label = style["vacant"]
            page.rect(x + 26, y, 102, 28, fill="FFFFFF", stroke="9AA5B1", width=0.6)
            for i, part in enumerate(_wrap(label, FONT, 6.4, 96, 2)):
                page.text(x + 29, y + (6 if len(_wrap(label, FONT, 6.4, 96, 2)) > 1 else 10.5) + i * 8, 96, part, 6.4,
                          False, "000000", "center")
            page.rect(x + 128, y, 22, 28, fill="FFFFFF", stroke="9AA5B1", width=0.6)
            value = legend[0 if kind == "filled" else 1][cat]
            page.text(x + 128, y + 10.5, 22, f"{value:02d}", 7, True, "000000", "center")
    unknown = legend[0]["other"] + legend[1]["other"]
    if unknown:
        page.rect(lx, ly - 22, 14, 14, fill=CATEGORIES["other"]["fill"], stroke=None)
        page.text(lx + 20, ly - 19, 460, f"Category not recorded in the source: {unknown:02d} position(s)", 7, True,
                  "000000", "left")
    page.line(660, 752, PAGE_W - 22, 752, ORANGE_RULE, 0.9)
    page.text(680, 762, 480, headcount, 13, True, TITLE_COLOR, "left")
    for x, label in ((70, "HOD"), (210, "COO"), (350, "CEO")):
        page.text(x, 764, 100, label, 12, True, TITLE_COLOR, "center")
    for x in (180, 320, 460):
        page.line(x, 748, x, 790, ORANGE_RULE, 0.9)


def _stack(key, children, limit):
    items, deeper = [], False
    for child in children.get(key, []):
        items.append((child, 1))
        for grand in children.get(child, []):
            items.append((grand, 2))
            if children.get(grand):
                deeper = True
    shown = items[:max(0, limit)]
    if shown and shown[-1][1] == 1 and len(items) > len(shown) and items[len(shown)][1] == 2:
        shown = shown[:-1]
    return shown, len(items) - len(shown), deeper or len(shown) < len(items)


def _depth(key, children):
    best, stack = 0, [(key, 0)]
    while stack:
        current, level = stack.pop()
        best = max(best, level)
        stack.extend((c, level + 1) for c in children.get(current, []))
    return best


def _mode(key, children):
    for child in children.get(key, []):
        if len(children.get(child, [])) + sum(len(children.get(g, [])) for g in children.get(child, [])) > STACK_MAX + 2:
            return "overview"
    return "team"


def layout(positions, root_key, title, manager_key=None, year=None, footer=""):
    by_key, children = build_tree(positions)
    year = year or datetime.date.today().year
    subtitle = f"ORGANOGRAM FOR YEAR {year}"
    base = str(title).split(" – ")[0].upper()
    if manager_key is None and len(children.get(root_key, [])) == 1 and children.get(children[root_key][0]):
        manager_key, root_key = root_key, children[root_key][0]
    pages, queue, planned = [], [(root_key, manager_key, str(title).upper())], {root_key}
    while queue and len(pages) < MAX_PAGES:
        key, manager, page_title = queue.pop(0)
        deferred = _layout_root(pages, key, manager, page_title, subtitle, by_key, children, _mode(key, children), footer)
        for child in deferred:
            if child not in planned:
                planned.add(child)
                queue.append((child, None, base))
    return pages, len(queue)


def _layout_root(pages, key, manager, title, subtitle, by_key, children, mode, footer=""):
    members = subtree(key, children)
    legend = counts(members, by_key)
    available = sum(legend[0].values())
    vacant = sum(legend[1].values())
    headcount = f"TOTAL HEADCOUNT: {len(members)} (Available: {available}, Vacant: {vacant})"
    kids = children.get(key, [])
    deferred = []
    fits = max(1, min(len(kids), int((BODY_RIGHT - BODY_LEFT + (COL_W - BOX_W)) // COL_W)))

    def draw(cols):
        rows = [kids[i:i + cols] for i in range(0, len(kids), cols)] or [[]]
        body = Page(title, subtitle, footer)
        cx = PAGE_W / 2
        top = 40.0
        if manager:
            _box(body, by_key[manager], cx - BOX_W / 2, top)
            body.line(cx, top + BOX_H, cx, top + BOX_H + 22, arrow=True)
            top += BOX_H + 22
        _box(body, by_key[key], cx - BOX_W / 2, top)
        trunk_top = top + BOX_H
        y = trunk_top + 34
        last_bus = None
        if mode == "overview":
            planned = [[([], 0, bool(children.get(child))) for child in row] for row in rows]
        else:
            planned = [[_stack(child, children, STACK_MAX + 2) for child in row] for row in rows]
        grid_left = cx - (cols * COL_W - (COL_W - BOX_W)) / 2
        trunk_x = cx
        if len(rows) > 1:
            busy = [{i for row in planned[:-1] for i, st in enumerate(row) if any(level == 2 for _, level in st[0])}]
            options = sorted(range(1, cols), key=lambda k: abs(k - cols / 2))
            pick = next((k for k in options if k - 1 not in busy[0]), options[0] if options else 0)
            trunk_x = grid_left + pick * COL_W - (COL_W - BOX_W - INDENT - 6) / 2 if options else cx
        for index, row in enumerate(rows):
            width = len(row) * COL_W - (COL_W - BOX_W)
            left = grid_left if len(row) == cols else cx - width / 2
            stacks = planned[index]
            height = BOX_H + max([len(st[0]) for st in stacks] + [0]) * STACK_STEP + (30 if mode == "team" else 40)
            bus = y - 16
            centers = [left + i * COL_W + BOX_W / 2 for i in range(len(row))]
            join = cx if index == 0 and len(rows) == 1 else trunk_x
            ends = centers + [join] + ([cx] if index == 0 else [])
            body.line(min(ends), bus, max(ends), bus)
            if index == 0:
                first_bus = bus
            last_bus = bus
            for i, child in enumerate(row):
                bx = left + i * COL_W
                body.line(centers[i], bus, centers[i], y, arrow=True)
                _box(body, by_key[child], bx, y)
                items, hidden, more = stacks[i]
                last_mid = {1: None, 2: None}
                anchor = {1: bx + 10, 2: None}
                anchor_top = {2: None}
                for n, (member, level) in enumerate(items):
                    sy = y + BOX_H + 14 + n * STACK_STEP
                    sx = bx + INDENT * level
                    if level == 2 and anchor[2] is None:
                        continue
                    _box(body, by_key[member], sx, sy)
                    ax = anchor[level]
                    start = (y + BOX_H) if level == 1 else anchor_top[2]
                    body.line(ax, start if last_mid[level] is None else last_mid[level], ax, sy + 22)
                    body.line(ax, sy + 22, sx, sy + 22, arrow=True)
                    last_mid[level] = sy + 22
                    if level == 1:
                        anchor[2] = sx + 10
                        anchor_top = {2: sy + BOX_H}
                        last_mid[2] = None
                if more:
                    if child not in deferred:
                        deferred.append(child)
                    count = len(subtree(child, children)) - 1
                    note_y = (y + BOX_H + 14 + (len(items) - 1) * STACK_STEP + BOX_H + 3) if items else (y + BOX_H + 4)
                    if mode == "overview" or not items:
                        label = f"Team of {count} – see its page"
                    elif hidden:
                        label = f"+{hidden} more – see its page"
                    else:
                        label = "Next level – see its page"
                    body.text(bx - 6, note_y, BOX_W + 12, label, 6.5, True, TITLE_COLOR, "center")
            y += height
        if last_bus is not None:
            body.line(cx, trunk_top, cx, first_bus)
            if last_bus != first_bus:
                body.line(trunk_x, first_bus, trunk_x, last_bus)
        body.anchor = trunk_top + 18
        return body

    best, best_scale = None, -1.0
    for cols in [fits] + list(range(fits + 1, min(len(kids), 24) + 1)):
        body = draw(cols)
        scale = _scale_for(body.ops, PAGE_W / 2, body.anchor)
        if scale > best_scale + 0.01:
            best, best_scale = body, scale
        if scale >= 1.0:
            break
    page = Page(title, subtitle, footer)
    _frame(page, legend, headcount)
    cx = PAGE_W / 2
    body = best
    page.ops += _fit_body(body.ops, cx, body.anchor)
    pages.append(page)
    return deferred


def _extent(ops):
    xs, ys = [], []
    for op in ops:
        if op[0] == "rect":
            xs += [op[1], op[1] + op[3]]
            ys += [op[2], op[2] + op[4]]
        elif op[0] == "line":
            xs += [op[1], op[3]]
            ys += [op[2], op[4]]
        elif op[0] == "text":
            xs += [op[1], op[1] + op[3]]
            ys += [op[2], op[2] + op[5] * 1.3]
        elif op[0] == "image":
            xs += [op[2], op[2] + op[4]]
            ys += [op[3], op[3] + op[5]]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else (0, 0, 0, 0)


def _below(op, top):
    if op[0] == "line":
        return min(op[2], op[4]) >= top - 0.5
    if op[0] == "image":
        return op[3] >= top - 0.5
    return op[2] >= top - 0.5


def _scale_for(ops, cx, top):
    rows = [op for op in ops if _below(op, top)]
    if not rows:
        return 1.0
    x0, y0, x1, y1 = _extent(rows)
    half = max(cx - x0, x1 - cx, 1.0)
    return min(1.0, (cx - BODY_LEFT + 6) / half, (BODY_BOTTOM - top) / max(y1 - top, 1.0))


def _fit_body(ops, cx, top):
    scale = _scale_for(ops, cx, top)
    if scale >= 1.0:
        return ops

    def px(x, y):
        return cx + (x - cx) * scale if y >= top - 0.5 else x

    def py(y):
        return top + (y - top) * scale if y >= top else y

    fitted = []
    for op in ops:
        kind = op[0]
        k = scale if _below(op, top) else 1.0
        if kind == "rect":
            _, x, y, w, h, fill, stroke, width, radius, dash = op
            fitted.append(("rect", px(x, y), py(y), w * k, h * k, fill, stroke, max(0.5, width * k), radius * k, dash))
        elif kind == "line":
            _, x1, y1, x2, y2, color, width, arrow, dash = op
            fitted.append(("line", px(x1, y1), py(y1), px(x2, y2), py(y2), color, max(0.8, width * k), arrow, dash))
        elif kind == "text":
            _, x, y, w, text, size, bold, color, align = op
            fitted.append(("text", px(x, y), py(y), w * k, text, size * k, bold, color, align))
        elif kind == "image":
            _, path, x, y, w, h = op
            fitted.append(("image", path, px(x, y), py(y), w * k, h * k))
    return fitted


def layout_list(positions, keys, title, footer="", year=None):
    by_key, _ = build_tree(positions)
    year = year or datetime.date.today().year
    legend = counts(keys, by_key)
    available, vacant = sum(legend[0].values()), sum(legend[1].values())
    headcount = f"TOTAL: {len(keys)} (Available: {available}, Vacant: {vacant})"
    cols = int((BODY_RIGHT - BODY_LEFT + (COL_W - BOX_W)) // COL_W)
    per_page = cols * int((LEFT_BOTTOM - 120) // 80)
    pages = []
    for start in range(0, len(keys), per_page):
        page = Page(f"{title} – NOT LINKED TO A MANAGER" + (" (CONTINUED)" if start else ""), f"ORGANOGRAM FOR YEAR {year}",
                    footer)
        _frame(page, legend, headcount)
        page.text(60, 84, 700, "These people have no manager (or their manager is not in the source), so they are listed "
                               "here instead of in the chart.", 8, False, TITLE_COLOR, "left")
        chunk = keys[start:start + per_page]
        for index, key in enumerate(chunk):
            row, col = divmod(index, cols)
            width = min(len(chunk) - row * cols, cols) * COL_W - (COL_W - BOX_W)
            left = max(BODY_LEFT, PAGE_W / 2 - width / 2)
            x, y = left + col * COL_W, 120 + row * 80
            if y + BOX_H > (LEFT_BOTTOM if x + BOX_W < LEGEND_LEFT else BODY_BOTTOM):
                continue
            _box(page, by_key[key], x, y)
        pages.append(page)
    return pages


def render_pdf(pages):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    buffer = io.BytesIO()
    sheet = canvas.Canvas(buffer, pagesize=(PAGE_W, PAGE_H))
    images = {}
    for page in pages:
        for op in page.ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, h, fill, stroke, width, radius, dash = op
                sheet.setLineWidth(width)
                sheet.setDash(*(dash or []))
                if fill:
                    sheet.setFillColor(HexColor("#" + fill))
                if stroke:
                    sheet.setStrokeColor(HexColor("#" + stroke))
                args = (x, PAGE_H - y - h, w, h)
                if radius:
                    sheet.roundRect(*args, radius, stroke=1 if stroke else 0, fill=1 if fill else 0)
                else:
                    sheet.rect(*args, stroke=1 if stroke else 0, fill=1 if fill else 0)
                sheet.setDash()
            elif kind == "line":
                _, x1, y1, x2, y2, color, width, arrow, dash = op
                sheet.setStrokeColor(HexColor("#" + color))
                sheet.setFillColor(HexColor("#" + color))
                sheet.setLineWidth(width)
                sheet.line(x1, PAGE_H - y1, x2, PAGE_H - y2)
                if arrow:
                    _arrow_pdf(sheet, x1, PAGE_H - y1, x2, PAGE_H - y2)
            elif kind == "text":
                _, x, y, w, text, size, bold, color, align = op
                sheet.setFillColor(HexColor("#" + color))
                sheet.setFont(FONT_BOLD if bold else FONT, size)
                base = PAGE_H - y - size * 0.82
                if align == "center":
                    sheet.drawCentredString(x + w / 2, base, text)
                elif align == "right":
                    sheet.drawRightString(x + w, base, text)
                else:
                    sheet.drawString(x, base, text)
            elif kind == "image":
                _, path, x, y, w, h = op
                if path not in images:
                    images[path] = ImageReader(path)
                sheet.drawImage(images[path], x, PAGE_H - y - h, w, h, mask="auto")
        sheet.showPage()
    sheet.save()
    return buffer.getvalue()


def _arrow_pdf(sheet, x1, y1, x2, y2):
    import math
    angle = math.atan2(y2 - y1, x2 - x1)
    size = 4.2
    path = sheet.beginPath()
    path.moveTo(x2, y2)
    path.lineTo(x2 - size * math.cos(angle - 0.45), y2 - size * math.sin(angle - 0.45))
    path.lineTo(x2 - size * math.cos(angle + 0.45), y2 - size * math.sin(angle + 0.45))
    path.close()
    sheet.drawPath(path, stroke=0, fill=1)


def render_pptx(pages):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.oxml.ns import qn
    from pptx.util import Pt
    deck = Presentation()
    deck.slide_width, deck.slide_height = Pt(PAGE_W), Pt(PAGE_H)
    blank = deck.slide_layouts[6]
    for page in pages:
        slide = deck.slides.add_slide(blank)
        for op in page.ops:
            kind = op[0]
            if kind == "rect":
                _, x, y, w, h, fill, stroke, width, radius, dash = op
                shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if radius else MSO_SHAPE.RECTANGLE,
                                               Pt(x), Pt(y), Pt(w), Pt(h))
                if radius:
                    shape.adjustments[0] = min(0.5, radius / max(min(w, h), 1))
                if fill:
                    shape.fill.solid()
                    shape.fill.fore_color.rgb = RGBColor.from_string(fill)
                else:
                    shape.fill.background()
                if stroke:
                    shape.line.color.rgb = RGBColor.from_string(stroke)
                    shape.line.width = Pt(width)
                else:
                    shape.line.fill.background()
                shape.shadow.inherit = False
                shape.text_frame.text = ""
            elif kind == "line":
                _, x1, y1, x2, y2, color, width, arrow, dash = op
                connector = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Pt(x1), Pt(y1), Pt(x2), Pt(y2))
                connector.line.color.rgb = RGBColor.from_string(color)
                connector.line.width = Pt(width)
                if arrow:
                    line = connector.line._get_or_add_ln()
                    tail = line.makeelement(qn("a:tailEnd"), {"type": "triangle", "w": "sm", "len": "sm"})
                    line.append(tail)
            elif kind == "text":
                _, x, y, w, text, size, bold, color, align = op
                box = slide.shapes.add_textbox(Pt(x), Pt(y - 1), Pt(w), Pt(size * 1.4))
                frame = box.text_frame
                frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = 0
                frame.word_wrap = False
                frame.vertical_anchor = MSO_ANCHOR.TOP
                paragraph = frame.paragraphs[0]
                paragraph.alignment = {"center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}.get(align, PP_ALIGN.LEFT)
                run = paragraph.add_run()
                run.text = text
                run.font.size = Pt(size)
                run.font.bold = bold
                run.font.name = "Arial"
                run.font.color.rgb = RGBColor.from_string(color)
            elif kind == "image":
                _, path, x, y, w, h = op
                slide.shapes.add_picture(path, Pt(x), Pt(y), Pt(w), Pt(h))
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def render_png(pdf, scale=2.0):
    import pypdfium2 as pdfium
    document = pdfium.PdfDocument(pdf)
    images = []
    try:
        for index in range(len(document)):
            picture = document[index].render(scale=scale).to_pil().convert("RGB")
            out = io.BytesIO()
            picture.save(out, "PNG", optimize=True)
            images.append(out.getvalue())
    finally:
        document.close()
    return images


def preview_png(png, longest=1000):
    from PIL import Image
    picture = Image.open(io.BytesIO(png)).convert("RGB")
    picture.thumbnail((longest, longest))
    out = io.BytesIO()
    picture.save(out, "PNG", optimize=True)
    return out.getvalue()


def bundle_png(images, names):
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        used = set()
        for number, (image, name) in enumerate(zip(images, names), 1):
            base = re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 _()-]+", " ", name.replace("–", "-"))).strip()[:70] or "Org Chart"
            file_name = f"{number:02d} {base}.png"
            while file_name in used:
                file_name = file_name.replace(".png", " (2).png")
            used.add(file_name)
            archive.writestr(file_name, image)
    return out.getvalue()


def _people_rows(positions, keys):
    by_key = {p["key"]: p for p in positions}
    labels = {"expat": "Expat Nigeria", "national": "National", "baroda": "Baroda", "other": ""}
    rows = []
    for key in keys:
        p = by_key[key]
        manager = by_key.get(p.get("parent")) or {}
        manager_name = ("TBH – " + str(manager.get("role") or "")) if manager and is_vacant(manager) else manager.get("name") or ""
        rows.append(["TBH" if is_vacant(p) else p.get("name") or "", p.get("employee_id") or "", p.get("role") or "",
                     manager_name, labels[p.get("category") or "other"], "TBH" if is_vacant(p) else "Filled"])
    return rows


def render_docx(images, positions, keys, title, footer=""):
    from docx import Document
    from docx.enum.section import WD_ORIENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt, RGBColor
    document = Document()
    section = document.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width, section.page_height = Inches(16.54), Inches(11.69)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, side, Inches(0.4))
    style = document.styles["Normal"]
    style.font.name = "Arial"
    style.font.size = Pt(9)
    if footer:
        paragraph = section.footer.paragraphs[0]
        paragraph.text = footer
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
        for run in paragraph.runs:
            run.font.size = Pt(8)
            run.font.color.rgb = RGBColor(0x55, 0x55, 0x55)
    for number, image in enumerate(images):
        if number:
            document.add_page_break()
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.add_run().add_picture(io.BytesIO(image), width=Inches(15.6))
    document.add_page_break()
    heading = document.add_paragraph()
    run = heading.add_run(f"{title} – people in this chart")
    run.bold = True
    run.font.size = Pt(14)
    run.font.color.rgb = RGBColor(0x1F, 0x4E, 0x79)
    headers = ["Name", "Employee ID", "Role", "Reports To", "Category", "Status"]
    rows = _people_rows(positions, keys)
    table = document.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    for cell, text in zip(table.rows[0].cells, headers):
        cell.text = text
        for run in cell.paragraphs[0].runs:
            run.bold = True
    for row in rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, row):
            cell.text = str(value)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


HTML_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--ink:#1F2D3D;--title:#1F4E79;--rule:#F07F2D;--band:#0070C0;--line:#1F4E79;--paper:#FFFFFF;--bg:#F3F6FA}
*{box-sizing:border-box}body{margin:0;font-family:Arial,Helvetica,sans-serif;color:var(--ink);background:var(--bg)}
header{background:var(--paper);border-bottom:3px solid var(--rule);padding:14px 20px;display:flex;flex-wrap:wrap;gap:12px;align-items:center}
header h1{margin:0;font-size:20px;color:var(--title);text-transform:uppercase}header .sub{color:var(--title);font-size:12px}
header .grow{flex:1}input{padding:7px 10px;border:1px solid #9AA5B1;border-radius:6px;min-width:220px;font-size:13px}
button{padding:7px 10px;border:1px solid var(--title);background:#fff;color:var(--title);border-radius:6px;cursor:pointer;font-size:12px}
button:hover{background:#EAF1F8}.legend{display:flex;flex-wrap:wrap;gap:8px;padding:10px 20px;background:var(--paper);font-size:12px;align-items:center}
.legend span{display:inline-flex;align-items:center;gap:6px;border:1px solid #D5DCE3;padding:4px 8px;border-radius:4px}
.legend i{width:14px;height:14px;display:inline-block}.total{font-weight:bold;color:var(--title);margin-left:auto}
#wrap{overflow:auto;padding:24px;height:calc(100vh - 150px)}#tree{transform-origin:0 0;display:inline-block}
.tree ul{padding-top:18px;position:relative;display:flex;justify-content:center;margin:0;padding-left:0}
.tree li{list-style:none;text-align:center;position:relative;padding:18px 6px 0 6px}
.tree li::before,.tree li::after{content:"";position:absolute;top:0;right:50%;border-top:1.5px solid var(--line);width:50%;height:18px}
.tree li::after{right:auto;left:50%;border-left:1.5px solid var(--line)}.tree li:only-child::after,.tree li:only-child::before{display:none}
.tree li:only-child{padding-top:0}.tree li:first-child::before,.tree li:last-child::after{border:0 none}
.tree li:last-child::before{border-right:1.5px solid var(--line);border-radius:0 4px 0 0}.tree li:first-child::after{border-radius:4px 0 0 0}
.tree ul ul::before{content:"";position:absolute;top:0;left:50%;border-left:1.5px solid var(--line);width:0;height:18px}
.card{display:inline-block;width:170px;text-align:left;cursor:pointer;position:relative}
.card .top{display:flex;gap:6px;padding:4px;min-height:58px;align-items:center}
.card .ph{width:44px;height:48px;background:#B5B5B5;flex:none;border-radius:2px;position:relative;overflow:hidden}
.card .ph::before{content:"";position:absolute;width:18px;height:18px;border-radius:50%;background:#fff;left:13px;top:7px}
.card .ph::after{content:"";position:absolute;width:34px;height:22px;border-radius:17px 17px 0 0;background:#fff;left:5px;top:28px}
.card .txt{font-size:10px;font-weight:bold;text-transform:uppercase;line-height:1.25;text-align:center;flex:1}
.card .id{font-weight:normal;font-size:10px}.card .name{background:#fff;border:1.5px solid var(--title);margin:0 -6px;padding:2px 4px;
font-size:10px;font-weight:bold;text-align:center;text-transform:uppercase;color:#000}
.filled{color:#fff}.vacant{background:#fff;border:2px solid}.count{font-size:10px;color:var(--title);font-weight:bold;margin-top:3px}
.closed>ul{display:none}.hit .card{outline:3px solid #FFD400;outline-offset:2px}
footer{position:fixed;bottom:0;left:0;right:0;background:var(--band);color:#fff;font-size:12px;padding:6px 20px}
</style></head><body>
<header><div><h1>__TITLE__</h1><div class="sub">ORGANOGRAM FOR YEAR __YEAR__</div></div><div class="grow"></div>
<input id="q" placeholder="Search name, ID or role" aria-label="Search"><button id="find">Find</button>
<button id="open">Expand all</button><button id="shut">Collapse all</button>
<button id="fitb">Fit</button><button id="minus" aria-label="Zoom out">−</button><button id="plus" aria-label="Zoom in">+</button></header>
<div class="legend" id="legend"></div><div id="wrap"><div id="tree" class="tree"></div></div><footer>__FOOTER__</footer>
<script>
(function(){
const DATA=__DATA__;const COLORS=__COLORS__;
const byKey={};DATA.people.forEach(p=>{byKey[p.key]=p;p.kids=[]});
DATA.people.forEach(p=>{if(p.parent&&byKey[p.parent])byKey[p.parent].kids.push(p.key)});
function size(k){return byKey[k].kids.reduce((n,c)=>n+1+size(c),0)}
function card(p){const c=COLORS[p.category]||COLORS.other;const d=document.createElement("div");
d.className="card "+(p.vacant?"vacant":"filled");if(p.vacant){d.style.borderColor=c.border}else{d.style.background=c.fill}
const id=p.employee_id?'<div class="id">'+esc(p.employee_id)+'</div>':(p.vacant?'<div class="id">MEMBER ID</div>':'');
d.innerHTML='<div class="top"><div class="ph"></div><div class="txt" style="color:'+(p.vacant?"#1F2D3D":"#fff")+'">'+id+esc(p.role)+'</div></div><div class="name">'+(p.vacant?"TBH":esc(p.name))+'</div>';
return d}
function esc(s){return String(s||"").replace(/[&<>"]/g,m=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[m]))}
function build(k,depth){const p=byKey[k];const li=document.createElement("li");li.dataset.key=k;const c=card(p);li.appendChild(c);
if(p.kids.length){const n=document.createElement("div");n.className="count";n.textContent=size(k)+" in team";li.appendChild(n);
const ul=document.createElement("ul");p.kids.forEach(x=>ul.appendChild(build(x,depth+1)));li.appendChild(ul);if(depth>=2)li.classList.add("closed");
c.addEventListener("click",()=>li.classList.toggle("closed"))}return li}
const root=document.getElementById("tree");const treeTop=document.createElement("ul");DATA.roots.forEach(r=>treeTop.appendChild(build(r,0)));root.appendChild(treeTop);
const wrap=document.getElementById("wrap");
const lg=document.getElementById("legend");DATA.legend.forEach(x=>{const s=document.createElement("span");
s.innerHTML='<i style="'+(x.vacant?'border:2px solid '+x.color+';background:#fff':'background:'+x.color)+'"></i>'+esc(x.label)+' <b>'+String(x.count).padStart(2,"0")+'</b>';lg.appendChild(s)});
const t=document.createElement("div");t.className="total";t.textContent=DATA.headcount;lg.appendChild(t);
let zoom=1;function setZoom(z){zoom=Math.max(.3,Math.min(2,z));root.style.transform="scale("+zoom+")"}
document.getElementById("plus").onclick=()=>setZoom(zoom+.1);document.getElementById("minus").onclick=()=>setZoom(zoom-.1);
document.getElementById("open").onclick=()=>document.querySelectorAll("li.closed").forEach(l=>l.classList.remove("closed"));
document.getElementById("shut").onclick=()=>document.querySelectorAll("#tree li").forEach(l=>{if(l.querySelector("ul")&&l.parentElement!==treeTop)l.classList.add("closed")});
function find(){const q=document.getElementById("q").value.trim().toLowerCase();document.querySelectorAll(".hit").forEach(l=>l.classList.remove("hit"));if(!q)return;
let first=null;document.querySelectorAll("#tree li").forEach(l=>{const p=byKey[l.dataset.key];const hay=[p.name,p.employee_id,p.role].join(" ").toLowerCase();
if(hay.includes(q)){l.classList.add("hit");let a=l.parentElement.closest("li");while(a){a.classList.remove("closed");a=a.parentElement.closest("li")}first=first||l}});
if(first)first.scrollIntoView({behavior:"smooth",block:"center",inline:"center"})}
function fit(){const w=wrap.clientWidth-48;const full=root.scrollWidth;setZoom(full>w?w/full:1);
const first=root.querySelector(".card");if(first){const r=first.getBoundingClientRect();const box=wrap.getBoundingClientRect();
wrap.scrollLeft+=r.left+r.width/2-(box.left+box.width/2)}}
document.getElementById("fitb").onclick=fit;fit();
document.getElementById("find").onclick=find;document.getElementById("q").addEventListener("keydown",e=>{if(e.key==="Enter")find()});
})();
</script></body></html>"""


def render_html(positions, roots, title, footer="", year=None, manager=None):
    import html
    import json
    by_key, children = build_tree(positions)
    keys = []
    for root in roots:
        for key in subtree(root, children):
            if key not in keys:
                keys.append(key)
    filled, vacant = counts(keys, by_key)
    legend = []
    for cat in ("expat", "national", "baroda", "other"):
        style = CATEGORIES[cat]
        for is_vac, bucket, label in ((False, filled, style["label"]), (True, vacant, style["vacant"])):
            if cat != "other" or bucket[cat]:
                legend.append({"label": label, "count": bucket[cat], "vacant": is_vac,
                               "color": "#" + (style["border"] if is_vac else style["fill"])})
    available, open_roles = sum(filled.values()), sum(vacant.values())
    shown = ([manager] if manager in by_key and manager not in keys else []) + keys
    top_keys = [manager] if manager in by_key and manager not in keys else list(roots)
    people = [{"key": k, "parent": (manager if k in roots and manager in shown and k != manager else
                                    by_key[k].get("parent") if by_key[k].get("parent") in keys else None),
               "name": by_key[k].get("name") or "", "role": by_key[k].get("role") or "",
               "employee_id": by_key[k].get("employee_id") or "", "category": by_key[k].get("category") or "other",
               "vacant": is_vacant(by_key[k])} for k in shown]
    data = {"people": people, "roots": top_keys, "legend": legend,
            "headcount": f"TOTAL HEADCOUNT: {len(keys)} (Available: {available}, Vacant: {open_roles})"}
    colors = {c: {"fill": "#" + v["fill"], "border": "#" + v["border"]} for c, v in CATEGORIES.items()}
    page = HTML_PAGE
    for marker, value in (("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")),
                          ("__COLORS__", json.dumps(colors)), ("__TITLE__", html.escape(str(title))),
                          ("__YEAR__", str(year or datetime.date.today().year)), ("__FOOTER__", html.escape(footer or ""))):
        page = page.replace(marker, value)
    return page.encode("utf-8")


def render_master(positions):
    import xlsxwriter
    by_key = {p["key"]: p for p in positions}
    out = io.BytesIO()
    book = xlsxwriter.Workbook(out, {"in_memory": True})
    sheet = book.add_worksheet("Org Master")
    head = book.add_format({"bold": True, "font_color": "white", "bg_color": "#1F4E79", "border": 1, "text_wrap": True})
    note = book.add_format({"font_color": "#C00000"})
    for c, (name, width) in enumerate(zip(COLUMNS, (13, 13, 30, 38, 14, 24, 10, 22, 30, 40))):
        sheet.write(0, c, name, head)
        sheet.set_column(c, c, width)
    labels = {"expat": "Expat Nigeria", "national": "National", "baroda": "Baroda", "other": ""}
    for r, p in enumerate(positions, 1):
        values = [p["key"], p.get("employee_id") or "", "TBH" if is_vacant(p) else p.get("name") or "", p.get("role") or "",
                  p.get("parent") if p.get("parent") in by_key else "", labels[p.get("category") or "other"],
                  "TBH" if is_vacant(p) else "Filled", p.get("department") or "", p.get("team") or "", p.get("notes") or ""]
        for c, value in enumerate(values):
            sheet.write(r, c, value, note if c == 9 and value else None)
    sheet.autofilter(0, 0, max(len(positions), 1), len(COLUMNS) - 1)
    sheet.freeze_panes(1, 3)
    guide = book.add_worksheet("How to use")
    guide.set_column(0, 0, 110)
    for r, line in enumerate([
        "One row per position, filled or vacant (TBH).",
        "Position Key: a unique short code for the row (for example P001).",
        "Reports To: the Position Key of the manager's row. Employee ID or the manager's full name also work.",
        "Category: Expat Nigeria, National or Baroda.",
        "Status: Filled or TBH. For TBH rows leave Name empty or write TBH.",
        "Team: optional page title for this person's team page (for example DIGITALIZATION – SAAS).",
        "Notes: anything VIRA could not confirm is listed here; please check those rows."]):
        guide.write(r, 0, line)
    book.close()
    return out.getvalue()


HEADERS = {
    "key": (("position key",), ("position id",), ("key",)),
    "employee_id": (("employee id",), ("employee no",), ("employee number",), ("emp id",), ("emp no",), ("staff id",),
                    ("staff no",), ("member id",), ("personnel number",), ("id",)),
    "name": (("full name",), ("employee name",), ("staff name",), ("name",)),
    "role": (("role",), ("designation",), ("position title",), ("job title",), ("position",), ("title",)),
    "parent_id": (("manager", "id"), ("manager", "no"), ("manager", "number"), ("reports to", "id"), ("supervisor", "id"),
                  ("reporting", "id")),
    "parent": (("reports to",), ("direct manager",), ("line manager",), ("reporting manager",), ("reporting to",),
               ("manager name",), ("supervisor",), ("manager",)),
    "category": (("category",), ("staff category",), ("company",), ("nationality",), ("employee type",), ("type",)),
    "status": (("status",), ("filled/tbh",), ("vacancy",)),
    "location": (("base location",), ("location",), ("office",)),
    "department": (("department",), ("current department",), ("dept",), ("division",)),
    "team": (("team",), ("sub department",), ("sub-department",), ("group",), ("unit",), ("section",), ("page",)),
    "notes": (("notes",), ("remarks",), ("comment",)),
}
VACANT_STATUS = ("tbh", "vacant", "open", "hold", "on hold", "yto", "yet to offer", "yet to approve", "not filled", "to be hired")
UPCOMING_STATUS = ("ytj", "yet to join", "offered", "offer released")


def _match_headers(header):
    found, used = {}, set()
    for field, patterns in HEADERS.items():
        for words in patterns:
            for i, h in enumerate(header):
                if i in used or not h:
                    continue
                if (len(words) == 1 and (h == words[0] or (len(words[0]) > 4 and words[0] in h and "id" not in h.split()
                                                           and field not in ("employee_id",)))) or \
                        (len(words) > 1 and all(w in h.split() or w in h for w in words)):
                    found[field] = i
                    used.add(i)
                    break
            if field in found:
                break
    if found.get("name") is not None and "employee_id" in found and found["employee_id"] == found.get("parent_id"):
        found.pop("employee_id")
    return found


def read_master(rows):
    if not rows:
        return []
    header = [re.sub(r"\s+", " ", str(h or "")).strip().lower() for h in rows[0]]
    header_map = _match_headers(header)
    if "name" not in header_map or not ("parent" in header_map or "parent_id" in header_map):
        return []
    positions = []
    for n, row in enumerate(rows[1:], 1):
        if not any(str(v or "").strip() for v in row):
            continue

        def cell(field):
            i = header_map.get(field)
            if i is None or i >= len(row) or row[i] is None:
                return ""
            value = row[i]
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            return re.sub(r"\s+", " ", str(value).replace("\xa0", " ")).strip()

        if not any(cell(field) for field in ("name", "employee_id", "role", "key")):
            continue
        status = cell("status").lower()
        name = cell("name")
        category = category_of(cell("category"))
        if category in ("other", "expat") and re.search(r"vadodara|baroda|india", cell("location"), re.I):
            category = "baroda"
        notes = [cell("notes")] if cell("notes") else []
        if status in UPCOMING_STATUS and name:
            notes.append(f"Status: {cell('status')}")
        positions.append({"key": cell("key") or f"R{n:04d}", "employee_id": cell("employee_id"), "name": name,
                          "role": cell("role"), "parent_ref": cell("parent"), "parent_id_ref": cell("parent_id"),
                          "category": category,
                          "vacant": status in VACANT_STATUS or name.upper() in ("TBH", "VACANT") or not (name or cell("employee_id")),
                          "department": cell("department"), "team": cell("team"), "notes": "; ".join(notes)})
    return link(positions)


def link(positions):
    keys = {p["key"].lower(): p["key"] for p in positions}
    ids, names = {}, {}
    for p in positions:
        if p.get("employee_id"):
            ids.setdefault(str(p["employee_id"]).lower(), p["key"])
        if p.get("name") and not is_vacant(p):
            names.setdefault(re.sub(r"\s+", " ", p["name"]).strip().lower(), p["key"])
    extra = {}
    compact = {}
    for name, key in names.items():
        compact.setdefault(re.sub(r"[^a-z]", "", name), set()).add(key)
    named = {}
    for p in positions:
        ref_id, ref = str(p.get("parent_id_ref") or "").strip().lower(), str(p.get("parent_ref") or "").strip()
        if ref_id and ref:
            named.setdefault(ref_id, {})[ref.lower()] = ref
    for p in positions:
        ref = re.sub(r"\s+", " ", str(p.pop("parent_ref", "") or p.get("parent") or "")).strip()
        ref_id = str(p.pop("parent_id_ref", "") or "").strip()
        by_id = ids.get(ref_id.lower()) if ref_id else None
        parent = (keys.get(ref.lower()) or ids.get(ref.lower()) or names.get(ref.lower())) if ref else None
        if not parent and ref:
            parent, how = _near_name(ref, names, compact)
            if parent and how and parent != by_id:
                matched = next(q["name"] for q in positions if q["key"] == parent)
                note = f"Manager '{ref}' matched to '{matched}' – please check"
                p["notes"] = f"{p['notes']}; {note}" if p.get("notes") else note
        if parent and by_id and parent != by_id:
            other = next(q["name"] for q in positions if q["key"] == by_id)
            note = f"Manager ID {ref_id} belongs to '{other}'; the manager name was followed"
            p["notes"] = f"{p['notes']}; {note}" if p.get("notes") else note
        if not parent and by_id:
            other = next(q["name"] for q in positions if q["key"] == by_id)
            if _different_person(ref, other):
                note = f"Manager ID {ref_id} belongs to '{other}'; the manager name was followed"
                p["notes"] = f"{p['notes']}; {note}" if p.get("notes") else note
                ref_id = ""
            else:
                parent = by_id
        if not parent and (ref_id or ref) and not ref_id.lower() in ("0", "na", "n/a", "-"):
            if not ref and len(named.get(ref_id.lower(), {})) == 1:
                ref = next(iter(named[ref_id.lower()].values()))
            marker = (ref or ref_id).lower()
            if marker in extra and ref_id and ref_id not in extra[marker]["ids"]:
                extra[marker]["ids"].append(ref_id)
            if marker not in extra:
                extra[marker] = {"key": f"M-{ref or ref_id}", "employee_id": ref_id, "name": ref if ref else "",
                                 "ids": [ref_id] if ref_id else [],
                                 "role": "", "parent": None, "category": "other", "vacant": False,
                                 "department": p.get("department") or "", "team": "",
                                 "notes": "Manager is not a row in this sheet; shown from the manager columns"}
            parent = extra[marker]["key"]
        p["parent"] = parent if parent != p["key"] else None
    for manager in extra.values():
        given = manager.pop("ids")
        manager["employee_id"] = given[0] if len(given) == 1 else ""
        if len(given) > 1:
            manager["notes"] += f"; the sheet gives different IDs for this manager ({', '.join(given)}), so no ID is shown"
    return positions + list(extra.values())


def _different_person(ref, other):
    import difflib
    words, others = re.findall(r"[a-z]{3,}", ref.lower()), re.findall(r"[a-z]+", str(other or "").lower())
    if len(words) < 2 or not others or set(words) & set(others):
        return False
    return difflib.SequenceMatcher(None, "".join(words), "".join(others)).ratio() < 0.6


def _near_name(ref, names, compact):
    import difflib
    wanted = re.sub(r"\s+", " ", ref).strip().lower()
    squeezed = re.sub(r"[^a-z]", "", wanted)
    if len(compact.get(squeezed, ())) == 1:
        return next(iter(compact[squeezed])), False
    if len(squeezed) < 3:
        return None, False
    starts = {key for name, key in names.items() if name == wanted or name.startswith(wanted + " ")}
    if len(starts) == 1:
        return starts.pop(), True
    words = re.findall(r"[a-z]+", wanted)
    if len(words) >= 2:
        within = set()
        for name, key in names.items():
            parts = re.findall(r"[a-z]+", name)
            if len(parts) > len(words) and parts[0] == words[0] and parts[-1] == words[-1] and set(words) <= set(parts):
                within.add(key)
        if len(within) == 1:
            return within.pop(), True
    close = [key for name, key in names.items()
             if difflib.SequenceMatcher(None, re.sub(r"[^a-z]", "", name), squeezed).ratio() >= 0.86]
    if len(set(close)) == 1:
        return close[0], True
    return None, False


def link_score(positions):
    if not positions:
        return 0.0
    real = [p for p in positions if not str(p["key"]).startswith("M-")]
    linked = sum(1 for p in real if p.get("parent") and not str(p["parent"]).startswith("M-"))
    return linked / max(len(real), 1)
