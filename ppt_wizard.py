"""Presentation set-up in the chat, one question at a time, without a form (Teams and the VIRA web app).

A new presentation request ("make a presentation about phishing", a file with "turn this into slides"...) starts a short
conversation. VIRA asks, each as its own message with tap-to-answer buttons (suggested actions):
  1. logo:    SEEPCO logo | No logo | Upload my own logo (then the user sends the picture)
  2. look:    Corporate | Bold dark | Fresh light | Minimal                        (ppt_design.LOOKS)
              | My own template (then the user sends a .pptx/.potx: ppt_template keeps its masters, layouts and colours)
  3. style:   Text-based | Image-based | Text and images (both: some slides with a large picture, the rest full text;
              the user's pictures where given, AI pictures for the rest)
  4. slides:  5 | 8 | 10 | 12, or any number up to 20 (content slides; cover, agenda and closing come on top)
  5. content: paste it, upload file(s) and pictures, or (with a topic) "Write a first draft"
Anything the request already says is not asked again ("an 8-slide image-based deck in the dark look", a file attached,
"make slides of this" after an answer). "cancel" stops; a message that is clearly something else (a new question or
command) ends the set-up and is handled normally. Then ppt_module builds the deck with the choices (ppt_module._start).

A request with a .pptx/.potx and "template" ("use my template", "in our company template") takes that file as the
template, not as content; "my own template" without the file asks for it.

After a deck is made, "use the dark look", "remove the logo", "use my own logo" (with the picture), "use my template"
(with the file) or "make it
image-based" restyle the last deck: the look and logo are redrawn at once, a change of style re-plans the slides.
"""
import asyncio
import io
import re
import time

from microsoft_agents.activity import Activity, ActivityTypes, CardAction, SuggestedActions

import background
import ppt_design
import ppt_module as pm
import ppt_template
from bounded_cache import BoundedDict

FLOW_SECONDS = 1800
MAX_SLIDES = pm.MAX_SLIDES
# the style question (text / image-based / both) only when VIRA can make pictures (ppt_module.AI_PICTURES); otherwise text-based
STEPS = ("logo", "look", "style", "slides", "content") if pm.AI_PICTURES else ("logo", "look", "slides", "content")
LOOK_BUTTONS = {"corporate": "Corporate", "dark": "Bold dark", "fresh": "Fresh light", "minimal": "Minimal",
                ppt_design.TEMPLATE: "My own template"}
LOGO_BUTTONS = ["SEEPCO logo", "No logo", "Upload my own logo"]
STYLE_BUTTONS = ["Text-based", "Image-based", "Text and images"]
SLIDE_BUTTONS = ["5", "8", "10", "12"]
DRAFT_BUTTON = "Write a first draft"

CANCEL_RE = re.compile(r"^\s*(cancel|stop|never\s*mind|forget it|quit|exit)\W*$", re.I)
SLIDES_RE = re.compile(r"\b(\d{1,2})\s*-?\s*(?:content\s+)?(?:slides?|pages?)\b", re.I)
IMAGE_RE = re.compile(r"\b(image|picture|photo|visual)[- ]?(based|heavy|rich|led)\b|\bwith\s+(?:lots of\s+|many\s+)?"
                      r"(images|pictures|photos|visuals)\b", re.I)
MIXED_RE = re.compile(r"\btext\s*(and|&|\+|with)\s*(images?|pictures?|photos?|visuals?)\b|"
                      r"\b(images?|pictures?|photos?)\s*(and|&|\+)\s*text\b|\bmixed\s+(style|slides|deck)\b", re.I)
BOTH_RE = re.compile(r"\s*(both|mix|mixed|a\s+mix|half\s+and\s+half|both,?\s+please|both\s+of\s+them)\W*", re.I)   # only as the answer
TEXT_RE = re.compile(r"\btext[- ]?(based|only|heavy)\b|\b(no|without)\s+(images|pictures|photos)\b", re.I)
LOOK_WORDS = {ppt_design.TEMPLATE: r"(my\s+|our\s+)?(own\s+)?template", "corporate": r"corporate", "dark": r"(bold\s+)?dark",
              "fresh": r"fresh(\s+light)?|light", "minimal": r"minimal|clean"}
