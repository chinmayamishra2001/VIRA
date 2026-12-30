import asyncio
import base64
import hashlib
import io
import json
import os
import re
import time
import urllib.parse

import aiohttp
from microsoft_agents.activity import Activity, ActivityTypes, Attachment

import background
import org_render as orr
import ppt_module as pm
from ld_module import FILE_CONSENT_CARD, _is_personal_chat

ORG_RE = re.compile(r"\b(org(?:ani[sz]ation(?:al)?)?[\s-]*(?:chart|structure|tree|hierarchy|diagram)s?|organo?grams?|"
                    r"reporting\s+(?:structure|lines?|hierarchy)|who\s+reports\s+to)\b", re.I)
TARGET_RE = re.compile(r"\b(?:for|of|under|in)\s+(?:the\s+)?(.+?)\s*(?:department|dept|team|division|unit)?\s*[?.!]*$", re.I)
FILLER_RE = re.compile(r"\b(please|pls|kindly|show|give|get|send|create|make|generate|build|prepare|draw|me|my|us|the|a|an|"
                       r"in|as|pdf|ppt|pptx|powerpoint|excel|format|formats|template|like|this|that|same|and|with|of|for|"
                       r"png|jpg|jpeg|image|images|picture|pictures|photo|word|docx|doc|html|htm|web|webpage|page|"
                       r"interactive|browser|file|files|also|both|too|version)\b", re.I)
MY_RE = re.compile(r"\b(?:my|our)\s+(?:team|org|organi[sz]ation|department|dept|reports|reportees|structure)\b", re.I)
CACHE_SECONDS = 1800
GRAPH = "https://graph.microsoft.com/v1.0"
USER_FIELDS = "id,displayName,givenName,surname,mail,jobTitle,department,employeeId,accountEnabled,userType,companyName"
NOT_PERSON_RE = re.compile(r"\b(no-?reply|noreply|invoices?|mailbox|support|team|test|admin|service|helpdesk|pulse|automation|connect|erp|sap|signavio|powerapp|power\s*bi|development|project|management|digitali[sz]ation)\b", re.I)
UPLOAD_SECONDS = 12 * 3600
_uploaded = {}
_newer = {}
SHEET_TYPES = (".xlsx", ".xlsm", ".csv")
MAX_AD_PEOPLE = 400
_master = {"at": 0.0, "positions": None, "name": None}

PAGE_PROMPT = """This image is one page of an organisation chart. List every position box on it.
Return ONE JSON object: {"title": "<page title or null>", "stated_total": <total headcount printed on the page, or null>,
"positions": [{"key": "<unique short id on this page, e.g. A1>", "employee_id": "<id printed in the box, or empty>",
"name": "<person's name printed in the box, or empty when the box says TBH or vacant>", "role": "<role printed in the box>",
"reports_to": "<key of the box it connects up to, or null for the top box>", "category": "expat | national | baroda | other",
"vacant": true|false}]}
- Follow only the SOLID connector lines to decide reports_to. Dashed or dotted lines are secondary links: ignore them for
  reports_to. A box that is joined to the page only by dashed lines gets reports_to null.
- Colours: solid orange box = expat (Nigeria); solid green = national; solid blue = Baroda; a white box with a coloured
  border is a vacant (TBH) position of that colour's category. If the page has its own legend, follow that legend.
- Copy names, IDs and roles exactly as printed. Never guess: leave a field empty when it is not printed."""

TEXT_PROMPT = """The text below comes from a file that describes an organisation structure. List every position in it.
Return ONE JSON object: {"title": "<department or chart title, or null>", "positions": [{"key": "<unique short id>",
"employee_id": "<id or empty>", "name": "<name, or empty when vacant>", "role": "<role>", "reports_to": "<key of the
manager's position, or null>", "category": "expat | national | baroda | other", "vacant": true|false}]}
Copy names, IDs and roles exactly as written. Never guess: leave a field empty when it is not in the text.

TEXT:
"""

MAP_PROMPT = """These are the column headers of a spreadsheet that lists an organisation's people, with three sample rows.
Tell me which column holds each field. Return ONE JSON object with column numbers (0-based) or null:
{"name": n, "employee_id": n, "role": n, "parent": n, "category": n, "status": n, "department": n, "team": n, "key": n}
"parent" is the column that names or identifies each person's manager.

"""


SHORT_REQUEST = 400
MAX_TARGET = 80


def request_part(text):
    text = (text or "").strip()
    if len(text) <= SHORT_REQUEST:
        return text
    return next((line.strip() for line in text.splitlines() if line.strip()), "")[:SHORT_REQUEST]


def wants_org(text):
    return bool(ORG_RE.search(request_part(text)))


