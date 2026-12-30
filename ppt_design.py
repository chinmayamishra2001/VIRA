"""Modern slide design for VIRA presentations (16:9), drawn with python-pptx from a blank deck.

build(plan, tables, pictures, footer, design) turns a slide plan (ppt_module PLAN_PROMPT) into a .pptx:
- cover (a picture beside the title for image-based decks), agenda (5+ content slides), content slides, closing slide;
- a LOOK (colours and type): corporate, dark, fresh or minimal;
- the user's choice of logo: SEEPCO, none, or their own picture (white backgrounds are made transparent);
- STYLE "image": slides with a picture show it full-bleed on the right half, or behind the title when the slide has no text;
- points as numbered cards (short lists), as columns (2-3 sections) or as a styled list (long text, or next to a visual);
- charts, tables, KPI cards and process / timeline flows in the look's colours; speaker notes kept.

Sizes are in cm on a 33.867 x 19.05 cm slide. Text is fitted with ppt_module's estimate and split over "(cont.)" pages.
"""
import io
import os
import re
from datetime import datetime

import ppt_module as pm

W, H = 33.867, 19.05
X0 = 1.6
CONTENT_W = W - 2 * X0
TITLE_Y, TITLE_H = 1.15, 1.75
SUB_Y, SUB_H = 2.95, 0.95
TOP_SUB, TOP = 4.35, 3.4
BOTTOM = 16.9
FOOT_Y = 17.75
GAP = 0.9
TEXT_W, WIDE_TEXT_W = 13.4, 9.8
IMAGE_X = W * 0.5
SEGOE_WIDER = 0.88          # Segoe UI is wider than the Calibri ppt_module's text estimate assumes
HEAD, BODY = "Segoe UI Semibold", "Segoe UI"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEPCO_LOGO = os.path.join(BASE_DIR, "templates", "doc_cover_logo.jpg")

LOOKS = {
    "corporate": {"name": "Corporate", "bg": "FFFFFF", "surface": "F2F6FB", "line": "DCE5F0", "text": "1F2937", "muted": "64748B",
                  "title": "0B2A55", "accent": "1670B8", "accent2": "F7941E", "on_accent": "FFFFFF",
                  "cover": ("0B2A55", "1670B8"), "cover_text": "FFFFFF", "cover_muted": "C7D7EC", "dark": False,
                  "chart": ["1670B8", "F7941E", "0B2A55", "5BA4E0", "FBB867", "0EA5A4", "94A3B8", "6366F1"]},
    "dark": {"name": "Bold dark", "bg": "0F172A", "surface": "1E293B", "line": "334155", "text": "E2E8F0", "muted": "94A3B8",
             "title": "FFFFFF", "accent": "38BDF8", "accent2": "F59E0B", "on_accent": "0F172A",
             "cover": ("020617", "1E3A8A"), "cover_text": "FFFFFF", "cover_muted": "A5B4CF", "dark": True,
             "chart": ["38BDF8", "F59E0B", "A78BFA", "34D399", "F472B6", "94A3B8", "FB7185", "FACC15"]},
    "fresh": {"name": "Fresh light", "bg": "F8FAFC", "surface": "FFFFFF", "line": "E2E8F0", "text": "1E293B", "muted": "64748B",
              "title": "0F766E", "accent": "0D9488", "accent2": "F97316", "on_accent": "FFFFFF",
              "cover": ("0F766E", "4F46E5"), "cover_text": "FFFFFF", "cover_muted": "CCFBF1", "dark": False,
              "chart": ["0D9488", "F97316", "6366F1", "22C55E", "EAB308", "EC4899", "64748B", "0EA5E9"]},
    "minimal": {"name": "Minimal", "bg": "FFFFFF", "surface": "F4F4F5", "line": "E4E4E7", "text": "18181B", "muted": "71717A",
                "title": "09090B", "accent": "2563EB", "accent2": "18181B", "on_accent": "FFFFFF",
                "cover": ("FFFFFF", "FFFFFF"), "cover_text": "09090B", "cover_muted": "71717A", "dark": False,
                "chart": ["2563EB", "18181B", "1E40AF", "52525B", "3B82F6", "3F3F46", "60A5FA", "71717A"]},
}
DEFAULT_DESIGN = {"look": "corporate", "style": "text", "slides": None, "logo": "seepco", "logo_data": None}
LOGO_NAMES = {"seepco": "SEEPCO logo", "none": "no logo", "own": "your logo"}
TEMPLATE = "template"        # look: the user's own PowerPoint template (design["template_data"]; see ppt_template)


def describe(design):
    """'Corporate look, image-based, SEEPCO logo' for the messages to the user."""
    design = {**DEFAULT_DESIGN, **(design or {})}
    look = "Your template" if design["look"] == TEMPLATE else (LOOKS.get(design["look"]) or LOOKS["corporate"])["name"]
    style = {"image": "image-based", "mixed": "text and images"}.get(design["style"], "text-based")
    return f"{look} look, {style}, {LOGO_NAMES.get(design['logo'], 'no logo')}"

_logo_cache = {}


# ---------------------------------------------------------------- small drawing helpers

def _rgb(hex_colour):
    from pptx.dml.color import RGBColor
    return RGBColor.from_string(hex_colour)


def _cm(v):
    from pptx.util import Cm
    return Cm(v)


def _background(slide, colour, theme=None):
    if theme and theme.get("template"):
        return                                                  # the template's own background stays
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(colour)


