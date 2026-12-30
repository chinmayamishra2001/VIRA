"""Edit the last presentation's text slide by slide, in the chat (no forms).

1. After a deck is made, the user taps "Edit slide text" or says "edit slides" / "edit slide 4" / "show the text of
   slides 3-5". VIRA sends the text of those slides in a copyable block:

       Slide 4
       Title: Phishing attacks target people
       Subtitle: Social engineering exploits trust
       Section: Understanding the threat
       - Phishing aims to steal login details
       - Attackers use email, SMS and phone calls

2. The user changes what they want and sends it back (all slides, or only the ones they changed). VIRA rebuilds the
   deck with exactly that text (no AI re-planning, so nothing else moves) and sends the new version.
   - "Slide 4" with the word "delete" under it removes the slide.
   - A number after the last slide adds a new slide at the end.
   - Charts, tables, pictures, KPI cards and flows stay as they are; to change those, the user just asks
     ("make slide 5 a pie chart"), which goes to ppt_module's AI changes.

Slide numbers are the page numbers printed on the slides (the cover is 1, then the agenda if there is one).
"""
import asyncio
import copy
import re
import time

import background
import ppt_module as pm

EDIT_BUTTON = "Edit slide text"
MAX_MESSAGE_CHARS = 9000                        # one chat message; longer listings are split by slide

HEADER_RE = re.compile(r"^\s*[#*_`>]*\s*(?:slide|page)\s*(?:no\.?|number|#)?\s*(\d{1,3})\b\s*[:.\-–)]?\s*(.*)$", re.I)
FIELD_RE = re.compile(r"^\s*(title|subtitle|section|heading|notes?|speaker notes)\s*:\s*(.*)$", re.I)
POINT_RE = re.compile(r"^\s*(?:[-*•▪◦–]|\d{1,2}[.)]|[ivx]{1,4}[.)])\s+(.*)$", re.I)
DELETE_RE = re.compile(r"^\s*(delete|remove|drop)(\s+(this|the)\s+(slide|page))?\s*[.!]?\s*$", re.I)
VISUAL_LINE_RE = re.compile(r"^\s*\(?\s*(visual|chart|table|picture|image|kpi|process|timeline|calculated)\b.*\b(unchanged|stays|kept)\b", re.I)

SHOW_VERB_RE = re.compile(r"\b(edit|show|view|see|open|give|send|display|list|change|correct|update)\b", re.I)
SHOW_WHAT_RE = re.compile(r"\b(slides?|pages?|deck|presentation|ppt)\b", re.I)
SHOW_TEXT_RE = re.compile(r"\b(edit|text|content|contents|wording|words)\b", re.I)
SHOW_BLOCK_RE = re.compile(r"\b(to|as|into|chart|graph|picture|image|photo|look|logo|style|theme|dark|minimal|corporate|fresh"
                           r"|add|insert|remove|delete|make|shorter|longer|translate|excel|word|pdf|new|another|why|how)\b|[:?]", re.I)


# ---------------------------------------------------------------- what the user sees

def _numbers(text):
    """Page numbers named in a request: "slide 4", "slides 3-5", "slides 3, 6 and 8"."""
    found = set()
    for a, b in re.findall(r"(\d{1,3})\s*(?:-|–|to|through)\s*(\d{1,3})", text, re.I):
        lo, hi = sorted((int(a), int(b)))
        found.update(range(lo, min(hi, lo + 40) + 1))
    found.update(int(n) for n in re.findall(r"\d{1,3}", text))
    return sorted(found)


def wants_listing(text):
    """"edit slides", "edit slide 4", "show the text of slides 3-5", the button."""
    text = (text or "").strip()
    if not text or len(re.findall(r"\w+", text)) > 10:
        return False
    if text.lower() == EDIT_BUTTON.lower():
        return True
    return bool(SHOW_VERB_RE.search(text) and SHOW_WHAT_RE.search(text) and SHOW_TEXT_RE.search(text)
                and not SHOW_BLOCK_RE.search(text))


def _visual_note(visual):
    if not visual:
        return None
    kind = str(visual.get("type") or "")
    title = visual.get("title") or visual.get("caption")
    if kind in ("chart", "summary_chart"):
        return "Chart" + (f": {title}" if title else "")
    if kind == "calculation":
        return "Calculated chart" + (f": {title}" if title else "")
    if kind in ("image", "picture"):
        return "Picture"
    if kind == "kpis":
        return "KPI cards: " + ", ".join(f"{c.get('value')} {c.get('label') or ''}".strip() for c in visual.get("cards") or [])
    if kind == "flow":
        return ("Timeline: " if visual.get("style") == "timeline" else "Process flow: ") + " → ".join(
            str(st.get("label") or "") for st in visual.get("steps") or [])
    if kind in ("table", "summary_table"):
        return "Table" + (f": {title}" if title else "")
    return "Visual"


