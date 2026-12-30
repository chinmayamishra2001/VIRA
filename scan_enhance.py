"""Gentle clean-up of scanned PDF pages before the AI reads them, so it misreads less. Off unless SCAN_ENHANCE=true.

Nothing is made for anyone: the cleaned pages exist only in memory while the AI reads them, and are never saved or shown.
Each step runs only on pages that need it:
- turned upright when the text runs sideways or upside down (judged from how the lines and margins fall; no OCR);
- straightened when scanned at a slant (up to 6 degrees);
- lighting evened out (shadows, grey or yellowed paper);
- contrast lifted when the text is faint;
- enlarged to about 300 DPI when scanned at a low resolution.
Nothing harsher: pages are never forced to pure black and white, sharpened or de-speckled, because that wipes out faint
text, decimal points, handwriting and stamps. A page that needs none of it is left as it is (see pages()).
ppt_module.read_pdf_text uses it, and reads the original page instead when the cleaned one reads badly.
"""
import io
import os

import numpy as np
from PIL import Image, ImageFilter

TARGET_DPI = 300
LOW_DPI = 200                        # scanned below this: enlarged
MAX_SIDE = 3500                      # pixels on the long side, so a few pages fit in one request to the AI
JPEG_QUALITY = 88
MOST_SKEW = 6.0                      # degrees tried either way when straightening
LEAST_SKEW = 0.3                     # smaller slants are left alone
UNEVEN_LIGHT = 0.06                  # spread of the background brightness (0-1) above which lighting is evened out
GREY_PAPER = 215                     # background darker than this (0-255): evened out too
FAINT = 140                          # text-to-paper difference (0-255) below which contrast is lifted
SURE = 2.0                           # how much clearer one way must be before a page is turned
EDGE = 0.07                          # of each side left out when judging direction and slant (scanner borders, punched holes)


def enabled() -> bool:
    return os.getenv("SCAN_ENHANCE", "").strip().lower() in ("1", "true", "yes", "on")


def _ink(gray):
    """Where the dark marks are, on a small copy: True for ink."""
    small = gray[::2, ::2] if max(gray.shape) > 1600 else gray
    lo, hi = np.percentile(small[::2, ::2], 2), np.percentile(small[::2, ::2], 90)
    return small < lo + (hi - lo) * 0.5


def _line_score(ink):
    """How sharply the ink switches on and off from row to row: high when lines of text run left to right, low when they run
    up and down (then only the margins change it)."""
    rows = ink.mean(axis=1)
    return float((np.diff(rows) ** 2).mean())


