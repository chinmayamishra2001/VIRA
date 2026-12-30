import asyncio
import io
import json
import os
import re
import zipfile

from lxml import etree

import ppt_module as pm

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
CONTAINERS = {f"{{{W}}}p", f"{{{A}}}p", f"{{{S}}}si", f"{{{S}}}is"}
TEXT_TAGS = {f"{{{W}}}t", f"{{{A}}}t", f"{{{S}}}t"}
SKIP_PARENTS = {f"{{{S}}}rPh"}
OFFICE_PARTS = {
    "docx": re.compile(r"^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$|^word/(charts/chart|diagrams/data)\d*\.xml$"),
    "pptx": re.compile(r"^ppt/(slides/slide|notesSlides/notesSlide|charts/chart|diagrams/data)\d*\.xml$"),
    "xlsx": re.compile(r"^xl/(sharedStrings|worksheets/sheet\d+|charts/chart\d+|drawings/drawing\d+)\.xml$"),
}
SUPPORTED = (".docx", ".pptx", ".xlsx", ".pdf")
LETTERS = re.compile(r"[^\W\d_]")
TAG_RE = re.compile(r"<(\d+)>(.*?)</\1>", re.S)
ANY_TAG = re.compile(r"</?\d+>")
BATCH_ITEMS = 60
BATCH_CHARS = 9000
PARALLEL = 4
MAX_UNITS = 20000
PDF_MAX_PAGES = 300
SCAN_LETTERS = 20
RTL_TARGET = {"Arabic", "Hebrew", "Persian", "Urdu", "Pashto", "Sindhi", "Kurdish", "Yiddish", "Dhivehi"}
SHAPED_SCRIPT = re.compile("[\u0590-\u08FF\u0900-\u0DFF\u0E00-\u0E7F\u1000-\u109F\u1780-\u17FF]")
CJK_SCRIPT = re.compile("[\u3040-\u30FF\u3400-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF]")
HANGUL = re.compile("[\uAC00-\uD7AF\u1100-\u11FF]")
ETHIOPIC = re.compile("[\u1200-\u139F]")
FONT_DIRS = [os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts"), "/usr/share/fonts/truetype/dejavu",
             "/usr/share/fonts/truetype/msttcorefonts"]
FONT_FILES = {
    "latin": (["arial.ttf", "DejaVuSans.ttf", "Arial.ttf"], ["arialbd.ttf", "DejaVuSans-Bold.ttf", "Arial_Bold.ttf"]),
    "cjk": (["msyh.ttc", "simsun.ttc", "msgothic.ttc"], ["msyhbd.ttc", "msyh.ttc", "simsun.ttc"]),
    "hangul": (["malgun.ttf"], ["malgunbd.ttf", "malgun.ttf"]),
    "ethiopic": (["ebrima.ttf", "nyala.ttf"], ["ebrimabd.ttf", "ebrima.ttf"]),
}

UNITS_PROMPT = """Translate each item in "items" into {language}. Return ONE JSON object {{"items": ["<translation>", ...]}} with
exactly the same number of items in the same order.
- Some items contain numbered tags such as <0>...</0><1>...</1>. They mark formatting. Keep every tag exactly once and in the
  same order, translate the text inside each tag, and write nothing outside the tags.
- Translate meaning fully and naturally; never add, drop, summarise or explain anything.
- Keep exactly as written: numbers and their digits, dates, codes, IDs, part numbers, model numbers, units, e-mail addresses,
  file names, and names of products, systems, people, companies and places.
- If an item shows the same text in two languages side by side (a bilingual label), return only the {language} version,
  once.
- If an item is already in {language}, return it unchanged."""

SCAN_PROMPT = """This is one scanned page (or part of one). Find every piece of readable text on it, including headings, table cells,
handwriting, labels on drawings and footers, and translate it into {language}.
Return ONE JSON object: {{"blocks": [{{"box": [ymin, xmin, ymax, xmax], "text": "<original text>",
"translation": "<translation in {language}>", "lines": <number of text lines in the original block>, "bold": true|false,
"color": "#RRGGBB", "unclear": true|false}}]}}
- box is the tight box around that text, as integers from 0 to 1000: ymin and ymax relative to the image height,
  xmin and xmax relative to the image width. Order is always [ymin, xmin, ymax, xmax].
- One block per table cell or per paragraph: put all lines of the same cell or paragraph in one block. Never merge
  separate cells, columns or rows.
- If a block already shows the same text in {language} next to the other language (a bilingual label such as
  "<foreign words> Cylinder Head"), the translation is only the {language} part.
- Read handwriting and blurred text carefully, letter by letter, including names, dates, numbers and codes, and write them
  clearly. Copy numbers, dates, codes, IDs, part numbers and units exactly as written; never correct or complete them.
  Write people's names in Latin letters (for example pinyin for Chinese names).
- If some characters cannot be read, write "[?]" for them and set "unclear": true. Never guess.
- When a printed label is followed by a handwritten value (a form field such as "Time: <handwritten date>"), make one
  block that covers both, and the translation must contain the translated label and the value.
- Every cell that contains handwriting or text must get a block, even when it is hard to read.
- If a block is already only in {language} or has no words (only numbers or codes), copy it unchanged into translation."""