def _items(section):
    return [i if isinstance(i, dict) else {"text": str(i)} for i in section.get("items") or []]


def slide_text(slide, number, with_notes=False):
    lines = [f"Slide {number}", f"Title: {slide.get('title') or ''}"]
    if slide.get("subtitle"):
        lines.append(f"Subtitle: {slide['subtitle']}")
    for section in slide.get("sections") or []:
        if section.get("heading"):
            lines.append(f"Section: {section['heading']}")
        lines += [f"- {i.get('text', '')}" for i in _items(section)]
    note = _visual_note(slide.get("visual"))
    if note:
        lines.append(f"({note}, stays as it is)")
    if with_notes and slide.get("notes"):
        lines.append(f"Notes: {slide['notes']}")
    return "\n".join(lines)


def cover_text(plan):
    lines = ["Slide 1", f"Title: {plan.get('title') or ''}"]
    if plan.get("subtitle"):
        lines.append(f"Subtitle: {plan['subtitle']}")
    return "\n".join(lines)


def _pages(plan):
    """[(first page, last page, index in plan["slides"])] for the content slides."""
    agenda = len(plan["slides"]) >= 5
    out, number = [], 3 if agenda else 2
    for i, s in enumerate(plan["slides"]):
        first = s.get("_page") or number
        last = s.get("_page_last") or first
        out.append((first, last, i))
        number = last + 1
    return out


def _agenda_page(plan):
    return 2 if len(plan["slides"]) >= 5 else None


def _closing_page(plan):
    pages = _pages(plan)
    return (pages[-1][1] if pages else 1) + 1


def listing(plan, wanted=None):
    """The messages showing the slides' text (wanted: page numbers, or None for all)."""
    pages = _pages(plan)
    blocks, unknown = [], []
    if not wanted:
        blocks.append(cover_text(plan))
        blocks += [slide_text(plan["slides"][i], first) for first, _, i in pages]
    else:
        for n in wanted:
            if n == 1:
                blocks.append(cover_text(plan))
                continue
            hit = next(((first, i) for first, last, i in pages if first <= n <= last), None)
            if hit and slide_text(plan["slides"][hit[1]], hit[0], True) not in blocks:
                blocks.append(slide_text(plan["slides"][hit[1]], hit[0], with_notes=True))
            elif not hit:
                unknown.append(n)
    if not blocks:
        return None, unknown
    intro = ("Here is the text of your presentation" + (", slide by slide" if not wanted else "") + ". **Copy it, change what "
             "you like, and send it back to me**. You can send only the slides you changed.\n\n"
             "- Keep the *Slide* number line so I know which slide it is.\n"
             "- One point per line, starting with *-*. *Section:* lines are the small headings.\n"
             "- To delete a slide, send its number with the word *delete* under it. To add a slide, use the number after "
             f"the last one (*Slide {_closing_page(plan)}*).\n"
             "- Charts, tables and pictures stay as they are. To change one, just tell me, e.g. *\"make slide "
             f"{pages[0][0] if pages else 2} a pie chart\"*.")
    messages, current = [], []
    for block in blocks:
        if current and len("\n\n".join(current + [block])) > MAX_MESSAGE_CHARS:
            messages.append(current)
            current = []
        current.append(block)
    messages.append(current)
    out = [f"```\n{chr(10).join(chr(10).join([b, '']) for b in m).strip()}\n```" for m in messages]
    out[0] = intro + "\n\n" + out[0]
    return out, unknown


# ---------------------------------------------------------------- reading the user's corrections