def _rect(slide, box, fill, kind=None, line=None, radius=None, alpha=None, gradient=None, angle=0):
    from lxml import etree
    from pptx.enum.shapes import MSO_SHAPE
    from pptx.oxml.ns import qn
    shape = slide.shapes.add_shape(kind or (MSO_SHAPE.ROUNDED_RECTANGLE if radius else MSO_SHAPE.RECTANGLE),
                                   _cm(box[0]), _cm(box[1]), _cm(box[2]), _cm(box[3]))
    if radius is not None and shape.adjustments and len(shape.adjustments):
        shape.adjustments[0] = radius
    if gradient:
        shape.fill.gradient()
        shape.fill.gradient_angle = angle
        stops = shape.fill.gradient_stops
        stops[0].color.rgb, stops[0].position = _rgb(gradient[0]), 0
        stops[1].color.rgb, stops[1].position = _rgb(gradient[1]), 1.0
    else:
        shape.fill.solid()
        shape.fill.fore_color.rgb = _rgb(fill)
        if alpha is not None:
            colour = shape._element.spPr.find(qn("a:solidFill")).find(qn("a:srgbClr"))
            etree.SubElement(colour, qn("a:alpha")).set("val", str(int(alpha * 100000)))
    if line:
        shape.line.color.rgb = _rgb(line)
        shape.line.width = _cm(0.03)
    else:
        shape.line.fill.background()
    shape.shadow.inherit = False
    shape.text_frame.text = ""
    return shape


def _text(slide, box, runs_by_paragraph, align="left", anchor="top", spacing=None, wrap=True):
    """A text box; runs_by_paragraph: [[(text, {font, size, bold, color})...], ...]."""
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Pt
    shape = slide.shapes.add_textbox(_cm(box[0]), _cm(box[1]), _cm(box[2]), _cm(box[3]))
    tf = shape.text_frame
    tf.word_wrap = wrap
    tf.margin_left = tf.margin_right = _cm(0.05)
    tf.margin_top = tf.margin_bottom = _cm(0.02)
    tf.vertical_anchor = {"top": MSO_ANCHOR.TOP, "middle": MSO_ANCHOR.MIDDLE, "bottom": MSO_ANCHOR.BOTTOM}[anchor]
    for i, runs in enumerate(runs_by_paragraph):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}[align]
        if spacing:
            p.line_spacing = spacing
        for text, style in runs:
            run = p.add_run()
            run.text = str(text)
            font = run.font
            font.name = style.get("font", BODY)
            font.size = Pt(style.get("size", 16))
            font.bold = style.get("bold", False)
            font.color.rgb = _rgb(style.get("color", "000000"))
    return shape


def _picture_fill(slide, data, box):
    """The picture fills the box completely (cropped to its shape, never stretched)."""
    from PIL import Image
    w, h = Image.open(io.BytesIO(data)).size
    pic = slide.shapes.add_picture(io.BytesIO(data), _cm(box[0]), _cm(box[1]), _cm(box[2]), _cm(box[3]))
    target, actual = box[2] / box[3], w / h
    if actual > target:
        cut = (1 - target / actual) / 2
        pic.crop_left = pic.crop_right = cut
    else:
        cut = (1 - actual / target) / 2
        pic.crop_top = pic.crop_bottom = cut
    return pic


def _picture_fit(slide, data, box, align="center"):
    """The picture fits inside the box (whole picture shown); returns its box."""
    from PIL import Image
    w, h = Image.open(io.BytesIO(data)).size
    scale = min(box[2] / w, box[3] / h)
    cw, ch = w * scale, h * scale
    x = box[0] + {"left": 0, "center": (box[2] - cw) / 2, "right": box[2] - cw}[align]
    y = box[1] + (box[3] - ch) / 2
    slide.shapes.add_picture(io.BytesIO(data), _cm(x), _cm(y), _cm(cw), _cm(ch))
    return (x, y, cw, ch)


# ---------------------------------------------------------------- logos

def _transparent_logo(raw):
    """PNG of the logo with its white background made transparent and its empty margins trimmed."""
    from PIL import Image
    image = Image.open(io.BytesIO(raw)).convert("RGBA")
    if image.getextrema()[3][0] == 255:            # no transparency yet: white becomes transparent
        pixels = image.load()
        for y in range(image.height):
            for x in range(image.width):
                r, g, b, a = pixels[x, y]
                if r > 236 and g > 236 and b > 236:
                    pixels[x, y] = (255, 255, 255, 0)
    box = image.getbbox()
    if box:
        image = image.crop(box)
    image.thumbnail((900, 900))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def logo_bytes(design):
    """The logo to show (PNG), or None."""
    kind = (design or {}).get("logo")
    if kind == "own" and design.get("logo_data"):
        key = hash(design["logo_data"])
        if key not in _logo_cache:
            _logo_cache[key] = _transparent_logo(design["logo_data"])
        return _logo_cache[key]
    if kind == "seepco":
        if "seepco" not in _logo_cache:
            with open(SEEPCO_LOGO, "rb") as f:
                _logo_cache["seepco"] = _transparent_logo(f.read())
        return _logo_cache["seepco"]
    return None


def _place_logo(slide, logo, box, theme, on_dark):
    """The logo inside box (fitted, right-aligned); on a dark background it sits on a white badge."""
    if not logo:
        return
    if on_dark:
        _rect(slide, (box[0] - 0.25, box[1] - 0.2, box[2] + 0.5, box[3] + 0.4), "FFFFFF", radius=0.18)
    _picture_fit(slide, logo, box, align="center" if on_dark else "right")


# ---------------------------------------------------------------- slides