class LayoutError(ValueError):
    pass


def _strip_tags(text):
    return ANY_TAG.sub("", text or "")


def _respace(original, translated):
    lead = original[:len(original) - len(original.lstrip())]
    trail = original[len(original.rstrip()):]
    return lead + translated.strip() + trail


async def translate_strings(items, language, gemini_key):
    import translate_module as tm
    unique = list(dict.fromkeys(i for i in items if LETTERS.search(_strip_tags(i))))
    done, kept = {}, 0
    batches, current, size = [], [], 0
    for item in unique:
        if current and (len(current) >= BATCH_ITEMS or size + len(item) > BATCH_CHARS):
            batches.append(current)
            current, size = [], 0
        current.append(item)
        size += len(item)
    if current:
        batches.append(current)
    gate = asyncio.Semaphore(PARALLEL)

    async def one(batch):
        nonlocal kept
        payload = json.dumps({"items": batch}, ensure_ascii=False)
        result = []
        for attempt in range(2):
            async with gate:
                raw = await pm._gemini([{"text": UNITS_PROMPT.format(language=language)}, {"text": payload}], gemini_key,
                                       json_out=True)
            try:
                result = tm._parse(raw).get("items") or []
            except Exception:
                result = []
            if len(result) == len(batch):
                break
        if len(result) != len(batch):
            kept += len(batch)
            return
        for original, translated in zip(batch, result):
            translated = str(translated or "").translate(tm.LOCAL_DIGITS)
            if translated.strip() and tm._same_numbers(_strip_tags(original), _strip_tags(translated)):
                done[original] = translated
            else:
                kept += 1

    await asyncio.gather(*(one(b) for b in batches))
    return done, kept


def _units(root):
    units = []
    for container in root.iter(*CONTAINERS):
        nodes = []
        for node in container.iter(*TEXT_TAGS):
            parent, skip = node.getparent(), False
            while parent is not None and parent is not container:
                if parent.tag in CONTAINERS:
                    skip = True
                    break
                if parent.tag in SKIP_PARENTS:
                    skip = True
                parent = parent.getparent()
            if not skip:
                nodes.append(node)
        if nodes and LETTERS.search("".join(n.text or "" for n in nodes)):
            units.append((container, nodes))
    return units


def _unit_text(nodes):
    filled = [i for i, n in enumerate(nodes) if n.text]
    if len(filled) == 1:
        return nodes[filled[0]].text, filled
    return "".join(f"<{k}>{nodes[i].text}</{k}>" for k, i in enumerate(filled)), filled


def _apply(nodes, filled, translated):
    if len(filled) == 1:
        node = nodes[filled[0]]
        node.text = _respace(node.text, translated)
        _keep_spaces(node)
        return
    pieces = TAG_RE.findall(translated)
    if [int(k) for k, _ in pieces] == list(range(len(filled))):
        for (_, text), i in zip(pieces, filled):
            original = nodes[i].text
            nodes[i].text = _respace(original, text) if text.strip() else (original if not original.strip() else text)
            _keep_spaces(nodes[i])
        return
    plain = _strip_tags(translated).strip()
    first = nodes[filled[0]]
    first.text = _respace(first.text, plain)
    _keep_spaces(first)
    for i in filled[1:]:
        nodes[i].text = ""


def _keep_spaces(node):
    if node.tag == f"{{{W}}}t" or node.tag == f"{{{S}}}t":
        node.set(XML_SPACE, "preserve")


def _set_rtl(container):
    if container.tag != f"{{{A}}}p":
        return
    ppr = container.find(f"{{{A}}}pPr")
    if ppr is None:
        ppr = etree.Element(f"{{{A}}}pPr")
        container.insert(0, ppr)
    ppr.set("rtl", "1")
    if ppr.get("algn") in (None, "l"):
        ppr.set("algn", "r")


async def translate_office(data, ext, language, gemini_key):
    pattern = OFFICE_PARTS[ext]
    source = zipfile.ZipFile(io.BytesIO(data))
    trees, work = {}, []
    for info in source.infolist():
        if pattern.match(info.filename):
            root = etree.fromstring(source.read(info.filename), parser=etree.XMLParser(huge_tree=True, remove_blank_text=False))
            trees[info.filename] = root
            for container, nodes in _units(root):
                text, filled = _unit_text(nodes)
                work.append((container, nodes, filled, text))
    if not work:
        raise LayoutError("No text to translate")
    if len(work) > MAX_UNITS:
        raise LayoutError(f"The file has more than {MAX_UNITS} text blocks")
    done, kept = await translate_strings([w[3] for w in work], language, gemini_key)
    changed = 0
    for container, nodes, filled, text in work:
        if text in done and done[text] != text:
            _apply(nodes, filled, done[text])
            if language in RTL_TARGET:
                _set_rtl(container)
            changed += 1
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            if info.filename in trees:
                body = etree.tostring(trees[info.filename], xml_declaration=True, encoding="UTF-8", standalone=True)
            else:
                body = source.read(info.filename)
            target.writestr(info, body)
    return out.getvalue(), {"blocks": len(work), "translated": changed, "kept": kept}


