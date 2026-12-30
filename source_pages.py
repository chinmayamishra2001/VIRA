"""Page numbers for Knowledge Search sources: on which page(s) of a cited document the answer's information is.

Why here: the search index has no page numbers. Its "_pages_N" pieces are 2,000-character chunks made by the indexer's
SplitSkill, not the document's pages. So after the answer is written, VIRA opens each cited PDF, PowerPoint or Word file
(the same file the person was already allowed to find) and looks for the page whose words best match what the answer
took from it: its figures first, then its less common words. Pages that hold only common words are never chosen.

- PDF: each page's text (PyMuPDF; pypdf when that fails).
- PowerPoint: each slide's text, shown as "slide N".
- Word: Word saves where its pages broke the last time the file was opened (lastRenderedPageBreak) plus manual page
  breaks; files without those have no reliable pages and get none.
- Excel and other files: no pages.

Each file is read once per version (kept in memory, newest 60). A source gets no page when its file can't be opened
in time (PAGES_SECONDS for the whole answer) or no page matches clearly: the answer is never held up for long.
"""
import asyncio
import base64
import io
import math
import re
import time
from collections import OrderedDict

import aiohttp

from net_tls import tls_context

GRAPH = "https://graph.microsoft.com/v1.0"
PAGES_SECONDS = 12            # at most this long for all cited files of one answer
MAX_BYTES = 40 * 1024 * 1024  # larger files are not opened
MAX_PAGES_SHOWN = 3
CACHE_SIZE = 60
KINDS = {".pdf": "page", ".pptx": "slide", ".docx": "page"}

_cache = OrderedDict()        # (url, modified) -> list of page texts (None: no pages for this file)
_STOP = {
    "about", "above", "after", "again", "against", "along", "also", "among", "another", "because", "before", "being", "below",
    "between", "could", "document", "documents", "during", "each", "every", "following", "further", "having", "information",
    "other", "please", "provide", "provided", "should", "since", "their", "there", "these", "those", "through", "under",
    "until", "where", "which", "while", "within", "without", "would", "according", "includes", "including", "based",
}


def _ext(source) -> str:
    for text in (str(source.get("title") or ""), str(source.get("url") or "").split("?")[0]):
        for ext in KINDS:
            if text.lower().endswith(ext):
                return ext
    return ""


# ---------------------------------------------------------------- reading pages