def target_of(text):
    rest = ORG_RE.sub(" ", text or "")
    match = TARGET_RE.search(rest)
    candidate = match.group(1) if match else rest
    candidate = FILLER_RE.sub(" ", candidate)
    candidate = re.sub(r"[^\w\s&./'-]", " ", candidate)
    return re.sub(r"\s+", " ", candidate).strip(" -.")


async def handle_org_activity(context, get_user_email, connect, gemini_key) -> bool:
    activity = context.activity
    text = (getattr(activity, "text", None) or "").strip()
    owner = getattr(getattr(activity, "from_property", None), "aad_object_id", None)
    if not text or not wants_org(text):
        _note_new_file(activity, owner)
        return False
    if not _is_personal_chat(activity) or not owner:
        await context.send_activity("Org charts can only be created in a 1:1 chat with VIRA.")
        return True
    files = pm._attachments(activity)
    sender = getattr(activity, "from_property", None)
    user = {"email": await get_user_email(context, []), "object_id": owner, "name": getattr(sender, "name", None),
            "conversation_id": getattr(getattr(activity, "conversation", None), "id", None)}
    if files:
        await background.run(context, lambda chat: _from_upload(chat, text, files, user, connect, gemini_key), "Org chart",
                             "Reading your file to build the org chart...")
        return True
    target = target_of(request_part(text))
    if MY_RE.search(request_part(text)):
        target = user["name"] or user["email"] or target
    if not target or len(target) > MAX_TARGET:
        await context.send_activity("Whose org structure should I prepare? Tell me a person or a department, e.g. "
                                    "*\"Show the org structure for Digitalization\"* or *\"org chart of Kaushik Yadav\"*.")
        return True
    await background.run(context, lambda chat: _from_lookup(chat, text, target, user, connect), "Org chart",
                         f"Preparing the org structure for {target}...")
    return True