def _find_font(kind, bold):
    for name in FONT_FILES[kind][1 if bold else 0]:
        for folder in FONT_DIRS:
            path = os.path.join(folder, name)
            if os.path.exists(path):
                return path
    return None


_registered = {}


def _font(text, bold):
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    kind = "cjk" if CJK_SCRIPT.search(text) else "hangul" if HANGUL.search(text) else "ethiopic" if ETHIOPIC.search(text) else "latin"
    key = (kind, bool(bold))
    if key not in _registered:
        path = _find_font(kind, bold) or _find_font(kind, False)
        if not path:
            _registered[key] = "Helvetica-Bold" if bold else "Helvetica"
        else:
            name = f"VIRA-{kind}-{'b' if bold else 'r'}"
            pdfmetrics.registerFont(TTFont(name, path, subfontIndex=0) if path.lower().endswith(".ttc") else TTFont(name, path))
            _registered[key] = name
    return _registered[key]


def _wrap(text, font, size, width):
    lines = _wrap_line(" ".join(str(text).split()), font, size, width)
    return [line for line in lines if line] or [""]


def _wrap_line(text, font, size, width):
    from reportlab.pdfbase.pdfmetrics import stringWidth
    words = re.findall(r"\S+\s*", text) if " " in text.strip() else list(text)
    lines, line = [], ""
    for word in words:
        trial = line + word
        if line and stringWidth(trial.rstrip(), font, size) > width:
            lines.append(line.rstrip())
            line = word.lstrip()
            while stringWidth(line.rstrip(), font, size) > width and len(line) > 1:
                cut = len(line) - 1
                while cut > 1 and stringWidth(line[:cut], font, size) > width:
                    cut -= 1
                lines.append(line[:cut])
                line = line[cut:]
        else:
            line = trial
    if line.strip():
        lines.append(line.rstrip())
    return lines


def _fit(text, font, start, width, height, pitch=1.18):
    size = max(start, 4.0)
    while size > 4.0:
        lines = _wrap(text, font, size, width)
        if len(lines) * size * pitch <= height + size * 0.1:
            return size, lines
        size -= 0.25
    return 4.0, _wrap(text, font, 4.0, width)


