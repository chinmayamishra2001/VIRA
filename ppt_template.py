"""Presentations in the user's own PowerPoint template (.pptx or .potx).

VIRA keeps the template's slide masters and layouts (backgrounds, logos, decorations) and its colour scheme, removes the
template's own slides, and lays its slides out on top:
- cover and closing: the template's title-slide layout, with the title and subtitle in its placeholders (its fonts);
- agenda and content: the template's blank layout (or the emptiest one), VIRA's layout in the template's colours.
A template that isn't widescreen at VIRA's size (33.867 x 19.05 cm) has its masters scaled to that size.
"""
import io
import re
import zipfile

W_EMU, H_EMU = 12192000, 6858000          # 33.867 x 19.05 cm: the size ppt_design draws for
MAX_TEMPLATE_BYTES = 30 * 1024 * 1024
TEMPLATE_TYPES = (".pptx", ".potx")
# "my own template", "our company template", "use this template": the user's template (OWN_TEMPLATE_RE asks for it when no
# file came); with a .pptx/.potx attached, the word "template" alone is enough (TEMPLATE_RE)
OWN_TEMPLATE_RE = re.compile(r"\b(my|our|own|company|brand(?:ed)?|custom|this|the attached|attached)\s+(?:own\s+)?"
                             r"(?:ppt\s+|powerpoint\s+|slide\s+|company\s+)?(template|slide\s+master)\b", re.I)
TEMPLATE_RE = re.compile(r"\btemplate\b|\bslide\s+master\b", re.I)


class TemplateError(ValueError):
    """The file can't be used as a template (the message is for the user)."""


def is_template_name(name: str) -> bool:
    return str(name or "").lower().endswith(TEMPLATE_TYPES)


def _as_presentation_package(data: bytes) -> bytes:
    """A .potx is a .pptx with a different main content type: python-pptx only opens the latter."""
    try:
        zin = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise TemplateError("That file isn't a PowerPoint file. Please send a .pptx or .potx template.")
    types = zin.read("[Content_Types].xml").decode("utf-8")
    if "presentationml.template.main+xml" not in types:
        return data
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for item in zin.infolist():
            body = zin.read(item.filename)
            if item.filename == "[Content_Types].xml":
                body = types.replace("presentationml.template.main+xml", "presentationml.presentation.main+xml").encode("utf-8")
            zout.writestr(item, body)
    return out.getvalue()


def _open(data: bytes):
    from pptx import Presentation
    if not data or len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateError("The template must be a PowerPoint file under 30 MB.")
    try:
        return Presentation(io.BytesIO(_as_presentation_package(data)))
    except TemplateError:
        raise
    except Exception:
        raise TemplateError("I couldn't open that template. Please send it as a .pptx or .potx PowerPoint file.")


def check(data: bytes) -> str:
    """Raises TemplateError when the file can't be used; else a short description ("16:9, 11 layouts")."""
    prs = _open(data)
    ratio = (prs.slide_width or W_EMU) / (prs.slide_height or H_EMU)
    layouts = sum(len(m.slide_layouts) for m in prs.slide_masters)
    return f"{'widescreen' if abs(ratio - 16 / 9) < 0.02 else 'standard 4:3' if abs(ratio - 4 / 3) < 0.02 else 'custom size'}, {layouts} layouts"


# ---------------------------------------------------------------- colours

def _hex(v):
    v = (v or "").strip().lstrip("#").upper()
    return v if re.fullmatch(r"[0-9A-F]{6}", v) else None


def _scheme(prs) -> dict:
    """The theme's colour scheme {dk1, lt1, dk2, lt2, accent1..6} as hex, from the first slide master."""
    from pptx.oxml.ns import qn
    master = prs.slide_masters[0]
    theme_part = next((r.target_part for r in master.part.rels.values() if r.reltype.endswith("/theme")), None)
    out = {}
    if theme_part is None:
        return out
    from lxml import etree
    root = etree.fromstring(theme_part.blob)
    scheme = root.find(".//" + qn("a:clrScheme"))
    if scheme is None:
        return out
    for el in scheme:
        name = etree.QName(el).localname
        srgb = el.find(qn("a:srgbClr"))
        sysc = el.find(qn("a:sysClr"))
        value = _hex(srgb.get("val")) if srgb is not None else _hex(sysc.get("lastClr")) if sysc is not None else None
        if value:
            out[name] = value
    return out


