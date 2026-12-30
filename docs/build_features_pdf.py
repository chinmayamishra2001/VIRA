"""Builds docs/VIRA_Web_App_Features.pdf, the feature overview of the VIRA web app, and keeps it up to date by itself.

    python docs/build_features_pdf.py              build the PDF
    python docs/build_features_pdf.py --if-changed build only when VIRA's features changed since the PDF was made
    python docs/build_features_pdf.py --check      exit code 1 when the PDF is out of date (nothing is written)

What is automatic:
- The "All VIRA features in one menu" table is read from the web app's menu (MODULES in templates/webchat.html).
- Modules added later without a hand-made screen (feature_registry.py) get their own "New" section, from the module's
  VIRA_FEATURE dict or written by Claude from its code (ANTHROPIC_API_KEY), and appear in the menu table and "At a glance".
- A fingerprint of all of that (and of the texts and pictures below) is stored in the PDF's keywords, so --if-changed
  rebuilds only when something really changed. The GitHub workflow .github/workflows/features-pdf.yml runs it on every
  push to any branch and commits the new PDF.

Hand-written: the SECTIONS below (texts and screenshots in docs/features_assets). Edit them for wording; they are part
of the fingerprint, so the PDF is rebuilt after any edit.

Rendering: the page is HTML printed to PDF by a Chromium browser (Edge or Chrome on Windows, google-chrome/chromium on
Linux; set CHROME_PATH to choose one). pymupdf writes the title and fingerprint into the PDF.
"""
import argparse
import asyncio
import base64
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

