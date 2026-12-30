"""Summarise or answer questions about documents people attach in a chat with VIRA (web app and Teams).

Triggers on a message that has attached files (Word, PowerPoint, Excel, CSV, PDF, text) and some text:
  - "Summarise this", "key points", "TL;DR"...           -> a structured summary
  - any other question ("What is the deadline in this?") -> an answer based only on the document(s)
It does not take: files sent without text, and messages about liquidated damages (both stay with the LD calculator),
flipbook and presentation requests (handled earlier, in flipbook_module and ppt_module).

The text is read with ppt_module's readers (PDFs are transcribed by Gemini), then Gemini answers. In the web app the
answer is written in the language the user chose (channelData.webLanguage)."""
import re

from microsoft_agents.activity import Activity, ActivityTypes

import background
from ld_module import FILE_DOWNLOAD_INFO, _download, _is_personal_chat
from ppt_module import ALLOWED_TYPES, file_limit, read_source

MAX_FILES = 5
MAX_CHARS = 300_000                 # of document text sent to the AI (about 75,000 words)
SUMMARY_RE = re.compile(r"\b(summar(y|ies|i[sz]e[sd]?|i[sz]ing)|sum\s*up|key\s+points|main\s+points|highlights|overview|tl;?dr|"
                        r"gist|résumé|resume|résumer|resumen|resumir|resumo)\b", re.I)
LD_RE = re.compile(r"\b(ld|l\.d\.|liquidated|damages|penalt(y|ies)|purchase\s+order|po)\b", re.I)

SUMMARY_PROMPT = """You summarise documents for a colleague at work. Write everything in {language}, including the headings
(translate the four headings below).
Use Markdown and this structure, leaving out any part that does not apply:
**Summary**: 2-4 sentences on what the document is and its main message.
**Key points**: up to 8 short bullet points with the most important facts, figures and decisions.
**Dates and deadlines**: bullet points, only if the document has any.
**Actions**: who has to do what, only if the document says so.
Use only what the document says: never invent facts or numbers. Keep names, numbers, amounts and dates exactly as written.
If the user asked for something specific (length, focus), follow it."""

ASK_PROMPT = """You help a colleague with the document(s) they attached: answer their question, or do what they ask with it
(for example extract a list or table, explain a section, rewrite or shorten it, draft an email about it, translate it,
compare documents). Write in {language} unless they ask for another language.
Use only the document text below for facts. Quote exact figures, names and dates. Say which document (and section or page,
when it is clear) the answer comes from when there are several. If the document does not contain the answer, say so
plainly and suggest what to look for instead; never guess. Be concise; use Markdown lists or a small table when that is clearer."""


def _language(activity) -> tuple:
    """(language name for the prompt, True if VIRA's web app should keep the reply as written)."""
    data = getattr(activity, "channel_data", None)
    code = data.get("webLanguage") if isinstance(data, dict) and getattr(activity, "channel_id", "") == "webchat" else None
    if code and code != "en":
        from i18n_module import LANGUAGE_NAMES
        if code in LANGUAGE_NAMES:
            return LANGUAGE_NAMES[code], True
    return "the same language as the user's message (English if unclear)", False


def _readable(files) -> tuple:
    ok = [f for f in files if str(getattr(f, "name", "")).lower().endswith(ALLOWED_TYPES)]
    return ok, [getattr(f, "name", "file") for f in files if f not in ok]


async def handle_doc_activity(context, gemini_key: str) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    files = [a for a in activity.attachments or [] if getattr(a, "content_type", "") == FILE_DOWNLOAD_INFO]
    if not files or not text or LD_RE.search(text):
        return False
    readable, unreadable = _readable(files)
    if not readable:
        return False                      # pictures, archives...: not something this module can read
    import access_module                  # roles and permissions
    if not await access_module.allowed_in_turn(context, "docs", "summary" if SUMMARY_RE.search(text) else "question"):
        return True
    if not _is_personal_chat(activity):
        await context.send_activity("I can only read attached documents in a 1:1 chat with VIRA.")
        return True
    mode = "summary" if SUMMARY_RE.search(text) else "ask"
    language, localized = _language(activity)
    label = "Document summary" if mode == "summary" else "Document question"
    await background.run(context, lambda chat: _answer(chat, mode, text, readable[:MAX_FILES], unreadable, language,
                                                       localized, gemini_key, len(readable) > MAX_FILES), label)
    return True


async def _answer(context, mode, request, files, unreadable, language, localized, gemini_key, too_many):
    names = ", ".join(getattr(f, "name", "document") for f in files)
    await context.send_activity(("Reading " if mode == "ask" else "Summarising ") + f"{names}. This can take a moment.")
    sources, notes = [], []
    if unreadable:
        notes.append(f"I skipped {', '.join(unreadable)}: I can read Word, PowerPoint, Excel, CSV, PDF and text files.")
    if too_many:
        notes.append(f"I read the first {MAX_FILES} files only.")
    for f in files:
        name = getattr(f, "name", "document")
        try:
            limit = file_limit(name)
            name, data = await _download(f, limit)
            if len(data) > limit:
                notes.append(f"{name} is larger than {limit // (1024 * 1024)} MB, so I skipped it.")
                continue
            text, _ = await read_source(name, data, gemini_key)
        except Exception as ex:
            print(f"[Documents] Reading {name} failed: {type(ex).__name__}: {ex}")
            notes.append(f"I couldn't read {name}. If it is password protected, please send an unprotected copy.")
            continue
        if (text or "").strip():
            sources.append((name, text))
        else:
            notes.append(f"{name} has no text I can read (it may be a scanned image).")
    if not sources:
        await context.send_activity(" ".join(notes) or "I couldn't read the attached file.")
        return

    budget = MAX_CHARS // len(sources)
    body = "\n\n".join(f"=== DOCUMENT: {name} ===\n{text[:budget]}" + ("\n[... the rest of this document was cut for length]"
                       if len(text) > budget else "") for name, text in sources)
    system = (SUMMARY_PROMPT if mode == "summary" else ASK_PROMPT).format(language=language)
    from llm import call_gemini_chat
    reply = await call_gemini_chat([{"role": "system", "content": system},
                                    {"role": "user", "content": f"{body}\n\n=== THE USER'S REQUEST ===\n{request}"}])
    if notes:
        reply = f"{reply}\n\n_{' '.join(notes)}_"
    await context.send_activity(Activity(type=ActivityTypes.message, text=reply,
                                         channel_data={"viraLocalized": True} if localized else None))