def build(plan, tables, pictures=None, footer=None, design=None):
    from pptx import Presentation
    design = {**DEFAULT_DESIGN, **(design or {})}
    logo = logo_bytes(design)
    title_layout = None
    if design.get("look") == TEMPLATE and design.get("template_data"):
        import ppt_template                                     # the user's template: its masters, layouts and colours
        prs, theme, title_layout, blank = ppt_template.open_for_build(design["template_data"])
    else:
        theme = LOOKS.get(design.get("look")) or LOOKS["corporate"]
        prs = Presentation()
        prs.slide_width, prs.slide_height = _cm(W), _cm(H)
        blank = prs.slide_layouts[6]
    image_style = design.get("style") in ("image", "mixed")       # picture slides use the large-picture layout
    pages = []
    content_count = len(plan["slides"])
    number = 3 if content_count >= 5 else 2                     # first content page: after the cover (and the agenda)
    for slide_plan in plan["slides"]:                           # remember the printed page numbers: "slide 5" means that page
        own = pm._pages(slide_plan, tables, pictures, _geometry(slide_plan, image_style))
        slide_plan["_page"], slide_plan["_page_last"] = number, number + max(len(own), 1) - 1
        number += len(own)
        pages += own

    if title_layout is not None:                                # cover in the template's own title layout
        import ppt_template
        slide, filled = ppt_template.title_slide(prs, title_layout, plan.get("title") or "Presentation",
                                                 (plan.get("subtitle") or "") + ("\n" if plan.get("subtitle") else "") + _meta_line(footer))
        if not filled:
            _cover(slide, plan, theme, logo, footer, plan.get("_cover_image"))
        elif logo:
            _place_logo(slide, logo, (X0, 1.4, 4.2, 3.2), theme, on_dark=False)
    else:
        _cover(prs.slides.add_slide(blank), plan, theme, logo, footer, plan.get("_cover_image"))
    number = 1
    if content_count >= 5:
        number += 1
        _agenda(prs.slides.add_slide(blank), plan, theme, logo, footer, number)
    for page in pages:
        number += 1
        slide = prs.slides.add_slide(blank)
        _content(slide, page, theme, logo, footer, number, image_style)
        if page.get("notes"):
            slide.notes_slide.notes_text_frame.text = page["notes"]
    if title_layout is not None:
        import ppt_template
        slide, filled = ppt_template.title_slide(prs, title_layout, "Thank you", "Questions and discussion")
        if not filled:
            _closing(slide, plan, theme, logo)
    else:
        _closing(prs.slides.add_slide(blank), plan, theme, logo)
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue(), len(prs.slides)


def _geometry(slide_plan, image_style):
    """Text widths and heights for ppt_module._pages, matching how _content will lay the slide out."""
    picture_right = _picture_layout(slide_plan, image_style) == "right"
    text = (IMAGE_X - X0 - GAP) if picture_right else TEXT_W
    return {"text": text * SEGOE_WIDER, "wide_text": WIDE_TEXT_W * SEGOE_WIDER, "full": CONTENT_W * SEGOE_WIDER,
            "height_sub": BOTTOM - TOP_SUB, "height": BOTTOM - TOP, "sizes": (22, 20, 18, 16, 15, 14, 13)}


def _picture_layout(slide_plan, image_style):
    """'right' (picture full-bleed on the right half), 'full' (picture behind the title) or None."""
    kind = (slide_plan.get("visual") or {}).get("type")
    if kind not in ("image", "picture") or not image_style:
        return None
    return "right" if slide_plan.get("sections") else "full"


def _meta_line(footer):
    when = datetime.now().strftime("%d %B %Y").lstrip("0")
    who = re.sub(r"^Generated by VIRA( for)?\s*", "", footer or "").strip()
    return f"{when}  ·  Prepared with VIRA" + (f" for {who}" if who else "")


def _cover(slide, plan, theme, logo, footer, picture):
    title = plan.get("title") or "Presentation"
    subtitle = plan.get("subtitle") or ""
    light_cover = theme["cover"][0].upper() == "FFFFFF"
    if light_cover:
        _background(slide, "FFFFFF")
    else:
        _rect(slide, (0, 0, W, H), None, gradient=theme["cover"], angle=315)
    text_w = 15.2 if picture else 24.0
    if picture:
        _picture_fill(slide, picture, (W * 0.52, 0, W * 0.48, H))
        if not light_cover:
            _rect(slide, (W * 0.52, 0, 0.35, H), theme["accent2"])
    else:     # decorative rings on the right
        ring = theme["accent"] if light_cover else "FFFFFF"
        for (x, y, d, a) in ((24.5, -3.5, 14.0, 0.10), (27.5, 8.5, 10.0, 0.08), (21.0, 11.0, 5.0, 0.12)):
            from pptx.enum.shapes import MSO_SHAPE
            _rect(slide, (x, y, d, d), ring, kind=MSO_SHAPE.OVAL, alpha=a)
    _rect(slide, (X0, 7.2, 2.4, 0.22), theme["accent2"] if not light_cover else theme["accent"])
    size = 40 if len(title) <= 28 else 34 if len(title) <= 45 else 28
    _text(slide, (X0, 7.75, text_w, 5.0), [[(title, {"font": HEAD, "size": size, "color": theme["cover_text"]})]],
          spacing=0.95)
    if subtitle:
        _text(slide, (X0, 12.9, text_w, 1.8), [[(subtitle, {"size": 17, "color": theme["cover_muted"]})]])
    _text(slide, (X0, 16.6, text_w, 0.8), [[(_meta_line(footer), {"size": 11, "color": theme["cover_muted"]})]])
    if logo:
        _place_logo(slide, logo, (X0, 1.4, 4.2, 3.2), theme, on_dark=not light_cover)


