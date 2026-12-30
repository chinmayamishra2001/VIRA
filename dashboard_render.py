"""Draws a dashboard (dashboard_module.py) as an interactive web page, a PDF, a preview picture and Excel sheets. Every figure
comes from dashboard_data.py; nothing here calculates."""
import base64
import contextvars
import html
import io
import json
import math
import os
import re
from functools import lru_cache
from pathlib import Path

import dashboard_data as dd
import doc_render

TEMPLATE = Path(__file__).resolve().parent / "templates" / "dashboard.html"
# Company blue and orange first, then hues that stay apart for colour-blind readers (checked in this order; the same in
# templates/dashboard.html, with a second set for dark screens). Never add a hue without checking the whole set again.
COLOURS = ["#2F56A3", "#D8833A", "#00b894", "#f2a600", "#ee7fac", "#008a17"]
# The colour themes people can choose (editing the dashboard, or "use the ocean colours"): the same hues in orders that pass the
# data-viz checks (colour-blind separation of neighbours, normal-vision floor, lightness band) on white and on dark
# screens; light set, then dark set. Corporate is the default. Re-check the whole set before changing any of them.
THEME_COLOURS = {
    "corporate": (COLOURS, ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23"]),
    "ocean": (["#257de0", "#00b894", "#6a4ce2", "#f2a600", "#ee7fac", "#008a17"], ["#338ced", "#00a888", "#9887ef", "#d28e05", "#e24d8b", "#0aac23"]),
    "sunset": (["#f47230", "#6a4ce2", "#00b894", "#257de0", "#008a17", "#ee7fac"], ["#e76624", "#9887ef", "#00a888", "#338ced", "#0aac23", "#e24d8b"]),
    "forest": (["#008a17", "#257de0", "#f47230", "#6a4ce2", "#f2a600", "#ee7fac"], ["#0aac23", "#338ced", "#e76624", "#9887ef", "#d28e05", "#e24d8b"]),
}
THEME_NAMES = {"corporate": "Corporate (blue and orange)", "ocean": "Ocean (blue and aqua)", "sunset": "Sunset (orange and violet)",
               "forest": "Forest (green and blue)"}
_PALETTE = contextvars.ContextVar("palette", default=None)   # the theme of the dashboard being drawn (each build in its own thread)


def theme_colours(theme) -> tuple:
    return THEME_COLOURS.get(str(theme or "").lower()) or THEME_COLOURS["corporate"]


def _pal() -> list:
    return _PALETTE.get() or COLOURS
OTHER, INK, SOFT, GRID, AXIS, EDGE, BRAND = "#9aa1ab", "#191919", "#5f6670", "#e7e7e7", "#c2c2c2", "#dfe3e8", "#1C3666"


COLUMNS = {"two": 2, "three": 3, "one": 1}          # the layouts (dashboard_data.LAYOUTS): charts a row


def arrange(charts, data, layout=None) -> None:
    """Each chart's width, as "span" sixths of a row ("wide": the whole row), page by page. A chart the person sized keeps
    its size; otherwise, when the charts don't fill the rows evenly, the first chart over time takes a full row (it reads best
    wide), and a short last row is shared out so no gap is left. The same in templates/dashboard.html (arrange)."""
    cols = COLUMNS.get(layout or "two", 2)
    for page in sorted({c.get("page") or 0 for c in charts}):
        group = [c for c in charts if (c.get("page") or 0) == page]
        for c in group:
            c["wide"] = cols == 1 or c.get("size") == "wide"
        free = [c for c in group if not c["wide"]]
        if cols > 1 and len(free) % cols and not any(c.get("size") for c in group):
            over_time = [c for c in free if c["dimension"] and data.column(c["dimension"]) and data.column(c["dimension"]).kind == "date"]
            if over_time:
                over_time[0]["wide"] = True
        run = []

        def close():
            for c in run:
                c["span"] = 6 // len(run)
            run.clear()
        for c in group:
            if c["wide"]:
                close()
                c["span"] = 6
            else:
                run.append(c)
                if len(run) == cols:
                    close()
        close()
        for c in group:
            c["wide"] = c["span"] == 6


# ---------------------------------------------------------------- the logo and the key figures' icons

ROOT = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def _logo_file():
    """(bytes, MIME type) of the logo at the top of every dashboard, or None. DASHBOARD_LOGO: a picture file (PNG or JPEG),
    relative to the app's folder; "off" for none. The default is the Seepco logo."""
    name = (os.environ.get("DASHBOARD_LOGO") or "static/brand/seepco-logo.jpg").strip()
    if name.lower() in ("off", "none", "0", "false"):
        return None
    path = Path(name) if Path(name).is_absolute() else ROOT / name
    try:
        raw = path.read_bytes()
    except OSError:
        print(f"[DASHBOARD] The dashboard logo {name} couldn't be read: no logo is shown.")
        return None
    kind = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if raw[:3] == b"\xff\xd8\xff" else None
    if not kind or len(raw) > 300_000:
        print(f"[DASHBOARD] The dashboard logo {name} isn't a PNG or JPEG under 300 KB: no logo is shown.")
        return None
    return raw, kind


def logo_uri() -> str:
    found = _logo_file()
    return f"data:{found[1]};base64,{base64.b64encode(found[0]).decode()}" if found else ""


LOGO_NAME = os.environ.get("DASHBOARD_LOGO_NAME", "Seepco")   # what a screen reader says for the logo

# Outline icons on a 24 by 24 grid, drawn with a 2-wide round line: the web page draws them as SVG, the PDF with matplotlib,
# so only these shapes are used: ("path", "M L H V C Z", absolute), ("circle", cx, cy, r), ("rect", x, y, w, h, corner).
ICONS = {
    "hash": [("path", "M4 9H20M4 15H20M10 3L8 21M16 3L14 21")],
    "money": [("rect", 2, 6, 20, 12, 2), ("circle", 12, 12, 2.5), ("path", "M6 12H6.01M18 12H18.01")],
    "percent": [("path", "M19 5L5 19"), ("circle", 6.5, 6.5, 2.5), ("circle", 17.5, 17.5, 2.5)],
    "sum": [("path", "M18 4H6L12 12L6 20H18")],
    "average": [("path", "M3 3V21H21M7 16V12M12 16V8M17 16V5")],
    "up": [("path", "M12 19V5M5 12L12 5L19 12")],
    "down": [("path", "M12 5V19M19 12L12 19L5 12")],
    "layers": [("path", "M12 2L2 7L12 12L22 7ZM2 17L12 22L22 17M2 12L12 17L22 12")],
    "users": [("circle", 9, 7, 4), ("path", "M3 21V19C3 16.8 4.8 15 7 15H11C13.2 15 15 16.8 15 19V21M16 3.1C17.8 3.6 19 5.2 19 7C19 8.8 17.8 10.4 16 10.9M21 21V19C21 17.2 19.8 15.6 18 15.1")],
    "check": [("circle", 12, 12, 10), ("path", "M8 12L11 15L16 9")],
    "alert": [("circle", 12, 12, 10), ("path", "M12 7V13M12 17H12.01")],
    "pause": [("circle", 12, 12, 10), ("path", "M10 9V15M14 9V15")],
    "clock": [("circle", 12, 12, 10), ("path", "M12 6V12L16 14")],
    "calendar": [("rect", 3, 4, 18, 18, 2), ("path", "M16 2V6M8 2V6M3 10H21")],
    "drop": [("path", "M12 2.7C12 2.7 5 10 5 14.5C5 18.4 8.1 21.5 12 21.5C15.9 21.5 19 18.4 19 14.5C19 10 12 2.7 12 2.7Z")],
    "flame": [("path", "M12 22C8 22 5 19.2 5 15.5C5 11.5 8 9.5 9 5C11 7 12 8.5 12 10.5C13.2 9.5 13.8 8 13.8 6.5C17 9 19 12 19 15.5C19 19.2 16 22 12 22Z")],
    "zap": [("path", "M13 2L3 14H12L11 22L21 10H12L13 2Z")],
    "shield": [("path", "M12 22C12 22 20 18 20 12V5L12 2L4 5V12C4 18 12 22 12 22Z")],
    "briefcase": [("rect", 2, 7, 20, 14, 2), ("path", "M16 21V5C16 3.9 15.1 3 14 3H10C8.9 3 8 3.9 8 5V21")],
    "box": [("path", "M21 8L12 3L3 8V16L12 21L21 16ZM3 8L12 13L21 8M12 13V21")],
    "star": [("path", "M12 2L15.1 8.3L22 9.3L17 14.1L18.2 21L12 17.8L5.8 21L7 14.1L2 9.3L8.9 8.3Z")],
    "target": [("circle", 12, 12, 10), ("circle", 12, 12, 6), ("circle", 12, 12, 2)],
    "cart": [("circle", 8, 21, 1), ("circle", 19, 21, 1), ("path", "M2 2H4L6.7 14.4C6.9 15.3 7.7 16 8.7 16H18.4C19.3 16 20.1 15.4 20.3 14.5L22 7H5.1")],
    "file": [("path", "M14 2H6C4.9 2 4 2.9 4 4V20C4 21.1 4.9 22 6 22H18C19.1 22 20 21.1 20 20V8ZM14 2V8H20M8 13H16M8 17H13")],
}
# what a key figure is about, from its name and what it counts (first match wins)
_STATE_ICONS = [("check", r"\b(closed|complete[d]?|done|approved|resolved|finished|delivered|paid|passed|on track|achieved)\b"),
                ("pause", r"\b(on hold|hold|paused|suspended|deferred)\b"),
                ("alert", r"\b(open|pending|overdue|late|delay(ed)?|outstanding|backlog|fail(ed|ure)?|breach(es)?|rejected)\b")]
_TOPIC_ICONS = [("shield", r"\b(safety|hse|incidents?|injur\w*|accidents?|lti\w*|trir|near miss\w*|hazards?|security|compliance|risks?)\b"),
                ("drop", r"\b(oil|crude|barrels?|bbls?|bopd|fluids?|water|liquids?|condensate|diesel|fuel|production|produced|output)\b"),
                ("flame", r"\b(gas|flare[sd]?|flaring|mmscf\w*|scf|lng|lpg)\b"),
                ("zap", r"\b(power|energy|electric\w*|kwh|mwh|mw|kw|voltage)\b"),
                ("users", r"\b(staff|employees?|people|persons?|headcount|workers?|crew|teams?|customers?|clients?|users?|members?|"
                          r"contractors?|vendors?|suppliers?|applicants?|candidates?|students?|patients?|visitors?)\b"),
                ("money", r"\b(budgets?|costs?|spend|spent|spending|expenses?|expenditure|revenue|income|sales|prices?|amounts?|invoices?|"
                          r"payments?|salar(y|ies)|profits?|capex|opex|bills?|fees?|tips?|dollars?|naira)\b"),
                ("star", r"\b(ratings?|scores?|satisfaction|nps|csat|quality)\b"),
                ("target", r"\b(targets?|goals?|achievement|forecasts?|plan(ned)?)\b"),
                ("clock", r"\b(hours?|hrs|duration|time|days|downtime|uptime|response|minutes|tat)\b"),
                ("calendar", r"\b(dates?|months?|years?|weeks?|periods?)\b"),
                ("cart", r"\b(orders?|purchases?|po|procurement)\b"),
                ("briefcase", r"\b(projects?|contracts?|jobs?|work orders?|tasks?|activit(y|ies))\b"),
                ("box", r"\b(stock|inventory|quantity|qty|units?|items?|materials?|assets?|equipment|products?)\b"),
                ("file", r"\b(documents?|reports?|tickets?|requests?|permits?)\b")]
_AGG_ICONS = {"share": "percent", "ratio": "percent", "count": "hash", "distinct": "layers", "avg": "average", "max": "up", "min": "down",
              "sum": "sum"}


def kpi_icon(spec) -> str:
    text = f"{spec.get('label') or ''} {spec.get('caption') or ''} {dd.words(spec.get('column') or '')}".lower()
    for name, pattern in _STATE_ICONS:
        if re.search(pattern, text):
            return name
    if spec.get("unit") == "%":
        return "percent"
    if spec.get("unit") in ("₦", "$", "€", "£"):
        return "money"
    for name, pattern in _TOPIC_ICONS:
        if re.search(pattern, text):
            return name
    return _AGG_ICONS.get(spec.get("agg"), "hash")


# ---------------------------------------------------------------- web page

def _column_payload(column, counted_only):
    entry = {"kind": column.kind, "words": dd.proper(dd.words(column.name)), "unit": column.unit, "ordered": column.ordered}
    if column.kind in ("category", "id"):
        index = {label: i for i, label in enumerate(column.labels)}
        entry["v"] = [None if v is None else index[v] for v in column.values]
        entry["labels"] = [] if counted_only else [dd.proper_value(label) for label in column.labels]
    else:
        entry["v"] = [int(v) if isinstance(v, float) and v.is_integer() and abs(v) < 2 ** 53 else v for v in column.values]
    return entry


def ready(data, spec) -> dict:
    """A key figure or chart as the page uses it: conditions by position, words for the axis."""
    where = [{"column": w["column"], "index": [data.column(w["column"]).labels.index(v) for v in w["values"]]} for w in spec["where"]]
    words = dd.proper(dd.words(spec.get("dimension") or spec["column"] or ""))
    extra = {"icon": kpi_icon(spec)} if "label" in spec and "title" not in spec else {}     # a key figure
    return {**spec, "where": where, "dimensionWords": words, **extra}


def build_html(data, plan, source, footer, edit=None, live=None) -> bytes:
    """One file that works offline. Only the columns the dashboard uses go in; IDs that are only counted go in as numbers.
    edit: the page is opened in VIRA to change the dashboard (dashboard_live.py): what it may offer ("raw" plans per figure and
    chart, the other chart types, the columns for new filters and charts), and the extra columns those need. live: a live
    dashboard (live_dashboards.py): where its data is, when it changed, and the address the page asks whether it changed since."""
    used, named = set(plan["filters"]) | ({plan["date"]} if plan["date"] else set()), set(plan["filters"])
    for spec in plan["kpis"] + plan["charts"] + [v for vs in (edit or {}).get("variants", []) for v in vs.values()]:
        used |= {spec["column"], spec.get("of"), spec.get("dimension"), spec.get("series")} | {w["column"] for w in spec["where"]}
        named |= {spec.get("dimension"), spec.get("series")}
    if edit:                                                 # columns for a filter or chart that may be added
        used |= set(edit.get("columns", [])); named |= set(edit.get("named", []))
    used.discard(None)
    payload = {"title": plan["title"], "source": source, "footer": footer, "notes": data.notes, "rows": data.count,
               "logo": logo_uri(), "logoName": LOGO_NAME, "icons": ICONS, "layout": plan.get("layout") or "two",
               "pages": plan.get("pages") or ["Overview"],
               "columns": {name: _column_payload(data.column(name), name not in named) for name in used},
               "filters": plan["filters"], "date": plan["date"], "kpis": [ready(data, k) for k in plan["kpis"]],
               "charts": [ready(data, c) for c in plan["charts"]]}
    if edit:
        payload["edit"] = {k: v for k, v in edit.items() if k not in ("columns", "named", "variants")}
        payload["edit"]["variants"] = [{t: ready(data, v) for t, v in vs.items()} for vs in edit.get("variants", [])]
        payload["edit"]["live"] = bool(live)
    if live:
        payload["live"] = live
    # "<" never appears in the data block, so nothing in the data can end it and become part of the page
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
    values = {"__TITLE__": html.escape(plan["title"]), "__PAYLOAD__": text}
    page = re.sub("|".join(values), lambda m: values[m[0]], _without_comment(TEMPLATE.read_text(encoding="utf-8")))
    sets = iter(theme_colours(plan.get("theme")))                # the theme: the light set, then the dark-screen set
    page = re.sub(r"--s0:#[0-9a-fA-F]{6};--s1:#[0-9a-fA-F]{6};--s2:#[0-9a-fA-F]{6};--s3:#[0-9a-fA-F]{6};--s4:#[0-9a-fA-F]{6};--s5:#[0-9a-fA-F]{6};",
                  lambda m: "".join(f"--s{i}:{c};" for i, c in enumerate(next(sets))), page, count=2)
    return page.encode("utf-8")


def _without_comment(page):
    return re.sub(r"<!--.*?-->\n?", "", page, count=1, flags=re.S)


# ---------------------------------------------------------------- PDF and preview (A4 landscape)

PAGE_W, PAGE_H = 11.69, 8.27


@lru_cache(maxsize=4096)
def _width(text, size, bold=False):
    """Text width in inches."""
    from matplotlib.font_manager import FontProperties
    from matplotlib.textpath import TextPath
    return TextPath((0, 0), text, size=size, prop=FontProperties(family="DejaVu Sans", weight="bold" if bold else "normal"),
                    usetex=False).get_extents().width / 72 if text.strip() else 0


def _fit(text, size, room, bold=False):
    text = str(text)
    if _width(text, size, bold) <= room:
        return text
    while len(text) > 1 and _width(text + "…", size, bold) > room:
        text = text[:-1]
    return text.rstrip() + "…"


class _Page:
    """A drawing surface measured in inches from the top left."""

    def __init__(self):
        from matplotlib.figure import Figure       # not pyplot: several dashboards may be drawn at the same time
        self.fig = Figure(figsize=(PAGE_W, PAGE_H), facecolor="white")
        self.ax = self.fig.add_axes([0, 0, 1, 1])
        self.ax.set_xlim(0, PAGE_W)
        self.ax.set_ylim(PAGE_H, 0)
        self.ax.axis("off")
        self.order = 0

    def _next(self):
        """Whatever is drawn later lies on top (bars over grid lines)."""
        self.order += 1
        return self.order

    def text(self, x, y, text, size=8, colour=SOFT, bold=False, align="left", room=None, middle=False):
        text = _fit(text, size, room, bold) if room else str(text)
        self.ax.text(x, y, text, fontsize=size, color=colour, family="DejaVu Sans", weight="bold" if bold else "normal", ha=align,
                     va="center" if middle else "baseline", parse_math=False, zorder=self._next())

    def rect(self, x, y, w, h, colour, edge=None, radius=0.0):
        from matplotlib.patches import FancyBboxPatch, Rectangle
        if radius:
            patch = FancyBboxPatch((x + radius, y + radius), w - 2 * radius, h - 2 * radius, boxstyle=f"round,pad={radius}",
                                   facecolor=colour, edgecolor=edge or "none", linewidth=.8)
        else:
            patch = Rectangle((x, y), w, h, facecolor=colour, edgecolor=edge or "none", linewidth=.8)
        patch.set_zorder(self._next())
        self.ax.add_patch(patch)

    def line(self, xs, ys, colour=GRID, width=.6, marker=None):
        self.ax.plot(xs, ys, color=colour, linewidth=width, solid_capstyle="round", solid_joinstyle="round", marker=marker, markersize=4,
                     zorder=self._next())

    def area(self, xs, ys, base, colour):
        self.ax.fill_between(xs, ys, base, color=colour, alpha=.1, linewidth=0, zorder=self._next())

    def icon(self, name, x, y, size, colour):
        """One of ICONS, size inches square, its top left at x, y."""
        from matplotlib.patches import Circle, FancyBboxPatch, PathPatch
        k, width = size / 24, max(.6, size * 72 / 24 * 1.6)      # the 2-wide line of the 24 grid, in points
        for shape in ICONS.get(name) or ICONS["hash"]:
            if shape[0] == "circle":
                patch = Circle((x + shape[1] * k, y + shape[2] * k), shape[3] * k)
            elif shape[0] == "rect":
                _, rx, ry, rw, rh, corner = shape
                patch = FancyBboxPatch((x + (rx + corner) * k, y + (ry + corner) * k), (rw - 2 * corner) * k, (rh - 2 * corner) * k,
                                       boxstyle=f"round,pad={corner * k}")
            else:
                patch = PathPatch(_svg_path(shape[1], x, y, k))
            patch.set(facecolor="none", edgecolor=colour, linewidth=width, capstyle="round", joinstyle="round", zorder=self._next())
            self.ax.add_patch(patch)

    def picture(self, raw, x, y, w, h):
        """A PNG or JPEG fitted into w by h inches, its top left at x, y."""
        from matplotlib.image import imread
        img = imread(io.BytesIO(raw), format="png" if raw[:4] == b"\x89PNG" else "jpg")
        rows, cols = img.shape[:2]
        scale = min(w / cols, h / rows)
        dw, dh = cols * scale, rows * scale
        holder = self.fig.add_axes([x / PAGE_W, 1 - (y + dh) / PAGE_H, dw / PAGE_W, dh / PAGE_H])
        holder.imshow(img, interpolation="none", aspect="auto")      # vector files keep every pixel
        holder.axis("off")


def _svg_path(text, x, y, k):
    """An SVG path (absolute M L H V C Z only) on the 24 grid, as a matplotlib Path placed at x, y, k inches a unit."""
    from matplotlib.path import Path as MplPath
    verts, codes, at, start = [], [], (0.0, 0.0), (0.0, 0.0)
    for cmd, args in re.findall(r"([MLHVCZ])([^MLHVCZ]*)", text):
        n = [float(v) for v in re.findall(r"-?\d*\.?\d+", args)]
        if cmd == "Z":
            verts.append(start); codes.append(MplPath.CLOSEPOLY)
            at = start
            continue
        if cmd == "H":
            n = [v for h in n for v in (h, at[1])]
        elif cmd == "V":
            n = [v for h in n for v in (at[0], h)]
        step = 6 if cmd == "C" else 2
        for i in range(0, len(n), step):
            group = n[i:i + step]
            points = list(zip(group[::2], group[1::2]))
            if cmd == "C":
                codes += [MplPath.CURVE4] * 3
            else:
                codes.append(MplPath.MOVETO if cmd == "M" and i == 0 else MplPath.LINETO)
            verts += points
            at = points[-1]
            if cmd == "M" and i == 0:
                start = at
    return MplPath([(x + vx * k, y + vy * k) for vx, vy in verts], codes)


def _tint(colour, part):
    """colour mixed into white: part 0 white, 1 the colour."""
    rgb = [int(colour[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(255 + (c - 255) * part):02x}" for c in rgb)


def _shown(r):
    """A chart's result with the data's values as the page shows them (dashboard_data.proper_value)."""
    return {**r, "labels": [dd.proper_value(v) for v in r["labels"]],
            "series": [{**s, "name": dd.proper_value(s["name"])} for s in r["series"]]}


def _colour(series):
    return OTHER if series["color"] < 0 else _pal()[series["color"] % len(_pal())]


def _legend(p, items, x, y, w):
    """Swatches and names in rows; returns the space used."""
    left, top = x, y
    for name, colour in items:
        need = .2 + min(1.6, _width(name, 7.5)) + .16
        if left > x and left + need > x + w:
            left, top = x, top + .18
        p.rect(left, top - .05, .1, .1, colour, radius=.02)
        p.text(left + .15, top, name, 7.5, room=1.62, middle=True)
        left += need
    return top - y + .22


def _ticks(low, high):
    if high == low:
        high = low + 1
    step = dd._nice_step(high - low, 4)
    start, end = math.floor(low / step), math.ceil(high / step - 1e-9)
    return [(start + i) * step for i in range(end - start + 1)]


def _draw_axes(p, c, r, x, y, w, h):
    line, stacked, n = c["type"] == "trend", c["type"] == "stacked", len(r["labels"])
    if len(r["series"]) > 1:
        used = _legend(p, [(s["name"], _colour(s)) for s in r["series"]], x, y + .06, w)
        y, h = y + used, h - used
    tops = [sum(s["values"][i] or 0 for s in r["series"]) for i in range(n)] if stacked else [v for s in r["series"] for v in s["values"] if v is not None]
    if not tops:
        return p.text(x, y + .3, "No figures for this chart.")
    low, high = min(tops), max(tops)
    if not (line and c["agg"] not in ("count", "sum") and low > high / 2):
        low, high = min(0, low), max(0, high)
    ticks = _ticks(low, high)
    names = [dd.show(v, c["unit"]) for v in ticks]
    left, bottom = x + max(_width(t, 7) for t in names) + .1, y + h - .22
    at = lambda v: y + .08 + (bottom - y - .08) * (1 - (v - ticks[0]) / (ticks[-1] - ticks[0]))
    for v, name in zip(ticks, names):
        p.line([left, x + w], [at(v)] * 2, AXIS if abs(v) < 1e-9 else GRID)
        p.text(left - .07, at(v), name, 7, align="right", middle=True)
    band = (x + w - left) / n
    centre = lambda i: left + band * (i + .5)
    labels = [_fit(t, 7, 1.2) for t in r["labels"]]
    every = max(1, math.ceil((max(_width(t, 7) for t in labels) + .12) / band))
    for i in range(0, n, every):
        p.text(centre(i), y + h - .04, labels[i], 7, align="center")
    if line:
        for s in r["series"]:
            points = [(centre(i), at(v)) if v is not None else (centre(i), math.nan) for i, v in enumerate(s["values"])]
            xs, ys = zip(*points)
            if len(r["series"]) == 1 and None not in s["values"] and ticks[0] <= 0 <= ticks[-1]:
                p.area(xs, ys, at(0), _colour(s))
            p.line(xs, ys, _colour(s), 1.6, "o" if n <= 24 else None)
        return None
    thick = min(.26, max(.015, band - .04))
    for i in range(n):
        base = 0
        for s in r["series"]:
            v = s["values"][i]
            if not v:
                continue
            a, b = at(base if stacked else 0), at((base if stacked else 0) + v)
            base += v
            gap = .015 if stacked and abs(a - b) > .04 else 0
            p.rect(centre(i) - thick / 2, min(a, b) + gap, thick, max(.005, abs(a - b) - gap), _colour(s))
    return None


def _draw_bars(p, c, r, x, y, w, h):
    n = len(r["labels"])
    if len(r["series"]) > 1:
        used = _legend(p, [(s["name"], _colour(s)) for s in r["series"]], x, y + .06, w)
        y, h = y + used, h - used
    totals = [sum(s["values"][i] or 0 for s in r["series"]) for i in range(n)]
    names = min(w * .36, max(_width(t, 7.5) for t in r["labels"]) + .05)
    left, room = x + names + .1, w - names - .1 - .62
    low, high = min(0, *totals), max(0, *totals)
    span, step = (high - low) or 1, h / n
    thick = min(.2, step * .68)
    for i, label in enumerate(r["labels"]):
        middle = y + step * (i + .5)
        p.text(left - .08, middle, label, 7.5, INK, align="right", room=names, middle=True)
        start = left - low / span * room
        for s in r["series"]:
            v = s["values"][i]
            if not v:
                continue
            size = abs(v) / span * room
            rest = r.get("others") and i == n - 1
            p.rect(start - (size if v < 0 else 0), middle - thick / 2, max(.01, size - (.015 if len(r["series"]) > 1 else 0)), thick,
                   OTHER if rest else _colour(s))
            start += size if v > 0 else 0
        p.text(start + .06, middle, dd.show(totals[i] if len(r["series"]) > 1 else r["series"][0]["values"][i], c["unit"]), 7.5, INK, middle=True)


def _draw_split(p, c, r, x, y, w, h, labels):
    values = r["series"][0]["values"]
    total = sum(values)
    if not total:
        return
    left, bar_y, names = x, y + .15, []
    for label, v in zip(r["labels"], values):
        if not v:
            continue
        colour, size = _pal()[labels.index(label) % len(_pal())], v / total * w
        p.rect(left, bar_y, max(.01, size - .02), .16, colour)
        names.append((label, colour, dd.show(100 * v / total, "%"), v))
        left += size
    step = min(.3, (h - .5) / len(names))
    for i, (label, colour, text, v) in enumerate(names):
        row = bar_y + .42 + i * step
        p.rect(x, row - .05, .1, .1, colour, radius=.02)
        p.text(x + .18, row, label, 8, INK, room=w * .55, middle=True)
        p.text(x + w * .78, row, dd.show(v, c["unit"]), 8, INK, align="right", middle=True)
        p.text(x + w, row, text, 8, align="right", middle=True)


def _draw_heat(p, c, r, x, y, w, h):
    rows, cols = len(r["labels"]), len(r["series"])
    high = max((abs(v or 0) for s in r["series"] for v in s["values"]), default=0) or 1
    names = min(w * .3, max(_width(t, 7.5) for t in r["labels"]) + .05)
    cw, ch = (w - names - .08) / cols, min(.34, (h - .22) / rows)
    blue = [int(_pal()[0][i:i + 2], 16) for i in (1, 3, 5)]
    for k, s in enumerate(r["series"]):
        left = x + names + .08 + k * cw
        p.text(left + cw / 2, y + .1, s["name"], 7, align="center", room=cw - .04, middle=True)
        for i, v in enumerate(s["values"]):
            part = abs(v or 0) / high
            shade = "#" + "".join(f"{round(255 + (b - 255) * part):02x}" for b in blue)
            p.rect(left, y + .22 + i * ch, cw - .02, ch - .02, shade)
            text = "·" if v is None or (v == 0 and c["agg"] in ("count", "sum")) else dd.show(v, c["unit"])
            if _width(text, 7) < cw - .04:
                p.text(left + cw / 2, y + .22 + (i + .5) * ch - .01, text, 7, "white" if part > .5 else INK, align="center", middle=True)
    for i, label in enumerate(r["labels"]):
        p.text(x + names, y + .22 + (i + .5) * ch, label, 7.5, INK, align="right", room=names, middle=True)


def _draw_card(p, data, c, r, x, y, w, h):
    p.rect(x, y, w, h, "white", EDGE, radius=.07)
    x, w = x + .18, w - .36
    p.text(x, y + .28, c["title"], 10, INK, bold=True, room=w)
    p.text(x, y + .46, dd.caption(c, r["suffix"]), 7.5, room=w)
    top, bottom = y + .58, y + h - .16
    if r["highlight"]:
        p.text(x, bottom, r["highlight"], 8, INK, room=w)
        bottom -= .2
    if not r["labels"]:
        return p.text(x, top + .3, "No records for this chart.")
    dimension = data.column(c["dimension"]) if c["dimension"] else None
    if c["type"] == "heatmap":
        _draw_heat(p, c, r, x, top, w, bottom - top)
    elif c["type"] == "split":
        _draw_split(p, c, r, x, top, w, bottom - top, [dd.proper_value(v) for v in dimension.labels])
    elif c["type"] == "bar" or (c["type"] == "stacked" and dimension.kind != "date" and not dimension.ordered):
        _draw_bars(p, c, r, x, top, w, bottom - top)
    else:
        _draw_axes(p, c, r, x, top, w, bottom - top)
    return None


def build_pages(data, plan, results, figures, source, footer):
    """(PDF, PNG of the first page), in the plan's colour theme."""
    token = _PALETTE.set(theme_colours(plan.get("theme"))[0])
    try:
        return _build_pages(data, plan, results, figures, source, footer)
    finally:
        _PALETTE.reset(token)


def _rows(charts):
    """The charts of one page in rows that each fill the width ("span" sixths, from arrange)."""
    rows, row, used = [], [], 0
    for item in charts:
        span = item[0].get("span") or (6 if item[0].get("wide") else 3)
        if row and used + span > 6:
            rows.append(row)
            row, used = [], 0
        row.append(item)
        used += span
    if row:
        rows.append(row)
    return rows


def _build_pages(data, plan, results, figures, source, footer):
    from matplotlib.backends.backend_pdf import PdfPages
    margin, gap, sheets = .45, .14, []
    width = PAGE_W - 2 * margin
    names = plan.get("pages") or ["Overview"]
    items = list(zip(plan["charts"], [_shown(r) for r in results]))
    for number, name in enumerate(names):            # each page of the dashboard starts a sheet; two rows of charts a sheet
        rows = _rows([it for it in items if (it[0].get("page") or 0) == number])
        for i in range(0, max(len(rows), 1 if number == 0 else 0), 2):
            sheets.append((name if len(names) > 1 and i == 0 else None, rows[i:i + 2]))
    logo, total = _logo_file(), len(sheets)
    pages = []
    for count, (heading, chunk) in enumerate(sheets, 1):
        p = _Page()
        p.rect(0, 0, PAGE_W, PAGE_H, "#f5f7fa")
        p.rect(0, 0, PAGE_W, .06, _pal()[0])                     # the brand line along the top
        p.rect(PAGE_W * .62, 0, PAGE_W * .38, .06, _pal()[1])
        top = margin
        if count == 1:
            left = margin
            if logo:
                p.rect(margin, top - .04, .58, .58, "white", EDGE, radius=.08)
                p.picture(logo[0], margin + .06, top + .02, .46, .46)
                left += .74
            p.text(left, top + .2, plan["title"], 16, BRAND, bold=True, room=width - (left - margin))
            p.text(left, top + .43, source, 8, room=width - (left - margin))
            top += .7
            if figures:
                each = (width - gap * (len(figures) - 1)) / len(figures)
                for i, (k, value) in enumerate(zip(plan["kpis"], figures)):
                    x0, colour = margin + i * (each + gap), _pal()[i % len(_pal())]
                    p.rect(x0, top, each, 1.02, "white", EDGE, radius=.07)
                    p.rect(x0 + .14, top + .14, .34, .34, _tint(colour, .14), radius=.07)
                    p.icon(kpi_icon(k), x0 + .2, top + .2, .22, colour)
                    p.text(x0 + .58, top + .31, k["label"], 8, SOFT, bold=True, middle=True, room=each - .72)
                    p.text(x0 + .14, top + .74, dd.show(value, k["unit"]), 18, INK, bold=True, room=each - .28)
                    if k["caption"].lower() != k["label"].lower():
                        p.text(x0 + .14, top + .92, k["caption"], 6.5, room=each - .28)
                top += 1.02 + gap
        if heading:
            p.text(margin, top + .14, heading, 11, BRAND, bold=True, room=width)
            p.rect(margin, top + .22, min(width, _width(heading, 11, True) + .02), .025, _pal()[0])
            top += .34
        bottom = PAGE_H - .42
        if chunk:
            height = min((bottom - top - gap * (len(chunk) - 1)) / len(chunk), 3.5)
            for i, row in enumerate(chunk):
                left = margin
                for c, r in row:
                    span = c.get("span") or (6 if c.get("wide") else 3)
                    each = (width + gap) * span / 6 - gap
                    _draw_card(p, data, c, r, left, top + i * (height + gap), each, height)
                    left += each + gap
        p.text(margin, PAGE_H - .2, footer, 7, room=width - 1)
        p.text(PAGE_W - margin, PAGE_H - .2, f"Page {count} of {total}", 7, align="right")
        pages.append(p.fig)
    pdf, png = io.BytesIO(), io.BytesIO()
    with PdfPages(pdf, metadata={"Title": plan["title"], "Creator": "VIRA"}) as book:
        for fig in pages:
            book.savefig(fig)
    pages[0].savefig(png, format="png", dpi=130)
    return pdf.getvalue(), png.getvalue()


# ---------------------------------------------------------------- Excel (excel_module.build_workbook)

def excel_sheets(data, plan, results, figures) -> list:
    unit = lambda spec: f" ({spec['unit']})" if spec["unit"] else ""
    exact = lambda v: None if v is None else round(v, 2)
    sheets = [{"name": "Key figures", "header": ["Figure", "Value", "How it is worked out"], "chart": None, "notes": data.notes,
               "text_columns": (0, 2), "rows": [[k["label"] + unit(k), exact(v), k["caption"]] for k, v in zip(plan["kpis"], figures)]}]
    kinds = {"trend": "line", "bar": "bar", "column": "column", "histogram": "column", "split": "bar", "heatmap": None,
             "stacked": "stacked_column"}
    for c, r in zip(plan["charts"], results):
        if not r["labels"]:
            continue
        header = [dd.words(c["dimension"] or c["column"])] + [s["name"] + unit(c) for s in r["series"]]
        kind = kinds[c["type"]]
        sheets.append({"name": c["title"], "header": header, "text_columns": (0,),
                       "rows": [[label] + [exact(s["values"][i]) for s in r["series"]] for i, label in enumerate(r["labels"])],
                       "notes": [c["caption"] + r["suffix"]] + ([r["highlight"]] if r["highlight"] else []),
                       "chart": {"type": kind, "category_column": 0, "value_columns": list(range(1, len(header))), "title": c["title"]} if kind else None})
    return sheets


def footer_text(generated_by) -> str:
    return f"{generated_by} · {doc_render.today()} · {doc_render.CLASSIFICATION}"