DOCS = Path(__file__).resolve().parent
ROOT = DOCS.parent
ASSETS = DOCS / "features_assets"
OUT = DOCS / "VIRA_Web_App_Features.pdf"
FINGERPRINT_TAG = "vira-features:"
sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------- hand-written content
# Each section: title, summary (for "At a glance"), intro, bullets (HTML allowed: <b>, <i>), figures [(file, caption)],
# optional "table" ("menu" = the live menu table) or "html" (extra block), "note" (a "Good to know" box).
SECTIONS = [
    {"title": "Chat with VIRA", "summary": "ask anything, get answers and interactive cards, pick up recent chats",
     "intro": "Type a question or request in everyday words; VIRA replies with text and interactive cards (buttons, forms, choices), just as in Teams.",
     "bullets": ["Typing mistakes are tolerated: VIRA still understands what you meant.",
                 "<b>Recent chats</b> sit at the top of the menu: the latest five, with \u201cShow all\u201d for older ones. Every chat is saved, so you can continue it later on any device.",
                 "Attach files with the paperclip, or drag and drop them anywhere on the page.",
                 "Hover a message to copy it, translate it or have it read aloud.",
                 "VIRA's character reacts: it waves when you arrive, looks up while you type, and shows a thinking animation while working on your answer.",
                 "Long jobs (presentations, documents, reports) run in the background with a progress message, so you can keep chatting."]},
    {"title": "All VIRA features in one menu", "summary": "support tickets, approvals, email, calendar, people, documents, presentations and more",
     "intro": "Each menu item starts the right request for you, so nobody has to remember what to type. A search box (\u201cFind a feature\u2026\u201d) finds any item quickly.",
     "table": "menu"},
    {"title": "Favorites", "summary": "pin the features you use most",
     "intro": "Tap the star on any feature to pin it. Favorites appear in the menu right after Recent chats and as shortcuts on the home screen. They are saved to your account, so they follow you to every device."},
    {"title": "My Approval", "summary": "everything waiting for your approval, in Outlook or Freshservice, approved or rejected with a comment",
     "intro": "Click <b>My Approval</b> in the menu (or type it) to open the approvals page, then choose <b>Outlook</b> or <b>Freshservice</b>.",
     "bullets": ["<b>A table</b> of everything waiting for you: <b>Sender</b>, <b>Mail subject</b> and <b>Sent on</b>, with a <b>View</b> button on each row. Click a column title to sort it.",
                 "<b>Filters</b> above the table: 1 day, 2 days, 5 days, 1 week or custom dates. Click one and the table updates. The <b>search box</b> filters the table as you type.",
                 "<b>View</b> opens the whole email (or ticket) with <b>Approve</b> and <b>Reject</b> and a comment box (required to reject). VIRA replies to the requester with APPROVED or REJECTED and your comment; Freshservice approvals are saved on the ticket.",
                 "<b>History</b> lists every decision you made, on the page or in chat: when, where, subject, requester, decision, comment and whether it was sent. Filter it by source or decision, or search it.",
                 "<b>Outlook</b>: VIRA reads your inbox (read and unread) and finds the emails that ask <i>you</i> to approve, sign off or decide. Emails you already answered are left out, and approval emails are filed in a <b>VIRA_Approvals</b> folder under your Inbox."],
     "figures": [("approvals_page.png", "Outlook approvals: filters, search and the table."), ("approvals_view.png", "View: the email with Approve and Reject.")]},
    {"title": "Create documents, spreadsheets and charts", "summary": "presentations, Word and PDF documents, Excel workbooks, charts, translations and summaries",
     "intro": "VIRA turns your files, your notes or its own last answer into finished files on the company template. Every figure is checked against the source.",
     "bullets": ["<b>Presentations</b>: modern slide decks; VIRA asks for the logo, the look, text-based, image-based or both, and the number of slides, then uses pasted content, your files or a first draft. With charts (column, bar, line, area, pie, doughnut, stacked), KPI cards, timelines, process flows, tables and generated pictures.",
                 "<b>Word and PDF documents</b>: reports and memos with charts and tables; ask for changes in your own words or for the other format.",
                 "<b>Excel workbooks</b>: styled tables with real Excel charts, from a file, typed numbers or VIRA's last answer.",
                 "<b>Charts in the chat</b>: \u201cdraw a pie chart of \u2026\u201d, from your numbers or VIRA's last reply.",
                 "<b>Translate files</b>: Word, PowerPoint, Excel or PDF into any language; only the text changes, the layout stays.",
                 "<b>Summarise a document</b>: a summary of an attached file, or answers to questions about it, using only what it says.",
                 "\u201cCreate a PPT / Word / Excel for that\u201d uses VIRA's last answer. Files are downloaded with one click and kept in My documents."]},
    {"title": "People, org charts and SharePoint", "summary": "colleagues, org charts and the SharePoint sites you can open",
     "bullets": ["<b>Find a colleague</b> by name, role or department, and see work details.",
                 "<b>Org charts</b>: \u201cshow the org structure for \u2026\u201d draws who reports to whom on the company organogram template, as PDF, editable PowerPoint, picture, Word or an interactive page; an uploaded org chart or staff list can be redrawn.",
                 "<b>SharePoint browser</b>: browse the sites, libraries and lists you can open, preview files and ask VIRA about them.",
                 "<b>Search documents</b>: answers from company SharePoint documents, with the source, only from files you may open."]},
    {"title": "My documents", "summary": "every file you shared or VIRA made, with in-app previews",
     "intro": "One place for every file you attached in a chat and every file VIRA made for you (presentations, documents, spreadsheets, flipbooks and more). Files are kept for 7 days.",
     "bullets": ["Search, and filter by: All, Attached, From VIRA, Flipbooks.",
                 "<b>Preview inside the app</b>, with zoom: PDF, Word and PowerPoint as pages; Excel and CSV as tables; pictures and text files as they are.",
                 "Download any file.",
                 "<b>Make a flipbook</b> from any PDF, Word or PowerPoint document with one click, with an optional logo."],
     "figures": [("documents.png", "My documents."), ("documents_flipbook.png", "Make a flipbook from a document, with an optional logo.")]},
    {"title": "Flipbooks", "summary": "turn PDF, Word and PowerPoint files into page-turning books",
     "intro": "Turn a PDF, Word or PowerPoint file into an online book whose pages turn like paper. Ideal for reports, brochures, newsletters and presentations.",
     "bullets": ["Upload from the chat (\u201cflipbook\u201d), the Flipbook menu item, or My documents. Works in Teams and in the web app.",
                 "Password-protected files: VIRA asks for the password. Unsupported files (pictures, spreadsheets and so on) get a clear explanation.",
                 "Optional logo at the top of the book, and a discreet \u201cGenerated by VIRA\u201d watermark on every page.",
                 "<b>Autoplay</b>: pages turn by themselves, with a timer you choose and an optional loop; plus full screen and PDF download.",
                 "\u201cMy flipbooks\u201d lists your books; delete any of them at any time. Books are kept for one week.",
                 "Only signed-in colleagues can open a flipbook; every flipbook is logged for audit."],
     "figures": [("flipbook.png", "A flipbook with a company logo, the VIRA watermark and autoplay controls.")]},
    {"title": "Languages", "summary": "the whole app in 18 languages, replies in your language and one-click translation",
     "intro": "Choose a language from the switch at the top right, or in Settings. Each language is listed by its own name with the English name underneath, so everyone can find theirs.",
     "html": "languages",
     "bullets": ["The whole app (menus, buttons, help pages, documents, flipbook viewer) switches to the chosen language. Arabic and Urdu read right to left.",
                 "<b>VIRA replies in your chosen language</b>, even when you type in English.",
                 "<b>Translate any message</b>: hover a VIRA message or card and choose Translate; Show original switches back.",
                 "Names, email addresses, ticket and asset numbers, file names and links are never translated."],
     "figures": [("language_hindi.png", "The app in Hindi, with the language list."), ("language_translate.png", "A Punjabi card translated into English with one click.")]},
    {"title": "Voice chat", "summary": "speak to VIRA and hear its answers",
     "intro": "Talk to VIRA instead of typing, and hear its answers. It uses the speech features built into Edge, Chrome and Safari: nothing to install.",
     "bullets": ["<b>Speak</b>: tap the microphone in the message box. It glows red while VIRA listens, and your words appear as you talk.",
                 "<b>In your language</b>: VIRA listens in the language chosen at the top right, and answers in it.",
                 "<b>VIRA answers out loud</b> with the most natural voice on the device; tap to interrupt at any time.",
                 "<b>Read aloud</b>: every VIRA message has a speaker button; a translated message is read in its new language.",
                 "<b>Your choice</b>: Settings \u2192 Voice replies: When I speak (default), Always or Off."],
     "figures": [("voice_listening.png", "Speaking to VIRA: the microphone is listening."), ("voice_settings.png", "Settings \u2192 Voice replies."),
                 ("voice_guide.png", "Voice chat in the training guide.")],
     "note": "Voice works in Edge, Chrome and Safari; Firefox can read aloud but not listen. Spoken replies are available in the languages the device has voices for; for Hausa, Yor\u00f9b\u00e1 and Igbo VIRA replies in text. The microphone needs a secure (https) address."},
    {"title": "Your settings", "summary": "menu layout, colour, light or dark theme and voice replies",
     "intro": "Open Settings (the gear next to your name). Choices are saved to your account and apply on every device.",
     "bullets": ["<b>Menu layout</b>: vertical, on the side (default), or horizontal, across the top.",
                 "<b>Colour</b>: ten preset colours or any custom colour; the VIRA purple is the default, one click restores it.",
                 "<b>Theme</b>: follow the device, light or dark.",
                 "<b>Voice replies</b>: when VIRA reads its answers aloud (see Voice chat)."],
     "figures": [("settings.png", "Settings: language, menu layout, colour and theme."), ("layout_horizontal.png", "The horizontal menu layout.")]},
    {"title": "Install it like an app", "summary": "on phones and computers",
     "intro": "The web app can be installed on phones, tablets and computers, so it opens from the home screen or Start menu in its own window, without browser bars.",
     "bullets": ["<b>Android and computers</b> (Chrome, Edge): \u201cInstall VIRA app\u201d in the menu.",
                 "<b>iPhone and iPad</b> (Safari): Share, then \u201cAdd to Home Screen\u201d; the app shows the steps.",
                 "Designed for small screens: a slide-out menu, large touch targets and full-width cards.",
                 "If the connection drops, a friendly offline page appears and the app reconnects by itself."],
     "figures": [("phone.png", "On a phone.")], "narrow": True},
    {"title": "Access to features", "summary": "roles, requests and manager approval for restricted features",
     "intro": "Most features are open to everyone. A few are given by role (for example the LD calculator) and show a lock in the menu.",
     "bullets": ["<b>My access</b> shows what you can use and where each permission comes from.",
                 "<b>Request access</b> to a locked feature: say why and for how long, with an optional screenshot. The request goes to VIRA's administrators or to your manager, who approve or reject it by email or in VIRA; the decision arrives by email and access starts at once.",
                 "<b>Roles and permissions</b> (administrators): create roles, give roles or single modules to several people, groups and departments at once, permanently or until a date, and lock or open any module.",
                 "Every change is logged for audit."]},
    {"title": "Internal or External", "summary": "work tools, or general questions with words the administrators block",
     "intro": "After signing in, VIRA asks where to go. <b>Internal</b> is the full VIRA workspace described in this guide. <b>External</b> is a simple chat for any general question (ideas, writing, explanations, learning) with no access to company systems, mail or files.",
     "bullets": ["Switch straight from one to the other: the <b>Internal</b> button on External, the globe button next to Sign out on Internal.",
                 "External speaks your language: pick it at the top and VIRA answers in it; <b>Translate</b> turns any answer into another language, and <b>Read aloud</b> speaks it.",
                 "<b>Voice</b>: tap the microphone, ask your question, hear the answer, and keep talking; tap Stop or stay silent to end.",
                 "<b>History</b>: your questions are saved (only you see them). Search them, open one again, delete one or clear them all.",
                 "No files on External: nothing can be attached, dropped or pasted, and answers can't be copied.",
                 "<b>Only administrators customise External</b> (Access page, then \u201cExternal screen and blocked words\u201d): the title, welcome text, suggested questions and the refusal message, and they can switch External off.",
                 "<b>Keywords</b> are blocked wherever they appear, even inside a longer word or disguised with spaces, dots or numbers. <b>Reserved words</b> are blocked only as a whole word or phrase, for names and codes.",
                 "A question with a blocked word never reaches the AI: the person sees \u201cSorry, VIRA could not assist with such requests.\u201d VIRA's answers are checked the same way.",
                 "Administrators can test a question before people ask it and see every refused question, who asked it and which word stopped it."],
     "figures": [("start_screen.png", "Internal or External after sign-in."), ("external_words.png", "Blocked keywords and reserved words.")]},
    {"title": "Training guide", "summary": "built-in help for every feature",
     "intro": "A built-in training guide, always in the menu, explains how to use the web app and every feature, with example requests to try, a search box, and \u201cTry it\u201d buttons that start the feature. It is translated into the chosen language like the rest of the app, and can be printed or saved as a PDF.",
     "bullets": ["New VIRA modules appear in the menu and the guide <b>automatically</b>, marked <b>New</b>, with their own steps and examples."],
     "figures": [("training_guide.png", "The training guide.")]},
    {"title": "Privacy and security", "summary": "",
     "bullets": ["Sign-in with the company Microsoft account; sessions end automatically after 8 hours.",
                 "Each person sees only their own chats, documents, flipbooks, mailbox and approvals.",
                 "Uploaded files and documents are deleted after 7 days, flipbooks after one week.",
                 "Restricted features are checked on the server on every use, not only hidden in the menu.",
                 "Chat content is never used to translate the app's menus and buttons; only the app's own fixed texts are.",
                 "Flipbook activity and access changes are logged in the database for audit.",
                 "Voice: the microphone only listens after a tap on it. The browser turns speech into text with its own speech service."]},
]
LANGUAGES = [("English", ""), ("Fran\u00e7ais", "French"), ("Espa\u00f1ol", "Spanish"), ("Portugu\u00eas", "Portuguese"),
             ("\u0627\u0644\u0639\u0631\u0628\u064a\u0629", "Arabic"), ("Hausa", ""), ("Yor\u00f9b\u00e1", "Yoruba"), ("Igbo", ""),
             ("\u0939\u093f\u0928\u094d\u0926\u0940", "Hindi"), ("\u09ac\u09be\u0982\u09b2\u09be", "Bengali"), ("\u092e\u0930\u093e\u0920\u0940", "Marathi"),
             ("\u0c24\u0c46\u0c32\u0c41\u0c17\u0c41", "Telugu"), ("\u0ba4\u0bae\u0bbf\u0bb4\u0bcd", "Tamil"), ("\u0a97\u0ac1\u0a9c\u0ab0\u0abe\u0aa4\u0ac0", "Gujarati"),
             ("\u0c95\u0ca8\u0ccd\u0ca8\u0ca1", "Kannada"), ("\u0d2e\u0d32\u0d2f\u0d3e\u0d33\u0d02", "Malayalam"), ("\u0a2a\u0a70\u0a1c\u0a3e\u0a2c\u0a40", "Punjabi"),
             ("\u0627\u0631\u062f\u0648", "Urdu")]