def _color(value, fallback=(0, 0, 0)):
    try:
        if isinstance(value, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", value.strip()):
            v = value.strip().lstrip("#")
            return tuple(int(v[i:i + 2], 16) / 255 for i in (0, 2, 4))
        if isinstance(value, (list, tuple)):
            if len(value) == 1:
                return (float(value[0]),) * 3
            if len(value) == 3:
                return tuple(float(x) for x in value)
            if len(value) == 4:
                c, m, y, k = (float(x) for x in value)
                return ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    except Exception:
        pass
    return fallback


def _text_blocks(page):
    page_width, page_height = float(page.width), float(page.height)
    lines = page.extract_text_lines(return_chars=True, strip=True)
    rows = []
    for line in lines:
        chars = [c for c in line["chars"] if c.get("text")]
        if not chars:
            continue
        groups, group = [], [chars[0]]
        for prev, char in zip(chars, chars[1:]):
            gap = char["x0"] - prev["x1"]
            if gap > max(prev.get("size", 10), 6) * 1.6 or abs(char.get("size", 0) - prev.get("size", 0)) > 1.5:
                groups.append(group)
                group = [char]
            else:
                group.append(char)
        groups.append(group)
        rows.append(groups)
    items = []
    for groups in rows:
        row_items = []
        for group in groups:
            text = ""
            for prev, char in zip([None] + group[:-1], group):
                if prev is not None and char["x0"] - prev["x1"] > char.get("size", 10) * 0.18 and not text.endswith(" "):
                    text += " "
                text += char["text"]
            if not text.strip():
                continue
            sizes = sorted(c.get("size", 10) for c in group)
            row_items.append({"x0": min(c["x0"] for c in group), "x1": max(c["x1"] for c in group),
                              "top": min(c["top"] for c in group), "bottom": max(c["bottom"] for c in group),
                              "size": sizes[len(sizes) // 2], "bold": "bold" in str(group[0].get("fontname", "")).lower(),
                              "color": _color(group[0].get("non_stroking_color")), "text": text.strip(),
                              "alone": len(groups) == 1})
        row_items.sort(key=lambda b: b["x0"])
        for item, following in zip(row_items, row_items[1:] + [None]):
            item["room"] = (following["x0"] - 5 if following else page_width - 18) - item["x0"]
        items += row_items
    items.sort(key=lambda b: (round(b["top"]), b["x0"]))
    blocks = []
    for item in items:
        for block in reversed(blocks[-6:]):
            last = block["lines"][-1]
            if (item["alone"] and block["alone"] and abs(item["x0"] - block["x0"]) <= max(2.5, item["size"] * 0.3)
                    and abs(item["size"] - block["size"]) <= 0.6 and 0 <= item["top"] - last["bottom"] <= item["size"] * 0.7
                    and item["bold"] == block["bold"] and not re.match(r"^([•\-–*]|\d+[.)])\s", item["text"])):
                block["lines"].append(item)
                block["x1"] = max(block["x1"], item["x1"])
                block["bottom"] = item["bottom"]
                block["room"] = min(block["room"], item["room"])
                break
        else:
            blocks.append(dict(item, lines=[item]))
    for block in blocks:
        block["text"] = " ".join(line["text"] for line in block["lines"])
        tops = [line["top"] for line in block["lines"]]
        block["pitch"] = (tops[-1] - tops[0]) / (len(tops) - 1) if len(tops) > 1 else block["size"] * 1.18
        if len(block["lines"]) > 1:
            block["width"] = min((block["x1"] - block["x0"]) * 1.04 + 2, block["room"])
        else:
            block["width"] = max(block["room"], block["x1"] - block["x0"] + 2)
        below = [b["top"] for b in blocks if b is not block and b["top"] > block["bottom"] - 1
                 and b["x0"] < block["x0"] + block["width"] and b["x1"] > block["x0"]]
        limit = (min(below) if below else page_height - 24) - block["top"] - 2
        own = block["bottom"] - block["top"] + block["size"] * 0.15
        block["space"] = max(own, min(limit, own * 2.5))
    return blocks


def _strip_text_ops(page, reader):
    from pypdf.generic import ContentStream, NameObject
    contents = page.get_contents()
    if contents is None:
        return
    stream = ContentStream(contents, reader)
    stream.operations = [(ops, op) for ops, op in stream.operations if op not in (b"Tj", b"TJ", b"'", b'"')]
    page.replace_contents(stream)
    resources = page.get("/Resources")
    xobjects = resources.get_object().get("/XObject") if resources is not None else None
    if xobjects is None:
        return
    for key in list(xobjects.get_object().keys()):
        xobject = xobjects.get_object()[key].get_object()
        if xobject.get("/Subtype") == "/Form":
            try:
                form = ContentStream(xobject, reader)
                form.operations = [(ops, op) for ops, op in form.operations if op not in (b"Tj", b"TJ", b"'", b'"')]
                xobject.set_data(form.get_data())
            except Exception as ex:
                print(f"[TRANSLATE] Form text left in place: {type(ex).__name__}: {ex}")


def _render_pages(data, indexes, longest=2000):
    import pypdfium2 as pdfium
    document = pdfium.PdfDocument(data)
    pictures = {}
    try:
        for index in indexes:
            page = document[index]
            width, height = page.get_size()
            scale = longest / max(width, height, 1)
            pictures[index] = page.render(scale=scale).to_pil().convert("RGB")
    finally:
        document.close()
    return pictures


def _background(picture, box):
    from collections import Counter
    w, h = picture.size
    x0, y0, x1, y1 = (max(0, min(w - 1, int(v))) for v in (box[0] - 5, box[1] - 5, box[2] + 5, box[3] + 5))
    ring = []
    for strip in (picture.crop((x0, y0, x1 + 1, y0 + 4)), picture.crop((x0, y1 - 3, x1 + 1, y1 + 1)),
                  picture.crop((x0, y0, x0 + 4, y1 + 1)), picture.crop((x1 - 3, y0, x1 + 1, y1 + 1))):
        if strip.width and strip.height:
            ring += list(strip.getdata())
    if not ring:
        return (1, 1, 1)
    counts = Counter((r // 24, g // 24, b // 24) for r, g, b in ring)
    best = counts.most_common(1)[0][0]
    members = [c for c in ring if (c[0] // 24, c[1] // 24, c[2] // 24) == best]
    return tuple(sum(c[i] for c in members) / len(members) / 255 for i in range(3))


def _json_blocks(raw):
    text = (raw or "").strip()
    for candidate in (text, text[text.find("{"):text.rfind("}") + 1], "[" + text[text.find("{"):text.rfind("}") + 1] + "]"):
        try:
            value = json.loads(candidate)
        except Exception:
            continue
        if isinstance(value, dict):
            value = value.get("blocks")
        if isinstance(value, list):
            return [b for b in value if isinstance(b, dict)]
    return None


VERIFY_PROMPT = """Each image above is a small crop of a scanned page, labelled Image 1, Image 2 and so on. For each image, in
order, transcribe exactly the text you can see inside it, in its original language, including handwriting, numbers and
codes. Do not translate. Write [?] for characters you cannot read. Return ONE JSON object
{"texts": ["<text of Image 1>", "<text of Image 2>", ...]} with exactly one entry per image."""
VERIFY_BATCH = 25
SURE_MIN = 0.85


def _norm(text):
    return "".join(ch.lower() for ch in str(text or "") if ch.isalnum())


def _similar(a, b):
    import difflib
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def _crop(picture, box, pad=3):
    w, h = picture.size
    x0, y0, x1, y1 = box
    crop = picture.crop((max(0, int(x0 * w) - pad), max(0, int(y0 * h) - pad), min(w, int(x1 * w) + pad),
                         min(h, int(y1 * h) + pad)))
    if crop.height < 48:
        scale = 48 / max(crop.height, 1)
        crop = crop.resize((max(1, int(crop.width * scale)), 48))
    return crop


async def _read_crops(picture, boxes, gemini_key):
    import base64
    import translate_module as tm
    results = [None] * len(boxes)
    for start in range(0, len(boxes), VERIFY_BATCH):
        chunk = boxes[start:start + VERIFY_BATCH]
        parts = []
        for k, box in enumerate(chunk, 1):
            buffer = io.BytesIO()
            _crop(picture, box).save(buffer, "JPEG", quality=92)
            parts += [{"text": f"Image {k}:"},
                      {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buffer.getvalue()).decode()}}]
        parts.append({"text": VERIFY_PROMPT})
        for attempt in range(3):
            try:
                texts = tm._parse(await pm._gemini(parts, gemini_key, json_out=True)).get("texts") or []
            except Exception:
                texts = []
            if len(texts) == len(chunk):
                for k, value in enumerate(texts):
                    results[start + k] = str(value or "")
                break
    return results


async def _verify(picture, blocks, language, gemini_key):
    import translate_module as tm
    seen = await _read_crops(picture, [b["box"] for b in blocks], gemini_key)
    unread = [b for b, text in zip(blocks, seen) if text is None]
    readable = [(b, str(text).strip()) for b, text in zip(blocks, seen) if text and LETTERS.search(str(text))]
    done, _ = await translate_strings([text for _, text in readable], language, gemini_key)
    good, skipped = [], len(blocks) - len(readable) - len(unread)
    for block in unread:
        if block["text"] and _norm(block["text"]) != _norm(block["original"]):
            good.append(block)
        else:
            skipped += 1
    if unread:
        print(f"[TRANSLATE] {len(unread)} block(s) could not be re-checked, first reading kept")
    for block, text in readable:
        translated = done.get(text)
        if not translated:
            if block["text"] and _norm(block["text"]) != _norm(block["original"]) and _similar(text, block["original"]) >= 0.6:
                good.append(block)
                continue
            if _norm(text) and set(tm._digits(text)) == set(tm._digits(block["text"])) and _similar(text, block["original"]) >= SURE_MIN:
                translated = block["text"]
            else:
                skipped += 1
                continue
        translated = translated.strip()
        if set(tm._digits(text)) != set(tm._digits(translated)) or _norm(translated) == _norm(text):
            skipped += 1
            continue
        disagree = set(tm._digits(block["original"])) != set(tm._digits(text)) or _similar(text, block["original"]) < 0.6
        block["unclear"] = block["unclear"] or "[?]" in text or "[?]" in translated or disagree
        block["text"] = translated
        good.append(block)
    return good, skipped


def _accept(found, span=(0.0, 1.0), window=(0.0, 0.0, 1.0, 1.0)):
    import translate_module as tm
    blocks, kept = [], 0
    wx0, wy0, wx1, wy1 = window
    for block in found:
        try:
            ymin, xmin, ymax, xmax = (float(v) / 1000 for v in block["box"])
            original, translated = str(block.get("text") or ""), str(block.get("translation") or "").translate(tm.LOCAL_DIGITS)
        except Exception:
            continue
        top, bottom = block.get("_span", span)
        ymin, ymax = top + ymin * (bottom - top), top + ymax * (bottom - top)
        xmin, xmax = wx0 + xmin * (wx1 - wx0), wx0 + xmax * (wx1 - wx0)
        ymin, ymax = wy0 + ymin * (wy1 - wy0), wy0 + ymax * (wy1 - wy0)
        if not translated.strip() or translated.strip() == original.strip() or not LETTERS.search(original):
            continue
        if set(tm._digits(original)) != set(tm._digits(translated)):
            kept += 1
            continue
        if xmax > 1.02 or ymax > 1.02:
            continue
        xmin, ymin, xmax, ymax = (min(max(v, 0.0), 1.0) for v in (xmin, ymin, xmax, ymax))
        if xmax - xmin < 0.003 or ymax - ymin < 0.003:
            continue
        blocks.append({"box": (xmin, ymin, xmax, ymax), "text": translated.strip(), "original": original,
                       "lines": max(1, int(block.get("lines") or 1)), "bold": bool(block.get("bold")),
                       "color": _color(block.get("color")),
                       "unclear": bool(block.get("unclear")) or "[?]" in translated})
    blocks = [b for b in blocks if not any(_inside(b, other) for other in blocks if other is not b)]
    return blocks, kept


async def _ask_blocks(picture, language, gemini_key):
    import base64
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=90)
    for attempt in range(2):
        raw = await pm._gemini([{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buffer.getvalue()).decode()}},
                                {"text": SCAN_PROMPT.format(language=language)}], gemini_key, json_out=True)
        found = _json_blocks(raw)
        if found is not None:
            return found
    return None


async def _scan_page(picture, language, gemini_key):
    found = await _ask_blocks(picture, language, gemini_key)
    if found is None:
        w, h = picture.size
        cut, extra = h // 2, h // 40
        found = []
        for crop, top, bottom in ((picture.crop((0, 0, w, cut + extra)), 0.0, (cut + extra) / h),
                                  (picture.crop((0, cut - extra, w, h)), (cut - extra) / h, 1.0)):
            blocks = await _ask_blocks(crop, language, gemini_key)
            if blocks is None:
                raise ValueError("The scanned page could not be read")
            for block in blocks:
                block["_span"] = (top, bottom)
            found += blocks
    blocks, kept = _accept(found)
    good, skipped = await _verify(picture, blocks, language, gemini_key)
    unclear = sum(1 for b in good if b["unclear"])
    return good, kept, unclear, skipped


def _inside(block, other):
    x0, y0, x1, y1 = block["box"]
    a0, b0, a1, b1 = other["box"]
    area = max(1e-9, (x1 - x0) * (y1 - y0))
    overlap = max(0.0, min(x1, a1) - max(x0, a0)) * max(0.0, min(y1, b1) - max(y0, b0))
    return overlap / area > 0.85 and (a1 - a0) * (b1 - b0) > area


def _draw(canvas, text, bold, color, size, x0, top, width, height, page_height, pitch_ratio=1.18, cover=None, room=None):
    font = _font(text, bold)
    if cover is not None:
        canvas.setFillColorRGB(*cover)
        canvas.rect(x0 - 2, page_height - top - height - 2, width + 4, height + 4, stroke=0, fill=1)
    fitted, lines = _fit(text, font, size, width, height, pitch_ratio)
    if room and len(lines) > 1 and fitted < size * 0.9:
        from reportlab.pdfbase.pdfmetrics import stringWidth
        left, right = room
        needed = stringWidth(" ".join(str(text).split()), font, size)
        if needed <= right - left:
            middle = x0 + width / 2
            x0 = max(left, min(middle - needed / 2, right - needed))
            width, fitted, lines = needed + 1, size, [" ".join(str(text).split())]
    size = fitted
    canvas.setFillColorRGB(*color)
    canvas.setFont(font, size)
    y = page_height - top - size * 0.86
    for line in lines:
        canvas.drawString(x0, y, line)
        y -= size * pitch_ratio


def _runs(line, minimum):
    import numpy as np
    padded = np.concatenate(([0], line.astype(np.int8), [0]))
    edges = np.flatnonzero(np.diff(padded))
    starts, ends = edges[0::2], edges[1::2]
    keep = (ends - starts) >= minimum
    return list(zip(starts[keep], ends[keep]))


def _rules(picture):
    import numpy as np
    gray = np.asarray(picture.convert("L"))
    dark = gray < 150
    h, w = dark.shape
    found = []
    for kind, grid, length, size in (("h", dark, int(w * 0.12), h), ("v", dark.T, int(h * 0.04), w)):
        other = grid.shape[1]
        previous, group = None, []
        for index in range(grid.shape[0]):
            runs = _runs(grid[index], length)
            if runs and previous is not None and index == previous + 1:
                group.append((index, runs))
            else:
                if group:
                    found.append((kind, group))
                group = [(index, runs)] if runs else []
            previous = index if runs else None
        if group:
            found.append((kind, group))
    rules = []
    for kind, group in found:
        size, other = (h, w) if kind == "h" else (w, h)
        middle = (group[0][0] + group[-1][0]) / 2 / size
        thick = (group[-1][0] - group[0][0] + 1) / size
        if thick > 0.01:
            continue
        start = min(r[0] for _, runs in group for r in runs) / other
        end = max(r[1] for _, runs in group for r in runs) / other
        rules.append((kind, middle, start, end, thick))
    return rules


def _crosses(kind, at, start, end, box):
    x0, y0, x1, y1 = box
    margin = 0.01
    if kind == "h":
        return (abs(at - y0) <= margin or abs(at - y1) <= margin) and start < x1 and end > x0
    return (abs(at - x0) <= margin or abs(at - x1) <= margin) and start < y1 and end > y0


def _cell_of(dark, box):
    import numpy as np
    h, w = dark.shape
    x0, y0, x1, y1 = (int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h))
    if x1 - x0 < 8 or y1 - y0 < 4:
        return None
    span_x = dark[:, x0:x1]
    span_y = dark[y0:y1, :]

    def find(values, start, stop, step):
        for i in range(start, stop, step):
            if values[i] > 0.5:
                return i
        return None

    rows = span_x.mean(axis=1)
    cols = span_y.mean(axis=0)
    bottom = find(rows, y1, min(h, y1 + int(h * 0.2)), 1)
    top = find(rows, y0, max(-1, y0 - int(h * 0.08)), -1)
    right = find(cols, x1, min(w, x1 + int(w * 0.2)), 1)
    left = find(cols, x0, max(-1, x0 - int(w * 0.08)), -1)
    if bottom is None or top is None or (left is None and right is None):
        return None
    left = left if left is not None else x0 - 4
    right = right if right is not None else x1 + 4
    inset = 4
    cell = ((left + inset) / w, (top + inset) / h, (right - inset) / w, (bottom - inset) / h)
    if cell[2] - cell[0] <= 0 or cell[3] - cell[1] <= 0:
        return None
    area = (cell[2] - cell[0]) * (cell[3] - cell[1])
    own = (box[2] - box[0]) * (box[3] - box[1])
    if area > own * 8 or area > 0.25:
        return None
    return tuple(round(v, 4) for v in cell)