def _norm(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _find(positions, target):
    wanted = _norm(target)
    by_key, children = orr.build_tree(positions)
    in_dept = [p for p in positions if wanted and (_norm(p.get("department")) == wanted or _norm(p.get("team")) == wanted)]
    if not in_dept and wanted:
        pattern = re.compile(r"(?<![a-z0-9])" + re.escape(wanted) + r"(?![a-z0-9])")
        teams = [p for p in positions if pattern.search(_norm(p.get("team")))]
        if teams:
            members = {p["key"] for p in teams}
            heads = [p["key"] for p in teams if p.get("parent") not in members]
            title = teams[0].get("team")
            dept = teams[0].get("department") or ""
            if dept and dept.lower() not in str(title).lower():
                title = f"{dept} – {title}"
            manager = by_key[heads[0]].get("parent") if len(heads) == 1 and by_key[heads[0]].get("parent") in by_key else None
            return heads, manager, str(title).upper(), []
        in_dept = [p for p in positions if pattern.search(_norm(p.get("department")))]
    if in_dept:
        keys = {p["key"] for p in in_dept}
        roots = [p["key"] for p in in_dept if p.get("parent") not in keys]
        title = (in_dept[0].get("team") if _norm(in_dept[0].get("team")) == wanted else in_dept[0].get("department")) or target
        return roots, None, str(title).upper(), []
    people = [p for p in positions if not orr.is_vacant(p) and (_norm(p.get("name")) == wanted
                                                                 or _norm(p.get("employee_id")) == wanted)]
    if not people:
        words = wanted.split()
        people = [p for p in positions if not orr.is_vacant(p) and words and all(w in _norm(p.get("name")) for w in words)]
    names = sorted({p.get("name") for p in people})
    if len(names) > 1:
        return [], None, None, names[:6]
    if people:
        person = people[0]
        dept = person.get("department") or ""
        title = person.get("team") or _join(dept, person.get("role")) or person.get("name")
        return [person["key"]], person.get("parent") if person.get("parent") in by_key else None, str(title).upper(), []
    return [], None, None, []


def _join(department, role):
    department, role = str(department or "").strip(), str(role or "").strip()
    if not department:
        return role
    if not role or department.lower() in role.lower():
        return department
    return f"{department} – {role}"


def _share_id(url):
    return "u!" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


async def _graph_get(session, url, raw=False):
    for attempt in range(4):
        async with session.get(url) as resp:
            if resp.status == 429 or resp.status >= 500:
                await asyncio.sleep(int(resp.headers.get("Retry-After", "3")))
                continue
            if resp.status == 404:
                return None
            if resp.status != 200:
                raise ValueError(f"Graph HTTP {resp.status}")
            return await resp.read() if raw else await resp.json()
    raise ValueError("Graph kept throttling")


async def _session():
    import clients
    token = await clients.get_graph_token()
    if not token:
        raise ValueError("No Graph token")
    return aiohttp.ClientSession(headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"},
                                 timeout=aiohttp.ClientTimeout(total=120))


async def _can_open(email, file_name):
    import knowledge
    from config import AZURE_SEARCH_API_KEY, AZURE_SEARCH_SERVICE_ENDPOINT
    oid, groups = await knowledge.fetch_user_security_groups(email)
    if not oid:
        return False, "unknown_user"
    url = f"{AZURE_SEARCH_SERVICE_ENDPOINT.rstrip('/')}/indexes/{knowledge.knowledge_index()}/docs/search?api-version=2024-07-01"
    safe = file_name.replace("'", "''")
    headers = {"Content-Type": "application/json", "api-key": AZURE_SEARCH_API_KEY}
    async with aiohttp.ClientSession() as session:
        totals = []
        for flt in (f"title eq '{safe}'", f"title eq '{safe}' and ({knowledge.knowledge_security_filter(oid, groups)})"):
            async with session.post(url, headers=headers, json={"search": "*", "filter": flt, "top": 0, "count": True},
                                    timeout=60) as resp:
                totals.append((await resp.json()).get("@odata.count", 0) if resp.status == 200 else 0)
    if not totals[0]:
        return False, "not_indexed"
    return totals[1] > 0, "no_access" if not totals[1] else "ok"


async def _load_master(email):
    location = os.getenv("ORG_MASTER_FILE", "").strip()
    if not location:
        return None, "not_configured"
    async with await _session() as session:
        if not _master["name"] or time.time() - _master["at"] > CACHE_SECONDS:
            item = await _graph_get(session, f"{GRAPH}/shares/{_share_id(location)}/driveItem?$select=name")
            if not item:
                return None, "missing"
            content = await _graph_get(session, f"{GRAPH}/shares/{_share_id(location)}/driveItem/content", raw=True)
            _, tables = await asyncio.to_thread(pm.read_xlsx, item["name"], content)
            candidates = [orr.read_master([t.header] + t.rows) for t in tables if t.rows]
            candidates = [c for c in candidates if c]
            positions = max(candidates, key=lambda c: (round(orr.link_score(c), 1), len(c))) if candidates else []
            _master.update(at=time.time(), positions=positions, name=item["name"])
    allowed, reason = await _can_open(email, _master["name"])
    if not allowed:
        return None, reason
    return _master["positions"], "ok"


def _ad_position(user, parent=None):
    return {"key": user["id"], "employee_id": user.get("employeeId") or "", "name": user.get("displayName") or "",
            "role": user.get("jobTitle") or "", "parent": parent, "category": "other", "vacant": False,
            "department": user.get("department") or "", "team": "", "notes": ""}


def _member(user):
    if user.get("userType", "Member") != "Member" or user.get("accountEnabled", True) is False:
        return False
    if "givenName" in user or "surname" in user:
        if not (user.get("givenName") or user.get("surname")):
            return False
    return not NOT_PERSON_RE.search(str(user.get("displayName") or ""))


async def _from_ad(target):
    quoted = target.replace("'", "''")
    async with await _session() as session:
        url = (f"{GRAPH}/users?$filter=" + urllib.parse.quote(f"department eq '{quoted}'") + f"&$select={USER_FIELDS}"
               "&$expand=manager($select=id)&$top=999")
        members = []
        while url and len(members) < MAX_AD_PEOPLE * 5:
            data = await _graph_get(session, url) or {}
            members += [u for u in data.get("value", []) if _member(u)]
            url = data.get("@odata.nextLink")
        if members:
            ids = {u["id"] for u in members}
            positions = [_ad_position(u, (u.get("manager") or {}).get("id")) for u in members]
            for p in positions:
                if p["parent"] not in ids:
                    p["parent"] = None
            roots = [p["key"] for p in positions if not p["parent"]]
            return positions, roots, None, target.upper(), []
        flt = urllib.parse.quote(f"startswith(displayName,'{quoted}') or startswith(mail,'{quoted}')")
        found = [u for u in ((await _graph_get(session, f"{GRAPH}/users?$filter={flt}&$select={USER_FIELDS}&$top=10")
                              or {}).get("value", [])) if _member(u)]
        if not found:
            search = urllib.parse.quote(f'"displayName:{target}"')
            found = [u for u in ((await _graph_get(session, f"{GRAPH}/users?$search={search}&$select={USER_FIELDS}&$top=10")
                                  or {}).get("value", [])) if _member(u)]
        names = sorted({u.get("displayName") for u in found})
        if len(names) > 1:
            return [], [], None, None, names[:6]
        if not found:
            return [], [], None, None, []
        person = found[0]
        positions = {person["id"]: _ad_position(person)}
        manager = await _graph_get(session, f"{GRAPH}/users/{person['id']}/manager?$select={USER_FIELDS}")
        manager_key = None
        if manager and manager.get("id"):
            positions[manager["id"]] = _ad_position(manager)
            positions[person["id"]]["parent"] = manager["id"]
            manager_key = manager["id"]
        level = [person["id"]]
        for depth in range(3):
            nxt = []
            for uid in level:
                if len(positions) >= MAX_AD_PEOPLE:
                    break
                data = await _graph_get(session, f"{GRAPH}/users/{uid}/directReports?$select={USER_FIELDS}&$top=999") or {}
                for u in data.get("value", []):
                    if u.get("id") and u["id"] not in positions and _member(u):
                        positions[u["id"]] = _ad_position(u, uid)
                        nxt.append(u["id"])
            level = nxt
        dept = person.get("department") or ""
        title = _join(dept, person.get("jobTitle")) or person.get("displayName")
        return list(positions.values()), [person["id"]], manager_key, str(title).upper(), []


def remember_upload(user, positions, name):
    now = time.time()
    for key in [k for k, v in _uploaded.items() if now - v["at"] > UPLOAD_SECONDS]:
        _uploaded.pop(key, None)
    if user.get("conversation_id") and user.get("object_id"):
        _uploaded[user["conversation_id"]] = {"at": now, "owner": user["object_id"], "positions": positions, "name": name}
        _newer.pop(user["conversation_id"], None)


def _note_new_file(activity, owner):
    conversation_id = getattr(getattr(activity, "conversation", None), "id", None)
    if not owner or not conversation_id or not _is_personal_chat(activity):
        return
    now = time.time()
    for key in [k for k, v in _newer.items() if now - v["at"] > UPLOAD_SECONDS]:
        _newer.pop(key, None)
    sheets = [a for a in pm._attachments(activity)
              if os.path.splitext(str(getattr(a, "name", "") or "").lower())[1] in SHEET_TYPES]
    if sheets:
        _newer[conversation_id] = {"at": now, "owner": owner, "file": sheets[-1]}


async def _use_newer_file(user):
    item = _newer.get(user.get("conversation_id"))
    if not item or item["owner"] != user.get("object_id") or time.time() - item["at"] > UPLOAD_SECONDS:
        return
    name, data = await pm._download(item["file"], pm.MAX_FILE_BYTES)
    _, tables = await pm.read_source(name, data, None)
    found = [p for p in (orr.read_master([t.header] + t.rows) for t in tables if t.rows)
             if p and 2 * sum(1 for q in p if q.get("parent")) >= len(p)]
    if found:
        remember_upload(user, max(found, key=lambda p: (round(orr.link_score(p), 1), len(p))), name)
    elif _newer.get(user["conversation_id"]) is item:
        _newer.pop(user["conversation_id"], None)


def _recall_upload(user):
    item = _uploaded.get(user.get("conversation_id"))
    if item and item["owner"] == user.get("object_id") and time.time() - item["at"] <= UPLOAD_SECONDS:
        return item
    return None


async def _from_lookup(chat, request, target, user, connect):
    note = ""
    roots, manager, title, choices = ([], None, None, [])
    positions, reason = None, "not_configured"
    try:
        await _use_newer_file(user)
    except Exception as ex:
        print(f"[ORG] Newer upload not read: {type(ex).__name__}: {ex}")
        await chat.send_activity("You uploaded a newer spreadsheet, but I couldn't open it, so I haven't used your older file. "
                                 "Please attach the new file again in the same message as your org chart request.")
        return True
    upload = _recall_upload(user)
    if upload:
        roots, manager, title, choices = _find(upload["positions"], target)
        if roots or choices:
            positions = upload["positions"]
            note = f"This chart is built from the file you uploaded in this chat ({upload['name']})."
    if not roots and not choices:
        try:
            positions, reason = await _load_master(user["email"])
        except Exception as ex:
            print(f"[ORG] Master file not read: {type(ex).__name__}: {ex}")
            reason = "error"
        if positions:
            roots, manager, title, choices = _find(positions, target)
    if not roots and not choices:
        try:
            positions, roots, manager, title, choices = await _from_ad(target)
        except Exception as ex:
            print(f"[ORG] Directory lookup failed: {type(ex).__name__}: {ex}")
            await chat.send_activity("I couldn't read the directory just now. Please try again in a moment.")
            return True
        if roots:
            note = {"not_configured": "The HR org master file isn't connected yet, so this chart is built from the "
                                      "Microsoft 365 directory (AD).",
                    "no_access": "You don't have access to the HR org master file, so this chart is built from the "
                                 "Microsoft 365 directory (AD).",
                    "not_indexed": "The HR org master file isn't available to me yet, so this chart is built from the "
                                   "Microsoft 365 directory (AD).",
                    "missing": "The HR org master file couldn't be found, so this chart is built from the Microsoft 365 "
                               "directory (AD).",
                    "error": "The HR org master file couldn't be read, so this chart is built from the Microsoft 365 "
                             "directory (AD).",
                    "ok": f"{target} isn't in the HR org master file, so this chart is built from the Microsoft 365 "
                          "directory (AD)."}.get(reason, "This chart is built from the Microsoft 365 directory (AD).")
            note += (" AD has no employee IDs, Expat/National/Baroda categories or vacant positions, and shows AD job "
                     "titles, so all boxes use one neutral colour. For the coloured chart with IDs, upload your employee "
                     "Excel here (or ask HR to connect the org master file) and ask again.")
    if choices:
        await chat.send_activity("I found more than one match. Which one do you mean?\n\n" +
                                 "\n".join(f"- {name}" for name in choices))
        return True
    if not roots:
        await chat.send_activity(f"I couldn't find a person or department called **{target}**. Please check the spelling, "
                                 "or use the person's full name or the department name.")
        return True
    return await _render_and_send(chat, request, positions, roots, manager, title, user, connect, note, master=False)


FORMATS = {
    "png": re.compile(r"\b(png|jpe?g|images?|pictures?|photos?|snapshots?|screenshots?)\b", re.I),
    "docx": re.compile(r"\b(word|docx|doc)\b", re.I),
    "html": re.compile(r"\b(html?|web\s*page|webpage|interactive|browser)\b", re.I),
    "pdf": re.compile(r"\bpdf\b", re.I),
    "pptx": re.compile(r"\b(ppt|pptx|power\s*point|slides?|deck)\b", re.I),
    "xlsx": re.compile(r"\b(excel|xlsx|spreadsheet)\b", re.I),
}
SOURCE_RE = re.compile(r"\b(?:from|using|with|of|based\s+on)\s+(?:the|this|that|my|attached|uploaded|above)?\s*"
                       r"(?:excel|xlsx|csv|pdf|picture|image|photo|file|spreadsheet|sheet|document|doc|word)\b", re.I)
LABELS = {"pdf": "PDF", "pptx": "PowerPoint", "xlsx": "Excel", "png": "PNG picture", "zip": "PNG pictures (zip)",
          "docx": "Word", "html": "interactive web page"}


def _display(title):
    words = []
    for word in str(title).split():
        words.append(word if len(word) <= 4 and word.isalpha() and word.isupper() else word.capitalize())
    return " ".join(words)


def wanted_formats(text, upload=False):
    text = SOURCE_RE.sub(" ", text or "")
    found = [fmt for fmt, pattern in FORMATS.items() if pattern.search(text)]
    if not found:
        found = ["pdf", "pptx"]
    if upload and "xlsx" not in found:
        found.append("xlsx")
    return found


async def _render_and_send(chat, request, positions, roots, manager, title, user, connect, note, master, extra=None):
    import doc_module as dm
    footer = pm.generated_by(user)
    formats = wanted_formats(request, upload=master)
    pages, skipped = [], 0
    by_key, children = orr.build_tree(positions)
    teams = [r for r in roots if children.get(r)] or roots[:1]
    singles = [r for r in roots if r not in teams]
    for root in teams:
        built, missed = await asyncio.to_thread(orr.layout, positions, root, title,
                                                manager if len(roots) == 1 else None, None, footer)
        pages += built
        skipped += missed
        if len(pages) >= orr.MAX_PAGES:
            break
    if singles:
        pages += await asyncio.to_thread(orr.layout_list, positions, singles, title, footer)
    pages = pages[:orr.MAX_PAGES + 3]
    keys = []
    for root in roots:
        for key in orr.subtree(root, children):
            if key not in keys:
                keys.append(key)
    if manager and manager in by_key and manager not in keys:
        keys.insert(0, manager)
    pdf = await asyncio.to_thread(orr.render_pdf, pages)
    images = await asyncio.to_thread(orr.render_png, pdf) if ("png" in formats or "docx" in formats) else []
    files = []
    for fmt in formats:
        if fmt == "pdf":
            files.append(("pdf", pdf))
        elif fmt == "pptx":
            files.append(("pptx", await asyncio.to_thread(orr.render_pptx, pages)))
        elif fmt == "xlsx":
            subset = [by_key[k] for k in keys] if not master else positions
            files.append(("xlsx", await asyncio.to_thread(orr.render_master, subset)))
        elif fmt == "png":
            if len(images) == 1:
                files.append(("png", images[0]))
            else:
                files.append(("zip", await asyncio.to_thread(orr.bundle_png, images, [p.title for p in pages])))
        elif fmt == "docx":
            files.append(("docx", await asyncio.to_thread(orr.render_docx, images, positions, keys, _display(title), footer)))
        elif fmt == "html":
            context = manager if manager and manager in by_key and len(roots) == 1 else None
            files.append(("html", await asyncio.to_thread(orr.render_html, positions, roots, _display(title), footer, None,
                                                          context)))
    members = {k for root in roots for k in orr.subtree(root, children)}
    vacant = sum(1 for k in members if orr.is_vacant(by_key[k]))
    stem = re.sub(r"[^A-Za-z0-9 _-]+", " ", _display(title)).strip()[:60] or "Org Structure"
    stem = re.sub(r"\s+", " ", f"{stem} Org Structure {time.strftime('%Y-%m-%d %H-%M-%S')}")
    sources = [{"name": "org structure", "size": len(positions), "sha256": hashlib.sha256(title.encode()).hexdigest()}]
    saved = []
    try:
        for fmt, content in files:
            name = f"{stem} (PNG).zip" if fmt == "zip" else f"{stem}.{fmt}"
            doc_id = await asyncio.to_thread(dm._save, connect, user, request, sources, {"title": title, "sections": []}, fmt,
                                             [], name, content, None)
            saved.append((fmt, doc_id, content, name))
    except Exception as ex:
        print(f"[ORG] Saving failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't save the org chart files, so I stopped. Please try again or contact IT.")
        return True
    listed = [LABELS[fmt] for fmt, _, _, _ in saved]
    joined = listed[0] if len(listed) == 1 else ", ".join(listed[:-1]) + " and " + listed[-1]
    summary = (f"Here is the org structure for **{_display(title)}** in the company template: **{len(members)} positions** "
               f"({len(members) - vacant} filled, {vacant} vacant) on {len(pages)} page(s), as {joined}.")
    if "html" in formats:
        summary += ("\n\nThe web page opens in your browser: search a name, zoom, and click a card to open or close a team.")
    if any(fmt == "zip" for fmt, _, _, _ in saved):
        summary += "\n\nThe PNG pictures (one per page) are in a zip file."
    if master:
        summary += ("\n\nI've also included the structure as an **Org Master Excel** file. Please check it; HR can correct it "
                    "and keep it on SharePoint as the master for future org charts.")
    if extra:
        summary += "\n\n" + extra
    if note:
        summary += "\n\n" + note
    if skipped:
        summary += f"\n\nThe chart is limited to {orr.MAX_PAGES} pages; {skipped} more team page(s) were left out."
    await chat.send_activity(summary)
    if "png" in formats and images:
        preview = await asyncio.to_thread(orr.preview_png, images[0])
        picture = Attachment(content_type="image/png", name="org-chart.png",
                             content_url="data:image/png;base64," + base64.b64encode(preview).decode())
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[picture]))
    for fmt, doc_id, content, name in saved:
        card = Attachment(content_type=FILE_CONSENT_CARD, name=name, content={
            "description": f"Org structure ({LABELS[fmt]}): {title[:80]}", "sizeInBytes": len(content),
            "acceptContext": {"doc_file": doc_id}, "declineContext": {"doc_file": doc_id}})
        await chat.send_activity(Activity(type=ActivityTypes.message, attachments=[card]))
    import validation_module          # checks the files after they are sent (VIRA web)
    for _, _, content, name in saved:
        await validation_module.check_created(chat, name, content, layout=False)
    return True


