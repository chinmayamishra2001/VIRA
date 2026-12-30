import re
import time

from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import ld_module
import ppt_module as pm
from ld_module import _is_personal_chat

UPLOAD_SECONDS = 3600
CHOICE_ACTION = "pdf_upload_choice"
SUMMARY_RE = re.compile(r"\b(summar(y|ies|ise|ize|ised|ized|ising|izing)|sum\s+(it|this)\s+up|key\s+(points|takeaways|highlights)|main\s+points"
                        r"|highlights|overview|gist|tl;?dr|brief\s+me|in\s+short|explain|what\s+(is|does)\s+(this|it|the\s+\w+)\s+(about|say))\b", re.I)
DOC_REF_RE = re.compile(r"\b(this|that|the|attached|uploaded|above|my)\s+(document|doc|file|pdf|attachment|report|contract|agreement|policy"
                        r"|manual|letter|proposal|presentation|deck|slides|sheet|spreadsheet|excel|word|invoice)s?\b"
                        r"|\b(in|from)\s+(it|this|the\s+file|the\s+document)\b", re.I)
QUESTION_RE = re.compile(r"\?\s*$|^\s*(what|who|when|where|which|why|how|is|are|does|do|can|list|find|tell|show|give)\b", re.I)
SHORT_REF_RE = re.compile(r"^\W*(can\s+you\s+|could\s+you\s+|please\s+|pls\s+)?(summar\w+|explain|sum\s+up|give\s+me\s+(a\s+|the\s+)?summary"
                          r"|tl;?dr)(\s+(it|this|that|the\s+same))?(\s+(please|pls))?\W*$", re.I)
LD_RE = re.compile(r"\b(ld|liquidated|penalt\w*|calculate|calculation)\b", re.I)
ANSWER_PROMPT = """You answer a user's request about the document(s) they uploaded to VIRA, BQube Global's IT and business assistant.

RULES
- Use ONLY the document text below. Never add facts, numbers, names or dates that are not in it.
- Copy every number, amount, date and name exactly as written in the document.
- If the document does not contain what the user asks, say so plainly.
- If the text says some rows or lines were not shown, mention that the summary covers only the part that was read.
- Write in clear, professional English using Teams markdown (bold, short bullet lists). No tables wider than 4 columns.

WHEN THE USER ASKS FOR A SUMMARY (or gives no other instruction)
- Start with one line: what the document is (type, title, who it is from or for, date if stated).
- Then **Summary**: 3 to 5 sentences covering the purpose and the most important content.
- Then **Key points**: 4 to 8 bullets with the important facts, figures, dates and decisions.
- Then **Actions / deadlines**: only if the document states any.
- Follow any length or format the user asks for (e.g. "in 3 bullets", "one paragraph").
- For several documents, summarise each under its file name, then add a short combined view only if they are related.

WHEN THE USER ASKS A QUESTION ABOUT THE DOCUMENT
- Answer the question directly first, then give the supporting detail, naming the page or section when the text shows it.

USER REQUEST:
{request}

DOCUMENT TEXT:
{documents}"""
_uploads = {}


def _owner(activity):
    return getattr(getattr(activity, "from_property", None), "aad_object_id", None)


def _conversation_id(activity):
    return getattr(getattr(activity, "conversation", None), "id", None)


def remember_uploads(activity) -> None:
    files = pm._attachments(activity)
    conversation_id, owner = _conversation_id(activity), _owner(activity)
    if not files or not conversation_id or not owner or not _is_personal_chat(activity):
        return
    _uploads[conversation_id] = {"owner": owner, "files": files, "at": time.time(), "sources": None}


def _recent_upload(activity):
    entry = _uploads.get(_conversation_id(activity))
    if not entry or entry["owner"] != _owner(activity) or time.time() - entry["at"] > UPLOAD_SECONDS:
        return None
    return entry


def _wants_answer(text: str, has_files: bool) -> bool:
    if LD_RE.search(text):
        return False
    if has_files:
        return bool(SUMMARY_RE.search(text) or DOC_REF_RE.search(text) or QUESTION_RE.search(text))
    if SHORT_REF_RE.search(text):
        return True
    return bool(DOC_REF_RE.search(text)) and bool(SUMMARY_RE.search(text) or QUESTION_RE.search(text))