def _agenda(slide, plan, theme, logo, footer, number):
    _background(slide, theme["bg"], theme)
    _heading(slide, "Agenda", None, theme, CONTENT_W)
    titles = [s.get("title") or "" for s in plan["slides"]][:14]
    per_col = (len(titles) + 1) // 2 if len(titles) > 7 else len(titles)
    cols = 2 if len(titles) > 7 else 1
    col_w = (CONTENT_W - GAP) / cols
    row_h = min(2.3, (BOTTOM - TOP) / max(per_col, 1))
    for i, t in enumerate(titles):
        c, r = divmod(i, per_col)
        x, y = X0 + c * (col_w + GAP), TOP + r * row_h
        _text(slide, (x, y, 2.2, row_h), [[(f"{i + 1:02d}", {"font": HEAD, "size": 26, "color": theme["accent"]})]],
              anchor="middle")
        _text(slide, (x + 2.4, y, col_w - 2.5, row_h), [[(pm._clip(t, 90), {"size": 17 if cols == 2 else 19, "color": theme["text"]})]],
              anchor="middle")
        _rect(slide, (x + 2.4, y + row_h - 0.03, col_w - 2.5, 0.03), theme["line"])
    _footer(slide, theme, logo, footer, number)


def _closing(slide, plan, theme, logo):
    light_cover = theme["cover"][0].upper() == "FFFFFF"
    if light_cover:
        _background(slide, "FFFFFF")
    else:
        _rect(slide, (0, 0, W, H), None, gradient=theme["cover"], angle=315)
    from pptx.enum.shapes import MSO_SHAPE
    ring = theme["accent"] if light_cover else "FFFFFF"
    _rect(slide, (W / 2 - 9, H / 2 - 9, 18, 18), ring, kind=MSO_SHAPE.OVAL, alpha=0.07)
    _text(slide, (X0, 6.3, CONTENT_W, 3.2), [[("Thank you", {"font": HEAD, "size": 48, "color": theme["cover_text"]})]],
          align="center", anchor="middle")
    _rect(slide, (W / 2 - 1.2, 9.8, 2.4, 0.22), theme["accent2"] if not light_cover else theme["accent"])
    _text(slide, (X0, 10.4, CONTENT_W, 1.2), [[("Questions and discussion", {"size": 18, "color": theme["cover_muted"]})]],
          align="center")
    if logo:
        _place_logo(slide, logo, (W / 2 - 2.0, 13.6, 4.0, 2.6), theme, on_dark=not light_cover)


def _heading(slide, title, subtitle, theme, width, colour=None, sub_colour=None):
    size = 28 if len(title) <= 50 else 24 if len(title) <= 70 else 21
    if width < CONTENT_W - 1:
        size = min(size, 24 if len(title) <= 55 else 20)
    _text(slide, (X0, TITLE_Y, width, TITLE_H), [[(title, {"font": HEAD, "size": size, "color": colour or theme["title"]})]],
          anchor="bottom", spacing=0.95)
    _rect(slide, (X0, TITLE_Y + TITLE_H + 0.12, 1.6, 0.12), theme["accent2"] if theme["dark"] else theme["accent"])
    if subtitle:
        _text(slide, (X0, SUB_Y + 0.2, width, SUB_H), [[(subtitle, {"size": 15, "color": sub_colour or theme["muted"]})]])


def _footer(slide, theme, logo, footer, number, on_picture=False):
    colour = "FFFFFF" if on_picture else theme.get("foot") or theme["muted"]
    _text(slide, (X0, FOOT_Y, 20, 0.7), [[(footer or "Generated by VIRA", {"size": 9, "color": colour})]], anchor="middle")
    _text(slide, (W - X0 - 2.0, FOOT_Y, 2.0, 0.7), [[(f"{number:02d}", {"font": HEAD, "size": 10, "color": colour})]],
          align="right", anchor="middle")
    if logo and not on_picture:
        _place_logo(slide, logo, (W - X0 - 3.3, 0.55, 3.3, 1.35), theme, on_dark=theme["dark"])