LOOK_IN_REQUEST_RE = re.compile(r"\b(corporate|bold\s+dark|dark|fresh(?:\s+light)?|minimal|clean)\s+(look|theme|style|design)\b"
                                r"|\b(look|theme|style|design)\s*(?:is|:|=|of|to)?\s*(corporate|bold\s+dark|dark|fresh(?:\s+light)?|minimal|clean)\b",
                                re.I)
NO_LOGO_RE = re.compile(r"\b(no|without|remove(?:\s+the)?|drop(?:\s+the)?)\s+(?:a\s+|the\s+)?logo\b|^\s*(no|none)\W*$", re.I)
OWN_LOGO_RE = re.compile(r"\b(my|our)\s+(own\s+)?logo\b|\bupload\b.*\blogo\b|\bown\s+logo\b", re.I)
SEEPCO_RE = re.compile(r"\bseepco\b|\b(company|with(?:\s+the)?)\s+logo\b|^\s*(yes|logo)\W*$", re.I)
DRAFT_RE = re.compile(r"\b(first\s+)?draft\b|\byou\s+write\b|\bwrite\s+it\b", re.I)
RESTYLE_RE = re.compile(r"\b(look|theme|style|design|colou?rs?|logo|template|image[- ]?based|text[- ]?based|text\s+and\s+images)\b",
                        re.I)

_flows = BoundedDict(200)          # conversation id -> the set-up in progress


# ---------------------------------------------------------------- reading answers

def _look_of(text):
    for key, pattern in LOOK_WORDS.items():
        if re.search(rf"\b({pattern})\b", text or "", re.I):
            return key
    return None


def _slides_of(text, alone=False):
    match = SLIDES_RE.search(text or "") or (re.fullmatch(r"\s*(\d{1,2})\s*", text or "") if alone else None)
    if not match:
        return None
    return max(1, min(MAX_SLIDES, int(match.group(1))))


def _style_of(text, alone=False):
    if MIXED_RE.search(text or "") or (alone and BOTH_RE.fullmatch(text or "")):
        return "mixed"
    if TEXT_RE.search(text or "") or re.fullmatch(r"\s*text\W*", text or "", re.I):
        return "text"
    if IMAGE_RE.search(text or "") or re.fullmatch(r"\s*(images?|pictures?|photos?)\W*", text or "", re.I):
        return "image"
    return None


def _logo_of(text):
    if NO_LOGO_RE.search(text or ""):
        return "none"
    if OWN_LOGO_RE.search(text or ""):
        return "own"
    if SEEPCO_RE.search(text or ""):
        return "seepco"
    return None


def choices_in_request(text):
    """The choices a request already states: {"slides", "style", "look", "logo"} (only those found)."""
    found = {}
    slides = _slides_of(text)
    if slides:
        found["slides"] = slides
    style = _style_of(text)
    if style:
        found["style"] = style
    look = LOOK_IN_REQUEST_RE.search(text or "")
    if look:
        found["look"] = _look_of(look.group(0))
    logo = _logo_of(text) if re.search(r"\blogo\b", text or "", re.I) else None
    if logo:
        found["logo"] = logo
    return found


# ---------------------------------------------------------------- the conversation

def _owner(activity):
    return getattr(getattr(activity, "from_property", None), "aad_object_id", None)


def _conversation(activity):
    return getattr(getattr(activity, "conversation", None), "id", None)


def _buttons(activity, options):
    user = getattr(activity, "from_property", None)
    return SuggestedActions(to=[user.id] if user and user.id else [],
                            actions=[CardAction(type="imBack", title=o, value=o) for o in options])


async def _say(context, text, options=None):
    message = Activity(type=ActivityTypes.message, text=text)
    if options:
        message.suggested_actions = _buttons(context.activity, options)
    await context.send_activity(message)


def _next_step(flow):
    for step in STEPS:
        if step == "content":
            if flow["content"] not in (None, "topic") or flow.get("content_chosen"):
                continue
            return step
        if step not in flow["answers"]:
            return step
    return None