def _clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


MEMBER_ID_RE = re.compile(r"^\W*b?m[ae]m?[be]+r\s*id\b[\s,:.-]*", re.I)
YEAR_RE = re.compile(r"\s*organo?gram\s+for\s+(?:the\s+)?year\s+\d{4}\s*", re.I)


def _role(value):
    return MEMBER_ID_RE.sub("", _clean(value)).strip()


def _title(value):
    return _clean(YEAR_RE.sub(" ", _clean(value))).strip(" -–")


def _key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _positions_from_json(found, prefix, page_title=None):
    positions = []
    for item in found.get("positions") or []:
        if not isinstance(item, dict) or not (item.get("role") or item.get("name") or item.get("employee_id")):
            continue
        name = _clean(item.get("name"))
        vacant = bool(item.get("vacant")) or name.upper() in ("TBH", "VACANT", "TBD") or not (name or _clean(item.get("employee_id")))
        positions.append({"key": f"{prefix}{_clean(item.get('key')) or len(positions) + 1}", "employee_id": _clean(item.get("employee_id")),
                          "name": "" if vacant else name, "role": _role(item.get("role")),
                          "parent": f"{prefix}{_clean(item.get('reports_to'))}" if item.get("reports_to") else None,
                          "category": orr.category_of(item.get("category")),
                          "vacant": vacant, "department": "", "team": "", "notes": ""})
    keys = {p["key"] for p in positions}
    for p in positions:
        if p["parent"] not in keys:
            p["parent"] = None
    roots = [p for p in positions if not p["parent"]]
    if page_title and len(roots) == 1 and _title(page_title):
        roots[0]["team"] = _title(page_title).upper()
    return positions