def _pdf_pages(data):
    try:
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return [page.get_text() or "" for page in doc]
    except Exception:
        from pypdf import PdfReader
        return [(p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages]


def _pptx_pages(data):
    from pptx import Presentation
    slides = []
    for slide in Presentation(io.BytesIO(data)).slides:
        parts = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                parts.append(shape.text_frame.text)
            if getattr(shape, "has_table", False) and shape.has_table:
                parts += [cell.text for row in shape.table.rows for cell in row.cells]
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            parts.append(slide.notes_slide.notes_text_frame.text)
        slides.append("\n".join(parts))
    return slides


def _docx_pages(data):
    """Pages as Word last laid them out; None when the file holds no page breaks at all."""
    import zipfile
    import defusedxml.ElementTree as SafeET   # uploaded files: no entity tricks or external references
    W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = SafeET.fromstring(z.read("word/document.xml"))
    pages, current, breaks = [], [], 0
    for el in root.iter():
        if el.tag == W + "lastRenderedPageBreak" or (el.tag == W + "br" and el.get(W + "type") == "page"):
            pages.append("".join(current)); current = []; breaks += 1
        elif el.tag == W + "t" and el.text:
            current.append(el.text)
        elif el.tag == W + "p":
            current.append("\n")
        elif el.tag == W + "tab":
            current.append(" ")
    pages.append("".join(current))
    return pages if breaks else None


def _pages(ext, data):
    return {".pdf": _pdf_pages, ".pptx": _pptx_pages, ".docx": _docx_pages}[ext](data)


async def _download(session, token, url):
    share = "u!" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
    async with session.get(f"{GRAPH}/shares/{share}/driveItem/content", headers={"Authorization": f"Bearer {token}"}) as resp:
        if resp.status != 200:
            raise ValueError(f"Graph HTTP {resp.status}")
        if int(resp.headers.get("Content-Length") or 0) > MAX_BYTES:
            raise ValueError("file too large")
        data = bytearray()
        async for chunk in resp.content.iter_chunked(1 << 16):        # the whole file, stopping at MAX_BYTES
            data += chunk
            if len(data) > MAX_BYTES:
                raise ValueError("file too large")
        return bytes(data)


async def _file_pages(session, token, source):
    key = (source["url"], source.get("modified") or "")
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    data = await _download(session, token, source["url"])
    pages = await asyncio.to_thread(_pages, _ext(source), data)
    _cache[key] = pages
    while len(_cache) > CACHE_SIZE:
        _cache.popitem(last=False)
    return pages


# ---------------------------------------------------------------- matching the answer to pages

def _norm(text):
    return re.sub(r"(?<=\d),(?=\d)", "", (text or "").lower())


def _terms(text):
    """(figures, words) worth matching: figures such as 1,250 or 2026-03-04, and words of 5+ letters."""
    text = _norm(text)
    figures = {t.strip(".-/:") for t in re.findall(r"\d[\d./:-]*", text)}
    figures = {t for t in figures if len(re.sub(r"\D", "", t)) >= 2}
    words = {w for w in re.findall(r"[a-z][a-z-]{4,}", text) if w not in _STOP}
    return figures, words


_MARK = re.compile(r"(\[[^\]\n]*\bS\d+\b[^\]\n]*\])")


def _claims(reply, sid):
    """The parts of the answer that cite this source: the text before each [S1] back to the previous citation on that line
    (a sentence with "e.g." or "3.5" stays whole). The whole answer when it cites none."""
    parts = []
    for line in (reply or "").splitlines():
        before = ""
        for piece in _MARK.split(line):
            if _MARK.fullmatch(piece):
                if re.search(rf"\b{sid}\b", piece):
                    parts.append(before if len(before.split()) >= 4 else line)
                before = ""
            else:
                before += piece
    return "\n".join(parts) or reply or ""


def _flat(text):
    return " ".join(re.findall(r"[a-z0-9]+", _norm(text)))


def _score(text, figures, words):
    t = _norm(text)
    return 3 * sum(1 for f in figures if f in t) + sum(1 for w in words if w in t)


def _by_phrases(texts, claim, passage):
    """Pages holding the passage lines the answer used, found word for word (runs of 5 words)."""
    figures, words = _terms(claim)
    lines = [l for l in re.split(r"\n+|(?<=[.;:!?])\s+", passage) if len(l.split()) >= 5]
    scored = sorted(((_score(l, figures, words), l) for l in lines), key=lambda x: -x[0])
    if not scored or scored[0][0] < 2:
        return []
    used = [(sc, l) for sc, l in scored if sc >= max(2, scored[0][0] * 0.7)][:6]   # the lines the answer used most
    flat = [_flat(t) for t in texts]
    hits, found = [0.0] * len(texts), [0] * len(texts)
    for sc, line in used:
        tokens = _flat(line).split()
        runs = {" ".join(tokens[i:i + 5]) for i in range(max(1, len(tokens) - 4))}
        for i, page in enumerate(flat):
            n = sum(1 for r in runs if r in page)
            hits[i] += sc * n / len(runs)              # a closer line counts for more
            found[i] += n
    best = max(hits)
    if best <= 0 or max(found) < 2:
        return []
    return [i for i, h in enumerate(hits) if h >= best * 0.5 and found[i] >= 2]


def _by_words(texts, claim, passage):
    """Pages with the most of the claim's less common figures and words (when the passage lines can't be found)."""
    figures, words = _terms(claim)
    if passage:                                       # keep what this source said, not words from other sources
        p_fig, p_words = _terms(passage)
        figures, words = (figures & p_fig) or figures, (words & p_words) or words
    n = len(texts)
    scores = [0.0] * n
    for weight, terms in ((3.0, figures), (1.0, words)):
        for t in terms:
            hits = [i for i, text in enumerate(texts) if t in text]
            if not hits or len(hits) > max(2, n // 2):          # on most pages: says nothing about where
                continue
            w = weight * math.log(1 + n / len(hits))
            for i in hits:
                scores[i] += w
    best = max(scores)
    if best < 3:
        return []
    return [i for i, sc in enumerate(scores) if sc >= best * 0.8]


def best_pages(pages, claim, passage=""):
    """1-based numbers of the page(s) that hold what the answer took from this file (at most MAX_PAGES_SHOWN), or []."""
    if not pages:
        return []
    texts = [_norm(p) for p in pages]
    picked = (_by_phrases(texts, claim, passage) if passage else []) or _by_words(texts, claim, passage)
    if len(picked) > MAX_PAGES_SHOWN:                 # spread over many pages: no clear place to point to
        return []
    return [i + 1 for i in sorted(picked)]


async def add_pages(reply, sources) -> None:
    """Sets source["pages"] and source["page_kind"] on the cited PDF, PowerPoint and Word sources it can place."""
    cited = set(re.findall(r"S\d+", " ".join(re.findall(r"\[((?:\s*S\d+\s*,?)+)\]", reply or ""))))
    wanted = [s for s in sources if s.get("url") and _ext(s) and (not cited or s["id"] in cited)]
    if not wanted:
        return
    started = time.time()
    try:
        from clients import get_graph_token
        token = await get_graph_token()
        if not token:
            return
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                         timeout=aiohttp.ClientTimeout(total=PAGES_SECONDS)) as session:
            async def one(s):
                try:
                    pages = await _file_pages(session, token, s)
                    found = await asyncio.to_thread(best_pages, pages, _claims(reply, s["id"]), str(s.get("match_text") or ""))
                    if found:
                        s["pages"], s["page_kind"] = found, KINDS[_ext(s)]
                except Exception as ex:
                    print(f"[Source pages] {s.get('title')}: no page number ({type(ex).__name__}: {ex})")
            await asyncio.wait_for(asyncio.gather(*(one(s) for s in wanted)), PAGES_SECONDS)
    except asyncio.TimeoutError:
        print(f"[Source pages] Stopped after {PAGES_SECONDS}s; sources shown without the pages not found yet")
    except Exception as ex:
        print(f"[Source pages] Skipped: {type(ex).__name__}: {ex}")
    finally:
        found = sum(1 for s in wanted if s.get("pages"))
        print(f"[Source pages] {found} of {len(wanted)} cited file(s) placed on a page in {time.time() - started:.1f}s")


def page_text(source) -> str:
    """'page 4', 'pages 4 and 7', 'slides 2, 3 and 9', or ''."""
    pages = source.get("pages") or []
    if not pages:
        return ""
    kind = source.get("page_kind") or "page"
    nums = [str(p) for p in pages]
    listed = nums[0] if len(nums) == 1 else ", ".join(nums[:-1]) + " and " + nums[-1]
    return f"{kind}{'s' if len(nums) > 1 else ''} {listed}"