async def begin(context, text, files, user, connect, gemini_key, pasted=None):
    """Start the set-up for a new presentation (asks the first open question, or builds at once if nothing is open)."""
    activity = context.activity
    flow = {"owner": _owner(activity), "at": time.time(), "text": text or "", "files": list(files or []), "pasted": pasted,
            "content": "pasted" if pasted else pm.known_content(text, files, user), "answers": choices_in_request(text),
            "user": user, "await_logo": False, "asked": 0}
    if flow["answers"].get("logo") == "own":            # "with my own logo": the picture is still needed
        flow["answers"].pop("logo")
        flow["await_logo"] = True
    template_files = [f for f in flow["files"] if ppt_template.is_template_name(getattr(f, "name", ""))]
    if template_files and ppt_template.TEMPLATE_RE.search(text or ""):    # "make slides about X in my template" + the file
        note = await _take_template(flow, template_files[0])
        flow["files"].remove(template_files[0])
        flow["content"] = "pasted" if pasted else pm.known_content(text, flow["files"], user)
        if note:
            await _say(context, note)
    elif ppt_template.OWN_TEMPLATE_RE.search(text or "") and flow["answers"].get("look") in (None, ppt_design.TEMPLATE):
        flow["answers"].pop("look", None)
        flow["await_template"] = True
    flow["total"] = sum(1 for _ in _open_steps(flow))
    _flows[_conversation(activity)] = flow
    if flow["await_logo"]:
        await _ask_logo_upload(context, flow, first=True)
        return True
    if flow.get("await_template") and _next_step(flow) == "look":
        await _ask_template_upload(context, flow, first=True)
        return True
    return await _continue(context, flow, connect, gemini_key, first=True)


async def _take_template(flow, file):
    """Reads and checks the template file; on success the look is the template and the logo defaults to the template's
    own (none added). Returns a note for the user ("" when fine)."""
    try:
        _, data = await pm._download(file, ppt_template.MAX_TEMPLATE_BYTES)
        about = await asyncio.to_thread(ppt_template.check, data)
    except ppt_template.TemplateError as ex:
        return str(ex)
    except Exception as ex:
        print(f"[PPT set-up] Template not read: {type(ex).__name__}")
        return "I couldn't read that template. Please send it as a .pptx or .potx PowerPoint file under 30 MB."
    flow["answers"]["look"], flow["template_data"], flow["await_template"] = ppt_design.TEMPLATE, data, False
    flow["template_name"] = str(getattr(file, "name", "") or "your template")
    flow["answers"].setdefault("logo", "none")            # the template carries its own logo
    return ""


def _open_steps(flow):
    copy = {**flow, "answers": dict(flow["answers"])}
    while True:
        step = _next_step(copy)
        if step is None:
            return
        yield step
        copy["answers"][step] = True
        if step == "content":
            copy["content_chosen"] = True


async def _continue(context, flow, connect, gemini_key, first=False, note=""):
    step = _next_step(flow)
    if step is None:
        return await _finish(context, flow, connect, gemini_key)
    flow["step"], flow["at"] = step, time.time()
    flow["asked"] += 1
    await _ask(context, flow, step, first, note)
    return True


def _progress(flow):
    return f"**Presentation set-up · {min(flow['asked'], flow['total'])} of {flow['total']}**\n\n" if flow["total"] > 1 else ""