NEW_BEFORE = "Training guide"      # automatic "New" sections go just before this one


# ---------------------------------------------------------------- what VIRA has right now (automatic)
def menu_groups() -> list:
    """[(group, [labels])] from the web app's menu (MODULES in templates/webchat.html)."""
    text = (ROOT / "templates" / "webchat.html").read_text(encoding="utf-8")
    block = text[text.index("const MODULES = ["):]
    block = block[:block.index("\n];")]
    groups = []
    for m in re.finditer(r'\{\s*group:\s*"([^"]+)"(.*?)\]\s*\}', block, re.S):
        labels = re.findall(r'label:\s*"([^"]+)"', m.group(2))
        groups.append((m.group(1), [l for l in labels if l != "Help"]))
    return groups


def new_features() -> list:
    """Modules without a hand-made screen, as feature_registry.py describes them (empty when there are none)."""
    try:
        import feature_registry
        return asyncio.run(feature_registry.refresh())
    except Exception as ex:
        print(f"[Features PDF] Could not read new modules: {type(ex).__name__}: {ex}")
        return []


def model() -> dict:
    return {"sections": SECTIONS, "languages": LANGUAGES, "menu": menu_groups(), "new": new_features(),
            "assets": {p.name: hashlib.sha1(p.read_bytes(), usedforsecurity=False).hexdigest() for p in sorted(ASSETS.glob("*.png")) + [ROOT / "static" / "brand" / "vira-pose-wave.png"]},
            "builder": hashlib.sha1(Path(__file__).read_bytes(), usedforsecurity=False).hexdigest()}