def _content(slide, page, theme, logo, footer, number, image_style):
    _background(slide, theme["bg"], theme)
    visual = page.get("visual")
    sections = page["sections"]
    layout = None
    if visual and visual["type"] == "image" and image_style:
        layout = "right" if sections else "full"
    if layout == "full":                       # picture behind the title, text on a dark band
        _picture_fill(slide, visual["data"], (0, 0, W, H))
        _rect(slide, (0, 0, W, H), "000000", alpha=0.35)
        _rect(slide, (0, H * 0.52, W, H * 0.48), "0B1220", alpha=0.55)
        _rect(slide, (X0, H * 0.6, 1.6, 0.12), theme["accent2"])
        _text(slide, (X0, H * 0.6 + 0.4, CONTENT_W, 3.4), [[(page["title"], {"font": HEAD, "size": 32, "color": "FFFFFF"})]],
              spacing=0.95)
        if page.get("subtitle"):
            _text(slide, (X0, H * 0.6 + 3.9, CONTENT_W, 1.2), [[(page["subtitle"], {"size": 16, "color": "E2E8F0"})]])
        _footer(slide, theme, logo, footer, number, on_picture=True)
        return
    if layout == "right":
        _picture_fill(slide, visual["data"], (IMAGE_X, 0, W - IMAGE_X, H))
        width = IMAGE_X - X0 - GAP
        _heading(slide, page["title"], page.get("subtitle"), theme, width)
        top = TOP_SUB if page.get("subtitle") else TOP
        _list(slide, (X0, top, width, BOTTOM - top), sections, page["size"], theme)
        _footer(slide, theme, None, footer, number)
        return
    _heading(slide, page["title"], page.get("subtitle"), theme, CONTENT_W - (3.8 if logo else 0))
    top = TOP_SUB if page.get("subtitle") else TOP
    height = BOTTOM - top
    wide = bool(visual and visual.get("wide"))
    if sections:
        if visual:
            width = WIDE_TEXT_W if wide else TEXT_W
            _list(slide, (X0, top, width, height), sections, page["size"], theme)
        elif not _cards(slide, (X0, top, CONTENT_W, height), sections, theme) and \
                not _columns(slide, (X0, top, CONTENT_W, height), sections, theme):
            _list(slide, (X0, top, CONTENT_W, height), sections, page["size"], theme)
    if visual:
        if sections:
            x = X0 + (WIDE_TEXT_W if wide else TEXT_W) + GAP
            box = (x, top, W - X0 - x, height)
        else:
            box = (X0, top, CONTENT_W, height)
        _visual(slide, box, visual, theme)
    _footer(slide, theme, logo, footer, number)


# ---------------------------------------------------------------- text layouts

def _items(sections):
    return [i for s in sections for i in (s.get("items") or [])]