async def _ask(context, flow, step, first=False, note=""):
    intro = ("" if not first else
             "Let's set up your presentation. I'll ask a few quick questions (say *cancel* to stop).\n\n" if flow["total"] > 1 else
             "Let's set up your presentation (say *cancel* to stop).\n\n")
    head = (note + "\n\n" if note else "") + _progress(flow) + intro
    if step == "logo":
        await _say(context, head + "Which **logo** should the slides carry?", LOGO_BUTTONS)
    elif step == "look":
        await _say(context, head + "Which **look** would you like?\n\n"
                   "- **Corporate**: white with SEEPCO blue and orange\n- **Bold dark**: dark navy with bright accents\n"
                   "- **Fresh light**: soft light background, teal and indigo\n- **Minimal**: black and white with one blue accent\n"
                   "- **My own template**: send your PowerPoint template (.pptx or .potx) and I'll use its layouts, colours and logo",
                   list(LOOK_BUTTONS.values()))
    elif step == "style":
        await _say(context, head + "**Text-based**, **image-based**, or **both**?\n\n- **Text-based**: full text, with charts, tables and diagrams where the "
                   "content needs them\n- **Image-based**: large pictures and fewer words on most slides\n- **Text and images**: "
                   "a mix, some slides with a large picture, the rest full text\n\nPictures are your own if you upload them with "
                   "the content, and made by VIRA for the rest.", STYLE_BUTTONS)
    elif step == "slides":
        await _say(context, head + f"How many **content slides**? Tap one or type any number up to {MAX_SLIDES}. The cover, "
                   "agenda and closing slides are added on top.", SLIDE_BUTTONS)
    elif step == "content":
        topic = pm.topic_of(flow["text"])
        text = (head + "Last step, the **content**. Paste it in your next message (points, notes, text or figures), or upload "
                "the file(s): Word, PDF, PowerPoint, Excel, CSV or text, up to 3, plus up to 5 PNG/JPG pictures to use on the slides.")
        if topic:
            await _say(context, text + f"\n\nOr tap **{DRAFT_BUTTON}** and I'll draft it from general knowledge about *{topic}*.",
                       [DRAFT_BUTTON])
        else:
            await _say(context, text + "\n\nOr tell me the topic and I'll write a first draft.")


async def _ask_logo_upload(context, flow, first=False):
    flow["step"], flow["await_logo"], flow["at"] = "logo", True, time.time()
    flow["asked"] += 1
    intro = "Let's set up your presentation (say *cancel* to stop).\n\n" if first else ""
    await _say(context, _progress(flow) + intro + "Please send your **logo** as a PNG or JPG picture in your next message. "
               "A white background is removed automatically.", ["SEEPCO logo", "No logo"])


async def _ask_template_upload(context, flow, first=False):
    flow["step"], flow["await_template"], flow["at"] = "look", True, time.time()
    flow["asked"] += 1
    intro = "Let's set up your presentation (say *cancel* to stop).\n\n" if first else ""
    await _say(context, _progress(flow) + intro + "Please send your **PowerPoint template** (.pptx or .potx, up to 30 MB) in your "
               "next message. I'll keep its backgrounds, logo and colours and lay the slides out on it.",
               [v for k, v in LOOK_BUTTONS.items() if k != ppt_design.TEMPLATE])


async def _logo_from(files):
    """The first picture among the files, as bytes, or None."""
    for f in files:
        if pm._is_picture(getattr(f, "name", "")):
            try:
                _, data = await pm._download(f, pm.MAX_PICTURE_BYTES)
                if len(data) > pm.MAX_PICTURE_BYTES:
                    return None
                from PIL import Image
                Image.open(io.BytesIO(data)).verify()
                return data
            except Exception as ex:
                print(f"[PPT set-up] Logo not read: {type(ex).__name__}: {ex}")
                return None
    return None


async def handle(context, get_user_email, connect, gemini_key) -> bool:
    """Answers to the set-up questions, and look / logo changes of the last deck. False: not for this module."""
    activity = context.activity
    if isinstance(getattr(activity, "value", None), dict):
        return False
    conversation_id = _conversation(activity)
    flow = _flows.get(conversation_id)
    if flow and (flow["owner"] != _owner(activity) or time.time() - flow["at"] > FLOW_SECONDS):
        _flows.pop(conversation_id, None)
        flow = None
    if flow is None:
        return await _restyle(context, get_user_email, connect, gemini_key)
    text = (getattr(activity, "text", None) or "").strip()
    files = pm._attachments(activity)
    if CANCEL_RE.match(text):
        _flows.pop(conversation_id, None)
        await context.send_activity("Okay, I've stopped setting up the presentation. Ask me again any time.")
        return True
    step = flow["step"]
    answered, note = await _apply(flow, step, text, files)
    if answered is None:                                  # something else entirely: end the set-up, handle it normally
        _flows.pop(conversation_id, None)
        return False
    if answered == "upload":
        flow["asked"] -= 1                                # same question, now waiting for the picture
        await _ask_logo_upload(context, flow)
        return True
    if answered == "template":
        flow["asked"] -= 1                                # same question, now waiting for the template file
        await _ask_template_upload(context, flow)
        return True
    if not answered:
        flow["asked"] -= 1
        return await _continue(context, flow, connect, gemini_key, note=note or "Please choose one of the options below.")
    return await _continue(context, flow, connect, gemini_key, note=note)