def fingerprint(m: dict) -> str:
    """New modules count by their source files, not by Gemini's wording, which differs a little on every run
    (CI has no description cache), so the PDF is rebuilt only when the code changed."""
    stable = dict(m, new=[_source_hash(e.get("module", "")) for e in m["new"]])
    return hashlib.sha1(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode("utf-8"), usedforsecurity=False).hexdigest()


def _source_hash(module: str) -> str:
    try:
        import feature_registry
        return module + ":" + feature_registry._source_facts(module)["hash"]
    except Exception:
        return module


def stored_fingerprint() -> str:
    if not OUT.exists():
        return ""
    try:
        import pymupdf
        keywords = pymupdf.open(OUT).metadata.get("keywords") or ""
        return keywords.split(FINGERPRINT_TAG, 1)[1].split()[0] if FINGERPRINT_TAG in keywords else ""
    except Exception:
        return ""


# ---------------------------------------------------------------- the page
CSS = """
@page { size: A4; margin: 16mm 15mm 16mm 15mm; }
* { box-sizing: border-box; }
body { margin: 0; color: #2b2d42; font: 10.5pt/1.55 "Segoe UI", "Noto Sans", "DejaVu Sans", system-ui, sans-serif; }
.cover { height: 263mm; border-radius: 14px; padding: 0 34px; color: #fff; position: relative; overflow: hidden; break-after: page;
         background: linear-gradient(160deg, #1c1b44 0%, #2a2a6e 55%, #5a52d5 100%); display: flex; flex-direction: column; justify-content: center; }
.cover .kicker { letter-spacing: .32em; font-size: 9pt; opacity: .8; }
.cover h1 { font-size: 30pt; margin: 10px 0 10px; letter-spacing: -.01em; }
.cover p { font-size: 12.5pt; max-width: 255px; opacity: .92; margin: 0; }
.cover .date { font-size: 9pt; opacity: .75; margin-top: 26px; }
.cover img { position: absolute; right: 28px; bottom: 46px; width: 205px; }
h2 { color: #3b3bc4; font-size: 17pt; margin: 22px 0 10px; padding-bottom: 5px; border-bottom: 1px solid #dfe0f0; break-after: avoid; }
h2 .new { font-size: 8.5pt; vertical-align: 4px; margin-left: 8px; padding: 2px 9px; border-radius: 99px; color: #fff; background: #f97316; }
section { break-inside: auto; }
section.page { break-before: page; }
section.page h2 { margin-top: 0; }
p { margin: 0 0 8px; }
ul { margin: 0 0 10px; padding-left: 18px; } li { margin: 0 0 4px; }
ol.glance { padding-left: 20px; columns: 2; column-gap: 26px; font-size: 9.5pt; } ol.glance li { margin-bottom: 4px; break-inside: avoid; }
.glance-fig img { max-height: 112mm; width: auto; max-width: 100%; margin: 0 auto; }
.figs { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 10px 0 8px; break-inside: avoid; }
.figs.one { grid-template-columns: 1fr; }
figure { margin: 0; break-inside: avoid; }
figure img { width: 100%; border-radius: 8px; border: 1px solid #e4e5f2; display: block; }
figcaption { font-size: 8.5pt; color: #6b6e8c; margin-top: 5px; }
.narrow { display: grid; grid-template-columns: 1fr 170px; gap: 18px; align-items: start; }
.narrow .figs { margin: 0; grid-template-columns: 1fr; }
table { width: 100%; border-collapse: collapse; margin: 6px 0 10px; font-size: 9.5pt; break-inside: avoid; }
th { text-align: left; background: #f1f1fb; color: #3b3bc4; padding: 7px 10px; font-size: 9pt; }
td { padding: 7px 10px; border-top: 1px solid #ececf6; vertical-align: top; } td:first-child { font-weight: 650; width: 135px; }
td .auto { color: #f97316; font-weight: 650; }
.langs { display: grid; grid-template-columns: repeat(6, 1fr); gap: 6px; margin: 4px 0 12px; }
.langs div { border: 1px solid #e4e5f2; border-radius: 8px; padding: 5px 7px; font-size: 9.5pt; line-height: 1.25; }
.langs small { display: block; color: #8a8ca6; font-size: 7.5pt; }
.note { background: #f4f4fc; border-radius: 10px; padding: 10px 13px; font-size: 9.5pt; margin: 8px 0; break-inside: avoid; }
.say span { display: inline-block; margin: 0 6px 6px 0; padding: 3px 10px; border-radius: 99px; background: #f1f1fb; font-size: 9pt; }
"""
PAGE_STARTS = {"Chat with VIRA", "My Approval", "Create documents, spreadsheets and charts", "My documents", "Flipbooks",
               "Languages", "Voice chat", "Your settings", "Access to features", "Training guide"}