def _lum(h):
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def _contrast(a, b):
    la, lb = sorted((_lum(a), _lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _mix(a, b, t):
    pa, pb = [int(a[i:i + 2], 16) for i in (0, 2, 4)], [int(b[i:i + 2], 16) for i in (0, 2, 4)]
    return "".join(f"{round(x + (y - x) * t):02X}" for x, y in zip(pa, pb))


def theme_from(prs) -> dict:
    """A ppt_design look built from the template's colour scheme (same keys as ppt_design.LOOKS)."""
    s = _scheme(prs)
    bg, text = s.get("lt1", "FFFFFF"), s.get("dk1", "000000")
    if _contrast(bg, text) < 3:                             # an odd scheme: fall back to readable defaults
        bg, text = "FFFFFF", "1F2937"
    dark = _lum(bg) < 0.25
    title = s.get("dk2") if s.get("dk2") and _contrast(bg, s["dk2"]) >= 4.5 else text
    accents = [s[k] for k in ("accent1", "accent2", "accent3", "accent4", "accent5", "accent6") if s.get(k)] or ["1670B8", "F7941E"]
    accent = next((a for a in accents if _contrast(bg, a) >= 3), accents[0])
    accent2 = next((a for a in accents if a != accent), accent)
    cover = (s.get("dk2") or _mix(accent, "000000", 0.45), accent)
    return {"name": "Your template", "bg": bg, "surface": _mix(bg, s.get("lt2") or _mix(bg, text, 0.06), 0.6),
            "line": _mix(bg, text, 0.14), "text": text, "muted": _mix(text, bg, 0.42), "title": title,
            "accent": accent, "accent2": accent2, "on_accent": "FFFFFF" if _lum(accent) < 0.45 else "111111",
            "cover": cover, "cover_text": "FFFFFF", "cover_muted": _mix("FFFFFF", cover[1], 0.25), "dark": dark,
            "chart": (accents + [s.get("dk2") or text, _mix(text, bg, 0.5)])[:8], "template": True}


# ---------------------------------------------------------------- slides and layouts

def _drop_slides(prs) -> None:
    ids = prs.slides._sldIdLst
    for sld in list(ids):
        prs.part.drop_rel(sld.rId)
        ids.remove(sld)


def _scale_masters(prs, fx: float, fy: float) -> None:
    """Moves and resizes every shape on the masters and layouts by fx, fy (backgrounds stretch by themselves)."""
    for master in prs.slide_masters:
        for holder in [master] + list(master.slide_layouts):
            for shape in holder.shapes:
                try:
                    if shape.left is not None:
                        shape.left, shape.top = int(shape.left * fx), int(shape.top * fy)
                        shape.width, shape.height = int(shape.width * fx), int(shape.height * fy)
                except Exception:
                    pass                                    # a shape without a position of its own keeps it


def _placeholder_count(layout) -> int:
    return sum(1 for _ in layout.placeholders)


def _layouts(prs):
    """(title layout, blank layout) of the first master."""
    layouts = list(prs.slide_masters[0].slide_layouts)
    by_name = lambda *words: next((l for l in layouts if any(w in (l.name or "").lower() for w in words)), None)
    title = by_name("title slide", "title") or layouts[0]
    blank = by_name("blank") or min(layouts, key=_placeholder_count)
    return title, blank


def open_for_build(data: bytes):
    """(presentation with no slides at VIRA's size, theme, title layout, blank layout)."""
    prs = _open(data)
    if prs.slide_width != W_EMU or prs.slide_height != H_EMU:
        _scale_masters(prs, W_EMU / (prs.slide_width or W_EMU), H_EMU / (prs.slide_height or H_EMU))
        prs.slide_width, prs.slide_height = W_EMU, H_EMU
    _drop_slides(prs)
    title, blank = _layouts(prs)
    theme = theme_from(prs)
    band = _footer_band(prs, blank)
    if band and _contrast(band, theme["muted"]) < 3:            # the template has a coloured bar where the footer goes
        theme["foot"] = "FFFFFF" if _contrast(band, "FFFFFF") >= _contrast(band, "111111") else "111111"
    return prs, theme, title, blank


def _footer_band(prs, blank, foot_top=0.95):
    """The fill colour of a wide solid shape on the master or blank layout behind the footer line, or None."""
    h, w = prs.slide_height, prs.slide_width
    for holder in (prs.slide_masters[0], blank):
        for shape in holder.shapes:
            try:
                if shape.is_placeholder or shape.width < w * 0.5:
                    continue
                if shape.top <= h * foot_top <= shape.top + shape.height and shape.fill.type == 1:
                    return str(shape.fill.fore_color.rgb)
            except Exception:
                continue                                    # theme colours or odd shapes: not worth guessing
    return None


def clear_placeholders(slide, keep=()) -> None:
    """Removes the slide's empty placeholders, except the idx values in keep."""
    for ph in list(slide.placeholders):
        if ph.placeholder_format.idx in keep:
            continue
        ph._element.getparent().remove(ph._element)


def title_slide(prs, layout, title: str, subtitle: str = ""):
    """(slide, filled): a slide from the template's title layout with title and subtitle in its placeholders. filled is
    False when the layout has no title placeholder (the caller then draws on the slide itself)."""
    slide = prs.slides.add_slide(layout)
    phs = {ph.placeholder_format.idx: ph for ph in slide.placeholders}
    title_ph = phs.get(0) or next((p for p in slide.placeholders if "title" in str(p.placeholder_format.type).lower()), None)
    if title_ph is None:
        clear_placeholders(slide)
        return slide, False
    title_ph.text = title
    sub = phs.get(1) or next((p for i, p in phs.items() if p is not title_ph and p.has_text_frame), None)
    keep = {title_ph.placeholder_format.idx}
    if sub is not None and subtitle:
        sub.text = subtitle
        keep.add(sub.placeholder_format.idx)
    clear_placeholders(slide, keep)
    return slide, True