def _same(a, b):
    if a.get("employee_id") and a.get("employee_id") == b.get("employee_id"):
        return True
    if not orr.is_vacant(a) and not orr.is_vacant(b):
        return bool(_norm(a.get("name"))) and _norm(a.get("name")) == _norm(b.get("name"))
    return orr.is_vacant(a) and orr.is_vacant(b) and _key(a.get("role")) == _key(b.get("role"))


def _merge(pages):
    merged = []
    for page in pages:
        mapping = {}
        for p in page:
            match = None
            if not orr.is_vacant(p) or not p.get("parent"):
                match = next((m for m in merged if _same(m, p) and (not orr.is_vacant(p) or not children_of(merged, m))), None)
            if not match and orr.is_vacant(p) and p.get("parent") in mapping:
                taken = set(mapping.values())
                match = next((m for m in children_of(merged, {"key": mapping[p["parent"]]})
                              if m["key"] not in taken and _same(m, p)), None)
            if match:
                mapping[p["key"]] = match["key"]
                if p.get("team") and not match.get("team"):
                    match["team"] = p["team"]
        for p in page:
            if p["key"] in mapping:
                continue
            p["parent"] = mapping.get(p["parent"], p["parent"])
            merged.append(p)
        for m in merged:
            if m.get("parent") in mapping:
                m["parent"] = mapping[m["parent"]]
    return merged