def _img(name: str) -> str:
    path = ASSETS / name if (ASSETS / name).exists() else ROOT / "static" / "brand" / name   # VIRA's own artwork
    data = base64.b64encode(path.read_bytes()).decode()
    return f"data:image/png;base64,{data}"


def _figures(figs) -> str:
    if not figs:
        return ""
    cls = "figs one" if len(figs) == 1 else "figs"
    return f'<div class="{cls}">' + "".join(
        f'<figure><img src="{_img(f)}" alt=""><figcaption>{html.escape(c)}</figcaption></figure>' for f, c in figs) + "</div>"


def _section_html(n: int, s: dict, new: bool = False) -> str:
    parts = [f'<h2>{n}. {html.escape(s["title"])}{"<span class=new>New</span>" if new else ""}</h2>']
    if s.get("intro"):
        parts.append(f'<p>{s["intro"]}</p>')
    if s.get("html") == "languages":
        parts.append('<div class="langs">' + "".join(
            f'<div>{html.escape(a)}{f"<small>{html.escape(b)}</small>" if b else ""}</div>' for a, b in LANGUAGES) + "</div>")
    if s.get("table") == "menu":
        parts.append(s["_menu_html"])
    body = ""
    if s.get("bullets"):
        body = "<ul>" + "".join(f"<li>{b}</li>" for b in s["bullets"]) + "</ul>"
    if s.get("say"):
        body += '<p class="say"><b>Try saying:</b> ' + "".join(f"<span>{html.escape(x)}</span>" for x in s["say"]) + "</p>"
    if s.get("narrow"):
        parts.append(f'<div class="narrow"><div>{body}</div>{_figures(s.get("figures"))}</div>')
    else:
        parts.append(body + _figures(s.get("figures")))
    if s.get("note"):
        parts.append(f'<div class="note"><b>Good to know.</b> {s["note"]}</div>')
    cls = "page" if s["title"] in PAGE_STARTS or new else ""
    return f'<section class="{cls}">' + "".join(parts) + "</section>"


