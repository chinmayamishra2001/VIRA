"""Document comparison: compare two or more documents people attach in a chat with VIRA (web app and Teams).

The user's message decides what is done with the documents, for example:
  - "What changed between these versions?"               -> the changes, oldest to newest
  - "Compare these three proposals, which is cheapest?"   -> a side-by-side table and the answer
  - "Do these policies contradict each other?"            -> the conflicts
  - "Check these contracts against the template"          -> how each one differs from the template
  - "Merge the key points into one summary"               -> one combined summary
VIRA answers in the chat. Files are only made when the user wants them:
  - the message names them ("... and give me a PDF", "... make a flipbook of each document"): made straight away;
  - otherwise a card offers them, and the user ticks what they want and presses Create (Word, PDF, PowerPoint, Excel with
    the comparison tables, a flipbook of the report, a flipbook of each document, one flipbook of all of them).
In the web app files are saved straight to My documents; in Teams they come as "save to OneDrive" cards (doc_module
saves them). Flipbooks go through flipbook_module as usual.
The files are laid out by compare_report: the AI returns findings with exact quotes, compare_report checks every quote
and figure against the documents (anything that doesn't match is left out), then builds the side-by-side tables, the
"what matters most" list, the evidence list and the Excel workbook from what passed.

It takes a message that has 2+ readable documents (attached now, or in the user's previous message) and asks to compare
them (COMPARE_RE), the card's Create button, and follow-ups about the last comparison in this chat for
FOLLOW_UP_SECONDS ("make a flipbook of it", "now only the prices", "give me the PDF"). Administrators set the most
documents per request on the admin page (Modules tab, "Document comparison"); access_module.max_files("compare").

It runs before flipbook_module (app.py), so "compare these and make a flipbook" reaches this module.
"""
import asyncio
import hashlib
import json
import re
import secrets
import time
from pathlib import Path

from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import compare_report as report
import doc_module
import ppt_module as pm
from doc_summary_module import _language
from ld_module import FILE_CONSENT_CARD, FILE_DOWNLOAD_INFO, FILE_INFO_CARD, _download, _is_personal_chat

MODULE = "compare"
MIN_FILES = 2
MAX_CHARS = 400_000                 # of document text sent to the AI in one request (about 100,000 words)
FOLLOW_UP_SECONDS = 1800            # follow-ups in the chat
CARD_SECONDS = 2 * 3600             # the Create button of the choices card
CREATE_ACTION = "compare_outputs"
ADAPTIVE = "application/vnd.microsoft.card.adaptive"
FLIPBOOK_TYPES = {".pdf", ".docx", ".doc", ".rtf", ".pptx", ".ppt"}
FILE_OUTPUTS = {"docx": "Word report", "pdf": "PDF report", "pptx": "PowerPoint slides", "xlsx": "Excel (comparison tables)"}
FLIPBOOK_OUTPUTS = {"fb_report": "Flipbook of the report", "fb_each": "Flipbook of each document",
                    "fb_combined": "One flipbook of all the documents"}
FORMAT_LABELS = {"docx": "Word", "pdf": "PDF", "pptx": "PowerPoint", "xlsx": "Excel"}
COMPARE_TYPES = pm.DOCUMENT_TYPES + (".json",)    # JSON is plain text: read as it is

COMPARE_RE = re.compile(          # asks to compare (or otherwise weigh several documents against each other)
    r"\b(compar\w*|differen\w*|differ|diff|vs\.?|versus|contrast\w*|side[\s-]+by[\s-]+side|what('?s|\s+has|\s+have)?\s+changed|"
    r"changes\s+(between|from|in|made)|redline\w*|track(ed)?\s+changes|conflict\w*|contradict\w*|inconsisten\w*|consisten\w*|"
    r"similarit\w*|similar|in\s+common|overlap\w*|gap\s+analysis|against\s+(the|our|this|my)\s+(template|standard|policy|"
    r"baseline|original|previous|old\w*|new\w*|latest)|which\s+(one|of\s+(these|them|the))|better|cheapest|reconcil\w*|"
    r"benchmark\w*|comparer|comparar|comparação|comparaison|différences?|diferencias?|diferenças?)\b", re.I)
MERGE_RE = re.compile(r"\b(merge|merging|combine|combining|consolidat\w*)\b", re.I)
TOGETHER_RE = re.compile(r"\b(one|single|combined|together|merged?|combine|all[\s-]+in[\s-]+one)\b", re.I)
LD_RE = re.compile(r"\b(ld|l\.d\.|liquidated|damages)\b", re.I)
FOLLOW_REF_RE = re.compile(r"\b(compar\w*|differen\w*|report|documents|files|versions?|proposals?|contracts?|polic(y|ies)|"
                           r"which\s+(document|file|version|proposal|contract|policy|one)|"
                           r"both|each\s+(one|document|file)|the\s+(first|second|third|last|other|older|newer|new|old)\s+(one|document|file))\b", re.I)
IT_RE = re.compile(r"\b(it|this|that|them|these|those|both|all)\b", re.I)
REPORT_RE = re.compile(r"\b(compar\w*|report|result\w*|analysis|summary|it)\b", re.I)
OTHER_CREATE_RE = re.compile(r"\b(ticket|incident|password|meeting|email|calendar)\b", re.I)
EACH_RE = re.compile(r"\b(each|every|separate|individual|one\s+per|all\s+(the\s+|of\s+the\s+)?(documents|files)|"
                     r"(the|my|those|these)\s+(original\s+)?(documents|files|originals|sources|versions|proposals))\b", re.I)
