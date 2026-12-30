"""VIRA External: "Download" on an answer (Word, PDF or PowerPoint), and "Generate and download" when someone asks for
a presentation or a document.

Everything is made from the conversation on the screen only, the question and VIRA's answer: no company systems, no
uploads, no stored files.
- Word and PDF: the answer's own text (headings, paragraphs, lists) is laid out by doc_render. No AI call is made.
- PowerPoint: one AI call turns the answer into a slide plan, then ppt_design draws it in VIRA's corporate look, without
  a logo. The call goes through the AI router as purpose "external", so it counts against the person's External
  token allowance like an answer does.
The same checks as a chat answer apply: sign-in and the "external" module, the request rate, blocked words (on what
comes in and what goes out) and the token allowance (blocked by an administrator: no file; used up: the cheapest model).
The file goes straight back to the browser; nothing is saved.
"""
import asyncio
import json
import re

from aiohttp import web

KINDS = {"docx": ("Word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
         "pdf": ("PDF", "application/pdf"),
         "pptx": ("PowerPoint", "application/vnd.openxmlformats-officedocument.presentationml.presentation")}
MAX_TEXT = 20000
MAX_SLIDES = 12

# "make a presentation about...", "create slides on...", "write a report on...", "give me a Word document..."
_MAKE = r"\b(make|create|generate|prepare|build|draft|write|design|produce|give\s+me|i\s+need|can\s+you\s+(?:make|create|write))\b"
DECK_RE = re.compile(_MAKE + r".{0,60}?\b(presentation|slides?|slide\s*deck|deck|power\s*point|pptx?)\b", re.I | re.S)
DOC_RE = re.compile(_MAKE + r".{0,60}?\b(word\s+(?:document|file|doc)|docx|pdf|report|document|proposal|handout|brochure)\b",
                    re.I | re.S)

OFFER_SYSTEM = (
    "\nThis screen can turn your answer into a file: below the answer the person gets a button to generate and download it "
    "as a PowerPoint, Word or PDF file. So when asked for a presentation, slides, a report or a document, never say you "
    "can't create files: write the full content now. For a presentation, give one short section per slide, each with a "
    "'## ' heading (the slide title) and 3-5 short bullet points. For a document, use '## ' section headings, paragraphs "
    "and lists. End with one line saying they can tap the button below to download it.")

PLAN_PROMPT = """Turn the content below into a slide plan for a presentation. Use only the facts in the content; do not
add new facts. Reply with JSON only, in this form:
{"title": "<deck title, max 60 characters>", "subtitle": "<one line, or null>",
 "slides": [{"title": "<slide headline, max 70 characters>",
             "sections": [{"heading": "<short heading, or null>", "style": "bullets | numbers | ticks",
                           "items": [{"text": "<one point, max 20 words>", "highlight": false}]}],
             "notes": "<2-4 sentences for the presenter>"}]}
Rules: 3 to %d content slides (the cover and closing slides are added automatically, don't include them); 2-5 items
per slide; "numbers" for steps or sequences, "ticks" for recommendations, "bullets" otherwise; highlight at most one
item per slide. Write in the language of the content.""" % MAX_SLIDES


def offer_for(question: str) -> list:
    """The file kinds to offer under the answer to this question ([] for an ordinary question)."""
    q = question or ""
    if DECK_RE.search(q):
        return ["pptx"]
    if DOC_RE.search(q):
        return ["pdf"] if re.search(r"\bpdf\b", q, re.I) else ["docx", "pdf"]
    return []


# ---------------------------------------------------------------- text to a document

_INLINE = [(re.compile(r"\*\*(.+?)\*\*"), r"\1"), (re.compile(r"__(.+?)__"), r"\1"), (re.compile(r"(?<!\w)\*(?!\s)(.+?)\*(?!\w)"), r"\1"),
           (re.compile(r"`([^`]+)`"), r"\1"), (re.compile(r"\[([^\]]+)\]\((?:https?://)?[^)]+\)"), r"\1")]
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_BOLD_LINE = re.compile(r"^\s*\*\*([^*]{2,90})\*\*:?\s*$")
_BULLET = re.compile(r"^\s*[-*\u2022]\s+(.+)$")
_NUMBER = re.compile(r"^\s*\d{1,3}[.)]\s+(.+)$")


def plain(text: str) -> str:
    for pattern, repl in _INLINE:
        text = pattern.sub(repl, text)
    return text.strip()


def title_from(question: str, answer: str) -> str:
    first = next((ln for ln in (answer or "").splitlines() if ln.strip()), "")
    m = _HEADING.match(first) or _BOLD_LINE.match(first)
    if m:
        return plain(m.group(m.lastindex))[:90]
    q = re.sub(r"^\s*(please|kindly|hi|hello|hey)[,!\s]+", "", question or "", flags=re.I)
    q = re.sub(r"^\s*(can|could|would|will)\s+you\s+(please\s+)?", "", q, flags=re.I)
    q = re.sub(r"^\s*(make|create|generate|prepare|build|draft|write|give\s+me|i\s+need)\s+(me\s+)?(an?\s+|the\s+)?"
               r"((?:\d+[- ]slide\s+|short\s+|simple\s+|detailed\s+|word\s+|pdf\s+)*(presentation|slides?|deck|document|report|"
               r"powerpoint|pptx?|docx|pdf)\s+)?(on|about|for|of)?\s*", "", q, flags=re.I)
    q = re.sub(r"[?.!\s]+$", "", plain(q)).strip()
    q = (q[:1].upper() + q[1:]) if q else "VIRA answer"
    return q if len(q) <= 90 else q[:87].rsplit(" ", 1)[0] + "..."


def chapters_from(answer: str, title: str) -> list:
    """doc_render chapters from Markdown-ish text: '#' and bold-only lines start a section; lists stay lists."""
    chapters, current = [], None

    def start(heading):
        nonlocal current
        current = {"heading": heading, "blocks": []}
        chapters.append(current)

    para = []

    def flush():
        if para:
            if current is None:
                start("")
            current["blocks"].append(("p", plain(" ".join(para))))
            para.clear()

    lines = (answer or "").splitlines()
    for i, line in enumerate(lines):
        m = _HEADING.match(line) or _BOLD_LINE.match(line)
        if m:
            flush()
            heading = plain(m.group(m.lastindex))
            if not chapters and i == next((k for k, ln in enumerate(lines) if ln.strip()), -1) and heading == title:
                continue                                        # the title line itself
            start(heading)
            continue
        b, n = _BULLET.match(line), _NUMBER.match(line)
        if b or n:
            flush()
            if current is None:
                start("")
            current["blocks"].append(("n" if n else "b", plain((n or b).group(1))))
            continue
        if not line.strip():
            flush()
            continue
        if re.fullmatch(r"\s*([-*_]\s*){3,}", line):            # a horizontal rule
            flush()
            continue
        para.append(line.strip())
    flush()

    out = []
    for number, ch in enumerate([c for c in chapters if c["blocks"]], 1):
        blocks = ch["blocks"]
        kinds = [k for k, _ in blocks]
        last_text = max((i for i, k in enumerate(kinds) if k == "p"), default=-1)
        list_tail = all(k != "p" for k in kinds[last_text + 1:]) and last_text < len(kinds) - 1
        first_list = next((i for i, k in enumerate(kinds) if k != "p"), len(kinds))
        if list_tail and first_list > last_text and len({k for k in kinds[first_list:]}) == 1:
            paragraphs = [t for k, t in blocks[:first_list]]
            points = {"style": "numbers" if kinds[first_list] == "n" else "bullets",
                      "items": [{"text": t} for _, t in blocks[first_list:]]}
        else:                                                   # lists between paragraphs: keep the order as text
            paragraphs, count = [], 0
            for k, t in blocks:
                count = count + 1 if k == "n" else 0
                paragraphs.append(t if k == "p" else f"{count}.  {t}" if k == "n" else f"\u2022  {t}")
            points = None
        out.append({"number": number, "heading": ch["heading"] or ("Overview" if number == 1 else f"Part {number}"),
                    "paragraphs": paragraphs, "points": points, "visual": None})
    return out


def build_document(question: str, answer: str, kind: str, user: dict) -> tuple:
    """(bytes, file name) of the answer as a Word or PDF document."""
    import doc_render
    import ppt_module as pm
    title = title_from(question, answer)
    chapters = chapters_from(answer, title) or [{"number": 1, "heading": "Overview", "paragraphs": [plain(answer)],
                                                  "points": None, "visual": None}]
    issued = str(user.get("name") or user.get("email") or "").strip()
    doc = {"title": title, "subtitle": None, "date": doc_render.today(), "generated_by": pm.generated_by(user),
           "issued_by": issued, "version": "1.0", "labels": {}, "rtl": False, "subject": "VIRA External",
           "chapters": chapters, "sources": []}
    pages = {}
    pdf = doc_render.build_pdf(doc, pages)
    if kind == "pdf":
        return pdf, file_name(title, "pdf")
    doc["toc_pages"] = pages
    return doc_render.build_docx(doc), file_name(title, "docx")


def file_name(title: str, ext: str) -> str:
    return (re.sub(r"[^A-Za-z0-9 _-]+", "", title or "").strip()[:60] or "VIRA") + "." + ext


# ---------------------------------------------------------------- text to a presentation

def _clean_plan(raw: str) -> dict:
    plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    if not isinstance(plan, dict) or not isinstance(plan.get("slides"), list):
        raise ValueError("no slides")
    slides = []
    for s in plan["slides"][:MAX_SLIDES]:
        if not isinstance(s, dict) or not s.get("title"):
            continue
        sections = []
        for sec in s.get("sections") or []:
            if not isinstance(sec, dict):
                continue
            items = [{"text": str(i.get("text") if isinstance(i, dict) else i).strip()[:300],
                      "highlight": bool(isinstance(i, dict) and i.get("highlight"))}
                     for i in sec.get("items") or [] if (i.get("text") if isinstance(i, dict) else i)]
            if items:
                style = sec.get("style") if sec.get("style") in ("bullets", "numbers", "ticks", "roman") else "bullets"
                sections.append({"heading": (str(sec["heading"])[:80] if sec.get("heading") else None), "style": style,
                                 "items": items[:6]})
        if sections:
            slides.append({"title": str(s["title"])[:90], "sections": sections, "visual": None,
                           "notes": str(s.get("notes") or "")[:1500] or None})
    if not slides:
        raise ValueError("no usable slides")
    return {"title": str(plan.get("title") or "Presentation")[:80], "subtitle": (str(plan["subtitle"])[:120] if plan.get("subtitle") else None),
            "slides": slides}


async def plan_deck(question: str, answer: str) -> dict:
    from llm import call_gemini_chat
    content = f"REQUEST:\n{question}\n\nCONTENT:\n{answer}"
    raw = await call_gemini_chat([{"role": "system", "content": PLAN_PROMPT}, {"role": "user", "content": content}],
                                 json_out=True, purpose="external")
    return _clean_plan(raw or "")


def build_deck(plan: dict, user: dict) -> tuple:
    import ppt_design
    import ppt_module as pm
    plan["_design"] = {"look": "corporate", "logo": "none", "style": "text"}
    content, _ = ppt_design.build(plan, [], {}, pm.generated_by(user), plan["_design"])
    return content, file_name(plan.get("title") or "Presentation", "pptx")


def plan_text(plan: dict) -> str:
    """Every word on the slides, for the blocked-words check."""
    parts = [plan.get("title") or "", plan.get("subtitle") or ""]
    for s in plan["slides"]:
        parts += [s["title"], s.get("notes") or ""]
        for sec in s["sections"]:
            parts += [sec.get("heading") or ""] + [i["text"] for i in sec["items"]]
    return "\n".join(p for p in parts if p)


# ---------------------------------------------------------------- the API

async def api_file(request):
    """POST {kind: docx | pdf | pptx, question, answer}: the file, as a download."""
    import external_module as X
    user = X._user(request)
    X._same_origin(request)
    oid = user["oid"].lower()
    if not await X._external_allowed(oid):
        raise web.HTTPForbidden(text=json.dumps({"error": "External VIRA isn't available to you."}), content_type="application/json")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Bad request."}, status=400)
    kind = str(body.get("kind") or "")
    if kind not in KINDS:
        return web.json_response({"error": "Choose Word, PDF or PowerPoint."}, status=400)
    question = str(body.get("question") or "").strip()[:X.MAX_MESSAGE]
    answer = str(body.get("answer") or "").strip()[:MAX_TEXT]
    if len(re.findall(r"\w+", answer)) < 5:
        return web.json_response({"error": "There's nothing in that answer to put in a file."}, status=400)
    if not X._rate_ok(oid):
        return web.json_response({"error": "You're going very quickly. Please wait a moment and try again."}, status=429)
    settings, words = await asyncio.to_thread(X._load)
    hit = X.find_blocked(question + "\n" + answer, words)
    if hit:
        await asyncio.to_thread(X._log, user, question or answer[:200], hit, "file")
        return web.json_response({"error": settings["refusal"], "blocked": True}, status=403)
    try:
        if kind == "pptx":
            allowance = await X._allowance(user, settings)
            if X._used_up(allowance):
                if allowance.get("blocked"):
                    return web.json_response({"error": await X._limit_text(allowance, user), "limit": True,
                                              "allowance": allowance}, status=403)
                X._economy()
            plan = await plan_deck(question, answer)
            hit = X.find_blocked(plan_text(plan), words)
            if hit:
                await asyncio.to_thread(X._log, user, question or answer[:200], hit, "file")
                return web.json_response({"error": settings["refusal"], "blocked": True}, status=403)
            data, name = await asyncio.to_thread(build_deck, plan, user)
        else:
            data, name = await asyncio.to_thread(build_document, question, answer, kind, user)
    except Exception as ex:
        print(f"[External] File not made ({kind}): {type(ex).__name__}")          # no chat text in the log
        return web.json_response({"error": f"I couldn't make the {KINDS[kind][0]} file this time. Please try again."}, status=500)
    return web.Response(body=data, content_type=KINDS[kind][1], headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store", "X-File-Name": name})


def add_routes(app: web.Application) -> None:
    app.router.add_post("/api/external/file", api_file)
