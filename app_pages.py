"""Chat can do what the menu does: open VIRA's pages and change the web app's settings.

Two AI tools (see prompts.py):
- open_page: "open my approvals", "I want to rate VIRA", "show me SharePoint", "where is the training guide?".
  In VIRA Web the page opens in the in-app window at once (channelData viraOpen) and a small card stays in the chat
  with an "Open again" button. In Teams the card has an Open button with the page's web address.
- change_setting: theme, colour, language, menu layout, collapsed menu and new chat ("switch to dark mode",
  "change the language to French", "collapse the menu"). VIRA Web applies it at once (channelData viraSetting);
  in Teams these settings don't exist, so the AI is told to say so.

Everything else in the menu is already a chat request (tickets, mail, calendar, documents and the rest).
"""
from microsoft_agents.activity import Activity, ActivityTypes

import access_module
import web_auth

# key: (path, title, what it is, module whose permission it needs or None)
PAGES = {
    "my_approval": ("/approvals", "My Approval", "Outlook and Freshservice approvals waiting on you, in one place", "approvals"),
    "access_request": ("/access-requests", "Access Request", "Request LinkedIn, YouTube, Job Portal and more, and follow their approval", "platform_access"),
    "access_request_history": ("/access-requests#history", "Access Request", "The access requests you raised and where they stand", "platform_access"),
    "connectors": ("/connectors", "Connectors", "Connect or disconnect your SharePoint libraries: on VIRA web, SharePoint is used only through them", None),
    "my_documents": ("/documents", "My documents", "Files you attached and files VIRA made for you", "documents"),
    "training_guide": ("/guide", "Training guide", "How to use every VIRA feature", None),
    "vira_idp": ("/idp-reviews", "VIRA IDP", "Extract O&M manuals and logbooks, then review and sign them off (IDP)", "extract"),
    "vira_sign": ("/sign", "VIRA Sign", "Send documents for signature, sign the ones waiting for you, and download signed copies", "sign"),
    "memos": ("/memo", "Memos", "Write a memo with VIRA on the company's memo layout, approve it and send it for signature", "memo"),
    "file_compressor": ("/compress", "File compressor", "Make files smaller: PDFs, Office files, pictures and more", "compress"),
    "automations": ("/automations", "Automations", "Your VIRA automations: what VIRA does for you on its own, their runs and templates", "automations"),
    "plugins": ("/plugins", "Plugins", "Add skills to VIRA, and see the plugins you have", None),
    "rate_vira": ("/feedback", "Rate VIRA Web", "Rate VIRA and tell the team what to improve", None),
    "my_feedback": ("/feedback#mine", "Rate VIRA Web", "Your feedback and the team's replies", None),
    "my_access": ("/access", "My access", "The features you can use, and requests for more", None),
    "approve_access": ("/access?tab=approve", "My access", "Access requests from your team waiting for your approval", None),
    # administrators only: the pages themselves refuse anyone else
    "roles_and_permissions": ("/admin/access", "Roles and permissions", "Who can use which VIRA feature", None),
    "access_log": ("/admin/access#log", "Access log", "Who used which feature, and who was refused", None),
    "app_feedback": ("/admin/feedback", "App feedback", "Ratings and comments from VIRA Web users", None),
    "memo_companies": ("/admin/memo-companies", "Memo companies", "The companies memos can be issued for, their logos and who may issue them", None),
    "access_request_types": ("/admin/access-requests", "Access request types", "The platforms people can request access to", None),
}
import task_module                                       # noqa: E402  VIRA Tasks: its page only when VIRA_TASKS=on
if task_module.enabled():
    PAGES["tasks"] = ("/tasks", "Tasks", "Your VIRA tasks: assigned to you, assigned by you, your team's, approvals and reports", "tasks")
import reimbursement_module                              # noqa: E402  Employee Reimbursement: its page unless VIRA_REIMBURSEMENT=off
if reimbursement_module.enabled():
    PAGES["reimbursements"] = ("/reimbursements", "Reimbursements", "Claim expenses back with receipts, follow your claims, approve claims and record payments", "reimburse")

THEMES = {"light", "dark", "system"}
LAYOUTS = {"vertical", "horizontal"}
MENU = {"collapsed", "expanded"}
LANGUAGES = {"en": "English", "fr": "French", "es": "Spanish", "pt": "Portuguese", "ar": "Arabic", "ha": "Hausa", "yo": "Yoruba",
             "ig": "Igbo", "hi": "Hindi", "bn": "Bengali", "mr": "Marathi", "te": "Telugu", "ta": "Tamil", "gu": "Gujarati",
             "kn": "Kannada", "ml": "Malayalam", "pa": "Punjabi", "ur": "Urdu"}           # the same as static/js/vira-ui.js
COLOURS = {"purple": "#5b5bd6", "blue": "#2563eb", "cyan": "#0891b2", "teal": "#0d9488", "green": "#16a34a", "gold": "#ca8a04",
           "orange": "#ea580c", "rose": "#e11d48", "pink": "#db2777", "slate": "#475569"}  # Settings > Colour in webchat.html

UI_TOOLS = {"open_page", "change_setting"}

