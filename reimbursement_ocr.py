"""Employee Reimbursement: receipt file -> text, on this server only (RapidOCR on onnxruntime; its models come with the package).

kind_of(name, data)  the file's real type, from its content, or Unreadable with a message for the person;
read(data, kind)     (text, confidence 0-100). The text keeps the receipt's lines: what is printed on one line stays on one
                     line, so "Total   120.00" isn't split.

PDF pages that hold real text use it. Scans and photos go through OCR; one that reads badly is turned, then cleaned up
(scan_enhance), and the best reading is kept. The file itself is never changed. Slow: call both in a thread.
PDFs are only ever opened in a separate process with a time limit (_child).
"""
import base64
import io
import json
import logging
import os
import subprocess
import sys
import threading

import numpy as np
from PIL import Image, ImageOps

logger = logging.getLogger("vira.reimbursement")
KINDS = {"image/png": "PNG", "image/jpeg": "JPG", "application/pdf": "PDF"}
MAX_PAGES = 10
MAX_PIXELS = 60_000_000              # a 50-megapixel phone photo passes; a "decompression bomb" doesn't
MAX_SIDE = 3000                      # larger pictures are made smaller before reading
GOOD = 88                            # average confidence below which another way of reading is tried
MAX_TEXT = 60_000
CHECK_SECONDS, PAGES_SECONDS = 20, 90    # how long a PDF may take to open, and to turn into text and pictures
_engine, _lock, _children = None, threading.Lock(), threading.BoundedSemaphore(3)


class Unreadable(Exception):
    """The file can't be used; the message is safe to show."""


def engine():
    """The OCR engine, loaded on first use (a few seconds)."""
    global _engine
    if _engine is None:
        from rapidocr import RapidOCR
        _engine = RapidOCR(params={"Global.log_level": "warning", "EngineConfig.onnxruntime.intra_op_num_threads": 4})
    return _engine


def kind_of(name: str, data: bytes) -> str:
    """Checks an upload without reading its text. Runs before anything is saved."""
    import access_evidence
    kind = access_evidence._kind(data)
    if kind not in KINDS:
        raise Unreadable("Only PDF, JPG, JPEG and PNG files can be added.")
    try:
        if kind == "application/pdf":
            facts = _child("facts", data, CHECK_SECONDS)
            if facts["locked"]:
                raise Unreadable("This PDF is locked with a password. Remove the password and add it again.")
            if not facts["pages"]:
                raise Unreadable("This PDF has no pages.")
            if facts["pages"] > MAX_PAGES:
                raise Unreadable(f"This PDF has {facts['pages']} pages. A receipt can have at most {MAX_PAGES}.")
        else:
            _open(data, check=True)
    except Unreadable:
        raise
    except Exception as ex:
        logger.info("Receipt refused as damaged: %s", type(ex).__name__)
        raise Unreadable("This file is damaged and can't be opened. Try saving or photographing the receipt again.")
    return kind


def _open(data: bytes, check: bool = False):
    img = Image.open(io.BytesIO(data), formats=("PNG", "JPEG"))
    if img.width * img.height > MAX_PIXELS:
        raise Unreadable("This picture is too large. Use one under 60 megapixels.")
    if check:
        img.verify()
        return None
    img.draft("RGB", (MAX_SIDE, MAX_SIDE))                # JPEG: decoded smaller, which saves memory
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P", "PA"):             # transparent parts are paper, not black
        img = img.convert("RGBA")
        img = Image.alpha_composite(Image.new("RGBA", img.size, "white"), img)
    img = img.convert("RGB")
    img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    return img


# ---------------------------------------------------------------- lines