def parse(text):
    """[(page number, block)] when the message is edited slide text, else None.
    block: {"delete": True} or {"title", "subtitle", "sections", "notes", "had": set of fields given}."""
    lines = [l for l in (text or "").replace("\r", "").split("\n") if not l.strip().startswith("```")]
    blocks, current = [], None
    for line in lines:
        head = HEADER_RE.match(line)
        if head and (not head.group(2) or FIELD_RE.match(head.group(2)) or len(head.group(2).split()) <= 0):
            current = {"number": int(head.group(1)), "lines": []}
            blocks.append(current)
        elif head and current is None and FIELD_RE.match(head.group(2) or ""):
            current = {"number": int(head.group(1)), "lines": [head.group(2)]}
            blocks.append(current)
        elif current is not None:
            current["lines"].append(line)
        elif line.strip():
            return None                                   # words before the first "Slide n": not an edit
    if not blocks:
        return None
    out = []
    for b in blocks:
        body = [l for l in b["lines"] if l.strip()]
        if len(body) == 1 and DELETE_RE.match(body[0]):
            out.append((b["number"], {"delete": True}))
            continue
        slide = {"title": None, "subtitle": None, "sections": [], "notes": None, "had": set()}
        section, in_notes = None, False
        for line in body:
            if VISUAL_LINE_RE.match(line):
                continue
            field = FIELD_RE.match(line)
            if field:
                key, value = field.group(1).lower(), field.group(2).strip()
                in_notes = False
                if key == "title":
                    slide["title"] = value
                    slide["had"].add("title")
                elif key == "subtitle":
                    slide["subtitle"] = value or None
                    slide["had"].add("subtitle")
                elif key in ("section", "heading"):
                    section = {"heading": value or None, "items": []}
                    slide["sections"].append(section)
                    slide["had"].add("sections")
                else:
                    slide["notes"] = value
                    slide["had"].add("notes")
                    in_notes = True
                continue
            if in_notes:
                slide["notes"] = (slide["notes"] + " " + line.strip()).strip()
                continue
            point = POINT_RE.match(line)
            value = (point.group(1) if point else line).strip()
            if not value:
                continue
            if section is None:
                section = {"heading": None, "items": []}
                slide["sections"].append(section)
            section["items"].append(value)
            slide["had"].add("sections")
        if not slide["had"]:
            return None                                   # "Slide 3" followed by an instruction: an AI change, not an edit
        out.append((b["number"], slide))
    return out if any(("title" in s.get("had", ())) or s.get("delete") for _, s in out) else None


def apply(plan, edits):
    """Apply parsed edits to a copy of the plan: (new plan, [what changed], [problems])."""
    plan = copy.copy(plan)
    plan["slides"] = [copy.copy(s) for s in plan["slides"]]
    pages = _pages(plan)
    agenda, closing = _agenda_page(plan), _closing_page(plan)
    by_page = {}
    for first, last, i in pages:
        for n in range(first, last + 1):
            by_page[n] = i
    changed, problems, deleted, added = [], [], set(), []
    for number, block in edits:
        if number == 1:
            if block.get("delete"):
                problems.append("The cover (slide 1) can't be deleted.")
                continue
            before = (plan.get("title"), plan.get("subtitle"))
            if "title" in block["had"] and block["title"]:
                plan["title"] = block["title"]
            if "subtitle" in block["had"] or "title" in block["had"]:
                plan["subtitle"] = block["subtitle"]
            if (plan.get("title"), plan.get("subtitle")) != before:
                changed.append("the cover")
            continue
        if number == agenda:
            problems.append(f"Slide {number} is the agenda: it is made from the slide titles, so change those instead.")
            continue
        if number in by_page:
            i = by_page[number]
            if block.get("delete"):
                deleted.add(i)
                changed.append(f"deleted slide {pages[[p[2] for p in pages].index(i)][0]}")
                continue
            old = plan["slides"][i]
            new = _merged(old, block)
            if new is None:
                problems.append(f"Slide {number} has no title and no points, so I left it as it was.")
                continue
            if _content(new) != _content(old):
                plan["slides"][i] = new
                changed.append(f"slide {pages[[p[2] for p in pages].index(i)][0]}")
            continue
        if number >= closing and not block.get("delete"):
            new = _merged({"visual": None}, block)
            if new is None or not new.get("title"):
                problems.append(f"New slide {number} needs a *Title:* line, so I didn't add it.")
                continue
            added.append(new)
            changed.append(f"a new slide ({new['title'][:60]})")
            continue
        problems.append(f"There is no slide {number} to {'delete' if block.get('delete') else 'change'}"
                        + (" (that's the closing slide, which is added automatically)." if number == closing else "."))
    plan["slides"] = [s for i, s in enumerate(plan["slides"]) if i not in deleted] + added
    if not plan["slides"]:
        return None, [], ["A presentation needs at least one content slide, so I didn't delete them all."]
    return plan, changed, problems


def _content(slide):
    return (slide.get("title"), slide.get("subtitle"), slide.get("notes"),
            [(s.get("heading"), [i.get("text") for i in _items(s)]) for s in slide.get("sections") or []])