# "What should VIRA do with it?": files sent without a message get the same choice as VIRA Web's chooser. Summarise and
# LD run here; the others put the files back on the turn with the request as its text (ROUTE_CHOICES) and the normal
# routing takes it from there. "Ask a question" and "Something else" wait for the user's next message (AWAIT_SECONDS) and
# give it the files.
READABLE_EXT = (".pdf", ".docx", ".pptx", ".xlsx", ".xlsm", ".csv", ".txt", ".md")
FLIPBOOK_EXT = (".pdf", ".doc", ".docx", ".rtf", ".ppt", ".pptx")
CHOICES = [  # key, title, description, module (roles and permissions), files it works on, (fewest, most)
    ("summary", "Summarise", "The key points, dates and actions", "docs", READABLE_EXT, (1, 10)),
    ("ask", "Ask a question", "Get answers from the document", "docs", READABLE_EXT, (1, 10)),
    ("compare", "Compare documents", "What changed, which is better, any conflicts", "compare", READABLE_EXT, (2, 10)),
    ("flipbook", "Flipbook", "A page-turning online book", "flipbook", FLIPBOOK_EXT, (1, 10)),
    ("presentation", "Presentation", "A slide deck made from the content", "presentation", READABLE_EXT, (1, 5)),
    ("ld", "LD calculation", "Liquidated damages from a purchase order", "ld", (".pdf",), (1, 1)),
    ("other", "Something else", "Type your own request", None, None, (1, 99)),
]
ROUTE_CHOICES = {"compare": "Compare these documents", "flipbook": "Make a flipbook from this file",
                 "presentation": "Make a presentation from this file"}
AWAIT_SECONDS = 1800
ICONS = {"previous": "▶️", "summary": "📄", "ask": "💬", "compare": "🔀", "flipbook": "📖", "presentation": "🖥️", "ld": "🧮", "other": "✏️"}


async def _choices(activity, files) -> list:
    import access_module
    names = [str(getattr(f, "name", "")).lower() for f in files]
    out = []
    for key, title, desc, module, exts, (least, most) in CHOICES:
        suited = len(names) if exts is None else sum(n.endswith(exts) for n in names)   # pictures next to a PDF go along
        if not least <= suited <= most or (key == "ld" and len(files) != 1):    # LD reads one purchase order
            continue
        if module and not await access_module.can(_owner(activity), module):
            continue
        out.append((key, title, desc))
    return out


def _choice_card(names: str, choices: list) -> dict:
    rows = [{"type": "Container", "style": "emphasis", "spacing": "Small",
             "selectAction": {"type": "Action.Submit", "title": title, "data": {"action": CHOICE_ACTION, "choice": key}},
             "items": [{"type": "TextBlock", "text": f"{ICONS.get(key, '')} **{title}**", "wrap": True},
                       {"type": "TextBlock", "text": desc, "isSubtle": True, "spacing": "None", "wrap": True, "size": "Small"}]}
            for key, title, desc in choices]
    return {
        "type": "AdaptiveCard", "version": "1.5", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [{"type": "TextBlock", "text": "What should VIRA do with it?", "weight": "Bolder", "size": "Medium", "wrap": True},
                 {"type": "TextBlock", "text": names, "isSubtle": True, "spacing": "None", "wrap": True}] + rows,
    }


async def _close_choice(context, text: str) -> None:
    card = {"type": "AdaptiveCard", "version": "1.5", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": [{"type": "TextBlock", "wrap": True, "text": text}]}
    try:
        await context.update_activity(Activity(id=context.activity.reply_to_id or context.activity.id, type=ActivityTypes.message,
                                               attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)]))
    except Exception as ex:
        print(f"[Summary] Choice card update failed: {type(ex).__name__}: {ex}")


async def _handle_choice(context, choice: str, get_user_email, connect, gemini_key: str) -> None:
    entry = _recent_upload(context.activity)
    if entry is None:
        await context.send_activity("I no longer have that file (it was uploaded more than an hour ago or VIRA was restarted). "
                                    "Please upload it again.")
        return
    activity = context.activity
    title = next((t for k, t, *_ in CHOICES if k == choice), "")
    if choice in ("ask", "other"):
        entry["await"] = time.time()
        await _close_choice(context, f"You chose: **{title}**")
        await context.send_activity("Type your question about the document." if choice == "ask" else
                                    "Tell me what to do with the file, and I'll use it for your next message.")
        return
    if choice == "ld":
        await _close_choice(context, "You chose: **Calculate LD**")
        sender = getattr(activity, "from_property", None)
        user = {"email": await get_user_email(context, []), "object_id": _owner(activity), "name": getattr(sender, "name", None),
                "conversation_id": _conversation_id(activity)}
        attachment = entry["files"][0]
        await background.run(context, lambda chat: ld_module._handle_upload(chat, attachment, user, connect, gemini_key), "LD PO reading")
        return
    await _close_choice(context, "You chose: **Summarise it**")
    await background.run(context, lambda chat: _answer(chat, "Summarise this document.", entry, gemini_key), "Document summary")