async def _apply(flow, step, text, files):
    """(True | False | "upload" | "template" | None, note): answered, not understood, logo picture or template file awaited,
    or not an answer at all."""
    answers = flow["answers"]
    templates = [f for f in files if ppt_template.is_template_name(getattr(f, "name", ""))]
    if templates and (step == "look" and flow.get("await_template") or ppt_template.TEMPLATE_RE.search(text)):
        note = await _take_template(flow, templates[0])
        if note:
            return False, note
        rest = [f for f in files if f is not templates[0]]
        done = "Got your template, " + flow["template_name"] + "."
        if step == "content" and not rest:                # the template, but the content is still to come
            return False, done
        if rest or step != "look":                        # content came with it, or another question was open
            answered, more = await _apply(flow, step, "" if step == "look" else text, rest)
            return (True if step == "look" else answered), (done + " " + more).strip()
        return True, done
    pictures_only = bool(files) and all(pm._is_picture(getattr(f, "name", "")) for f in files)
    if step == "logo" and files and (flow["await_logo"] or pictures_only):
        data = await _logo_from(files)
        if data is None:
            return False, "I couldn't read that picture. Please send the logo as a PNG or JPG (up to 15 MB)."
        answers["logo"], flow["logo_data"], flow["await_logo"] = "own", data, False
        return True, "Got your logo."
    if files and step != "content":                       # the content came early: keep it, carry on with the questions
        flow["files"] += files
        if not flow.get("content_chosen") and flow["content"] in (None, "topic"):
            flow["total"] = max(1, flow["total"] - 1)     # the content question is no longer needed
        flow["content"], flow["content_chosen"] = "files", True
        note = "Thanks, I'll use " + ", ".join(str(getattr(f, "name", "the file")) for f in files) + "."
        answered, _ = await _apply(flow, step, text, [])  # an answer typed with the file still counts
        if answered is True:
            return True, note
        if text and answered is None:                     # words about the content, not an answer
            flow["text"] = (flow["text"] + "\n" + text).strip()
        return False, note
    if step == "logo":
        logo = _logo_of(text)
        if logo == "own":
            return "upload", ""
        if logo:
            answers["logo"], flow["await_logo"] = logo, False
            return True, ""
    elif step == "look":
        look = _look_of(text)
        if look == ppt_design.TEMPLATE:
            return "template", ""
        if look:
            answers["look"], flow["await_template"] = look, False
            return True, ""
    elif step == "style":
        style = _style_of(text, alone=True)
        if style:
            answers["style"] = style
            return True, ""
    elif step == "slides":
        slides = _slides_of(text, alone=True)
        if slides:
            answers["slides"] = slides
            return True, ""
    elif step == "content":
        if files:
            flow["files"] += files
            if text:
                flow["text"] = (flow["text"] + "\n" + text).strip()
            flow["content"], flow["content_chosen"] = "files", True
            return True, ""
        if DRAFT_RE.search(text) and pm.topic_of(flow["text"]):
            flow["content"], flow["content_chosen"] = "topic", True
            return True, ""
        if pm._looks_like_topic(text) and len(re.findall(r"\w+", text)) <= 8:
            flow["text"] = f"{flow['text']} about {re.sub(r'^(about|on)\s+', '', text, flags=re.I)}"
            flow["content"], flow["content_chosen"] = "topic", True
            return True, ""
        if len(re.findall(r"\w+", text)) >= 3 and not pm.COMMAND_RE.match(text):
            flow["pasted"] = text
            flow["content"], flow["content_chosen"] = "pasted", True
            return True, ""
        if pm.COMMAND_RE.match(text) or text.endswith("?"):
            return None, ""
        return False, "Please paste the content, upload the file(s), or tell me the topic."
    is_command = bool(pm.COMMAND_RE.match(text)) and not re.fullmatch(r"\s*(yes|no|ok|okay)\W*", text, re.I)
    if is_command or text.endswith("?") or len(re.findall(r"\w+", text)) > 12:
        return None, ""
    return False, ""