def build_html(m: dict) -> str:
    sections = [dict(s) for s in SECTIONS]
    news = [{"title": f["label"], "summary": f["what"].rstrip("."), "intro": html.escape(f["what"]),
             "bullets": f.get("steps") or [], "say": f.get("say") or [],
             "note": " ".join(f.get("notes") or []) or None, "_new": True} for f in m["new"]]
    at = next(i for i, s in enumerate(sections) if s["title"] == NEW_BEFORE)
    sections[at:at] = news
    # the live menu, with new modules added to their group
    groups = [(g, list(labels)) for g, labels in m["menu"]]
    for f in m["new"]:
        target = next((x for x in groups if x[0] == f["group"]), groups[-1])
        target[1].append(f"\x00{f['label']}")
    menu_html = "<table><tr><th>Group</th><th>Features</th></tr>" + "".join(
        f"<tr><td>{html.escape(g)}</td><td>" + " \u00b7 ".join(
            f'<span class="auto">{html.escape(l[1:])} (new)</span>' if l.startswith("\x00") else html.escape(l) for l in labels)
        + "</td></tr>" for g, labels in groups) + "</table>"
    for s in sections:
        if s.get("table") == "menu":
            s["_menu_html"] = menu_html
    glance = "".join(f'<li><b>{html.escape(s["title"])}</b>{": " + s["summary"] if s.get("summary") else ""}.</li>' for s in sections)
    month = date.today().strftime("%B %Y")
    body = [f"""<div class="cover"><div class="kicker">FEATURE OVERVIEW</div><h1>VIRA Web App</h1>
      <p>Your IT assistant in the browser and on your phone: the same VIRA you know from Microsoft Teams, with approvals,
      documents, voice chat, flipbooks, 18 languages and your own settings.</p><div class="date">Updated {month}</div>
      <img src="{_img('vira-pose-wave.png')}" alt=""></div>""",
            f"""<section><h2>At a glance</h2><p>The VIRA web app brings every VIRA feature to any browser, on a computer, tablet or
      phone, without opening Teams. People sign in with their usual Microsoft work account and chat with VIRA exactly as they
      do in Teams.</p><ol class="glance">{glance}</ol><div class="glance-fig">{_figures([("home.png", "The home screen: the features menu on the left, favorites, and quick-start tiles.")])}</div></section>"""]
    for n, s in enumerate(sections, 1):
        body.append(_section_html(n, s, new=s.get("_new", False)))
    return f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>VIRA Web App: feature overview</title><style>{CSS}</style></head><body>{"".join(body)}</body></html>'