def _fits(text, width, height, size, reserved=0.0):
    per_line = max(8, int(width / (size * 0.0225)))
    lines = sum(max(1, -(-len(part) // per_line)) for part in str(text).split("\n"))
    return lines * size * 0.0353 * 1.22 + reserved <= height


def _cards(slide, box, sections, theme):
    """3-6 short points as numbered cards. False when they don't suit cards (then another layout is used)."""
    items = _items(sections)
    if not 3 <= len(items) <= 6 or len(sections) > 1 or any(len(str(i.get("text", ""))) > 170 for i in items):
        return False
    heading = sections[0].get("heading")
    top = box[1] + (1.1 if heading else 0)
    cols = len(items) if len(items) <= 3 else 2 if len(items) == 4 else 3
    rows = -(-len(items) // cols)
    gap = 0.6
    cw, ch = (box[2] - gap * (cols - 1)) / cols, min(6.4, (box[1] + box[3] - top - gap * (rows - 1)) / rows)
    size = next((s for s in (22, 20, 18, 16, 15, 14) if all(_fits(i.get("text", ""), cw - 1.2, ch - 2.3, s) for i in items)), None)
    if size is None:
        return False
    if heading:
        _text(slide, (box[0], box[1], box[2], 0.9), [[(heading.upper(), {"font": HEAD, "size": 12, "color": theme["accent"]})]])
    from pptx.enum.shapes import MSO_SHAPE
    for n, item in enumerate(items):
        r, c = divmod(n, cols)
        x, y = box[0] + c * (cw + gap), top + r * (ch + gap)
        strong = bool(item.get("highlight"))
        _rect(slide, (x, y, cw, ch), theme["accent"] if strong else theme["surface"], radius=0.06,
              line=None if strong or theme["dark"] else theme["line"])
        badge = _rect(slide, (x + 0.6, y + 0.6, 1.15, 1.15), "FFFFFF" if strong else theme["accent"], kind=MSO_SHAPE.OVAL)
        _label(badge, f"{n + 1}", 13, theme["accent"] if strong else theme["on_accent"])
        _text(slide, (x + 0.6, y + 2.05, cw - 1.2, ch - 2.4), [[(item.get("text", ""), {
            "size": size, "color": theme["on_accent"] if strong else theme["text"], "bold": False})]], spacing=1.05)
    return True


def _columns(slide, box, sections, theme):
    """2-3 sections side by side, each in its own card. False when they don't fit."""
    if not 2 <= len(sections) <= 3 or any(len(s.get("items") or []) > 6 for s in sections):
        return False
    gap = 0.6
    cw = (box[2] - gap * (len(sections) - 1)) / len(sections)
    size = None
    for s in (20, 18, 16, 15, 14, 13):
        if all(_fits("\n".join(str(i.get("text", "")) for i in sec.get("items") or []), cw - 1.6, box[3] - 2.4, s,
                     reserved=len(sec.get("items") or []) * 0.25) for sec in sections):
            size = s
            break
    if size is None:
        return False
    def needed(sec):          # card height for the section's text, so short columns don't leave a large empty card
        per_line = max(8, int((cw - 1.6) / (size * 0.0225)))
        lines = sum(max(1, -(-len(str(i.get("text", ""))) // per_line)) for i in sec.get("items") or [])
        return 0.55 + (1.35 if sec.get("heading") else 0) + lines * size * 0.0353 * 1.2 + len(sec.get("items") or []) * 0.3 + 0.8
    height = min(box[3], max(6.0, max(needed(sec) for sec in sections)))
    for n, sec in enumerate(sections):
        x = box[0] + n * (cw + gap)
        _rect(slide, (x, box[1], cw, height), theme["surface"], radius=0.04, line=None if theme["dark"] else theme["line"])
        _rect(slide, (x, box[1], cw, 0.16), theme["chart"][n % len(theme["chart"])])
        heading = sec.get("heading") or ""
        y = box[1] + 0.55
        if heading:
            _text(slide, (x + 0.8, y, cw - 1.6, 1.2), [[(heading, {"font": HEAD, "size": size + 2, "color": theme["title"]})]])
            y += 1.35
        _list(slide, (x + 0.8, y, cw - 1.6, box[1] + height - y - 0.4), [{**sec, "heading": None}], size, theme)
    return True


def _list(slide, box, sections, size, theme):
    """Sections as a styled list: accent headings, coloured bullets / numbers / ticks, highlighted points in bold."""
    from lxml import etree
    from pptx.oxml.ns import qn
    from pptx.util import Pt
    shape = slide.shapes.add_textbox(_cm(box[0]), _cm(box[1]), _cm(box[2]), _cm(box[3]))
    tf = shape.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = _cm(0.05)
    first = True

    def para():
        nonlocal first
        p = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        return p

    def space(p, points):
        etree.SubElement(etree.SubElement(p._p.get_or_add_pPr(), qn("a:spcBef")), qn("a:spcPts")).set("val", str(points * 100))

    for s_index, section in enumerate(sections):
        if section.get("heading"):
            p = para()
            if s_index:
                space(p, 14)
            etree.SubElement(p._p.get_or_add_pPr(), qn("a:buNone"))
            run = p.add_run()
            run.text = section["heading"]
            run.font.size, run.font.name, run.font.color.rgb = Pt(size + 2), HEAD, _rgb(theme["accent"] if not theme["dark"] else theme["accent"])
        style = (section.get("style") or "bullets").lower()
        for item in section.get("items") or []:
            p = para()
            pPr = p._p.get_or_add_pPr()
            pPr.set("marL", str(_cm(0.85)))
            pPr.set("indent", str(-_cm(0.85)))
            space(p, 9 if size >= 16 else 6)
            p.line_spacing = 1.05
            etree.SubElement(etree.SubElement(pPr, qn("a:buClr")), qn("a:srgbClr")).set("val", theme["accent"])
            if style in ("numbers", "roman"):
                etree.SubElement(pPr, qn("a:buFont")).set("typeface", HEAD)
                etree.SubElement(pPr, qn("a:buAutoNum")).set("type", "arabicPeriod" if style == "numbers" else "romanUcPeriod")
            elif style == "ticks":
                etree.SubElement(pPr, qn("a:buFont")).set("typeface", "Segoe UI Symbol")
                etree.SubElement(pPr, qn("a:buChar")).set("char", "✓")
            else:
                etree.SubElement(pPr, qn("a:buFont")).set("typeface", "Arial")
                etree.SubElement(pPr, qn("a:buChar")).set("char", "■")
                etree.SubElement(pPr, qn("a:buSzPct")).set("val", "70000")
            run = p.add_run()
            run.text = str(item.get("text", "")).strip()
            strong = bool(item.get("highlight"))
            run.font.size, run.font.name = Pt(size), HEAD if strong else BODY
            run.font.color.rgb = _rgb(theme["title"] if strong else theme["text"])
    return shape


def _label(shape, text, size, colour):
    from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
    from pptx.util import Pt
    tf = shape.text_frame
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    tf.text = text
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    run = p.runs[0]
    run.font.size, run.font.name, run.font.color.rgb = Pt(size), HEAD, _rgb(colour)


# ---------------------------------------------------------------- visuals

def _visual(slide, box, visual, theme):
    kind = visual["type"]
    if kind == "image":
        if visual.get("caption"):
            _picture_fill(slide, visual["data"], (box[0], box[1], box[2], box[3] - 0.9))
            _text(slide, (box[0], box[1] + box[3] - 0.8, box[2], 0.8), [[(pm._clip(visual["caption"], 120),
                                                                           {"size": 11, "color": theme["muted"]})]], align="center")
        else:
            _picture_fill(slide, visual["data"], box)
    elif kind == "chart":
        _chart(slide, box, visual, theme)
    elif kind == "table":
        _table(slide, box, visual, theme)
    elif kind == "kpis":
        _kpis(slide, box, visual, theme)
    elif kind == "flow":
        _flow(slide, box, visual, theme)


def _kpis(slide, box, visual, theme):
    cards = visual["cards"][:4]
    wide = box[2] >= CONTENT_W - 1
    gap = 0.6
    if wide:
        w, h = min(10.0, (box[2] - gap * (len(cards) - 1)) / len(cards)), min(7.2, box[3])
        left = box[0] + (box[2] - (w * len(cards) + gap * (len(cards) - 1))) / 2     # few cards: centred, not stretched
        spots = [(left + i * (w + gap), box[1] + (box[3] - h) / 2) for i in range(len(cards))]
    else:
        w, h = box[2], min(3.4, (box[3] - gap * (len(cards) - 1)) / len(cards))
        spots = [(box[0], box[1] + i * (h + gap)) for i in range(len(cards))]
    for i, (card, (x, y)) in enumerate(zip(cards, spots)):
        colour = theme["chart"][i % len(theme["chart"])]
        _rect(slide, (x, y, w, h), theme["surface"], radius=0.08, line=None if theme["dark"] else theme["line"])
        _rect(slide, (x, y, w, 0.16) if wide else (x, y, 0.16, h), colour)
        value = str(card.get("value") or "").strip()
        size = 48 if len(value) <= 6 else 38 if len(value) <= 9 else 28 if len(value) <= 13 else 22
        if not wide:
            size = min(size, 28)
        _text(slide, (x + 0.6, y + 0.3, w - 1.2, h * 0.58), [[(value, {"font": HEAD, "size": size, "color": colour})]],
              align="center" if wide else "left", anchor="middle")
        _text(slide, (x + 0.6, y + h * 0.6, w - 1.2, h * 0.36), [[(str(card.get("label") or ""), {"size": 16 if wide else 13,
                                                                                                 "color": theme["muted"]})]],
              align="center" if wide else "left")


def _flow(slide, box, visual, theme):
    from pptx.enum.shapes import MSO_SHAPE
    steps = [{**s, "label": re.sub(r"^\s*(step\s*)?\d+\s*[.):-]\s*", "", str(s.get("label") or ""), flags=re.I)}
             for s in visual["steps"][:6]]
    n = len(steps)
    timeline = (visual.get("style") or "process") == "timeline"
    if box[2] < CONTENT_W - 1:                                 # beside text: steps top to bottom
        row = min(3.6, box[3] / n)
        head_size, body_size = (18, 15) if row >= 3.0 else (16, 14) if row >= 2.4 else (14, 12)
        _rect(slide, (box[0] + 0.55, box[1] + 0.5, 0.06, row * (n - 1)), theme["line"])
        for i, step in enumerate(steps):
            y = box[1] + i * row
            colour = theme["chart"][i % len(theme["chart"])]
            dot = _rect(slide, (box[0], y, 1.15, 1.15), colour, kind=MSO_SHAPE.OVAL)
            _label(dot, "" if timeline else str(i + 1), 13, theme["on_accent"])
            _text(slide, (box[0] + 1.6, y - 0.05, box[2] - 1.6, row), [
                [(str(step.get("label") or ""), {"font": HEAD, "size": head_size, "color": colour})],
                [(str(step.get("text") or ""), {"size": body_size, "color": theme["text"]})]])
        return
    gap = 0.4
    w = (box[2] - gap * (n - 1)) / n
    card_h = max(4.5, min(6.5 if n <= 4 else 7.5, box[3] - 2.7))
    top = box[1] + max(0.0, (box[3] - 2.7 - card_h) / 2)
    head_size, body_size = (18, 15) if n <= 3 else (16, 14) if n == 4 else (15, 13) if n == 5 else (14, 12)
    _rect(slide, (box[0] + w / 2, top + 1.0, box[2] - w, 0.08), theme["line"])
    for i, step in enumerate(steps):
        x = box[0] + i * (w + gap)
        colour = theme["chart"][i % len(theme["chart"])]
        dot = _rect(slide, (x + w / 2 - 1.0, top, 2.0, 2.0), colour, kind=MSO_SHAPE.OVAL)
        _label(dot, "" if timeline else str(i + 1), 18, theme["on_accent"])
        _rect(slide, (x, top + 2.7, w, card_h), theme["surface"], radius=0.06, line=None if theme["dark"] else theme["line"])
        _text(slide, (x + 0.4, top + 3.1, w - 0.8, card_h - 0.8), [
            [(str(step.get("label") or ""), {"font": HEAD, "size": head_size, "color": colour})],
            [(" ", {"size": 6})],
            [(str(step.get("text") or ""), {"size": body_size, "color": theme["text"]})]], align="center")


def _chart(slide, box, visual, theme):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_AXIS_CROSSES, XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
    from pptx.util import Pt
    name = str(visual.get("kind") or "column").lower().replace(" ", "_").replace("-", "_")
    name = name if name in pm.CHART_KINDS else "column"
    round_chart = name in ("pie", "doughnut", "donut")
    series = visual["series"][:1] if round_chart else visual["series"]
    data = CategoryChartData()
    data.categories = [str(c)[:40] for c in visual["categories"]]
    for s_name, values in series:
        gaps = name.startswith("stacked") or name in ("line", "area")
        data.add_series(str(s_name)[:60], [v if v is not None and (v or not name.startswith("stacked")) else (None if gaps else 0)
                                           for v in values])
    note_height = visual.get("note_height", 0.6)
    height = box[3] - (note_height if visual.get("note") else 0)
    chart = slide.shapes.add_chart(getattr(XL_CHART_TYPE, pm.CHART_KINDS[name]), _cm(box[0]), _cm(box[1]), _cm(box[2]),
                                   _cm(height), data).chart
    chart.font.size, chart.font.name = Pt(11), BODY
    chart.font.color.rgb = _rgb(theme["muted"])
    if visual.get("title"):
        chart.has_title = True
        chart.chart_title.text_frame.text = visual["title"][:80]
        font = chart.chart_title.text_frame.paragraphs[0].runs[0].font
        font.size, font.name, font.bold, font.color.rgb = Pt(14), HEAD, False, _rgb(theme["title"])
    else:
        chart.has_title = False
    plot = chart.plots[0]
    values = [v for _, vals in series for v in vals if v is not None]
    whole = all(float(v).is_integer() for v in values)
    biggest = max((abs(v) for v in values), default=0)
    compact = '#,##0.0,,"M"' if biggest >= 1e6 else '#,##0,"K"' if biggest >= 1e4 else None
    plot.has_data_labels = visual.get("labels", True) and len(data.categories) * len(series) <= 40
    if plot.has_data_labels:
        labels = plot.data_labels
        labels.font.size = Pt(10)
        labels.font.color.rgb = _rgb(theme["text"])
        if round_chart:
            labels.show_value, labels.show_percentage, labels.show_category_name = False, True, False
            labels.number_format, labels.number_format_is_linked = "0%", False
            if name == "pie":
                labels.position = XL_LABEL_POSITION.OUTSIDE_END
        else:
            labels.number_format = compact or ("#,##0" if whole or biggest >= 100 else "#,##0.00")
            labels.number_format_is_linked = False
            if name.startswith("stacked"):
                labels.position = XL_LABEL_POSITION.CENTER
                labels.font.color.rgb = _rgb("FFFFFF")
    many = len(series) > 1 or round_chart
    chart.has_legend = many
    if many:
        chart.legend.position, chart.legend.include_in_layout = XL_LEGEND_POSITION.BOTTOM, False
        chart.legend.font.size = Pt(10)
        chart.legend.font.color.rgb = _rgb(theme["muted"])
    palette = theme["chart"]
    if round_chart:
        for i, point in enumerate(plot.series[0].points):
            point.format.fill.solid()
            point.format.fill.fore_color.rgb = _rgb(palette[i % len(palette)])
            point.format.line.color.rgb = _rgb(theme["bg"])
        return _chart_note(slide, box, visual, height, note_height, theme)
    if name not in ("line", "area"):
        plot.gap_width = 50 if len(series) > 1 else 70
        if name.startswith("stacked"):
            plot.overlap = 100
    for i, s in enumerate(plot.series):
        colour = _rgb(palette[i % len(palette)])
        if name == "line":
            s.format.line.color.rgb = colour
            s.format.line.width = Pt(3)
            s.smooth = True
        else:
            s.format.fill.solid()
            s.format.fill.fore_color.rgb = colour
    chart.value_axis.has_major_gridlines = name in ("line", "area")
    if chart.value_axis.has_major_gridlines:
        chart.value_axis.major_gridlines.format.line.color.rgb = _rgb(theme["line"])
    chart.value_axis.format.line.fill.background()
    chart.category_axis.format.line.color.rgb = _rgb(theme["line"])
    if name.endswith("bar"):
        chart.category_axis.reverse_order = True
        chart.category_axis.crosses = XL_AXIS_CROSSES.MAXIMUM
    chart.value_axis.tick_labels.font.size = Pt(10)
    if whole and values and max(values) <= 10:
        chart.value_axis.major_unit = 1
    chart.value_axis.tick_labels.number_format = compact or ("#,##0" if whole or biggest >= 20 else "#,##0.0")
    chart.value_axis.tick_labels.number_format_is_linked = False
    chart.value_axis.visible = not (plot.has_data_labels and name not in ("line", "area"))
    chart.category_axis.tick_labels.font.size = Pt(10)
    _chart_note(slide, box, visual, height, note_height, theme)


def _chart_note(slide, box, visual, height, note_height, theme):
    if visual.get("note"):
        _text(slide, (box[0], box[1] + height, box[2], note_height),
              [[(line, {"size": 10 if note_height <= 0.6 else 9, "color": theme["muted"]})] for line in visual["note"].split("\n")])


def _table(slide, box, visual, theme):
    from pptx.util import Pt
    header, rows = visual["header"], visual["rows"] or [[""] * len(visual["header"])]
    top = box[1]
    if visual.get("title"):
        _text(slide, (box[0], top, box[2], 0.8), [[(visual["title"], {"font": HEAD, "size": 13, "color": theme["title"]})]])
        top += 0.9
    count, full = len(rows), box[2] >= CONTENT_W - 1          # fewer rows: bigger text and rows
    font, row_h = (15, 1.15) if count <= 6 else (13, 0.9) if count <= 10 else (11, 0.68) if count <= 16 else (10, 0.58)
    if not full:
        font, row_h = max(10, font - 2), max(0.58, row_h - 0.15)
    shape = slide.shapes.add_table(len(rows) + 1, len(header), _cm(box[0]), _cm(top), _cm(box[2]), _cm(row_h * (len(rows) + 1)))
    table = shape.table
    tbl_pr = shape._element.graphic.graphicData.tbl.tblPr      # "No Style, No Grid": only the colours below, no white lines
    tbl_pr.set("bandRow", "0")
    tbl_pr.set("firstRow", "0")
    from pptx.oxml.ns import qn
    style_id = tbl_pr.find(qn("a:tableStyleId"))
    if style_id is None:
        from lxml import etree
        style_id = etree.SubElement(tbl_pr, qn("a:tableStyleId"))
    style_id.text = "{2D5ABB26-0587-4C30-8999-92F81FD0307C}"
    weights = [max(len(str(h)), *(len(str(r[i])) for r in rows), 4) ** 0.7 for i, h in enumerate(header)]
    for i, w in enumerate(weights):
        table.columns[i].width = _cm(box[2] * w / sum(weights))
    band = theme["surface"]
    for r, values in enumerate([header] + rows):
        for c, value in enumerate(values):
            cell = table.cell(r, c)
            number = pm._number(value)
            cell.text = pm._fmt(number) if (number is not None and r and re.fullmatch(r"-?[\d,]*\.?\d+", str(value).strip())) else str(value)
            for run in cell.text_frame.paragraphs[0].runs:
                run.font.size, run.font.name = Pt(font), HEAD if r == 0 else BODY
                run.font.color.rgb = _rgb(theme["on_accent"] if r == 0 else theme["text"])
            cell.margin_top = cell.margin_bottom = _cm(0.08)
            cell.margin_left = cell.margin_right = _cm(0.2)
            cell.fill.solid()
            cell.fill.fore_color.rgb = _rgb(theme["accent"] if r == 0 else (band if r % 2 == 0 else theme["bg"]))
    if visual.get("note"):
        _text(slide, (box[0], top + row_h * (len(rows) + 1) + 0.15, box[2], 0.6), [[(visual["note"], {"size": 10, "color": theme["muted"]})]])