def apply_choice(activity) -> None:
    """Before the routing: a chooser answer that another module handles (compare, flipbook, presentation) becomes that
    request with the files attached, and the message after "Ask a question" / "Something else" gets the files too."""
    value = getattr(activity, "value", None)
    entry = _recent_upload(activity)
    if entry is None:
        return
    if isinstance(value, dict) and value.get("action") == CHOICE_ACTION and value.get("choice") == "previous" and entry.get("previous"):
        activity.text, activity.value, activity.attachments = entry["previous"], None, list(entry["files"])   # their last request
        entry["await"] = None
        return
    if isinstance(value, dict) and value.get("action") == CHOICE_ACTION and value.get("choice") in ROUTE_CHOICES:
        activity.text, activity.value, activity.attachments = ROUTE_CHOICES[value["choice"]], None, list(entry["files"])
        entry["await"] = None
        return
    text = (getattr(activity, "text", None) or "").strip()
    if text and not pm._attachments(activity) and entry.get("await") and time.time() - entry["await"] < AWAIT_SECONDS:
        activity.attachments = list(activity.attachments or []) + list(entry["files"])
        entry["await"] = None


async def handle_summary_activity(context, get_user_email, connect, gemini_key: str) -> bool:
    activity = context.activity
    value = getattr(activity, "value", None)
    if isinstance(value, dict) and value.get("action") == CHOICE_ACTION:
        await _handle_choice(context, value.get("choice"), get_user_email, connect, gemini_key)
        return True
    text = (getattr(activity, "text", None) or "").strip()
    files = pm._attachments(activity)
    if files and not text:
        if not _is_personal_chat(activity) or not _owner(activity):
            return False
        names = ", ".join(str(getattr(f, "name", "file")) for f in files)
        choices = await _choices(activity, files)
        import chat_files
        previous = chat_files.last_request(activity)          # what they asked just before: first, one click to go on with it
        entry = _uploads.get(_conversation_id(activity))
        if previous and entry is not None:
            entry["previous"] = previous
            short = previous if len(previous) <= 70 else previous[:67].rstrip() + "..."
            choices = [("previous", f"Use it for: {short}", "Your last request in this chat")] + choices
        if len(choices) > 1:                                  # more than "Something else"
            await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
                Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_choice_card(names, choices))]))
            return True
        await context.send_activity(f"I've received **{names}**. Tell me what you'd like me to do with it.")
        return True
    if not text or not _wants_answer(text, bool(files)):
        return False
    entry = None
    if not files:
        entry = _recent_upload(activity)
        if entry is None:
            return False
    if not _is_personal_chat(activity) or not _owner(activity):
        await context.send_activity("Document summaries are only available in a 1:1 chat with VIRA.")
        return True
    if files:
        entry = _uploads.get(_conversation_id(activity))
    await background.run(context, lambda chat: _answer(chat, text, entry, gemini_key), "Document summary")
    return True


async def _answer(context, request: str, entry: dict, gemini_key: str) -> None:
    sources = entry.get("sources")
    if sources is None:
        names = ", ".join(str(getattr(f, "name", "file")) for f in entry["files"])
        read = await pm.read_uploads(context, entry["files"], gemini_key, starting=f"Reading {names}. This can take a minute.",
                                     what="summary")
        if read is None:
            return
        sources = read[0]
        entry["sources"] = sources
    else:
        await background.status(context, "Reading the document again to answer this.")
    prompt = ANSWER_PROMPT.format(request=request, documents=pm._source_block(sources))
    try:
        answer = (await pm._gemini([{"text": prompt}], gemini_key)).strip()
    except Exception as ex:
        print(f"[Summary] Answer failed: {type(ex).__name__}: {ex}")
        await context.send_activity("I read the document but couldn't prepare the answer just now. Please try again in a minute.")
        return
    if not answer:
        await context.send_activity("I couldn't prepare an answer from this document. Please try asking in a different way.")
        return
    await context.send_activity(answer)