def _small(ink, size):
    """A smaller copy of the ink map: averaged, so thin strokes stay as grey instead of vanishing."""
    img = Image.fromarray((ink * 255).astype(np.uint8))
    if max(img.size) > size:
        img = img.resize((max(1, img.width * size // max(img.size)), max(1, img.height * size // max(img.size))), Image.BOX)
    return img


def _level(img, around=0.0, span=MOST_SKEW, step=0.5) -> tuple:
    """(the turn that makes the lines sharpest, its score, the score without turning)."""
    score = lambda angle: _line_score(np.asarray(img.rotate(angle, resample=Image.BILINEAR, fillcolor=0), dtype=np.float32) / 255)
    tried = {0.0: score(0)}
    for k in range(-int(span / step), int(span / step) + 1):
        angle = round(around + k * step, 3)
        if angle not in tried:
            tried[angle] = score(angle)
    best = max(tried, key=tried.get)
    return best, tried[best], tried[0.0]


def _layout(gray) -> tuple:
    """(whether the text runs up and down the page, the turn in degrees that then makes its lines level; 0 when too small to
    matter). Both directions are tried with every slant: the text runs the way its lines come out much sharper."""
    h, w = gray.shape
    ink = _ink(gray[int(h * EDGE):int(h * (1 - EDGE)), int(w * EDGE):int(w * (1 - EDGE))])   # scanner borders left out
    if ink.mean() < 0.002:                                # nearly blank
        return False, 0.0
    across, down = _small(ink, 600), _small(np.rot90(ink, 1), 600)
    a_angle, a_score, _ = _level(across)
    d_angle, d_score, _ = _level(down)
    sideways = d_score > a_score * SURE
    big = _small(np.rot90(ink, 1) if sideways else ink, 900)
    best, score, flat = _level(big, d_angle if sideways else a_angle, 0.5, 0.125)
    if abs(best) < LEAST_SKEW or not flat or score < flat * 1.05:
        best = 0.0
    return sideways, best


def _upside_down(gray) -> bool:
    """Left-aligned text starts every line at the same place and ends it raggedly; upside down, the ragged edge is on the
    left. Justified or centred text gives no answer, and the page is left as it is."""
    ink = _ink(gray).copy()
    ink[:, ink.mean(axis=0) > 0.5] = False                # columns inked on most rows are borders or ruled lines, not text
    rows = [r for r in ink if r.sum() > 3]
    if len(rows) < 12:
        return False
    starts = np.array([np.argmax(r) for r in rows], dtype=float)
    ends = np.array([len(r) - np.argmax(r[::-1]) for r in rows], dtype=float)
    left, right = starts.std(), ends.std()
    return left > right * SURE and left > 0.03 * ink.shape[1]


def _background(gray):
    """The paper's brightness everywhere on the page, without the text (a blurred map)."""
    img = Image.fromarray(gray)
    small = img.resize((max(8, img.width // 16), max(8, img.height // 16)), Image.BILINEAR)
    small = small.filter(ImageFilter.MedianFilter(5)).filter(ImageFilter.GaussianBlur(1))   # median: bright edges don't spread
    return np.asarray(small.resize(img.size, Image.BILINEAR), dtype=np.float32)


def clean(gray: np.ndarray) -> tuple:
    """(the cleaned page as a grey image array, what was done). The light first, so shadows aren't taken for ink; then the
    direction and slant, found on the evened page."""
    done = []
    page = gray.astype(np.float32)
    paper = _background(gray)
    if paper.std() / 255 > UNEVEN_LIGHT or np.median(paper) < GREY_PAPER:
        page = np.clip(page / np.maximum(paper, 1) * 255, 0, 255)
        done.append("lighting evened")
    lo, hi = np.percentile(page[::4, ::4], 1), np.percentile(page[::4, ::4], 99)
    if hi - lo < FAINT and hi > lo:
        page = np.clip((page - lo) / (hi - lo) * 255, 0, 255)  # a straight stretch: no curve that could swallow faint marks
        done.append("contrast lifted")
    page = page.astype(np.uint8)
    sideways, slant = _layout(page)
    img, turned, moved = Image.fromarray(page), False, []
    if sideways:                                           # across, then level, then the right way up
        img, turned = img.rotate(90, expand=True), True     # PIL turns anticlockwise
    if slant:
        img = img.rotate(slant, resample=Image.BICUBIC, expand=True, fillcolor=255)
        moved.append(f"straightened {abs(slant):.1f}°")
    if _upside_down(np.asarray(img)):
        img, turned = img.rotate(180), True
    return np.asarray(img), (["turned upright"] if turned else []) + moved + done


def _scan_dpi(page) -> float:
    """The resolution of the biggest picture on the page, which on a scan is the page itself; 0 when there is none."""
    best = 0.0
    for info in page.get_images(full=True):
        width = info[2]
        if width and page.rect.width:
            best = max(best, width / (page.rect.width / 72))
    return best


def pages(data: bytes, numbers, plain=False) -> list:
    """For each page number (1-based): (number, JPEG of the cleaned page, what was done). A page that needs nothing has None
    for its JPEG, or with plain the page as it is, so that a few pages can go to the AI together as pictures."""
    import pymupdf
    out = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for n in numbers:
            page = doc[n - 1]
            dpi = _scan_dpi(page)
            low = 0 < dpi < LOW_DPI
            zoom = (dpi if low else TARGET_DPI) / 72             # a low-resolution scan at its own size, then enlarged smoothly
            longest = max(page.rect.width, page.rect.height)
            zoom = min(zoom, MAX_SIDE / longest)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csGRAY, alpha=False)
            gray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, :pix.width].copy()
            enlarged = []
            if low:
                scale = min(TARGET_DPI / dpi, MAX_SIDE / max(gray.shape))
                if scale > 1.1:
                    img = Image.fromarray(gray)
                    gray = np.asarray(img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS))
                    enlarged = [f"enlarged from {dpi:.0f} DPI"]
            cleaned, done = clean(gray)
            done += enlarged
            if not done and not plain:
                out.append((n, None, done))
                continue
            buffer = io.BytesIO()
            Image.fromarray(cleaned).save(buffer, "JPEG", quality=JPEG_QUALITY, optimize=True)
            out.append((n, buffer.getvalue(), done))
    return out