GROUP_RE = re.compile(r"\b(documents|files|all|them|these|those|both|originals|sources|versions|proposals)\b", re.I)
SEPARATE_RE = re.compile(r"\b(each|every|separate|individual|one\s+per)\b", re.I)
FORMAT_WORDS = {"docx": r"word|docx", "pdf": r"pdf", "pptx": r"power\s*point|pptx|ppt|slides?|slide\s+deck|deck",
                "xlsx": r"excel|xlsx|spreadsheet|workbook"}
ANY_FORMAT_RE = re.compile(r"\b(" + "|".join(FORMAT_WORDS.values()) + r")\b", re.I)


def _output_re(words):
    """The format asked for as a result ("as a PDF", "give me Word and PDF", "PDF report"), not "compare these PDFs"."""
    return re.compile(r"\b(as|in|into|to|give\s+me|send\s+me|make|create|generate|export|produce|prepare|want|need|get|and|&|plus|or)"
                      r"\s+(?:(?:a|an|the|me|it|this|that|them|one|of|both|also|too|version|copy)\s+){0,3}(?:" + words + r")\b"
                      r"|\b(?:" + words + r")\s+(copy|format|output)\b", re.I)


OUTPUT_RES = {fmt: _output_re(words) for fmt, words in FORMAT_WORDS.items()}
FORMAT_RES = {fmt: re.compile(r"\b(" + words + r")\b", re.I) for fmt, words in FORMAT_WORDS.items()}

PROMPT = """You are a senior analyst comparing documents for a colleague at work. Do exactly what they ask with the documents,
and be thorough, precise and genuinely useful: the comparison an expert reviewer would hand over, not a quick skim.
The documents are numbered (DOCUMENT 1, DOCUMENT 2, ...); "doc" below is that number. Return ONE JSON object:
{
 "title": "<report title, max 80 characters>",
 "subject": "<subject area for the page header, 1-3 words>",
 "subtitle": "<one line, e.g. which documents were compared, or null>",
 "chat_reply": "<the answer for the chat, in Markdown. Start with the direct answer to the request in 1-2 sentences, with
   the bottom line in bold. Then the most important differences, most significant first, as a short list, or a compact
   table with one column per document when that is clearer; name the document for every fact. End with one short line
   on what the user should check or what the documents leave open, if anything. At most about 300 words. Do not mention
   reports, files or flipbooks: VIRA offers those separately>",
 "new_report": <true if the report content below is new (see REPORT), else false>,
 "documents": [{"doc": <number>, "short": "<short name, max 24 characters, used for this document everywhere>",
   "kind": "<what the document is, max 8 words, e.g. Supply contract, Leave policy>",
   "date": "<date, version or revision copied exactly as written in the document, or null>",
   "by": "<author, issuer, owner or parties copied exactly as written in the document, or null>",
   "purpose": "<one sentence: what the document does or covers>"}],
 "findings": [
  {"topic": "<what is compared, max 8 words, e.g. Payment terms>",
   "type": "changed | added | removed | conflict | only_in_some | same",
   "significance": "high | medium | low",
   "positions": [{"doc": <number>,
     "says": "<what this document says on the topic: specific, with the figures, dates, parties and conditions exactly as
       written, max 45 words; \\"Not mentioned\\" if the document does not cover it>",
     "where": "<the clause, section, heading or page as written in the document, or null>",
     "quote": "<exact words copied from THIS document, 6-40 words, that prove 'says'; null only for \\"Not mentioned\\">"}],
   "why_it_matters": "<1-2 sentences on the practical effect, using only what the documents state (who pays, which deadline
     applies, what is now required or no longer allowed); no speculation and no figures of your own; or null>"}
 ],
 "open_questions": ["<something the request needs that the documents leave unclear, unanswered or contradictory, max 30 words>"],
 "sections": [
  {"heading": "<section heading, max 80 characters>",
   "paragraphs": [{"text": "<3-6 sentences of real analysis>", "evidence": ["<exact quote(s) from the documents, 4-30
      words each, covering every fact in the text>"]}],
   "points": null | {"style": "bullets | numbers | ticks", "items": [{"text": "<one specific point, max 40 words>",
      "highlight": <true for the 1-2 most critical>, "evidence": ["<exact quote(s) from the documents>"]}]},
   "visual": null | {"type": "summary_table", "title": "<table title>", "header": ["<column>", ...], "rows": [["<value copied exactly>", ...]]},
   "caption": "<one line under the table, or null>"}
 ],
 "labels": <LABELS, translated>,
 "flipbooks": {"report": <true or false>, "sources": "none | each | combined"}
}
WHAT TO DO
- Follow the user's request. Typical requests: what changed between versions (put the versions in order, oldest to newest,
  using dates or version numbers in the names or the text); compare options or proposals (side by side, and which is better
  on the criteria the user names, only as far as the documents support it); find conflicts or contradictions; check
  documents against one named as the template, standard or policy; merge or consolidate them into one summary; find what
  they have in common.
- If the user just says "compare", cover what each document is, what is the same, what is different (added, removed,
  changed), and conflicts or risks the documents themselves show.
FINDINGS (VIRA builds the side-by-side tables, the "what matters most" list and the evidence list from these)
- One finding per topic. "positions" has one entry for EVERY document, in document order.
- Be complete: cover every difference of substance relevant to the request: amounts, prices, quantities, rates, dates,
  deadlines, durations, scope, parties and roles, responsibilities, obligations, rights, conditions, exceptions,
  penalties, approvals, definitions, requirements, and anything added or dropped. For versions, every substantive change;
  ignore pure formatting and typo fixes unless they change the meaning. Usually 8-30 findings, at most 40, most
  significant first.
- "same" only for important points all the documents share (at most 6).
- type: for versions, changed/added/removed compared with the older version; "conflict" when documents that should agree
  say incompatible things; "only_in_some" when only some documents cover the topic.
- significance: "high" when it materially changes money, obligations, rights, risk, compliance or deadlines; "medium" for
  a notable change of scope, process or responsibility; "low" for minor detail or wording.
- Quotes are copied character for character from that one document (same spelling, numbers and punctuation), never
  paraphrased and never stitched together from different places. VIRA checks every quote and every figure against the
  document and removes any finding that doesn't match exactly, so a wrong quote loses the whole finding.
- Write "Not mentioned" only after checking the whole document.
REPORT (the content of the Word, PDF, PowerPoint and Excel files the user can ask for)
- new_report is true for the first comparison of these documents (when no PREVIOUS COMPARISON is given), and for a
  follow-up that changes what is compared or asks for a report, file or flipbook of the new answer. For a plain follow-up
  question it is false and "documents", "findings" and "sections" are [].
- Sections are the written analysis. Start with "Summary": 2 paragraphs (what the documents are, the overall picture and
  the bottom line for the request) and 4-8 key points. Then one section per theme (not document by document) that
  explains the differences in depth: what each document says, how they differ, and the effect the documents themselves
  show. Do NOT repeat the side-by-side table (VIRA makes it from the findings); use summary_table only for other tabular
  facts in the documents, such as price schedules, line items, rates or milestones. End with conclusions or a
  recommendation only if the user asks for one or the documents state it, and say which criteria it is based on.
FAITHFULNESS (most important)
- Use ONLY the documents. No general knowledge, assumptions or opinions. Copy names, numbers, amounts, dates and units
  exactly. Never estimate or invent anything.
- Every paragraph and point needs "evidence": exact quotes from the documents; anything without real evidence is removed.
- Say which document every fact comes from. If the documents can't answer the request, say so plainly in chat_reply.
- Never calculate totals, differences or percentages yourself unless the user asks; then show the figures you used.
FLIPBOOKS (only from the user's words; otherwise {"report": false, "sources": "none"})
- "report": true when they want the comparison, report or result as a flipbook, or ask for "a flipbook" without saying of what.
- "sources": "each" for a flipbook of each document; "combined" for one flipbook with all the documents together.
LABELS (fixed words VIRA uses in the files; return them translated into the report language, or unchanged for English):
{labels}
LANGUAGE: write chat_reply and the whole report (headings, labels and findings too) in {language}. Quotes stay exactly as
written in the documents, in their original language."""