def _grid_cell(rules, box, size):
    w, h = size
    cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    slack = 0.006
    left = [at for kind, at, a, b, _ in rules if kind == "v" and a - slack <= cy <= b + slack and at <= cx]
    right = [at for kind, at, a, b, _ in rules if kind == "v" and a - slack <= cy <= b + slack and at >= cx]
    top = [at for kind, at, a, b, _ in rules if kind == "h" and a - slack <= cx <= b + slack and at <= cy]
    bottom = [at for kind, at, a, b, _ in rules if kind == "h" and a - slack <= cx <= b + slack and at >= cy]
    if not (left and right and top and bottom):
        return None
    x0, x1, y0, y1 = max(left), min(right), max(top), min(bottom)
    if x0 > box[0] + 0.02 or x1 < box[2] - 0.02 or y0 > box[1] + 0.02 or y1 < box[3] - 0.02:
        return None
    inset_x, inset_y = 5 / w, 4 / h
    cell = (x0 + inset_x, y0 + inset_y, x1 - inset_x, y1 - inset_y)
    if cell[2] <= cell[0] or cell[3] <= cell[1] or (cell[2] - cell[0]) * (cell[3] - cell[1]) > 0.25:
        return None
    return tuple(round(v, 4) for v in cell)


def _fit_cells(picture, blocks):
    import numpy as np
    gray = np.asarray(picture.convert("L"))
    dark = gray < 150
    rules = _rules(picture)
    grouped, order = {}, []
    for block in blocks:
        cell = _grid_cell(rules, block["box"], picture.size)
        key = cell or ("own", id(block))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(dict(block))
    merged = []
    for key in order:
        members = sorted(grouped[key], key=lambda b: (b["box"][1], b["box"][0]))
        first = dict(members[0])
        if key[0] != "own":
            boxes = [b["box"] for b in members]
            line = min((b["box"][3] - b["box"][1]) / max(b["lines"], 1) for b in members)
            first["box"] = key
            first["text"] = " ".join(b["text"] for b in members)
            first["unclear"] = any(b["unclear"] for b in members)
            first["lines"] = sum(b["lines"] for b in members)
            first["line_height"] = line
        merged.append(first)
    return merged