def _merged(old, block):
    """The old slide with the user's text in place (highlight and style kept where a point is unchanged)."""
    new = {k: v for k, v in old.items() if k not in ("_page", "_page_last", "_warnings")}
    if "title" in block["had"]:
        new["title"] = block["title"] or old.get("title")
    if "subtitle" in block["had"] or "title" in block["had"]:
        new["subtitle"] = block["subtitle"]
    if "notes" in block["had"]:
        new["notes"] = block["notes"]
    if "sections" in block["had"] or "title" in block["had"]:
        known = {i.get("text"): i for s in old.get("sections") or [] for i in _items(s)}
        old_sections = old.get("sections") or []
        sections = []
        for n, s in enumerate(block["sections"]):
            items = [{**known[t]} if t in known else {"text": t, "highlight": False} for t in s["items"]]
            if not items:
                continue
            style = (old_sections[n].get("style") if n < len(old_sections) else None) or "bullets"
            sections.append({"heading": s["heading"], "style": style, "items": items})
        new["sections"] = sections
    if not new.get("title") or not (new.get("sections") or new.get("visual")):
        return None
    return new


# ---------------------------------------------------------------- the chat

async def handle(context, get_user_email, connect, gemini_key) -> bool:
    """"edit slides" (shows the text) and edited slide text sent back (rebuilds the deck). False: not for this module."""
    activity = context.activity
    if isinstance(getattr(activity, "value", None), dict) or pm._attachments(activity):
        return False
    text = (getattr(activity, "text", None) or "").strip()
    show = wants_listing(text)
    edits = None if show else parse(text)
    if not show and not edits:
        return False
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    cached = pm._cache.get(conversation_id)
    if cached and time.time() - cached["at"] > pm.CACHE_SECONDS:
        cached = None
    if cached is None:
        if edits or text.lower() == EDIT_BUTTON.lower() or re.search(r"\bslides?\b", text, re.I):
            await context.send_activity("I no longer have your last presentation here (it expired or VIRA was restarted), so I "
                                        "can't edit it. Create it again and I'll keep it ready for changes.")
            return True
        return False
    import access_module
    if not await access_module.allowed_in_turn(context, "presentation", "revise"):
        return True
    user = await pm._ppt_user(context, get_user_email, conversation_id)
    if user is None:
        return True
    plan = cached["plan"]
    if show:
        wanted = [n for n in _numbers(text)] if re.search(r"\d", text) else None
        messages, unknown = listing(plan, wanted)
        if messages is None:
            last = _closing_page(plan) - 1
            await context.send_activity(f"Your presentation has slides 1 to {last} (plus the closing slide). Say e.g. "
                                        f"*\"edit slide {min(3, last)}\"*, or *\"edit slides\"* for all of them.")
            return True
        if unknown:
            messages[0] = f"(Slide {', '.join(map(str, unknown))}: there is no such slide, or it is added automatically.)\n\n" + messages[0]
        for m in messages:
            await context.send_activity(m)
        return True
    new_plan, changed, problems = apply(plan, edits)
    note = "\n".join(f"- {p}" for p in problems)
    if new_plan is None or not changed:
        await context.send_activity(("I didn't find any changes to make." if new_plan is not None else "I couldn't make that change.")
                                    + (f"\n\n{note}" if note else "")
                                    + "\n\nSay *edit slides* to see the current text again.")
        return True

    async def rebuild(chat):
        try:
            content, slide_count = await asyncio.to_thread(pm.build_deck, new_plan, cached["tables"], cached["pictures"],
                                                           pm.generated_by(user))
        except Exception as ex:
            print(f"[PPT edit] Building failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("I couldn't rebuild the presentation with your text. Please try again.")
            return True
        summary = f"Done: {_describe(changed)}. Everything else is unchanged. The new version has **{slide_count} slides**."
        if note:
            summary += "\n\nPlease note:\n" + note
        summary += "\n\nTo edit more, say *edit slides* (or *edit slide 4*), or tell me the change in your own words."
        return await pm.save_and_send_deck(chat, cached["request"], cached["sources"], cached["tables"], cached["pictures"],
                                           new_plan, content, slide_count, [], user, connect, cached, summary=summary)

    await background.run(context, rebuild, "Presentation edit", "Updating your presentation with your text.")
    return True


def _join(parts):
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def _describe(changed):
    """"I updated the cover and slide 3 with your text, deleted slide 9 and added a new slide (Contacts)"."""
    updated = [c for c in changed if not c.startswith(("deleted ", "a new slide"))]
    deleted = [c[len("deleted "):] for c in changed if c.startswith("deleted ")]
    added = [c for c in changed if c.startswith("a new slide")]
    parts = []
    if updated:
        parts.append(f"I updated {_join(updated)} with your text, exactly as you wrote it")
    if deleted:
        parts.append(f"{'deleted' if parts else 'I deleted'} {_join(deleted)}")
    if added:
        parts.append(f"{'added' if parts else 'I added'} {_join(added)}")
    return _join(parts) if len(parts) > 1 else parts[0]