_entries = {}   # comparison id -> {"id", "conversation", "owner", "sources", "plan", "request", "built", "at"}
_latest = {}    # conversation id -> the id of its last comparison (for follow-ups)


# ---------------------------------------------------------------- deciding whether a message is for this module

def _readable(files) -> tuple:
    ok = [f for f in files if str(getattr(f, "name", "")).lower().endswith(COMPARE_TYPES)]
    return ok, [getattr(f, "name", "file") for f in files if f not in ok]


def _owner_id(activity):
    sender = getattr(activity, "from_property", None)
    return getattr(sender, "aad_object_id", None) or getattr(sender, "id", None)


def _purge() -> None:
    for cid in [c for c, e in _entries.items() if time.time() - e["at"] > CARD_SECONDS]:
        _entries.pop(cid, None)


def _recent(conversation_id, owner):
    """The last comparison in this chat, if it is recent enough for a follow-up."""
    _purge()
    entry = _entries.get(_latest.get(conversation_id))
    if not entry or entry["owner"] != owner or time.time() - entry["at"] > FOLLOW_UP_SECONDS:
        return None
    return entry


def _previous_files(activity):
    """Documents the user attached in their previous message (e.g. files first, then "compare them")."""
    import summary_module
    entry = summary_module._recent_upload(activity)
    return list(entry["files"]) if entry else []