def rows(boxes) -> str:
    """Text from pieces [(four corner points or (x0, y0, x1, y1), text)], put back into lines, top to bottom and left to
    right. A slightly slanted photo is levelled first; wide gaps (columns) become three spaces."""
    pieces = []
    for box, text in boxes:
        pts = np.asarray(box, dtype=float)
        if pts.ndim == 1:
            x0, y0, x1, y1 = pts
            pts = np.array([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
        if str(text).strip():
            pieces.append((pts, str(text).strip()))
    if not pieces:
        return ""
    slopes = [np.arctan2(p[1][1] - p[0][1], p[1][0] - p[0][0]) for p, _ in pieces if np.hypot(*(p[1] - p[0])) > 3 * np.hypot(*(p[3] - p[0]))]
    turn = -float(np.median(slopes)) if slopes else 0.0
    if abs(turn) > 0.35:                                  # more than 20 degrees isn't a slant
        turn = 0.0
    spin = np.array([[np.cos(turn), -np.sin(turn)], [np.sin(turn), np.cos(turn)]])
    flat = []
    for pts, text in pieces:
        p = pts @ spin.T
        flat.append((p[:, 0].min(), p[:, 0].max(), p[:, 1].mean(), max(1.0, (np.hypot(*(p[3] - p[0])) + np.hypot(*(p[2] - p[1]))) / 2), text))
    flat.sort(key=lambda f: f[2])
    lines = []
    for f in flat:
        if lines and abs(f[2] - np.mean([g[2] for g in lines[-1]])) < 0.5 * min(f[3], float(np.median([g[3] for g in lines[-1]]))):
            lines[-1].append(f)
        else:
            lines.append([f])
    out = []
    for line in lines:
        line.sort(key=lambda f: f[0])
        text = line[0][4]
        for before, f in zip(line, line[1:]):
            text += ("   " if f[0] - before[1] > 1.2 * f[3] else " ") + f[4]
        out.append(text)
    return "\n".join(out)


# ---------------------------------------------------------------- pictures

def _once(picture: np.ndarray) -> dict:
    result = engine()(picture, use_cls=False)
    texts, scores = list(result.txts or []), [float(s) for s in (result.scores if result.scores is not None else [])]
    boxes = list(result.boxes) if result.boxes is not None else []
    chars = sum(len(t) for t in texts)
    tall = sum(len(t) for b, t in zip(boxes, texts) if np.hypot(*(b[3] - b[0])) > 1.5 * np.hypot(*(b[1] - b[0])) and len(t) > 2)
    return {"text": rows(zip(boxes, texts)), "chars": chars, "sideways": tall > chars * 0.5,
            "confidence": 100 * sum(s * len(t) for s, t in zip(scores, texts)) / chars if chars else 0.0}


def _better(a: dict, b: dict) -> dict:
    """The reading with more, surer text."""
    worth = lambda r: 0 if r["sideways"] else (r["confidence"] / 100) ** 3 * r["chars"]
    return b if worth(b) > worth(a) * 1.05 else a


def _picture(img) -> dict:
    """The best reading of a picture. A cleaned-up version is only made when the plain one reads badly."""
    page = np.asarray(img.convert("RGB"))[:, :, ::-1]      # the engine expects BGR
    best = _once(page)
    if best["sideways"]:
        best = _better(_once(np.ascontiguousarray(np.rot90(page, 1))), _once(np.ascontiguousarray(np.rot90(page, 3))))
    elif best["chars"] and best["confidence"] < GOOD:
        best = _better(best, _once(np.ascontiguousarray(np.rot90(page, 2))))
    if best["confidence"] < GOOD:
        try:
            tidy = _clean(img)
            if tidy is not None:
                best = _better(best, _once(np.ascontiguousarray(np.asarray(tidy.convert("RGB"))[:, :, ::-1])))
        except Exception as ex:                            # the plain reading still stands
            logger.warning("Receipt clean-up failed: %s", type(ex).__name__)
    return best


def _clean(img):
    import scan_enhance
    page, done = scan_enhance.clean(np.asarray(img.convert("L")))
    return Image.fromarray(page) if done else None


# ---------------------------------------------------------------- PDFs

def _child(job: str, data: bytes, seconds: int) -> dict:
    """Opens a PDF in a process of its own (this file, run as a script) and returns its JSON answer. A few bytes of PDF can
    keep the PDF library busy for hours, and inside the server that would stop every page; a process can be ended."""
    if not _children.acquire(timeout=seconds):
        raise Unreadable("VIRA is busy with other PDFs. Try again in a minute.")
    try:
        done = subprocess.run([sys.executable, os.path.abspath(__file__), job], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=seconds, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        logger.warning("A PDF took longer than %s seconds to open and was stopped", seconds)
        raise Unreadable("This PDF takes too long to open. Add a photo or a simpler PDF of the receipt.")
    finally:
        _children.release()
    if done.returncode:
        raise ValueError(f"the PDF process ended with {done.returncode}")
    return json.loads(done.stdout)


def _pdf_facts(data: bytes) -> dict:
    """In the child process."""
    import pymupdf
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        locked = bool(doc.needs_pass)
        return {"locked": locked, "pages": 0 if locked else doc.page_count}


def _pdf_pages(data: bytes) -> dict:
    """In the child process: each page that isn't blank, as its text or as a picture to read."""
    import pymupdf
    out = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for n in range(min(doc.page_count, MAX_PAGES)):
            page = doc[n]
            words = [(w[:4], w[4]) for w in page.get_text("words")]
            typed = "".join(w for _, w in words)
            real = sum(ch.isalnum() for ch in typed)
            if real >= 40 and typed.count("\ufffd") < real * 0.05:
                out.append({"text": rows(words)[:MAX_TEXT], "chars": len(typed)})
                continue
            if not page.get_images() and not page.get_drawings() and not words:
                continue
            zoom = min(200 / 72, MAX_SIDE / max(page.rect.width, page.rect.height, 1))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), colorspace=pymupdf.csRGB, alpha=False)
            out.append({"picture": base64.b64encode(pix.tobytes("png")).decode()})
    return {"pages": out}


def _pdf(pages: list) -> list:
    return [{**p, "confidence": 100.0} if "text" in p else _picture(_open(base64.b64decode(p["picture"]))) for p in pages]


def read(data: bytes, kind: str) -> tuple:
    """(text, confidence 0-100). Raises Unreadable when there is nothing to read."""
    try:
        pages = _child("pages", data, PAGES_SECONDS)["pages"] if kind == "application/pdf" else None
        with _lock:                                        # one at a time: OCR uses several processor cores
            found = [_picture(_open(data))] if pages is None else _pdf(pages)
    except Unreadable:
        raise
    except Exception as ex:
        logger.exception("Receipt OCR failed")
        raise Unreadable("VIRA couldn't read this file. Try a clearer photo or scan, or fill in the details yourself.") from ex
    found = [f for f in found if f["text"]]
    chars = sum(f["chars"] for f in found)
    if chars < 5:
        raise Unreadable("VIRA found no text in this file. Try a clearer photo or scan, or fill in the details yourself.")
    return "\n\n".join(f["text"] for f in found)[:MAX_TEXT], round(sum(f["confidence"] * f["chars"] for f in found) / chars)


if __name__ == "__main__":                                 # the child process of _child(): PDF on stdin, JSON on stdout
    _out = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                                          # the PDF library prints its warnings on stdout
    _answer = {"facts": _pdf_facts, "pages": _pdf_pages}[sys.argv[1]](sys.stdin.buffer.read())
    _out.write(json.dumps(_answer).encode())
    _out.close()