async def translate_pdf(data, language, gemini_key, progress=None):
    import pdfplumber
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas as rl_canvas
    reader = PdfReader(io.BytesIO(data))
    total = len(reader.pages)
    if total > PDF_MAX_PAGES:
        raise LayoutError(f"The PDF has {total} pages; I can keep the layout for up to {PDF_MAX_PAGES} pages at a time")
    pages = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for number, page in enumerate(pdf.pages):
            letters = len(LETTERS.findall(page.extract_text() or ""))
            blocks = _text_blocks(page) if letters >= SCAN_LETTERS else []
            pages.append({"width": float(page.width), "height": float(page.height), "blocks": blocks,
                          "scanned": letters < SCAN_LETTERS})
    texts = [b["text"] for p in pages for b in p["blocks"]]
    done, kept = await translate_strings(texts, language, gemini_key)
    for text in done.values():
        if SHAPED_SCRIPT.search(text):
            raise LayoutError("This language needs letter shaping that my PDF maker can't draw yet")
    gate = asyncio.Semaphore(PARALLEL)
    scanned = [i for i, p in enumerate(pages) if p["scanned"]]
    rendered = await asyncio.to_thread(_render_pages, data, scanned) if scanned else {}
    pictures, unreadable, unclear, skipped = {}, [], 0, 0

    async def scan(index, last_try=False):
        nonlocal kept, unclear, skipped
        try:
            async with gate:
                blocks, missed, doubtful, left = await _scan_page(rendered[index], language, gemini_key)
                skipped += left
        except Exception as ex:
            print(f"[TRANSLATE] Page {index + 1} not read{' (final try)' if last_try else ', will retry'}: "
                  f"{type(ex).__name__}: {ex}")
            if last_try:
                unreadable.append(index + 1)
            else:
                retry.append(index)
            return
        kept += missed
        unclear += doubtful
        for block in blocks:
            if SHAPED_SCRIPT.search(block["text"]):
                raise LayoutError("This language needs letter shaping that my PDF maker can't draw yet")
        pictures[index] = (rendered[index], blocks)

    finished = 0

    async def tracked(index):
        nonlocal finished
        await scan(index)
        finished += 1
        if progress and finished % 5 == 0 and finished < len(scanned):
            await progress(finished, len(scanned))

    retry = []
    await asyncio.gather(*(tracked(i) for i in scanned))
    for index in list(retry):
        await scan(index, last_try=True)
    if scanned and len(unreadable) == len(scanned) and not texts:
        raise ValueError("None of the scanned pages could be read")

    def build():
        writer = PdfWriter(clone_from=reader)
        changed = 0
        for index, info in enumerate(pages):
            page = writer.pages[index]
            if index not in pictures and not info["blocks"]:
                continue
            if page.get("/Rotate"):
                page.transfer_rotation_to_content()
            box = page.mediabox
            width, height = float(box.width), float(box.height)
            overlay = io.BytesIO()
            sheet = rl_canvas.Canvas(overlay, pagesize=(width, height))
            if info["blocks"]:
                _strip_text_ops(page, writer)
                for block in info["blocks"]:
                    text = done.get(block["text"], block["text"])
                    changed += text != block["text"]
                    lines = len(block["lines"])
                    _draw(sheet, text, block["bold"], block["color"], block["size"], block["x0"], block["top"],
                          block["width"], block["space"], info["height"],
                          (block["pitch"] / block["size"]) if lines > 1 else 1.18)
            else:
                picture, blocks = pictures[index]
                pw, ph = picture.size
                blocks = _fit_cells(picture, blocks)
                for block in blocks:
                    x0, y0, x1, y1 = block["box"]
                    cover = _background(picture, (x0 * pw, y0 * ph, x1 * pw, y1 * ph))
                    w, h = (x1 - x0) * width, (y1 - y0) * height
                    start = min((block.get("line_height") or (y1 - y0) / block["lines"]) * height * 0.8, 14.0)
                    label = block["text"] + (" (?)" if block["unclear"] and "[?]" not in block["text"] else "")
                    room = None
                    if block["lines"] == 1:
                        beside = [b["box"] for b in blocks if b is not block and b["box"][1] < y1 and b["box"][3] > y0]
                        left = max([b[2] for b in beside if b[2] <= x0 + 0.002] + [0.03]) * width + 3
                        right = min([b[0] for b in beside if b[0] >= x1 - 0.002] + [0.97]) * width - 3
                        room = (left, right)
                    _draw(sheet, label, block["bold"], block["color"], start, x0 * width, y0 * height, w, h, height, cover=cover,
                          room=room)
                    changed += 1
                covered = [b["box"] for b in blocks]
                sheet.setStrokeColorRGB(0.12, 0.12, 0.12)
                for kind, at, start_at, end_at, thick in _rules(picture):
                    if not any(_crosses(kind, at, start_at, end_at, area) for area in covered):
                        continue
                    sheet.setLineWidth(max(0.6, thick * height))
                    if kind == "h":
                        sheet.line(start_at * width, height - at * height, end_at * width, height - at * height)
                    else:
                        sheet.line(at * width, height - start_at * height, at * width, height - end_at * height)
            sheet.showPage()
            sheet.save()
            page.merge_translated_page(PdfReader(io.BytesIO(overlay.getvalue())).pages[0], float(box.left), float(box.bottom))
        out = io.BytesIO()
        writer.write(out)
        return out.getvalue(), changed

    content, changed = await asyncio.to_thread(build)
    return content, {"blocks": len(texts) + sum(len(b) for _, b in pictures.values()), "translated": changed, "kept": kept,
                     "pages": total, "scanned": len(scanned),
                     "unreadable": sorted(unreadable), "unclear": unclear,
                     "skipped": skipped}


async def translate_file(name, data, language, gemini_key, progress=None):
    ext = os.path.splitext(str(name).lower())[1].lstrip(".")
    if ext in OFFICE_PARTS:
        return await translate_office(data, ext, language, gemini_key)
    if ext == "pdf":
        return await translate_pdf(data, language, gemini_key, progress)
    raise LayoutError("Unsupported file type")