async def handle_compare_activity(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    if isinstance(value, dict) and value.get("action") == CREATE_ACTION:
        return await _handle_create(context, value, get_user_email, connect)
    text = (getattr(activity, "text", None) or "").strip()
    if not text or LD_RE.search(text):
        return False
    files = [a for a in activity.attachments or [] if getattr(a, "content_type", "") == FILE_DOWNLOAD_INFO]
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    owner = _owner_id(activity)
    if files and pm.CREATE_RE.search(text) and not COMPARE_RE.search(text):
        return False                                       # "make a presentation from these": ppt_module
    from flipbook_module import mentions_flipbook
    flipbook = mentions_flipbook(text)
    compare = bool(COMPARE_RE.search(text) or (MERGE_RE.search(text) and not flipbook))
    if not files and (compare or (flipbook and _together_wanted(text))):
        previous = _previous_files(activity)
        if len(_readable(previous)[0]) >= MIN_FILES:
            files = previous
    readable, unreadable = _readable(files)
    cached = None if files else _recent(conversation_id, owner)
    if len(readable) >= MIN_FILES and compare:
        mode = "new"
    elif len(readable) >= MIN_FILES and flipbook and _together_wanted(text):
        mode = "together"                                  # "merge these into one flipbook": no comparison needed
    elif cached and not OTHER_CREATE_RE.search(text) and (compare or FOLLOW_REF_RE.search(text)
                                                         or ((flipbook or ANY_FORMAT_RE.search(text)) and IT_RE.search(text))):
        mode = "follow"
    else:
        return False

    import access_module                                   # roles and permissions
    if not await access_module.allowed_in_turn(context, MODULE, "comparison" if mode == "new" else "comparison follow-up"):
        return True
    if not _is_personal_chat(activity):
        await context.send_activity("I can only compare documents in a 1:1 chat with VIRA.")
        return True
    if mode in ("new", "together"):
        limit = await asyncio.to_thread(access_module.max_files, MODULE)
        if len(readable) > limit:
            await context.send_activity(f"You can compare up to **{limit} documents** at a time (a limit set by your VIRA "
                                        f"administrator), and you sent {len(readable)}. Please send at most {limit}.")
            return True
    user = await _user(context, get_user_email)
    language, localized = _language(activity)
    if mode == "new":
        work = lambda chat: _compare_new(chat, text, readable, unreadable, user, language, localized, connect, gemini_key)
    elif mode == "together":
        work = lambda chat: _together(chat, readable, unreadable, user, gemini_key)
    else:
        work = lambda chat: _follow_up(chat, text, cached, user, language, localized, connect, gemini_key)
    await background.run(context, work, "Document comparison")
    return True


async def _user(context, get_user_email) -> dict:
    activity = context.activity
    return {"email": await get_user_email(context, []), "object_id": _owner_id(activity),
            "name": getattr(getattr(activity, "from_property", None), "name", None),
            "conversation_id": getattr(getattr(activity, "conversation", None), "id", None)}


async def _handle_create(context, value, get_user_email, connect) -> bool:
    """The Create button on the choices card."""
    import access_module
    if not await access_module.allowed_in_turn(context, MODULE, "comparison files"):
        return True
    _purge()
    entry = _entries.get(str(value.get("cid") or ""))
    if not entry or entry["owner"] != _owner_id(context.activity):
        await context.send_activity("That comparison has expired. Please attach the documents again and ask me to compare them.")
        return True
    chosen = [o for o in str(value.get("outputs") or "").split(",") if o in FILE_OUTPUTS or o in FLIPBOOK_OUTPUTS]
    if not chosen:
        await context.send_activity("Please tick at least one option, then press **Create**.")
        return True
    user = await _user(context, get_user_email)
    entry["at"] = time.time()
    await background.run(context, lambda chat: _produce(chat, entry, chosen, user, connect), "Comparison files")
    return True


# ---------------------------------------------------------------- reading the documents

async def _read_one(attachment, gemini_key):
    """(source dict, note): source = {name, text, data, size, sha256}, or None with a note saying why."""
    name = getattr(attachment, "name", "document")
    try:
        limit = pm.file_limit(name)
        name, data = await _download(attachment, limit)
        if len(data) > limit:
            return None, f"{name} is larger than {limit // (1024 * 1024)} MB, so I skipped it."
        text, _ = await pm.read_source(name, data, gemini_key)
    except Exception as ex:
        print(f"[Compare] Reading {name} failed: {type(ex).__name__}: {ex}")
        return None, f"I couldn't read {name}. If it is password protected, please send an unprotected copy."
    text = report.clean_text(text or "")                   # no control characters: they break the Word/PDF/PowerPoint files
    if not text.strip():
        return None, f"{name} has no text I can read (it may be a scanned image)."
    return {"name": name, "text": text, "data": data, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, None


def _document_block(sources) -> str:
    budget = MAX_CHARS // len(sources)
    return "\n\n".join(f"=== DOCUMENT {n}: {s['name']} ===\n{s['text'][:budget]}"
                       + ("\n[... the rest of this document was cut for length]" if len(s["text"]) > budget else "")
                       for n, s in enumerate(sources, 1))


# ---------------------------------------------------------------- the comparison

async def _plan(request, sources, language, gemini_key, previous=None):
    parts = [{"text": PROMPT.replace("{language}", language).replace("{labels}", json.dumps(report.LABELS, ensure_ascii=False))}]
    if previous:
        public = {k: previous["plan"].get(k) for k in ("title", "chat_reply", "documents", "findings", "sections")}
        parts.append({"text": f"PREVIOUS COMPARISON (the user's earlier request: {previous['request'][:1000]}):\n{json.dumps(public)[:60000]}"})
    parts.append({"text": f"DOCUMENTS ({len(sources)}):\n{_document_block(sources)}\n\n=== THE USER'S REQUEST ===\n{request}"})
    raw = await pm._gemini(parts, gemini_key, json_out=True)
    plan = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
    if not isinstance(plan, dict) or not str(plan.get("chat_reply") or "").strip():
        raise ValueError("The comparison was empty")
    plan["sections"] = [s for s in plan.get("sections") or [] if isinstance(s, dict) and (s.get("paragraphs") or s.get("points")
                                                                                         or s.get("visual"))]
    if plan["sections"] or plan.get("findings"):          # a new report: keep only what the documents support
        check = await asyncio.to_thread(report.verify, plan, sources, MAX_CHARS // len(sources))
        print(f"[Compare] Checked: {check}")
    return plan


def _wanted_flipbooks(plan, request) -> dict:
    """The model's reading of the request, with the user's own words as a safety net."""
    from flipbook_module import mentions_flipbook
    wanted = plan.get("flipbooks") if isinstance(plan.get("flipbooks"), dict) else {}
    report, sources = bool(wanted.get("report")), str(wanted.get("sources") or "none").lower()
    if mentions_flipbook(request):
        if _together_wanted(request):
            sources = "combined"
        elif EACH_RE.search(request) and sources == "none":
            sources = "each"
        if not report and (sources == "none" or REPORT_RE.search(request)):
            report = True
    return {"report": report, "sources": sources if sources in ("each", "combined") else "none"}


def _together_wanted(text) -> bool:
    """"one flipbook of all the documents", "merge them into a single flipbook" (not "one flipbook of the report")."""
    return bool(TOGETHER_RE.search(text) and GROUP_RE.search(text) and not SEPARATE_RE.search(text))


def _asked_outputs(plan, request, follow_up=False) -> list:
    """What the message itself asks for. In a follow-up any format word counts ("the PDF"); in a first request only
    wording that asks for a result does ("give me a PDF", not "compare these PDFs")."""
    found = [fmt for fmt in FILE_OUTPUTS if (FORMAT_RES if follow_up else OUTPUT_RES)[fmt].search(request)]
    wanted = _wanted_flipbooks(plan, request)
    if wanted["report"]:
        found.append("fb_report")
    if wanted["sources"] != "none":
        found.append("fb_" + wanted["sources"])
    return found


# what the comparison step involves (it is one request to the AI, so these describe the work, not a measured position in it)
COMPARE_LINES = [
    "Comparing the documents topic by topic...",
    "Looking at amounts, prices, dates and deadlines...",
    "Looking at obligations, conditions and responsibilities...",
    "Looking for conflicts and for points only one document covers...",
    "Noting the exact wording behind each difference...",
    "Writing the summary and the analysis...",
    "Checking each quote and figure against the documents...",
]
FOLLOW_UP_LINES = [
    "Going back through the documents for your question...",
    "Finding the parts of the documents that answer it...",
    "Noting the exact wording behind the answer...",
    "Writing the answer...",
]


class _Progress:
    """A live progress card: the steps tick off in place (✅ done, ⏳ now, ○ next) while VIRA keeps its "thinking"
    dots on, so a long job never looks stuck; it ends as one line ("✅ Compared 3 documents in 48 s")."""
    PULSE = 5                                          # seconds between status updates while VIRA works

    def __init__(self, chat, title, steps, subtitle=None, done_text=None, lines=None):
        """lines: for each step, what that step involves, shown one after another every PULSE seconds (the web app's
        "VIRA is working" bubble; in Teams the card's note line), so the user always sees something new."""
        self.chat, self.title, self.steps, self.subtitle = chat, title, list(steps), subtitle
        self.done_text = done_text or "Done"
        self.lines = lines or {}
        self.state = ["todo"] * len(self.steps)
        self.current, self.note = 0, None
        self.web = getattr(getattr(chat, "activity", None), "channel_id", None) == "webchat"
        self.id, self.closed, self._pulse, self.started = None, False, None, time.time()

    def _card(self, title=None, note=None) -> dict:
        marks = {"done": "✅", "now": "⏳", "todo": "○", "fail": "⚠️"}
        rows = [{"type": "ColumnSet", "spacing": "Small", "columns": [
            {"type": "Column", "width": "24px", "items": [{"type": "TextBlock", "text": marks[st], "horizontalAlignment": "Center"}]},
            {"type": "Column", "width": "stretch", "items": [{"type": "TextBlock", "text": step, "wrap": True,
                                                               "weight": "Bolder" if st == "now" else "Default",
                                                               "isSubtle": st == "todo"}]}]}
                for step, st in zip(self.steps, self.state)]
        body = [{"type": "TextBlock", "text": title or f"⏳ {self.title}…", "weight": "Bolder", "size": "Medium", "wrap": True}]
        if self.subtitle:
            body.append({"type": "TextBlock", "text": self.subtitle, "isSubtle": True, "size": "Small", "spacing": "None",
                         "wrap": True, "maxLines": 2})
        body.append({"type": "Container", "spacing": "Small", "items": rows})
        if note:
            body.append({"type": "TextBlock", "text": note, "isSubtle": True, "size": "Small", "wrap": True, "spacing": "Small"})
        return {"type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "body": body}

    def _activity(self, **kw):
        return Activity(type=ActivityTypes.message, attachments=[Attachment(content_type=ADAPTIVE, content=self._card(**kw))])

    async def start(self, note="This usually takes under a minute. You can keep chatting while I work."):
        self.state[0] = "now"
        self.note = note
        try:
            sent = await self.chat.send_activity(self._activity(note=note))
            self.id = getattr(sent, "id", None) or (sent.get("id") if isinstance(sent, dict) else None)
        except Exception as ex:
            print(f"[Compare] Progress card: {type(ex).__name__}: {ex}")
        self._pulse = asyncio.get_running_loop().create_task(self._beat())

    def _line(self, beat):
        """The status for this beat of the current step; after its last line, how long it has been going."""
        lines = self.lines.get(self.current) or []
        if not lines:
            return None
        if beat < len(lines) or self.web:                # the web app's bubble counts the seconds itself
            return lines[beat % len(lines)]
        secs = round(time.time() - self.started)
        return f"Still working: {secs // 60} min {secs % 60:02d} s so far. Long documents take longer." if secs >= 60 \
            else f"Still working: {secs} s so far. Long documents take longer."

    async def _beat(self):
        beat, step = 0, self.current
        try:
            while not self.closed:
                if step != self.current:
                    beat, step = 0, self.current
                line = self._line(beat)
                await self.chat.send_activity(Activity(type=ActivityTypes.typing, **({"text": line} if self.web and line else {})))
                if line and not self.web and not self.closed and step == self.current:   # Teams: the card's note line
                    await self._show(note=line)
                beat += 1
                await asyncio.sleep(self.PULSE)
        except asyncio.CancelledError:
            pass
        except Exception as ex:
            print(f"[Compare] Progress signal stopped: {type(ex).__name__}: {ex}")

    async def _show(self, **kw):
        if not self.id:
            return
        if "note" in kw:
            self.note = kw["note"]
        update = self._activity(**kw)
        update.id = self.id
        try:
            await self.chat.update_activity(update)
        except Exception as ex:
            print(f"[Compare] Progress update: {type(ex).__name__}: {ex}")

    async def step(self, i, note=None):
        """Steps before i are done; step i is now running."""
        self.state = ["done" if j < i else "now" if j == i else "todo" for j in range(len(self.steps))]
        self.current = i
        await self._show(note=note)

    async def finish(self, ok=True, title=None):
        """Before VIRA's answer: stop the dots and leave one line saying how it went."""
        if self.closed:
            return
        self.closed = True
        if self._pulse:
            self._pulse.cancel()
            await asyncio.gather(self._pulse, return_exceptions=True)   # a status update in flight lands before the end
        secs = round(time.time() - self.started)
        took = f"{secs} s" if secs < 60 else f"{secs // 60} min {secs % 60:02d} s"
        if ok:
            self.state = ["done"] * len(self.steps)
            await self._show(title=title or f"✅ {self.done_text} in {took}")
        else:
            self.state = ["fail" if st == "now" else st for st in self.state]
            await self._show(title=title or "⚠️ That didn't finish")


async def _compare_new(chat, request, files, unreadable, user, language, localized, connect, gemini_key):
    names = ", ".join(getattr(f, "name", "document") for f in files)
    progress = _Progress(chat, f"Comparing {len(files)} documents",
                         [f"Reading the {len(files)} documents", "Comparing them and writing your answer"],
                         subtitle=names, done_text=f"Compared {len(files)} documents", lines={
                             0: [f"Reading {getattr(f, 'name', 'the document')}..." for f in files],
                             1: COMPARE_LINES})
    await progress.start()
    notes = [f"I skipped {', '.join(unreadable)}: I can compare Word, PowerPoint, Excel, CSV, PDF, JSON and text files."] if unreadable else []
    results = await asyncio.gather(*(_read_one(f, gemini_key) for f in files))
    sources = [s for s, _ in results if s]
    notes += [n for _, n in results if n]
    if len(sources) < MIN_FILES:
        await progress.finish(False, "⚠️ I couldn't read enough of the documents")
        await chat.send_activity(" ".join(notes + ["I need at least two readable documents to compare."]))
        return
    await progress.step(1, note="Reading done. Now comparing: this is the longest part.")
    await _run(chat, request, sources, notes, user, language, localized, connect, gemini_key, previous=None, progress=progress)


async def _follow_up(chat, request, cached, user, language, localized, connect, gemini_key):
    words = len(re.findall(r"\w+", request))
    asked = _asked_outputs({}, request, follow_up=True)
    if asked and words <= 14 and not COMPARE_RE.search(request):
        # "make a flipbook of it", "give me the PDF", "and as PowerPoint": from the last report, no need to compare again
        cached["at"] = time.time()
        await _produce(chat, cached, asked, user, connect)
        return
    progress = _Progress(chat, "Working on your question", [f"Going through the {len(cached['sources'])} documents again"],
                         done_text="Answered", lines={0: FOLLOW_UP_LINES})
    await progress.start(note="This usually takes under a minute.")
    await _run(chat, request, cached["sources"], [], user, language, localized, connect, gemini_key, previous=cached,
               progress=progress)


async def _run(chat, request, sources, notes, user, language, localized, connect, gemini_key, previous, progress=None):
    try:
        plan = await _plan(request, sources, language, gemini_key, previous)
    except Exception as ex:
        print(f"[Compare] Comparison failed: {type(ex).__name__}: {ex}")
        if progress:
            await progress.finish(False)
        await chat.send_activity("I couldn't compare the documents just now. Please try again in a moment.")
        return
    if progress:
        await progress.finish()
    fresh = report.has_report(plan) and (previous is None or bool(plan.get("new_report")) or not report.has_report(previous["plan"]))
    reply = str(plan["chat_reply"]).strip()
    check = plan.get("_check") or {}
    if fresh and check.get("reported"):
        labels = report.labels_for(plan)
        reply += f"\n\n_✔ {labels['kpi_diffs']}: {check['reported']}, {labels['checked_short']}._"
    if notes:
        reply += f"\n\n_{' '.join(notes)}_"
    await chat.send_activity(Activity(type=ActivityTypes.message, text=reply,
                                      channel_data={"viraLocalized": True} if localized else None))
    if not fresh and previous:                             # a plain follow-up question: the last report stays
        previous["at"] = time.time()
        asked = _asked_outputs(plan, request, follow_up=True)
        if asked:
            await _produce(chat, previous, asked, user, connect)
        return
    entry = {"id": secrets.token_urlsafe(12), "conversation": user["conversation_id"], "owner": user["object_id"],
             "sources": sources, "plan": plan, "request": request, "built": {}, "at": time.time()}
    _purge()
    _entries[entry["id"]] = entry
    _latest[user["conversation_id"]] = entry["id"]
    if not report.has_report(plan):
        return
    asked = _asked_outputs(plan, request, follow_up=previous is not None)
    if asked:
        await _produce(chat, entry, asked, user, connect)
    else:
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[
            Attachment(content_type=ADAPTIVE, content=_choices_card(entry))]))


def _choices_card(entry) -> dict:
    usable = [s for s in entry["sources"] if Path(s["name"]).suffix.lower() in FLIPBOOK_TYPES]
    choices = dict(FILE_OUTPUTS)
    choices["fb_report"] = FLIPBOOK_OUTPUTS["fb_report"]
    if usable:
        choices["fb_each"] = FLIPBOOK_OUTPUTS["fb_each"]
    if len(usable) >= 2:
        choices["fb_combined"] = FLIPBOOK_OUTPUTS["fb_combined"]
    return {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.5",
        "msteams": {"width": "Full"},
        "body": [
            {"type": "TextBlock", "text": "Would you like this comparison as a file?", "weight": "Bolder", "size": "Medium", "wrap": True},
            {"type": "TextBlock", "text": "Tick what you want, then press **Create**. Nothing is made until you do.",
             "isSubtle": True, "wrap": True, "spacing": "Small"},
            {"type": "Input.ChoiceSet", "id": "outputs", "isMultiSelect": True, "style": "expanded", "isRequired": True,
             "errorMessage": "Tick at least one option", "choices": [{"title": t, "value": k} for k, t in choices.items()]},
        ],
        "actions": [{"type": "Action.Submit", "title": "Create", "style": "positive",
                     "data": {"action": CREATE_ACTION, "cid": entry["id"]}}],
    }


# ---------------------------------------------------------------- making the files

def _build(entry, fmt, user) -> bytes:
    """One output file from the comparison, built once and kept with the comparison."""
    built = entry["built"]
    if fmt in built:
        return built[fmt]
    plan, user = report.clean(entry["plan"]), report.clean(user)   # no characters the file formats can't hold
    if fmt in ("docx", "pdf"):                             # each on its own: a problem in one never costs the other
        files, warnings = doc_module.build_files(report.report_plan(plan), [], {},
                                                 [{"name": report.clean_text(s["name"])} for s in entry["sources"]], [fmt], user=user)
        if warnings:
            print(f"[Compare] Report warnings: {warnings}")
        built[fmt] = files[fmt]
    elif fmt == "pptx":
        slides = doc_module._to_slides(report.report_plan(plan, deck=True))
        for slide in slides["slides"]:                     # a table with no text beside it gets the full slide width
            slide["sections"] = [s for s in slide["sections"] if s.get("items")]
        built["pptx"], _ = pm.build_deck(slides, [], {}, pm.generated_by(user))
    elif fmt == "xlsx":
        import doc_render
        built["xlsx"] = report.build_excel(plan, entry["sources"], _sheet_name, pm.generated_by(user), doc_render.today())
    return built[fmt]


def _sheet_name(text, used) -> str:
    name = re.sub(r"[\[\]:*?/\\]+", " ", str(text or "Table")).strip()[:28] or "Table"
    base, n = name, 2
    while name.lower() in used:
        name, n = f"{base[:25]} {n}", n + 1
    used.add(name.lower())
    return name


def _file_name(plan, fmt) -> str:
    return doc_module._file_name({"title": plan.get("title") or "Document comparison"}, fmt)


def _save_to_my_documents(object_id, name, content) -> str:
    """Web app: put the file in the user's My documents (webchat_files/downloads/<token>/); returns the token."""
    import webchat_module as wc
    token = secrets.token_urlsafe(24)
    folder = wc.FILES / "downloads" / token
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]+', "_", name) or "file"
    (folder / safe).write_bytes(content)
    (folder / "meta.json").write_text(json.dumps({"oid": object_id, "name": safe, "created": time.time(), "size": len(content),
                                                  "source": "created"}), encoding="utf-8")
    import onedrive_store
    onedrive_store.schedule(folder)
    return token


async def _produce(chat, entry, outputs, user, connect):
    """Make what the user chose: files (My documents / OneDrive) and flipbooks."""
    plan = entry["plan"]
    if not report.has_report(plan):
        await chat.send_activity("There is no comparison report to make files from yet. Ask me to compare the documents first.")
        return
    formats = [f for f in FILE_OUTPUTS if f in outputs]
    if formats:
        web = getattr(chat.activity, "channel_id", None) == "webchat"
        labels = [FORMAT_LABELS[f] for f in formats]
        progress = _Progress(chat, f"Creating {len(formats)} file{'s' if len(formats) != 1 else ''}",
                             [f"{label} file" for label in labels],
                             done_text=f"{len(formats)} file{'s' if len(formats) != 1 else ''} ready",
                             lines={i: [f"Making the {label} file..."] for i, label in enumerate(labels)})
        await progress.start(note="Usually a few seconds per file.")
        cards, made = [], []
        for step, fmt in enumerate(formats):
            if step:
                await progress.step(step)
            name = _file_name(plan, fmt)
            try:
                content = await asyncio.to_thread(_build, entry, fmt, user)
            except Exception as ex:
                print(f"[Compare] Building {fmt} failed: {type(ex).__name__}: {ex}")
                await chat.send_activity(f"I couldn't make the {FORMAT_LABELS[fmt]} file. Please try again.")
                continue
            import file_unlock                     # compared a password-protected file: the result gets its password
            content, ok = await asyncio.to_thread(file_unlock.protect_now, name, content)
            if not ok:
                await chat.send_activity(file_unlock.not_sent(name))
                continue
            try:
                doc_id = await asyncio.to_thread(doc_module._save, connect, user, entry["request"], entry["sources"], plan, fmt, [],
                                                 name, content, None)
            except Exception as ex:
                print(f"[Compare] Saving the file record failed: {type(ex).__name__}: {ex}")
                doc_id = None
            if web:
                token = await asyncio.to_thread(_save_to_my_documents, user["object_id"], name, content)
                cards.append(Attachment(content_type=FILE_INFO_CARD, name=name, content_url=f"/api/web/download/{token}",
                                        content={"uniqueId": token, "fileType": fmt}))
            elif doc_id is not None:        # Teams: doc_module.handle_doc_invoke saves it to OneDrive when accepted
                cards.append(Attachment(content_type=FILE_CONSENT_CARD, name=name, content={
                    "description": f"Comparison ({FORMAT_LABELS[fmt]}): {(plan.get('title') or '')[:100]}",
                    "sizeInBytes": len(content), "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}}))
            else:
                await chat.send_activity(f"I couldn't save the {FORMAT_LABELS[fmt]} file. Please try again.")
                continue
            made.append((name, content))
        await progress.finish(ok=bool(cards), title=None if cards else "⚠️ No files were made")
        if cards and web:
            await chat.send_activity(f"Done. {'They are' if len(cards) > 1 else 'It is'} also saved in **My documents**.")
        for card in cards:
            await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
        import validation_module      # checks the files after they are sent (VIRA web)
        for name, content in made:
            await validation_module.check_created(chat, name, content, entry["sources"], request=entry["request"],
                                                  layout=not name.endswith(".xlsx"))
    if "fb_report" in outputs or "fb_each" in outputs or "fb_combined" in outputs:
        if "fb_report" in outputs:
            await _make_flipbooks(chat, {"report": True, "sources": "none"}, entry, user)
        if "fb_each" in outputs:
            await _make_flipbooks(chat, {"report": False, "sources": "each"}, entry, user)
        if "fb_combined" in outputs:
            await _make_flipbooks(chat, {"report": False, "sources": "combined"}, entry, user)


async def _together(chat, files, unreadable, user, gemini_key):
    """One flipbook of all the documents, without comparing them."""
    notes = [f"I left out {', '.join(unreadable)}."] if unreadable else []
    results = await asyncio.gather(*(_download_one(f) for f in files))
    sources = [s for s, _ in results if s]
    notes += [n for _, n in results if n]
    if notes:
        await chat.send_activity(" ".join(notes))
    if sources:
        await _make_flipbooks(chat, {"report": False, "sources": "combined"}, {"sources": sources, "plan": {}, "built": {}}, user)


async def _download_one(attachment):
    name = getattr(attachment, "name", "document")
    try:
        import flipbook_module as fm
        name, data = await _download(attachment, fm.MAX_FILE_BYTES + 1)
        if len(data) > fm.MAX_FILE_BYTES:
            return None, f"{name} is larger than {fm.MAX_FILE_BYTES // (1024 * 1024)} MB, so I left it out."
    except Exception as ex:
        print(f"[Compare] Downloading {name} failed: {type(ex).__name__}: {ex}")
        return None, f"I couldn't download {name}. Please try attaching it again."
    return {"name": name, "data": data}, None


# ---------------------------------------------------------------- flipbooks

def _flipbook_owner(chat, user) -> dict:
    return {"object_id": user["object_id"], "name": user.get("name"), "email": user.get("email")}


async def _to_pdf(source) -> bytes:
    """A source document as PDF bytes (for one combined flipbook)."""
    import tempfile
    import flipbook_module as fm
    ext = Path(source["name"]).suffix.lower()
    if ext == ".pdf":
        return source["data"]
    converted = await fm._microsoft365_convert(source["name"], ext, source["data"], None)
    if converted:
        return converted[0]

    def office():
        with tempfile.TemporaryDirectory(prefix="compare_", ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / ("source" + ext)
            path.write_bytes(source["data"])
            pdf_path, _ = fm._office_to_pdf(path, Path(tmp))
            return pdf_path.read_bytes()
    return await asyncio.to_thread(office)


def _merge_pdfs(parts) -> bytes:
    import pymupdf as fitz
    merged = fitz.open()
    for data in parts:
        with fitz.open(stream=data, filetype="pdf") as doc:
            merged.insert_pdf(doc)
    out = merged.tobytes(garbage=3, deflate=True)
    merged.close()
    return out


async def _submit(chat, name, data, owner):
    import flipbook_module as fm
    channel = fm.CHANNEL_WEB if getattr(chat.activity, "channel_id", None) == "webchat" else fm.CHANNEL_TEAMS
    conversation_id = getattr(getattr(chat.activity, "conversation", None), "id", None)
    try:
        result = await fm.submit_file(name, data, owner, channel, conversation_id=conversation_id,
                                      extra={"ConversationId": conversation_id})
    except fm.FlipbookError as ex:
        await chat.send_activity(f"⚠️ {ex}")
        return
    await fm._send_result(chat, result, fm.use_dialog(chat.activity))


async def _make_flipbooks(chat, wanted, entry, user):
    """entry: a comparison (or {"sources": ..., "plan": {}, "built": {}} for documents that weren't compared)."""
    owner = _flipbook_owner(chat, user)
    plan, sources = entry["plan"], entry["sources"]
    usable = [s for s in sources if Path(s["name"]).suffix.lower() in FLIPBOOK_TYPES]
    skipped = [s["name"] for s in sources if s not in usable]
    if wanted["report"]:
        if report.has_report(plan):
            await chat.send_activity("Creating a flipbook of the comparison report.")
            try:
                pdf = await asyncio.to_thread(_build, entry, "pdf", user)
            except Exception as ex:
                print(f"[Compare] Building the PDF failed: {type(ex).__name__}: {ex}")
                await chat.send_activity("I couldn't make the report for the flipbook. Please try again.")
            else:
                await _submit(chat, _file_name(plan, "pdf"), pdf, owner)
        else:
            await chat.send_activity("There is no comparison report to make a flipbook from yet.")
    if wanted["sources"] == "none":
        return
    if skipped:
        await chat.send_activity(f"Flipbooks are made from PDF, Word and PowerPoint files, so I left out {', '.join(skipped)}.")
    if not usable:
        return
    if wanted["sources"] == "each":
        await chat.send_activity(f"Creating {len(usable)} flipbook{'s' if len(usable) > 1 else ''}, one per document. "
                                 "Large documents can take a minute.")
        for source in usable:
            await _submit(chat, source["name"], source["data"], owner)
        return
    await chat.send_activity("Creating one flipbook with all the documents. Large documents can take a minute.")
    parts = []
    for source in usable:
        try:
            parts.append(await _to_pdf(source))
        except Exception as ex:
            print(f"[Compare] Converting {source['name']} failed: {type(ex).__name__}: {ex}")
            await chat.send_activity(f"I couldn't convert {source['name']} (it may be password protected), so I left it out.")
    if not parts:
        return
    try:
        merged = await asyncio.to_thread(_merge_pdfs, parts)
    except Exception as ex:
        print(f"[Compare] Merging PDFs failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't put the documents together into one flipbook. Please try again.")
        return
    stems = [re.sub(r"[^A-Za-z0-9 _-]+", "", Path(s["name"]).stem).strip() or "Document" for s in usable]
    title = " + ".join(stems) if len(" + ".join(stems)) <= 90 else f"{stems[0][:60]} and {len(stems) - 1} more"
    await _submit(chat, f"Combined - {title}.pdf", merged, owner)