def children_of(positions, position):
    return [p for p in positions if p.get("parent") == position["key"]]


async def _ask_json(parts, gemini_key):
    for attempt in range(2):
        raw = await pm._gemini(parts, gemini_key, json_out=True)
        try:
            return json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception:
            continue
    return None


async def _read_picture_pages(pictures, gemini_key):
    gate = asyncio.Semaphore(4)

    async def one(index, picture):
        buffer = io.BytesIO()
        picture.save(buffer, "JPEG", quality=90)
        async with gate:
            found = await _ask_json([{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buffer.getvalue()).decode()}},
                                     {"text": PAGE_PROMPT}], gemini_key)
        return index, found or {}

    return sorted(await asyncio.gather(*(one(i, p) for i, p in enumerate(pictures))), key=lambda r: r[0])


def _text_layer(data):
    import pdfplumber
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            return [page.extract_text() or "" for page in pdf.pages]
    except Exception:
        return []


def _sheet_name(table):
    return str(getattr(table, "id", "") or "").split(" / ", 1)[-1].strip() or "the sheet"


async def _pick_table(tables, gemini_key):
    scored = []
    for table in tables:
        positions = orr.read_master([table.header] + table.rows)
        scored.append((orr.link_score(positions), len(positions), table, positions))
    usable = [item for item in scored if item[3] and item[0] >= 0.5]
    if usable:
        best = max(usable, key=lambda item: (round(item[0], 1), item[1]))
    else:
        biggest = max(tables, key=lambda t: len(t.rows))
        positions = await _from_table(biggest, gemini_key)
        best = (orr.link_score(positions), len(positions), biggest, positions)
    lines = []
    if len(tables) > 1:
        lines.append(f"I built the chart from the sheet **{_sheet_name(best[2])}** ({round(best[0] * 100)}% of its rows are "
                     "linked to a manager in the sheet).")
        for score, count, table, positions in scored:
            if table is best[2] or not table.rows:
                continue
            if not positions:
                why = "it has no name and manager columns I could use"
            else:
                why = (f"only {round(score * 100)}% of its rows can be linked to a manager (its manager column holds "
                       "initials, first names or blanks), so the reporting lines can't be placed exactly")
            lines.append(f"I didn't use the sheet **{_sheet_name(table)}** because {why}.")
    return best[3], " ".join(lines)


