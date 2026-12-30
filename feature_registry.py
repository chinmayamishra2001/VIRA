"""Automatic screens for new VIRA modules: the web app's menu and the training guide pick them up by themselves.

Why: VIRA grows by modules (Python files wired into app.py). Before this, every new module also needed a menu item in
templates/webchat.html and a section in templates/guide.html, written by hand. Now:

1. At start-up the registry reads app.py (without running anything) and finds every module it wires in: calls such as
   `org_module.handle_org_activity(...)` or `from tickets import handle_list_tickets`.
2. Modules that already have a hand-made screen are listed in COVERED. Every other one is a *new* module.
3. A new module can describe itself with a plain dict at the top of its file (read with ast, never imported):

       VIRA_FEATURE = {"label": "Org chart", "group": "People Search & Automation", "icon": "building-2",
                       "fill": "Show the org structure for ", "what": "...", "steps": [...], "say": [...], "notes": [...]}

   Without one, VIRA writes the entry itself with Gemini from the module's docstring, its README row and the phrases it
   reacts to (cached in feature_cache.json until the file changes; a plain entry from the README/docstring if Gemini is
   not available).
4. GET /api/web/features returns the entries; the web app adds them to its menu (with "Try it" shortcuts, favorites
   and search) and the guide adds them as sections.

Web views need no new code either: replies are Adaptive Cards, pictures and files, which the web app already shows,
and "Save to OneDrive" cards become a Download button (webchat_module.py), as long as the module checks upload
addresses with ld_module.trusted_file_url (not ".sharepoint.com" only).
"""
import ast
import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CACHE = Path(os.getenv("WEBCHAT_STORAGE") or BASE_DIR / "webchat_files") / "feature_cache.json"

# Modules with a hand-made menu item and guide section (templates/webchat.html, templates/guide.html), or that are
# parts of one (service_drill: the buttons on Team performance). Add a module here once it gets its own screen.
COVERED = {
    "access_request_form", "platform_access", "powerapps_access", "accounts", "approvals", "chart_module", "compare_module", "dashboard_module", "data_questions", "doc_module", "doc_summary_module", "employees", "excel_module", "feedback",
    "flipbook_module", "knowledge", "ld_module", "mail_calendar", "org_module", "plugins_module", "ppt_module", "service_drill",
    "summary_module", "table_search", "team_tools", "tickets", "translate_module", "validation_module", "idp_module", "pr_check_app",
    "automations", "compress_module", "sign_module", "memo_module",
    "task_module",                 # VIRA Tasks: its own menu item and guide entry (only when VIRA_TASKS=on)
}
# Background services wired into app.py that people don't open themselves: never listed as a feature.
NOT_FEATURES = {
    "daily_greeting",              # the morning greeting VIRA posts in Teams on its own
    "app_pages",                   # opens pages and changes settings when asked in chat
    "file_unlock",                 # asks for the password of a password-protected file, for every module
}
GROUPS = ("Enterprise Knowledge Search", "Intelligent Document Processing", "Business Document Services",
          "Teams & Email Self-service", "IT Services & Asset Management", "People Search & Automation")
ICONS = ("sparkles", "file-text", "table-2", "activity", "languages", "building-2", "book-open-text", "presentation",
         "calculator", "users", "user", "mail", "calendar", "ticket", "library", "folder-open", "search", "lightbulb",
         "trending-up", "shield-check", "key-round", "list", "bell", "globe", "laptop", "clock")
FIELDS = ("label", "group", "icon", "send", "fill", "attach", "tile", "what", "steps", "say", "notes")

_entries = {}          # module -> entry
_lock = asyncio.Lock()