PROMPT = (
    "35. Open one of VIRA's pages for the user. Use it whenever the user asks to open, show, go to or use one of these, "
    "or asks where to find it (e.g. 'open my approvals', 'I want to rate VIRA', 'take me to SharePoint', 'show the training guide', "
    "'request LinkedIn access on the page', 'my access requests history', 'who can use VIRA features'). Pages: "
    + "; ".join(f"{k} ({v[1]}: {v[2]})" for k, v in PAGES.items()) + ". "
    "Approvals can also be listed in chat with the approval tools, and access can be requested in chat with create_ticket: "
    "open the page only when the user asks for the page or for something only the page has (browsing, history):\n"
    "{\n"
    '  "tool": "open_page",\n'
    '  "page": "<one of: ' + "|".join(PAGES) + '>"\n'
    "}\n"
    "36. Change a VIRA Web setting, or start a new chat. Use for: dark/light mode or theme, the colour of the app, the language "
    "of the app, the menu across the top or on the side, collapse/expand/hide/show the menu, start a new chat:\n"
    "{\n"
    '  "tool": "change_setting",\n'
    '  "setting": "<theme|colour|language|layout|menu|new_chat>",\n'
    '  "value": "<theme: light|dark|system; colour: ' + "|".join(COLOURS) + '; language: '
    + "|".join(LANGUAGES) + "; layout: vertical|horizontal; menu: collapsed|expanded; new_chat: leave empty>\"\n"
    "}\n"
)


def _on_web(turn) -> bool:
    return getattr(turn.context.activity, "channel_id", None) == "webchat"


def _card(title: str, text: str, url: str, button: str) -> dict:
    return {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True},
                     {"type": "TextBlock", "text": text, "wrap": True, "isSubtle": True, "spacing": "Small"}],
            "actions": [{"type": "Action.OpenUrl", "title": button, "url": url}]}


async def handle_open_page(turn, tool_call: dict) -> dict:
    key = str(tool_call.get("page") or "").strip().lower()
    if key not in PAGES:
        return {"error": f"Unknown page '{key}'. Pages: {', '.join(PAGES)}."}
    path, title, about, module = PAGES[key]
    if module:
        denied = await access_module.module_allowed(turn, module, "open_page")   # the 403 card, as for any feature
        if denied:
            return denied
    web = _on_web(turn)
    # VIRA Web opens its own path in the in-app window (whatever address it was reached at); Teams needs the full address
    card = _card(("📄 Opened " if web else "📄 ") + title, about, path if web else web_auth.public_url() + path,
                 "Open again" if web else f"Open {title}")
    await turn.context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
        channel_data={"viraOpen": path} if web else None))
    turn.ui_done = True
    return {"status": "Done", "message": (f"{title} is now open in VIRA Web." if web else
                                          f"A card with a button that opens {title} in the browser was shown.")
            + " The user can see it: do not repeat it or give the link."}


async def handle_change_setting(turn, tool_call: dict) -> dict:
    setting = str(tool_call.get("setting") or "").strip().lower().replace("color", "colour")
    value = str(tool_call.get("value") or "").strip().lower()
    if not _on_web(turn):
        return {"error": "Themes, colours, the menu and the app language are VIRA Web settings; Teams has its own. Tell the user "
                         "they can change these in VIRA Web (Settings), and that Teams' own theme is in Teams settings. "
                         "For a new chat in Teams they can just carry on, or type 'start over'."}
    if setting == "theme" and value in THEMES:
        data, said = {"key": "theme", "value": value}, f"Theme set to {value}."
    elif setting == "colour" and (value in COLOURS or value.replace("#", "") in [c[1:] for c in COLOURS.values()]):
        hexa = COLOURS.get(value) or "#" + value.replace("#", "")
        data, said = {"key": "accent", "value": hexa}, f"Colour set to {value}."
    elif setting == "language":
        code = value if value in LANGUAGES else next((k for k, n in LANGUAGES.items() if n.lower() == value), None)
        if not code:
            return {"error": f"VIRA Web can be shown in: {', '.join(LANGUAGES.values())}. '{value}' is not one of them."}
        data, said = {"key": "lang", "value": code}, f"Language set to {LANGUAGES[code]}."
    elif setting == "layout" and value in LAYOUTS:
        data, said = {"key": "layout", "value": value}, "Menu moved " + ("across the top." if value == "horizontal" else "to the side.")
    elif setting == "menu" and value in MENU:
        data, said = {"key": "menu", "value": value}, "Menu " + value + "."
    elif setting == "new_chat":
        data, said = {"key": "new_chat", "value": ""}, "Starting a new chat."
    else:
        return {"error": "Unknown setting or value. Settings: theme (light, dark, system), colour (" + ", ".join(COLOURS)
                         + "), language, layout (vertical, horizontal), menu (collapsed, expanded), new_chat."}
    await turn.context.send_activity(Activity(type=ActivityTypes.message, text="⚙️ " + said, channel_data={"viraSetting": data}))
    turn.ui_done = True
    return {"status": "Done", "message": said + " The user already saw this confirmation: do not repeat it."}