async def _from_table(table, gemini_key):
    rows = [table.header] + table.rows
    positions = orr.read_master(rows)
    if positions:
        return positions
    sample = {"headers": table.header, "rows": table.rows[:3]}
    mapping = await _ask_json([{"text": MAP_PROMPT + json.dumps(sample, ensure_ascii=False, default=str)}], gemini_key) or {}
    names = {"name": "Name", "employee_id": "Employee ID", "role": "Role", "parent": "Reports To", "category": "Category",
             "status": "Status", "department": "Department", "team": "Team", "key": "Position Key"}
    header = list(table.header)
    used = set()
    for field, label in names.items():
        index = mapping.get(field)
        if isinstance(index, int) and 0 <= index < len(header) and index not in used:
            header[index] = label
            used.add(index)
    return orr.read_master([header] + table.rows)


async def _from_upload(chat, request, files, user, connect, gemini_key):
    pages, notes, stated, title, sheet, sheet_notes = [], 0, [], None, False, []
    try:
        for number, attachment in enumerate(files):
            name = str(getattr(attachment, "name", "") or "file")
            ext = os.path.splitext(name.lower())[1]
            name, data = await pm._download(attachment, pm.file_limit(name) if ext == ".pdf" else pm.MAX_FILE_BYTES)
            if ext in (".xlsx", ".xlsm", ".csv"):
                _, tables = await pm.read_source(name, data, gemini_key)
                tables = [t for t in tables if t.rows]
                if tables:
                    chosen, why = await _pick_table(tables, gemini_key)
                    pages.append(chosen)
                    sheet_notes.append(why)
                    sheet = True
                continue
            if ext in (".pdf", ".png", ".jpg", ".jpeg"):
                if ext == ".pdf":
                    import pypdfium2
                    import translate_layout
                    count = len(pypdfium2.PdfDocument(data))
                    pictures = await asyncio.to_thread(translate_layout._render_pages, data, list(range(min(count, 40))), 2200)
                    pictures = [pictures[i] for i in sorted(pictures)]
                    layer = _text_layer(data)
                else:
                    from PIL import Image
                    pictures, layer = [Image.open(io.BytesIO(data)).convert("RGB")], []
                for index, found in await _read_picture_pages(pictures, gemini_key):
                    title = title or found.get("title")
                    if found.get("stated_total"):
                        stated.append(found["stated_total"])
                    page = _positions_from_json(found, f"F{number}P{index + 1}-", found.get("title"))
                    if index < len(layer) and layer[index].strip():
                        flat = _norm(layer[index]).replace(" ", "")
                        for p in page:
                            for field in ("name", "employee_id"):
                                value = _norm(p.get(field)).replace(" ", "")
                                if value and value not in flat:
                                    p["notes"] = "Not found in the file text – please check"
                    pages.append(page)
                continue
            text, _ = await pm.read_source(name, data, gemini_key)
            found = await _ask_json([{"text": TEXT_PROMPT + (text or "")[:60000]}], gemini_key) or {}
            title = title or found.get("title")
            pages.append(_positions_from_json(found, f"F{number}T-", found.get("title")))
    except Exception as ex:
        print(f"[ORG] Reading upload failed: {type(ex).__name__}: {ex}")
        await chat.send_activity("I couldn't read the file. Please check it opens normally and upload it again.")
        return True
    positions = _merge([p for p in pages if p])
    if not positions:
        await chat.send_activity("I couldn't find an organisation structure in the file. Please upload an org chart (PDF or "
                                 "picture) or a spreadsheet with at least a Name and a Reports To column.")
        return True
    roots = [p["key"] for p in positions if not p.get("parent")]
    top = [r for r in roots if orr.build_tree(positions)[1].get(r)] or roots
    loose = len(roots) - len(top)
    for p in positions:
        p["department"] = p.get("department") or _title(title or "")
    from collections import Counter
    departments = Counter(p.get("department") for p in positions if p.get("department"))
    common = departments.most_common(1)[0][0] if departments else ""
    chart_title = _title(title or common or next((p.get("team") for p in positions if p["key"] == top[0]), "")
                         or "ORGANISATION").upper()
    notes = sum(1 for p in positions if p.get("notes") and not str(p["key"]).startswith("M-"))
    matched = sum(1 for p in positions if "matched to" in str(p.get("notes") or ""))
    outside = [p["name"] or p["employee_id"] for p in positions if str(p["key"]).startswith("M-")]
    source = ", ".join(str(getattr(f, "name", "") or "file") for f in files)
    extra = " ".join([f"This chart is built from **{source}**."] + [n for n in sheet_notes if n])
    if outside:
        extra += (f"{' ' if extra else ''}{len(outside)} manager(s) are not rows in the sheet ({', '.join(outside[:5])}"
                  f"{'…' if len(outside) > 5 else ''}); they are shown in grey from the manager columns.")
    if matched:
        extra += (f"{' ' if extra else ''}{matched} manager name(s) didn't match exactly and were linked to the closest "
                  "single person; they are marked in the Notes column, please check them.")
    if notes:
        extra += ("" if sheet and notes == matched else
                  f"{' ' if extra else ''}{notes - matched} row(s) have an entry in the Notes column; please check them." if sheet else
                  f"{notes} name(s) or ID(s) could not be confirmed in the file text; they are marked in the Notes column.")
    if loose:
        extra += (f"{' ' if extra else ''}{loose} person/box(es) have no manager in the file; they are shown on a "
                  "separate 'Not linked to a manager' page and listed in the Excel without a Reports To value.")
    if stated and str(max(stated)).isdigit() and int(max(stated)) != len(positions):
        extra += (f"{' ' if extra else ''}The file states a total headcount of {max(stated)}, and I found {len(positions)} "
                  "positions; please check the Excel for any missing boxes.")
    remember_upload(user, positions, source)
    return await _render_and_send(chat, request, positions, top + [r for r in roots if r not in top], None, chart_title,
                                  user, connect, "", master=True,
                                  extra=extra)