def wired_modules() -> list:
    """Modules app.py wires in as features (handle_*/send_* functions), that exist as files next to it."""
    tree = ast.parse((BASE_DIR / "app.py").read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.attr.startswith(("handle_", "send_")):
            found.add(node.value.id)
        if isinstance(node, ast.ImportFrom) and node.module and any(a.name.startswith("handle_") for a in node.names):
            found.add(node.module)
    return sorted(m for m in found if (BASE_DIR / f"{m}.py").exists())


def new_modules() -> list:
    return [m for m in wired_modules() if m not in COVERED and m not in NOT_FEATURES]


def _readme_row(module: str) -> str:
    try:
        for line in (BASE_DIR / "README.md").read_text(encoding="utf-8").splitlines():
            if line.startswith(f"| `{module}.py`"):
                return line.split("|")[2].strip()
    except OSError:
        pass
    return ""


def _source_facts(module: str) -> dict:
    """What the module says about itself, without importing it: VIRA_FEATURE, docstring, trigger phrases."""
    text = (BASE_DIR / f"{module}.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    declared = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "VIRA_FEATURE" for t in node.targets):
            try:
                declared = ast.literal_eval(node.value)
            except ValueError:
                pass
    patterns = []
    for node in ast.walk(tree):          # re.compile("...") arguments: the words the module reacts to
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "compile" and node.args:
            if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                patterns.append(node.args[0].value[:300])
    functions = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("_")]
    return {"hash": hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest(), "declared": declared,
            "doc": (ast.get_docstring(tree) or "")[:1500], "readme": _readme_row(module),
            "patterns": patterns[:8], "functions": functions[:25]}


def _title(module: str) -> str:
    return re.sub(r"[_ ]+(module|tools?)$", "", module).replace("_", " ").strip().capitalize()


def _clean(module: str, raw: dict, facts: dict) -> dict:
    """A safe, complete entry whatever the source (declared, Gemini or fallback)."""
    raw = raw if isinstance(raw, dict) else {}
    text = lambda v, n=200: re.sub(r"<(?!/?(b|i)>)[^>]*>", "", str(v))[:n] if v else ""   # only <b>/<i> kept
    first = (facts["readme"] or facts["doc"] or "").split(". ")[0].strip()
    entry = {
        "key": "auto_" + module, "module": module, "auto": True,
        "label": text(raw.get("label"), 40) or _title(module),
        "group": raw.get("group") if raw.get("group") in GROUPS else "Business Document Services",
        "icon": raw.get("icon") if raw.get("icon") in ICONS else "sparkles",
        "what": text(raw.get("what"), 240) or first[:240] or f"The {_title(module)} feature.",
        "steps": [text(s) for s in (raw.get("steps") or []) if s][:5],
        "say": [text(s, 120) for s in (raw.get("say") or []) if s][:4],
        "notes": [text(s, 300) for s in (raw.get("notes") or []) if s][:4],
        "attach": bool(raw.get("attach")),
        "tile": text(raw.get("tile"), 80) or None,
    }
    send, fill = text(raw.get("send"), 120), text(raw.get("fill"), 120)
    if send:
        entry["send"] = send
    else:
        entry["fill"] = fill or (entry["say"][0] if entry["say"] else "")
    if not entry["steps"]:
        entry["steps"] = [f"Choose <b>{entry['label']}</b> in the menu, or ask VIRA in your own words."]
    if not entry["say"] and entry.get("fill"):
        entry["say"] = [entry["fill"].strip()]
    return entry


async def _claude_direct(messages: list) -> str:
    """Claude (claude_ai.py) without the bot's settings: the features PDF job on GitHub has only ANTHROPIC_API_KEY."""
    import claude_ai
    if not claude_ai.available():
        raise RuntimeError("ANTHROPIC_API_KEY is not set")
    return await claude_ai.chat(messages)


async def _describe(module: str, facts: dict) -> dict:
    if facts["declared"]:
        return facts["declared"]
    try:
        from llm import call_gemini_chat
    except Exception:  # config needs the full bot settings; CI (the features PDF job) has only ANTHROPIC_API_KEY
        call_gemini_chat = _claude_direct
    prompt = (
        "You write one feature entry for VIRA's web app menu and training guide, for ordinary office staff.\n"
        "From the developer facts below, describe what the feature does for the user and how to use it in chat.\n"
        f"Reply with JSON only: {{\"label\": \"<2-4 words>\", \"group\": \"<one of {list(GROUPS)}>\", "
        f"\"icon\": \"<one of {list(ICONS)}>\", \"what\": \"<one sentence>\", "
        "\"fill\": \"<the start of a chat message the user finishes, e.g. 'Show the org structure for '>\", "
        "\"attach\": <true if the user must attach a file>, \"tile\": \"<short tagline>\", "
        "\"steps\": [\"<2-4 short steps; <b> allowed>\"], \"say\": [\"<2-3 example messages that trigger it>\"], "
        "\"notes\": [\"<0-3 limits or good-to-know>\"]}\n"
        "Example messages must match the trigger patterns. Plain English, no jargon, no file or function names.\n\n"
        f"FACTS:\n{json.dumps({k: facts[k] for k in ('doc', 'readme', 'patterns', 'functions')}, indent=1)}")
    raw = await call_gemini_chat([{"role": "user", "content": prompt}])
    return json.loads(raw[raw.find("{"):raw.rfind("}") + 1])


def _load_cache() -> dict:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    except OSError as ex:
        print(f"[Features] Could not save {CACHE}: {ex}")


async def refresh() -> list:
    """Work out the entries for every new module (cached per file version)."""
    async with _lock:
        cache = await asyncio.to_thread(_load_cache)
        changed, entries = False, {}
        for module in new_modules():
            facts = await asyncio.to_thread(_source_facts, module)
            hit = cache.get(module)
            if hit and hit.get("hash") == facts["hash"] and not facts["declared"]:
                entries[module] = hit["entry"]
                continue
            try:
                raw = await _describe(module, facts)
                generated = True
            except Exception as ex:                  # no Gemini: a plain entry now, a better one on the next start
                print(f"[Features] Using a plain entry for {module}: {type(ex).__name__}: {ex}")
                raw, generated = {}, False
            entries[module] = _clean(module, raw, facts)
            if generated and not facts["declared"]:
                cache[module] = {"hash": facts["hash"], "entry": entries[module]}
                changed = True
            print(f"[Features] New module on the web app menu and guide: {module} -> {entries[module]['label']}")
        if changed:
            await asyncio.to_thread(_save_cache, cache)
        _entries.clear()
        _entries.update(entries)
        return list(entries.values())


async def features(request):
    """GET /api/web/features: menu and guide entries for modules without a hand-made screen."""
    from aiohttp import web
    import webchat_module
    webchat_module._user(request)            # signed-in users only
    if not _entries and new_modules():
        await refresh()
    return web.json_response({"features": list(_entries.values())})


def add_routes(app) -> None:
    app.router.add_get("/api/web/features", features)

    async def start(app_):
        async def run():
            try:
                found = await refresh()
                print(f"[Features] {len(found)} new module(s) shown automatically" if found else
                      "[Features] Every module has its own screen")
            except Exception as ex:
                print(f"[Features] Could not read the modules: {type(ex).__name__}: {ex}")
        app_["feature_registry"] = asyncio.create_task(run())

    app.on_startup.append(start)