# ---------------------------------------------------------------- printing
def browsers() -> list:
    """Chromium browsers on this machine, CHROME_PATH first. Some company policies switch printing off in one of them
    (Edge here), so render() tries the next one when a browser prints nothing."""
    candidates = [os.getenv("CHROME_PATH"),
                  r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
                  r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                  shutil.which("google-chrome"), shutil.which("google-chrome-stable"), shutil.which("chromium"),
                  shutil.which("chromium-browser"), shutil.which("microsoft-edge"), shutil.which("msedge")]
    found = []
    for c in candidates:
        if c and Path(c).exists() and c not in found:
            found.append(c)
    if not found:
        raise SystemExit("No Chromium browser found (Chrome, Edge or Chromium). Set CHROME_PATH.")
    return found


def render(page_html: str, fp: str) -> None:
    import pymupdf
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(os.path.realpath(tmp))          # Windows: the long path (Edge ignores 8.3 short names here)
        src, raw = tmp / "features.html", tmp / "features.pdf"
        src.write_text(page_html, encoding="utf-8")
        for exe in browsers():
            subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-sandbox", "--no-pdf-header-footer",
                            f"--user-data-dir={tmp / ('profile-' + Path(exe).stem)}", f"--print-to-pdf={raw}", src.as_uri()],
                           check=False, capture_output=True, timeout=180)
            if raw.exists():
                break
            print(f"[Features PDF] {Path(exe).name} printed nothing, trying the next browser")
        if not raw.exists():
            raise SystemExit("No browser printed the PDF.")
        with pymupdf.open(raw) as doc:
            doc.set_metadata({"title": "VIRA Web App: feature overview", "author": "VIRA",
                              "subject": "Features of the VIRA web app", "keywords": FINGERPRINT_TAG + fp})
            doc.save(OUT, garbage=3, deflate=True)
            print(f"[Features PDF] {OUT.name}: {doc.page_count} pages")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the PDF is out of date; write nothing")
    ap.add_argument("--if-changed", action="store_true", help="build only when the features changed")
    ap.add_argument("--html", help="also write the HTML page here (for checking the layout)")
    args = ap.parse_args()
    m = model()
    fp = fingerprint(m)
    current = stored_fingerprint() == fp
    if args.check:
        print("[Features PDF] up to date" if current else "[Features PDF] out of date: run python docs/build_features_pdf.py")
        return 0 if current else 1
    if args.if_changed and current:
        print("[Features PDF] up to date, nothing to do")
        return 0
    page = build_html(m)
    if args.html:
        Path(args.html).write_text(page, encoding="utf-8")
    render(page, fp)
    return 0


if __name__ == "__main__":
    sys.exit(main())