async def _finish(context, flow, connect, gemini_key):
    _flows.pop(_conversation(context.activity), None)
    answers = flow["answers"]
    design = {"look": answers.get("look") or "corporate", "style": answers.get("style") or "text",
              "slides": answers.get("slides"), "logo": answers.get("logo") or "seepco", "logo_data": flow.get("logo_data")}
    if design["look"] == ppt_design.TEMPLATE:
        if flow.get("template_data"):
            design["template_data"] = flow["template_data"]
        else:                                             # never happens through the questions; a safe default
            design["look"] = "corporate"
    slides = f" with {design['slides']} content slides" if design.get("slides") else ""
    await context.send_activity(f"Great, I'm creating your presentation: {ppt_design.describe(design)}{slides}.")
    text = flow["text"]
    if flow["content"] == "topic" and not pm.topic_of(text):
        text += " about the topic above"
    return await pm._start(context, "new", text, flow["files"], None, flow["user"], connect, gemini_key, design=design,
                           pasted=flow.get("pasted"))


# ---------------------------------------------------------------- changing the look of the last deck

async def _restyle(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    if not text or not RESTYLE_RE.search(text) or len(re.findall(r"\w+", text)) > 15:
        return False
    cached = pm._cache.get(_conversation(activity))
    if not cached or time.time() - cached["at"] > pm.CACHE_SECONDS:
        return False
    files = pm._attachments(activity)
    current = {**ppt_design.DEFAULT_DESIGN, **(cached.get("design") or cached["plan"].get("_design") or {})}
    look = LOOK_IN_REQUEST_RE.search(text) or (re.search(r"\b(look|theme|design|colou?rs?)\b", text, re.I) and _look_of(text))
    look = _look_of(look.group(0)) if hasattr(look, "group") else look
    logo = _logo_of(text) if re.search(r"\blogo\b", text, re.I) else None
    style = _style_of(text)
    template_files = [f for f in files if ppt_template.is_template_name(getattr(f, "name", ""))]
    wants_template = bool(ppt_template.TEMPLATE_RE.search(text)) and not pm.NEW_DECK_RE.search(text)
    if wants_template:
        look = None
    if not (look or logo or style or wants_template):
        return False
    import access_module
    if not await access_module.allowed_in_turn(context, "presentation", "revise"):
        return True
    design = dict(current)
    if wants_template:
        if not template_files:
            await context.send_activity("Please send your PowerPoint template (.pptx or .potx) together with your message, e.g. "
                                        "*\"use my template\"* with the file attached.")
            return True
        flow = {"answers": {}}
        note = await _take_template(flow, template_files[0])
        if note:
            await context.send_activity(note)
            return True
        design["look"], design["template_data"] = ppt_design.TEMPLATE, flow["template_data"]
        if not logo:
            design["logo"], design["logo_data"] = "none", None
    if look:
        design["look"] = look
        design.pop("template_data", None)
    if logo == "own":
        data = await _logo_from(files)
        if data is None:
            await context.send_activity("Please send your logo as a PNG or JPG picture together with your message, e.g. "
                                        "*\"use my own logo\"* with the picture attached.")
            return True
        design["logo"], design["logo_data"] = "own", data
    elif logo:
        design["logo"], design["logo_data"] = logo, None
    user = await pm._ppt_user(context, get_user_email, _conversation(activity))
    if user is None:
        return True
    if style and style != current.get("style"):            # text / image based / both: the slides are planned again
        design["style"] = style
        await background.run(context, lambda chat: pm._plan_build_send(chat, text, cached["sources"], cached["tables"], user,
                                                                       connect, gemini_key, previous=cached,
                                                                       pictures=cached.get("pictures") or {}, design=design),
                             "Presentation restyle")
        return True

    async def redraw(chat):
        await background.status(chat, "Updating the design of your presentation.")
        plan = cached["plan"]
        plan["_design"] = design
        footer = pm.generated_by(user)
        content, count = await asyncio.to_thread(pm.build_deck, plan, cached["tables"], cached.get("pictures") or {}, footer)
        await pm.save_and_send_deck(chat, cached["request"], cached["sources"], cached["tables"], cached.get("pictures") or {},
                                    plan, content, count, [], user, connect, cached,
                                    summary=f"Here's your presentation with the new design: {ppt_design.describe(design)}.")
    await background.run(context, redraw, "Presentation restyle")
    return True
