import asyncio
import aiohttp
import re
from urllib.parse import quote
from microsoft_agents.activity import Activity, ActivityTypes, Attachment
from microsoft_agents.hosting.core import TurnContext
from clients import get_graph_token
from employees import get_current_user_email
from executive_protection import MESSAGE as PROTECTED_MESSAGE, is_protected
from llm import call_gemini_chat
import json
from bounded_cache import BoundedDict


def normalize_timezone(tz_name: str) -> str:
    if not tz_name:
        return None
    tz_clean = tz_name.strip().upper()
    mapping = {
        "IST": "India Standard Time",
        "INDIA STANDARD TIME": "India Standard Time",
        "GMT": "GMT Standard Time",
        "GMT STANDARD TIME": "GMT Standard Time",
        "UTC": "UTC",
        "COORDINATED UNIVERSAL TIME": "UTC",
        "EST": "Eastern Standard Time",
        "EASTERN STANDARD TIME": "Eastern Standard Time",
        "EDT": "Eastern Standard Time",
        "CST": "Central Standard Time",
        "CENTRAL STANDARD TIME": "Central Standard Time",
        "CDT": "Central Standard Time",
        "PST": "Pacific Standard Time",
        "PACIFIC STANDARD TIME": "Pacific Standard Time",
        "PDT": "Pacific Standard Time",
        "MST": "Mountain Standard Time",
        "MOUNTAIN STANDARD TIME": "Mountain Standard Time",
        "MDT": "Mountain Standard Time",
        "WAT": "W. Central Africa Standard Time",
        "WEST AFRICA TIME": "W. Central Africa Standard Time",
        "W. CENTRAL AFRICA STANDARD TIME": "W. Central Africa Standard Time",
        "CAT": "South Africa Standard Time",
        "CENTRAL AFRICA TIME": "South Africa Standard Time",
        "EAT": "E. Africa Standard Time",
        "EAST AFRICA TIME": "E. Africa Standard Time",
        "AST": "Arabian Standard Time",
        "ARABIAN STANDARD TIME": "Arabian Standard Time",
        "WEST ASIA STANDARD TIME": "West Asia Standard Time",
        "CHINA STANDARD TIME": "China Standard Time",
        "TOKYO STANDARD TIME": "Tokyo Standard Time",
        "JST": "Tokyo Standard Time",
        "JAPAN STANDARD TIME": "Tokyo Standard Time",
    }
    for k, v in mapping.items():
        if tz_clean == k or tz_clean == v.upper():
            return v
    return tz_name.strip()

_user_timezone_cache = BoundedDict(5000)

async def get_user_timezone(current_user_email: str, context: TurnContext) -> str:
    if current_user_email and current_user_email in _user_timezone_cache:
        print(f"[Timezone Cache] Found cached timezone for {current_user_email}: {_user_timezone_cache[current_user_email]}")
        return _user_timezone_cache[current_user_email]
        
    token = await get_graph_token()
    if token:
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if current_user_email:
            try:
                url_users = f"https://graph.microsoft.com/v1.0/users/{current_user_email}/mailboxSettings"
                async with aiohttp.ClientSession() as session:
                    async with session.get(url_users, headers=headers, timeout=5) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            tz = data.get("timeZone")
                            if tz:
                                _user_timezone_cache[current_user_email] = tz
                                return tz
            except Exception:
                pass
            
    if context.activity.local_timestamp:
        offset_str = context.activity.local_timestamp.strftime('%z')
        offset_map = {
            "+0000": "GMT Standard Time",
            "+0100": "W. Central Africa Standard Time",
            "+0200": "South Africa Standard Time",
            "+0300": "E. Africa Standard Time",
            "+0400": "Arabian Standard Time",
            "+0500": "West Asia Standard Time",
            "+0530": "India Standard Time",
            "+0700": "SE Asia Standard Time",
            "+0800": "China Standard Time",
            "+0900": "Tokyo Standard Time",
            "-0500": "Eastern Standard Time",
            "-0600": "Central Standard Time",
            "-0700": "Mountain Standard Time",
            "-0800": "Pacific Standard Time",
        }
        return offset_map.get(offset_str, "W. Central Africa Standard Time")
        
    return "W. Central Africa Standard Time"

def clean_html(html_str: str) -> str:
    if not html_str:
        return ""
    import html
    html_str = re.sub(r'<(style|script)[^>]*>.*?</\1>', '', html_str, flags=re.DOTALL)
    html_str = re.sub(r'</?(div|p|br|li|tr|h1|h2|h3|h4|h5|h6)[^>]*>', '\n', html_str)
    clean = re.sub(r'<[^>]+>', '', html_str)
    clean = html.unescape(clean)
    lines = [line.strip() for line in clean.split('\n')]
    non_empty_lines = []
    for line in lines:
        if line:
            non_empty_lines.append(line)
        elif not non_empty_lines or non_empty_lines[-1] != "":
            non_empty_lines.append("")
    return '\n'.join(non_empty_lines).strip()

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
LIST_MAX = 10                  # emails listed at once (cards and AI result)
AI_BODY_CHARS = 1500           # of each email's text given to the AI (the card shows the full text)


_SAFE_TAGS = {"p", "br", "b", "strong", "i", "em", "u", "ul", "ol", "li", "a", "h1", "h2", "h3", "h4", "blockquote",
              "table", "thead", "tbody", "tr", "th", "td", "div", "span", "hr"}
_VOID_TAGS = {"br", "hr"}
_TAG_RE = re.compile(r"</?(%s)\b[^>]*>" % "|".join(sorted(_SAFE_TAGS)), re.I)


def _safe_html(text: str) -> str:
    """Simple formatting the AI wrote (<p>, <br>, <b>, lists, links, tables) kept; every attribute except a link's
    http(s)/mailto address dropped; anything else (scripts, styles, images, forms) shown as text, not run."""
    import html
    from html.parser import HTMLParser
    out = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag not in _SAFE_TAGS:
                out.append(html.escape(self.get_starttag_text() or ""))
                return
            href = dict(attrs).get("href") if tag == "a" else None
            ok = href and re.match(r"^(https?:|mailto:)", href.strip(), re.I)
            out.append(f'<a href="{html.escape(href.strip(), quote=True)}">' if ok else f"<{tag}>")

        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag, attrs)

        def handle_endtag(self, tag):
            out.append(f"</{tag}>" if tag in _SAFE_TAGS and tag not in _VOID_TAGS else html.escape(f"</{tag}>"))

        def handle_data(self, data):
            out.append(html.escape(data).replace("\n", " "))

        def handle_entityref(self, name):
            out.append(f"&{name};" if name.isalnum() else html.escape(f"&{name};"))

        def handle_charref(self, name):
            out.append(f"&#{name};" if re.match(r"^x?[0-9a-fA-F]+$", name) else html.escape(f"&#{name};"))

        def handle_comment(self, data):
            pass

    p = P(convert_charrefs=False)
    p.feed(str(text))
    p.close()
    return "".join(out)


def plain_to_html(text: str) -> str:
    """Text typed by the user (or written by the AI) as safe HTML: special characters escaped, line breaks kept. When the
    AI wrote simple HTML (<p>, <br>, <b>, lists, links) that formatting is kept instead of showing the tags as text."""
    import html
    text = str(text or "").replace("\r\n", "\n")
    if _TAG_RE.search(text):
        return _safe_html(text)
    return html.escape(text).replace("\n", "<br>")


def reply_comment(text: str) -> str:
    """The comment of a reply, reply-all or forward: the user's text and the "Sent from VIRA" line."""
    body = plain_to_html(text)
    return (body + "<br><br>" if body else "") + '<span style="color:#888">Sent from VIRA</span>'


def local_time(iso: str, context=None) -> str:
    """A Graph time (UTC, e.g. 2026-12-11T08:15:00Z) in the user's own time, using the offset of their device that
    Teams and the web app send with each message; UTC (and said so) when it isn't known."""
    import datetime
    try:
        when = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")[:25])
    except (TypeError, ValueError):
        return str(iso or "")
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    stamp = getattr(getattr(context, "activity", None), "local_timestamp", None)
    offset = stamp.utcoffset() if stamp is not None and getattr(stamp, "tzinfo", None) else None
    if offset is None:
        return when.astimezone(datetime.timezone.utc).strftime("%b %d, %Y at %I:%M %p") + " UTC"
    return when.astimezone(datetime.timezone(offset)).strftime("%b %d, %Y at %I:%M %p")


async def resolve_recipients(value, unclear: dict = None) -> tuple:
    """(addresses, problems) for recipients given as addresses or as people's names ("John Smith"); names are looked
    up in the company directory. problems lists what couldn't be used. A name that fits several people is never
    guessed: it goes into `unclear` ({name: [people]}) when that is given, so the person can pick, otherwise into problems."""
    from clients import find_people_by_name
    items = value if isinstance(value, list) else str(value or "").replace(";", ",").split(",")
    found, problems = [], []
    for item in items:
        item = str(item or "").strip().strip("<>").strip()
        if not item:
            continue
        if EMAIL_RE.match(item):
            address = item
        elif "@" in item:
            problems.append(f"'{item}' is not a valid email address")
            continue
        else:
            people = await find_people_by_name(item)
            if people is None:
                problems.append(f"I could not look up '{item}' in the company directory right now")
                continue
            shown = [p for p in people if not is_protected(p["email"])]   # EXECUTIVE PROTECTION: never looked up from a name
            if not shown:
                problems.append(f"I can't look up the email address of '{item}'" if people
                                else f"no one called '{item}' was found in the company directory")
                continue
            if len(shown) > 1:
                if unclear is not None:
                    unclear[item] = shown
                else:
                    problems.append(f"several people match '{item}', so give their email address")
                continue
            address = shown[0]["email"]
        if address.lower() not in (a.lower() for a in found):
            found.append(address)
    return found, problems


def _pick_person_card(unclear: dict, reply: str = "Send it to {name} ({email})") -> dict:
    """One list per name that fits several people; pressing a person says `reply` in the chat, as if typed."""
    body = []
    for name, people in unclear.items():
        body.append({"type": "TextBlock", "wrap": True, "weight": "Bolder", "size": "Medium",
                     "spacing": "Medium" if body else "None", "text": f"Which {name[:1].upper() + name[1:]} do you mean?"})
        for p in people:
            about = " · ".join(x for x in (p.get("job_title"), p.get("department"), p.get("office")) if x)
            body.append({"type": "ColumnSet", "spacing": "Small", "separator": True, "columns": [
                {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center", "items": [
                    {"type": "TextBlock", "text": p["name"] or p["email"], "weight": "Bolder", "wrap": True},
                    {"type": "TextBlock", "text": about or " ", "isSubtle": True, "spacing": "None", "wrap": True, "size": "Small"},
                    {"type": "TextBlock", "text": p["email"], "isSubtle": True, "spacing": "None", "wrap": True, "size": "Small"}]},
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                    {"type": "ActionSet", "actions": [{"type": "Action.Submit", "title": "Choose", "data": {
                        "msteams": {"type": "imBack", "value": reply.format(name=p["name"] or p["email"], email=p["email"])}}}]}]}]})
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
            "msteams": {"width": "Full"}, "body": body}


async def get_email_attachments(user_email: str, message_id: str) -> list:
    token = await get_graph_token()
    if not token or not message_id:
        return []
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    
    if user_email:
        try:
            url_users = (f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{message_id}/attachments"
                         "?$select=name,size,isInline")      # names and sizes only, not the files
            async with aiohttp.ClientSession() as session:
                async with session.get(url_users, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return [a for a in data.get("value", []) if not a.get("isInline")]   # not pictures in the text
        except Exception:
            pass
    return []

_email_body_cache = BoundedDict(1000)

def _mail_approval_actions(msg_id: str, view_only: bool = False) -> list:
    """Approve / Reject buttons for a 'My Approval' card, each opening a comment box (mandatory for Reject).
    None for a view-only system's mail (Darwinbox, Epicor: approvals_page.VIEW_ONLY)."""
    if view_only:
        return []
    def decision(title, decision_key, style, placeholder, required):
        comment = {"type": "Input.Text", "id": "approval_comment", "placeholder": placeholder, "isMultiline": True}
        if required:
            comment.update({"isRequired": True, "errorMessage": "Please write what you need to know." if decision_key == "clarify"
                            else "A comment is required to reject."})
        return {
            "type": "Action.ShowCard",
            "title": title,
            "card": {
                "type": "AdaptiveCard",
                "body": [{"type": "TextBlock", "text": "What do you need to know?" if decision_key == "clarify" else
                          "Comment" + (" (required)" if required else " (optional)"), "weight": "Bolder"}, comment],
                "actions": [{"type": "Action.Submit", "title": "Send question" if decision_key == "clarify" else f"Send {decision_key.capitalize()}", "style": style,
                             "data": {"action": "mail_approval", "decision": decision_key, "message_id": msg_id}}],
            },
        }
    return [
        decision("✅ Approve", "approve", "positive", "Add a comment for the requester (optional)...", False),
        decision("❌ Reject", "reject", "destructive", "Say why you are rejecting this...", True),
        decision("❓ Ask for info", "clarify", "default", "What do you need to know before deciding?", True),
    ]


# ---------------------------------------------------------------- 'My Approval' list card (more than one approval mail)
_LIST_MAX = 10                 # approvals shown in one list card
_approval_lists = {}           # list_id -> {"period", "total", "items": [...]}; items get "decision"/"comment" when decided


def _ago(iso: str) -> str:
    import datetime
    try:
        then = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    mins = int((datetime.datetime.now(datetime.timezone.utc) - then).total_seconds() // 60)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 24:
        return f"{mins // 60} h ago"
    days = mins // (60 * 24)
    return "yesterday" if days == 1 else f"{days} days ago" if days < 7 else then.strftime("%d %b")


def _initials(name: str) -> str:
    parts = [p for p in re.split(r"[\s._@-]+", name or "") if p[:1].isalpha()]
    return "".join(p[0] for p in parts[:2]).upper() or "?"


def _mail_approvals_list_card(list_id: str, state: dict) -> dict:
    items, total = state["items"], state["total"]
    done = sum(1 for it in items if it.get("decision"))
    left = len(items) - done
    if left == 0:
        title, sub = f"\U0001F389 All done — {done} decision{'s' if done != 1 else ''} sent", "Each requester got your reply by email."
    else:
        title = f"\U0001F4DD {left} approval{'s' if left != 1 else ''} waiting for you"
        sub = f"Outlook · unread · {state['period']}" + (f" · {done} of {len(items)} done" if done else "")
    body = [{
        "type": "Container", "style": "accent", "bleed": True,
        "items": [
            {"type": "TextBlock", "text": title, "size": "Large", "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": sub, "isSubtle": True, "spacing": "None", "wrap": True},
        ],
    }]
    for i, it in enumerate(items):
        who = it.get("requested_by") or it.get("from") or "Unknown"
        if it.get("decision"):
            ok, ask = it["decision"] == "approve", it["decision"] == "clarify"
            rows = [{"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                    {"type": "TextBlock", "text": "❓" if ask else "✅" if ok else "❌", "size": "Medium"}]},
                {"type": "Column", "width": "stretch", "items": [
                    {"type": "TextBlock", "text": it["subject"], "weight": "Bolder", "wrap": True, "maxLines": 1},
                    {"type": "TextBlock", "spacing": "None", "size": "Small", "wrap": True,
                     "color": "Warning" if ask else "Good" if ok else "Attention",
                     "text": f"Asked {who} for more information · their reply will come back to My Approval" if ask
                     else f"{'Approved' if ok else 'Rejected'} · reply sent to {who}"}]}]}]
            if it.get("comment"):
                rows.append({"type": "TextBlock", "text": f"“{it['comment']}”", "isSubtle": True, "italic": True,
                             "size": "Small", "wrap": True, "maxLines": 2, "spacing": "Small"})
            body.append({"type": "Container", "style": "warning" if ask else "good" if ok else "attention", "spacing": "Medium", "items": rows})
            continue

        badge = ({"text": "↩ Reply to your question", "color": "Warning"} if it.get("clarification")
                 else {"text": f"⏰ Due {it['due']}", "color": "Warning"} if it.get("due")
                 else {"text": "● New", "color": "Accent"})

        def decide(title, key, style, input_id, placeholder, required):
            box = {"type": "Input.Text", "id": input_id, "placeholder": placeholder, "isMultiline": True}
            if required:
                box.update({"isRequired": True, "errorMessage": "Please write what you need to know." if key == "clarify"
                            else "A comment is required to reject."})
            return {"type": "Action.ShowCard", "title": title, "card": {
                "type": "AdaptiveCard",
                "body": [{"type": "TextBlock", "weight": "Bolder", "size": "Small",
                          "text": "What do you need to know?" if key == "clarify" else "Comment" + (" (required)" if required else " (optional)")}, box],
                "actions": [{"type": "Action.Submit", "title": "Send question" if key == "clarify" else f"Send {key.capitalize()}", "style": style,
                             "data": {"action": "mail_approval", "decision": key, "message_id": it["message_id"],
                                      "list_id": list_id, "idx": i, "comment_field": input_id}}]}}

        import approvals_page
        frm = str(it.get("from") or "")
        locked = approvals_page.is_view_only(frm.split(" (")[0], frm.rsplit("(", 1)[-1].rstrip(")") if "(" in frm else "", it.get("subject") or "")
        actions = ([] if locked else [
            decide("✅ Approve", "approve", "positive", f"a_{i}", "Add a comment for the requester (optional)...", False),
            decide("❌ Reject", "reject", "destructive", f"r_{i}", "Say why you are rejecting this...", True),
            decide("❓ Ask for info", "clarify", "default", f"q_{i}", "What do you need to know before deciding?", True),
        ]) + [{"type": "Action.ToggleVisibility", "title": "Details", "targetElements": [f"b_{i}"]}]
        if it.get("link"):
            actions.append({"type": "Action.OpenUrl", "title": "Open in Outlook", "url": it["link"]})
        body.append({
            "type": "Container", "style": "emphasis", "spacing": "Medium",
            "items": [
                {"type": "ColumnSet", "columns": [
                    {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                        {"type": "Container", "style": "accent", "minHeight": "38px", "verticalContentAlignment": "Center",
                         "items": [{"type": "TextBlock", "text": _initials(who), "weight": "Bolder",
                                    "horizontalAlignment": "Center", "color": "Accent"}]}]},
                    {"type": "Column", "width": "stretch", "items": [
                        {"type": "TextBlock", "text": it["subject"], "weight": "Bolder", "wrap": True, "maxLines": 2},
                        {"type": "TextBlock", "text": f"{who} · {_ago(it.get('received'))}", "isSubtle": True,
                         "size": "Small", "spacing": "None", "wrap": True}]},
                    {"type": "Column", "width": "auto", "items": [
                        {"type": "TextBlock", "size": "Small", "weight": "Bolder", **badge}]},
                ]},
                {"type": "TextBlock", "wrap": True, "size": "Small", "spacing": "Small",
                 "text": f"**You asked:** {(it.get('clarification') or {}).get('question', '')}" if it.get("clarification")
                 else f"**Needs approval:** {it.get('what_needs_approval') or it['subject']}"},
                {"type": "Container", "id": f"b_{i}", "isVisible": False, "spacing": "Small", "items": [
                    {"type": "TextBlock", "text": it.get("body") or "(no text)", "wrap": True, "size": "Small", "maxLines": 14}]},
                {"type": "ActionSet", "spacing": "Small", "actions": actions},
            ],
        })
    if total > len(items):
        body.append({"type": "TextBlock", "isSubtle": True, "size": "Small", "wrap": True, "spacing": "Medium",
                     "text": f"Showing the newest {len(items)} of {total}. Decide these, then type 'My Approval' again for the rest."})
    return {"type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "body": body}


async def send_mail_approvals_list_card(context: TurnContext, data: dict):
    import uuid
    list_id = uuid.uuid4().hex[:12]
    _approval_lists[list_id] = {"period": data.get("period", ""), "total": data.get("total", 0), "items": list(data.get("items") or [])}
    while len(_approval_lists) > 300:                   # keep memory bounded: forget the oldest lists
        _approval_lists.pop(next(iter(_approval_lists)))
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[Attachment(
        content_type="application/vnd.microsoft.card.adaptive", content=_mail_approvals_list_card(list_id, _approval_lists[list_id]))]))


CLARIFY_TITLE = "More information needed"      # also how _already_decided knows the approver's question


def decision_email_html(decision: str, comment: str = "", subject: str = "", requester: str = "", approver: str = "") -> str:
    """The reply sent to the requester: a small, email-safe card (tables and inline styles, so Outlook, Gmail and phones
    all show it the same). The words APPROVED / REJECTED stay in it for anyone filtering replies."""
    import datetime
    import html
    e = lambda t: html.escape(str(t or ""))
    ok, ask = decision == "approve", decision == "clarify"
    word, verb = ("APPROVED", "approved") if ok else ("REJECTED", "rejected")
    main, dark, soft, line = ("#0f9d58", "#0b7a44", "#ecfdf3", "#bbf7d0") if ok else ("#dc2626", "#b91c1c", "#fef2f2", "#fecaca")
    mark = "&#10003;" if ok else "&#10005;"
    if ask:     # a question, not a decision: no approved/rejected words anywhere (they would mark the trail as decided)
        word, main, dark, soft, line, mark = "MORE INFORMATION NEEDED", "#d97706", "#b45309", "#fffbeb", "#fde68a", "?"
    first = (str(requester or "").split("(")[0].strip().split() or [""])[0]
    who = e(approver) or "Your approver"
    font = "font-family:'Segoe UI',Segoe,Roboto,Helvetica,Arial,sans-serif;"
    when = datetime.datetime.now().strftime("%d %B %Y").lstrip("0")
    row = lambda k, v: (f"<tr><td style=\"{font}padding:9px 0;font-size:13px;color:#6b7280;width:120px;vertical-align:top;\">{k}</td>"
                        f"<td style=\"{font}padding:9px 0;font-size:14px;color:#111827;font-weight:600;vertical-align:top;\">{v}</td></tr>")
    badge = (f"<span style=\"display:inline-block;padding:3px 10px;border-radius:999px;background:{soft};border:1px solid {line};"
             f"color:{dark};font-size:12px;font-weight:700;letter-spacing:.04em;\">{mark}&nbsp;{word}</span>")
    rows = (row("Request", e(subject)) if subject else "") + row("Status" if ask else "Decision", badge) \
        + row("Asked by" if ask else "Decided by", who) + row("Date", when)
    note = ""
    if comment:
        note = (f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"margin-top:18px;\"><tr>"
                f"<td style=\"width:4px;background:{main};border-radius:4px;\"></td>"
                f"<td style=\"{font}background:#f9fafb;padding:14px 16px;border-radius:0 10px 10px 0;\">"
                f"<div style=\"font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:#6b7280;margin-bottom:6px;\">{'What is needed' if ask else 'Comment'}</div>"
                f"<div style=\"font-size:14px;line-height:1.55;color:#111827;\">{e(comment).replace(chr(10), '<br>')}</div></td></tr></table>")
    intro = (f"<b>{who}</b> needs <b style=\"color:{dark};\">a little more information</b> before deciding on your request. "
             "Please <b>reply to this email</b> with the details asked for below." if ask else
             f"Good news: <b>{who}</b> has <b style=\"color:{dark};\">{verb}</b> your request." if ok else
             f"<b>{who}</b> has <b style=\"color:{dark};\">{verb}</b> your request." + (" The reason is below." if comment else ""))
    return (
        f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"background:#f3f4f6;padding:24px 12px;\"><tr><td align=\"center\">"
        f"<table role=\"presentation\" width=\"560\" cellpadding=\"0\" cellspacing=\"0\" style=\"width:100%;max-width:560px;background:#ffffff;"
        f"border:1px solid #e5e7eb;border-radius:16px;overflow:hidden;\">"
        # banner
        f"<tr><td style=\"{font}background-color:{main};background-image:linear-gradient(135deg,{main},{dark});padding:22px 28px;color:#ffffff;\">"
        f"<table role=\"presentation\" cellpadding=\"0\" cellspacing=\"0\"><tr>"
        f"<td style=\"width:44px;height:44px;border-radius:22px;background:rgba(255,255,255,.2);text-align:center;vertical-align:middle;"
        f"font-size:22px;font-weight:700;color:#ffffff;{font}\">{mark}</td>"
        f"<td style=\"padding-left:14px;{font}\"><div style=\"font-size:11px;letter-spacing:.12em;text-transform:uppercase;color:#ffffff;opacity:.85;\">{'Approval request' if ask else 'Approval decision'}</div>"
        f"<div style=\"font-size:22px;font-weight:700;line-height:1.25;margin-top:2px;color:#ffffff;\">{CLARIFY_TITLE if ask else 'Request ' + verb}</div></td></tr></table></td></tr>"
        # body
        f"<tr><td style=\"{font}padding:24px 28px 8px;color:#111827;\">"
        f"<div style=\"font-size:15px;line-height:1.6;\">Hi{' ' + e(first) if first else ''},</div>"
        f"<div style=\"font-size:15px;line-height:1.6;margin-top:6px;\">{intro}</div>"
        f"<table role=\"presentation\" width=\"100%\" cellpadding=\"0\" cellspacing=\"0\" style=\"margin-top:18px;border-top:1px solid #f0f0f3;\">{rows}</table>"
        f"{note}</td></tr>"
        # footer
        f"<tr><td style=\"{font}padding:18px 28px 22px;\"><div style=\"border-top:1px solid #f0f0f3;padding-top:14px;font-size:12px;line-height:1.5;color:#9ca3af;\">"
        f"Sent with <b style=\"color:#6b7280;\">VIRA</b>, the AI assistant, on behalf of {who}. Reply to this email if you have any questions.</div></td></tr>"
        f"</table></td></tr></table>")


async def mail_view_only(user_email: str, message_id: str) -> str:
    """Why this mail can't be approved or rejected from VIRA (it comes from a view-only system such as Darwinbox or
    Epicor), or "" when it can. The sender and subject are read from the mailbox, not taken from the browser."""
    import approvals_page
    if not approvals_page.VIEW_ONLY:
        return ""
    token = await get_graph_token() if user_email and message_id else None
    if not token:
        return ""                                               # the reply itself will fail and say so
    try:
        async with aiohttp.ClientSession() as session:
            url = f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{quote(message_id, safe='')}?$select=from,subject"
            async with session.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=15) as resp:
                if resp.status != 200:
                    return ""
                m = await resp.json()
    except Exception:
        return ""
    sender = (m.get("from") or {}).get("emailAddress") or {}
    key = approvals_page.is_view_only(sender.get("name", ""), sender.get("address", ""), m.get("subject") or "")
    return approvals_page.view_only_text(key) if key else ""


async def send_mail_decision(user_email: str, message_id: str, decision: str, comment: str = "",
                             subject: str = "", requester: str = "", approver: str = "") -> str:
    """Reply to an approval mail with the decision card (decision_email_html). Returns "" when sent, else what went wrong.
    decision "clarify" asks the requester for more information: the question is recorded so that their reply comes
    back to My Approval (approvals_page); approve / reject closes such a question."""
    locked = await mail_view_only(user_email, message_id)     # Darwinbox / Epicor: decided in the system, not by a reply
    if locked:
        return locked
    token = await get_graph_token() if user_email and message_id else None
    if not token:
        return "Could not reach your mailbox to send the decision. Please try again."
    body = decision_email_html(decision, comment, subject, requester, approver or user_email)
    base = f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{quote(message_id, safe='')}"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    conversation_id = ""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(base + "?$select=conversationId,subject", headers=headers, timeout=15) as resp:
                if resp.status == 200:
                    got = await resp.json()
                    conversation_id = got.get("conversationId") or ""
                    subject = got.get("subject") or subject
            async with session.post(base + "/reply", headers=headers, json={"comment": body}, timeout=15) as resp:
                if resp.status not in (200, 202):
                    what = "question" if decision == "clarify" else "decision"
                    return f"Could not send your {what}: {resp.status} - {(await resp.text())[:300]}"
    except Exception as e:
        return f"Could not send your {'question' if decision == 'clarify' else 'decision'}: {e}"
    if conversation_id:
        import approvals_page
        if decision == "clarify":
            await asyncio.to_thread(approvals_page.record_clarification, user_email, conversation_id, message_id, subject, requester, comment)
        else:
            await asyncio.to_thread(approvals_page.close_clarification, user_email, conversation_id)
            await asyncio.to_thread(approvals_page.record_decided, user_email, conversation_id, subject, decision)
    return ""


async def handle_mail_approval_action(turn) -> bool:
    """Card submit from 'My Approval': reply to the requester with APPROVED/REJECTED and the approver's comment."""
    import html
    payload = turn.value_payload if isinstance(turn.value_payload, dict) else {}
    if payload.get("action") != "mail_approval":
        return False
    decision = payload.get("decision")
    message_id = payload.get("message_id")
    comment = (payload.get(payload.get("comment_field") or "approval_comment") or "").strip()
    list_state = _approval_lists.get(payload.get("list_id") or "")
    list_item = None
    if list_state is not None:
        try:
            list_item = list_state["items"][int(payload.get("idx"))]
        except (TypeError, ValueError, IndexError):
            list_item = None
        if list_item is not None and list_item.get("message_id") != message_id:
            list_item = None
    if list_item is not None and list_item.get("decision"):
        await turn.context.send_activity("ℹ️ You have already decided on this approval.")
        return True
    if decision not in ("approve", "reject", "clarify") or not message_id:
        await turn.context.send_activity("❌ This approval card is incomplete. Type 'My Approval' to load it again.")
        return True
    if decision == "reject" and not comment:
        await turn.context.send_activity("❌ A comment is required to reject. Please add one and send again.")
        return True
    if decision == "clarify" and not comment:
        await turn.context.send_activity("❌ Please write what you need to know, then send again.")
        return True

    user_email = getattr(turn, "current_user_email", None) or await get_current_user_email(turn.context, [])
    cached = _email_body_cache.get(message_id) or {}
    try:
        approver = turn.context.activity.from_property.name
    except Exception:
        approver = ""
    error = await send_mail_decision(user_email, message_id, decision, comment,
                                     (list_item or {}).get("subject") or cached.get("subject") or "",
                                     (list_item or {}).get("requested_by") or cached.get("sender_name") or "", approver)
    import approvals_page
    approvals_page.log_decision(
        user_email, "outlook", message_id, (list_item or {}).get("subject") or cached.get("subject") or "(No Subject)",
        (list_item or {}).get("requested_by") or cached.get("sender_name") or cached.get("sender_email") or "",
        decision, comment, not error, error or "", "chat")
    if error:
        await turn.context.send_activity(f"❌ {error}")
        return True

    if list_item is not None:   # list card: mark this one done and redraw the whole list in place
        list_item.update({"decision": decision, "comment": comment})
        try:
            await turn.context.update_activity(Activity(
                id=turn.context.activity.reply_to_id or turn.context.activity.id, type=ActivityTypes.message,
                attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive",
                                        content=_mail_approvals_list_card(payload["list_id"], list_state))]))
        except Exception as e_up:
            print(f"[Mail Approval List Update] {e_up}")
            label = "❓ Asked for more information" if decision == "clarify" else "✅ Approved" if decision == "approve" else "❌ Rejected"
            await turn.context.send_activity(f"{label}: \"{list_item['subject']}\". Your reply was sent to "
                                             f"{list_item.get('requested_by') or 'the requester'}.")
        return True

    cached = _email_body_cache.get(message_id) or {}
    subject = cached.get("subject") or "(No Subject)"
    sender = cached.get("sender_name") or cached.get("sender_email") or "the requester"
    done_card = {
        "type": "AdaptiveCard", "version": "1.3",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [
            {"type": "TextBlock", "text": subject, "weight": "Bolder", "size": "Large", "wrap": True},
            {"type": "FactSet", "facts": [{"title": "From", "value": f"{cached.get('sender_name', '')} ({cached.get('sender_email', '')})"},
                                          {"title": "Date", "value": cached.get("formatted_time", "")}]},
            {"type": "TextBlock", "wrap": True, "weight": "Bolder", "spacing": "Medium",
             "color": "Warning" if decision == "clarify" else "Good" if decision == "approve" else "Attention",
             "text": f"❓ Question sent to {sender}. Their reply will come back to My Approval." if decision == "clarify"
             else ("✅ Approved" if decision == "approve" else "❌ Rejected") + f" — your reply was sent to {sender}"},
        ] + ([{"type": "Container", "style": "emphasis", "items": [
                {"type": "TextBlock", "text": f"{'You asked' if decision == 'clarify' else 'Comment'}: {comment}", "wrap": True, "italic": True}]}] if comment else []),
    }
    try:
        await turn.context.update_activity(Activity(
            id=turn.context.activity.reply_to_id or turn.context.activity.id, type=ActivityTypes.message,
            attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=done_card)]))
    except Exception as e_up:
        print(f"[Mail Approval Card Update] {e_up}")
        label = "❓ Asked for more information" if decision == "clarify" else "✅ Approved" if decision == "approve" else "❌ Rejected"
        await turn.context.send_activity(f"{label}: \"{subject}\". Your reply was sent to {sender}.")
    return True


# ---------------------------------------------------------------- inbox card: compact rows, tap one to open it


def friendly_time(iso: str, context=None) -> str:
    """'09:12', 'Yesterday', 'Mon' or '03 Dec', in the user's own time (their device's offset), like a mail app."""
    import datetime
    try:
        when = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")[:25])
    except (TypeError, ValueError):
        return ""
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    stamp = getattr(getattr(context, "activity", None), "local_timestamp", None)
    offset = stamp.utcoffset() if stamp is not None and getattr(stamp, "tzinfo", None) else None
    tz = datetime.timezone(offset) if offset is not None else datetime.timezone.utc
    when, now = when.astimezone(tz), datetime.datetime.now(tz)
    days = (now.date() - when.date()).days
    if days <= 0:
        return when.strftime("%H:%M") + ("" if offset is not None else " UTC")
    if days == 1:
        return "Yesterday"
    if days < 7:
        return when.strftime("%a")
    return when.strftime("%d %b" if when.year == now.year else "%d %b %Y")


def _file_size(n) -> str:
    n = int(n or 0)
    return f"{n / (1024 * 1024):.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


_inbox_lists = {}              # list_id -> {"owner", "title", "summary", "open", "emails": [...]}; newest 300 kept
OPEN_BODY_CHARS = 6000         # of the open email's text shown in the card (the rest: Open in Outlook)


def _inbox_card(list_id: str, state: dict, context=None) -> dict:
    """One card for a list of emails: a compact row each (initials, sender, subject, one-line preview, time, 📎 ❗ ●).
    Tapping a row opens that email in the same card (full text, attachments, Reply / Reply all / Forward / Open in
    Outlook); tapping it again, or another row, folds it. One email open at a time keeps the card small."""
    emails, opened = state["emails"], state.get("open")
    n = len(emails)
    unread = sum(1 for e in emails if e["unread"])
    sub = "Inbox · " + (f"{unread} unread" if unread else "all read") + " · tap an email to open it"
    body = [{"type": "Container", "style": "accent", "bleed": True, "items": [
        {"type": "TextBlock", "text": state.get("title") or f"📬 Your latest {n} email{'s' if n != 1 else ''}",
         "size": "Large", "weight": "Bolder", "wrap": True},
        {"type": "TextBlock", "text": sub, "isSubtle": True, "spacing": "None", "wrap": True}]}]
    if state.get("summary"):
        body.append({"type": "TextBlock", "text": "✨ " + state["summary"], "wrap": True, "spacing": "Medium"})

    for i, e in enumerate(emails):
        is_open = i == opened
        weight = "Bolder" if e["unread"] else "Default"
        marks = ("📎 " if e["attachments"] else "") + ("❗" if e["important"] else "")
        header = {"type": "ColumnSet",
                  "selectAction": {"type": "Action.Submit", "title": "Close" if is_open else "Open",
                                   "data": {"action": "email_open", "l": list_id, "i": i, "quiet": True}},
                  "columns": [
            {"type": "Column", "width": "auto", "verticalContentAlignment": "Center", "items": [
                {"type": "Container", "style": "accent" if e["unread"] else "default", "minHeight": "38px",
                 "verticalContentAlignment": "Center", "items": [
                     {"type": "TextBlock", "text": _initials(e["sender_name"]), "weight": "Bolder",
                      "horizontalAlignment": "Center", "color": "Accent" if e["unread"] else "Default"}]}]},
            {"type": "Column", "width": "stretch", "items": [
                {"type": "TextBlock", "text": e["sender_name"], "weight": weight, "maxLines": 1},
                {"type": "TextBlock", "text": e["subject"], "weight": weight, "spacing": "None",
                 "color": "Accent" if e["unread"] else "Default", "wrap": is_open, "maxLines": 3 if is_open else 1}]
                + ([] if is_open else [{"type": "TextBlock", "text": e["preview"] or " ", "isSubtle": True,
                                        "size": "Small", "maxLines": 1, "spacing": "None"}])},
            {"type": "Column", "width": "auto", "items": [
                {"type": "TextBlock", "text": friendly_time(e["received"], context), "size": "Small",
                 "horizontalAlignment": "Right", "weight": weight, "isSubtle": not e["unread"],
                 "color": "Accent" if e["unread"] else "Default"},
                {"type": "TextBlock", "text": ("▴" if is_open else (marks + (" ●" if e["unread"] else "")).strip()) or " ",
                 "size": "Small", "horizontalAlignment": "Right", "spacing": "None", "color": "Accent"}]},
        ]}
        row = {"type": "Container", "style": "emphasis", "spacing": "Small", "items": [header]}
        if is_open:
            row["items"].append({"type": "Container", "separator": True, "spacing": "Small", "items": _open_email(e)})
        body.append(row)
    return {"type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "body": body}


def _open_email(e: dict) -> list:
    """The open row: who and when, the whole text, attachments, and the Reply / Reply all / Forward / Outlook buttons."""
    text = e["text"]
    shown = text if len(text) <= OPEN_BODY_CHARS else text[:OPEN_BODY_CHARS].rsplit(" ", 1)[0] + " …"

    def box(title, reply_type, fields, extra):
        return {"type": "Action.ShowCard", "title": title, "card": {
            "type": "AdaptiveCard", "body": fields,
            "actions": [{"type": "Action.Submit", "title": "Send", "style": "positive",
                         "data": {"action": "email_reply", "message_id": e["id"], "reply_type": reply_type, **extra}}]}}

    actions = [
        box("↩️ Reply", "reply", [{"type": "Input.Text", "id": "rb", "isMultiline": True, "isRequired": True,
                                   "placeholder": f"Reply to {e['sender_name']}...", "errorMessage": "Type your reply first."}],
            {"reply_body_field": "rb"}),
        box("🔄 Reply all", "reply_all", [{"type": "Input.Text", "id": "ra", "isMultiline": True, "isRequired": True,
                                           "placeholder": "Reply to everyone...", "errorMessage": "Type your reply first."}],
            {"reply_body_field": "ra"}),
        box("➡️ Forward", "forward", [
            {"type": "Input.Text", "id": "ft", "isRequired": True, "placeholder": "To: a name or an email address",
             "errorMessage": "Enter who to forward it to."},
            {"type": "Input.Text", "id": "fb", "isMultiline": True, "placeholder": "Add a message (optional)..."}],
            {"forward_to_field": "ft", "forward_body_field": "fb"}),
    ]
    if e["link"]:
        actions.append({"type": "Action.OpenUrl", "title": "Open in Outlook", "url": e["link"]})
    items = [
        {"type": "TextBlock", "wrap": True, "size": "Small", "isSubtle": True,
         "text": f"From {e['sender_name']}" + (f" <{e['sender_email']}>" if e["sender_email"] else "") + f" · {e['when']}"},
        {"type": "TextBlock", "text": shown or "(no text)", "wrap": True, "spacing": "Small"},
    ]
    if len(text) > OPEN_BODY_CHARS:
        items.append({"type": "TextBlock", "text": "The rest of this email is in Outlook.", "isSubtle": True,
                      "size": "Small", "spacing": "None", "wrap": True})
    if e["attachments"]:
        items.append({"type": "TextBlock", "wrap": True, "size": "Small", "spacing": "Small",
                      "text": "  \n".join(f"📎 {a['name']} ({_file_size(a['size'])})" for a in e["attachments"])})
    items.append({"type": "ActionSet", "spacing": "Small", "actions": actions})
    return items


def _inbox_entry(e: dict, attachments: list, context=None) -> dict:
    """What the card needs of one Graph message (kept in memory so opening an email needs no Graph call)."""
    import re as _re
    sender = (e.get("from") or {}).get("emailAddress") or {}
    text = clean_html((e.get("body") or {}).get("content") or e.get("bodyPreview") or "")
    entry = {
        "id": e.get("id"), "subject": e.get("subject") or "(No Subject)",
        "sender_name": sender.get("name") or sender.get("address") or "Unknown Sender", "sender_email": sender.get("address") or "",
        "received": e.get("receivedDateTime"), "when": local_time(e.get("receivedDateTime"), context),
        "unread": not e.get("isRead", True), "important": str(e.get("importance")).lower() == "high",
        "link": e.get("webLink") if str(e.get("webLink") or "").startswith("https://") else None,
        "preview": _re.sub(r"\s+", " ", e.get("bodyPreview") or text).strip()[:160], "text": text,
        "attachments": [{"name": a.get("name") or "Attachment", "size": a.get("size") or 0} for a in attachments or []],
    }
    if entry["id"]:                                 # the Reply / Forward confirmation shows what was answered from this
        _email_body_cache[entry["id"]] = {"clean_body": text, "subject": entry["subject"], "sender_name": entry["sender_name"],
                                          "sender_email": entry["sender_email"], "formatted_time": entry["when"]}
    return entry


async def _send_inbox_card(context: TurnContext, emails: list, title: str = None, summary: str = None):
    import asyncio
    import uuid
    emails = emails[:LIST_MAX]
    owner = await get_current_user_email(context, [])

    async def names(e):
        if not (owner and e.get("hasAttachments") and e.get("id")):
            return []
        try:
            return await get_email_attachments(owner, e["id"])
        except Exception as ex:
            print(f"[Attachments Fetch Error] {ex}")
            return []
    attachments = await asyncio.gather(*(names(e) for e in emails))     # all at once, not one after another
    list_id = uuid.uuid4().hex[:12]
    _inbox_lists[list_id] = {"owner": (owner or "").lower(), "title": title, "open": None,
                             "summary": (summary or "").strip()[:600] or None,
                             "emails": [_inbox_entry(e, a, context) for e, a in zip(emails, attachments)]}
    while len(_inbox_lists) > 300:                  # keep memory bounded: forget the oldest lists
        _inbox_lists.pop(next(iter(_inbox_lists)))
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=_inbox_card(list_id, _inbox_lists[list_id], context))]))


async def handle_inbox_open(turn) -> bool:
    """A row of the inbox card was tapped: open that email in the card (or fold it if it was open)."""
    import access_module
    if not await access_module.allowed_in_turn(turn.context, "emails", "inbox card"):
        return True
    payload = turn.value_payload
    state = _inbox_lists.get(str(payload.get("l") or ""))
    if not state:
        await turn.context.send_activity("This email list has expired. Ask me for your emails again.")
        return True
    me = (await get_current_user_email(turn.context, []) or "").lower()
    if not me or me != state["owner"]:              # only the person whose mailbox it is
        await turn.context.send_activity("❌ This email list belongs to someone else.")
        return True
    try:
        i = int(payload.get("i"))
    except (TypeError, ValueError):
        return True
    if not 0 <= i < len(state["emails"]):
        return True
    state["open"] = None if state.get("open") == i else i
    card = Activity(type=ActivityTypes.message, attachments=[Attachment(
        content_type="application/vnd.microsoft.card.adaptive", content=_inbox_card(payload["l"], state, turn.context))])
    try:
        card.id = turn.context.activity.reply_to_id or turn.context.activity.id
        await turn.context.update_activity(card)
    except Exception as ex:                         # the channel can't redraw a card: show it again below
        print(f"[Inbox card update] {ex}")
        card.id = None
        await turn.context.send_activity(card)
    return True


async def send_emails_list_card(context: TurnContext, emails: list, approval: bool = False,
                                title: str = None, summary: str = None):
    if not emails:
        await context.send_activity("No recent emails found.")
        return
    if not approval:                                # a list of emails: one compact card
        return await _send_inbox_card(context, emails, title, summary)

    for email_data in emails[:LIST_MAX]:
        msg_id = email_data.get("id")
        subject = email_data.get("subject") or "(No Subject)"
        sender = email_data.get("from", {}).get("emailAddress", {})
        sender_name = sender.get("name") or sender.get("address") or "Unknown Sender"
        sender_email = sender.get("address") or ""
        received_time = email_data.get("receivedDateTime", "")
        
        body_dict = email_data.get("body") or {}
        raw_body = body_dict.get("content") or email_data.get("bodyPreview") or ""
        clean_body = clean_html(raw_body)
        
        formatted_time = local_time(received_time, context)

        if msg_id:
            _email_body_cache[msg_id] = {
                "clean_body": clean_body,
                "subject": subject,
                "sender_name": sender_name,
                "sender_email": sender_email,
                "formatted_time": formatted_time
            }
        
        attachments_facts = []
        if email_data.get("hasAttachments"):
            try:
                user_email = await get_current_user_email(context, [])
                attachments_list = await get_email_attachments(user_email, msg_id)
                if attachments_list:
                    for att in attachments_list:
                        att_name = att.get("name") or "Attachment"
                        att_size = att.get("size", 0)
                        if att_size > 1024 * 1024:
                            size_str = f"{att_size / (1024 * 1024):.1f} MB"
                        else:
                            size_str = f"{att_size / 1024:.1f} KB"
                        attachments_facts.append(f"📎 {att_name} ({size_str})")
            except Exception as e_att:
                print(f"[Attachments Fetch Error] {e_att}")

        card_payload = {
            "type": "AdaptiveCard",
            "version": "1.3",
            "body": [
                {
                    "type": "TextBlock",
                    "text": "📧 New Email Received" if not email_data.get("isRead", True) else "📧 Email Details",
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": "Accent"
                },
                {
                    "type": "TextBlock",
                    "text": subject,
                    "weight": "Bolder",
                    "size": "Large",
                    "wrap": True
                },
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": "From", "value": f"{sender_name} ({sender_email})"},
                        {"title": "Date", "value": formatted_time}
                    ],
                    "spacing": "Medium"
                },
                {
                    "type": "TextBlock",
                    "text": "Message Body:",
                    "weight": "Bolder",
                    "spacing": "Medium"
                },
                {
                    "type": "Container",
                    "style": "accent",
                    "bleed": True,
                    "items": [
                        {
                            "type": "TextBlock",
                            "text": clean_body,
                            "wrap": True,
                            "maxLines": 15,
                            "spacing": "Small"
                        }
                    ]
                }
            ],
            "actions": [
                {
                    "type": "Action.ShowCard",
                    "title": "↩️ Reply",
                    "card": {
                        "type": "AdaptiveCard",
                        "body": [
                            {
                                "type": "Input.Text",
                                "id": "reply_body",
                                "placeholder": "Type your reply here...",
                                "isMultiline": True,
                                "isRequired": True,
                                "errorMessage": "Type your reply first."
                            }
                        ],
                        "actions": [
                            {
                                "type": "Action.Submit",
                                "title": "Send Reply",
                                "style": "positive",
                                "data": {
                                    "action": "email_reply",
                                    "message_id": msg_id,
                                    "reply_type": "reply"
                                }
                            }
                        ]
                    }
                },
                {
                    "type": "Action.ShowCard",
                    "title": "🔄 Reply All",
                    "card": {
                        "type": "AdaptiveCard",
                        "body": [
                            {
                                "type": "Input.Text",
                                "id": "reply_body",
                                "placeholder": "Type your reply to all here...",
                                "isMultiline": True,
                                "isRequired": True,
                                "errorMessage": "Type your reply first."
                            }
                        ],
                        "actions": [
                            {
                                "type": "Action.Submit",
                                "title": "Send Reply to All",
                                "style": "positive",
                                "data": {
                                    "action": "email_reply",
                                    "message_id": msg_id,
                                    "reply_type": "reply_all"
                                }
                            }
                        ]
                    }
                },
                {
                    "type": "Action.ShowCard",
                    "title": "➡️ Forward",
                    "card": {
                        "type": "AdaptiveCard",
                        "body": [
                            {
                                "type": "Input.Text",
                                "id": "forward_to",
                                "placeholder": "Recipient email address (e.g. user@example.com)",
                                "style": "email",
                                "isRequired": True,
                                "errorMessage": "Enter who to forward it to."
                            },
                            {
                                "type": "Input.Text",
                                "id": "forward_body",
                                "placeholder": "Type your forward message here (optional)...",
                                "isMultiline": True
                            }
                        ],
                        "actions": [
                            {
                                "type": "Action.Submit",
                                "title": "Forward Email",
                                "style": "positive",
                                "data": {
                                    "action": "email_reply",
                                    "message_id": msg_id,
                                    "reply_type": "forward"
                                }
                            }
                        ]
                    }
                }
            ],
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
        }
        
        if approval:
            card_payload["body"][0]["text"] = "\U0001F4DD Waiting for your approval"
            # Approve / Reject first, then the usual Reply (Reply All and Forward are left out to keep the card short).
            import approvals_page
            locked = approvals_page.is_view_only(sender_name, sender_email, subject)
            card_payload["actions"] = _mail_approval_actions(msg_id, bool(locked)) + card_payload["actions"][:1]
            if locked:
                card_payload["body"].append({"type": "TextBlock", "wrap": True, "size": "Small", "isSubtle": True,
                                             "text": "👁 " + approvals_page.view_only_text(locked)})

        if attachments_facts:
            card_payload["body"].append({
                "type": "TextBlock",
                "text": "**📎 Attachments:**\n" + "\n".join(attachments_facts),
                "wrap": True,
                "spacing": "Medium"
            })
            
        card_attachment = Attachment(
            content_type="application/vnd.microsoft.card.adaptive",
            content=card_payload
        )
        await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))

async def send_calendar_event_card(context: TurnContext, event_data: dict, title: str, color: str):
    subject = event_data.get("subject") or "(No Subject)"
    start = event_data.get("start") or {}
    end = event_data.get("end") or {}
    start_time = start.get("dateTime", "")
    end_time = end.get("dateTime", "")
    location = (event_data.get("location") or {}).get("displayName") or "No Location"
    attendees = event_data.get("attendees") or []
    
    def format_dt(dt_str):
        if not dt_str:
            return ""
        try:
            from datetime import datetime
            dt = datetime.strptime(dt_str[:19], "%Y-%m-%dT%H:%M:%S")
            return dt.strftime("%b %d, %Y at %I:%M %p")
        except Exception:
            return dt_str
            
    formatted_start = format_dt(start_time)
    formatted_end = format_dt(end_time)
    
    attendee_names = []
    for att in attendees:
        name = att.get("emailAddress", {}).get("name")
        addr = att.get("emailAddress", {}).get("address")
        disp = name if (name and name.strip()) else addr
        if disp:
            attendee_names.append(disp)
    attendee_str = ", ".join(attendee_names) if attendee_names else "None"
    
    theme_color = "Accent"
    if color.lower() == "good":
        theme_color = "Good"
    elif color.lower() == "warning":
        theme_color = "Warning"
    elif color.lower() == "attention":
        theme_color = "Attention"
        
    facts = [
        {"title": "Subject", "value": subject},
        {"title": "Starts", "value": formatted_start},
        {"title": "Ends", "value": formatted_end},
        {"title": "Location", "value": location or "None"},
        {"title": "Attendees", "value": attendee_str}
    ]
    
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": [
            {
                "type": "TextBlock",
                "text": title,
                "weight": "Bolder",
                "size": "Medium",
                "color": theme_color
            },
            {
                "type": "FactSet",
                "facts": facts,
                "spacing": "Medium"
            }
        ],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    
    event_id = event_data.get("id")
    if event_id:
        import urllib.parse
        encoded_id = urllib.parse.quote(event_id)
        card_payload["actions"] = [
            {
                "type": "Action.OpenUrl",
                "title": "📅 Open in Teams",
                "url": f"https://teams.microsoft.com/l/calendar/0/0?eventId={encoded_id}"
            }
        ]
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))

async def send_calendar_events_list_card(context: TurnContext, events_list: list):
    body_elements = []
    
    active_events = [ev for ev in events_list if not ev.get("isCancelled")]
    cancelled_events = [ev for ev in events_list if ev.get("isCancelled")]
    
    body_elements.append({
        "type": "TextBlock",
        "text": "📅 Active Meetings",
        "weight": "Bolder",
        "size": "Medium",
        "color": "Accent"
    })
    
    def format_dt(dt_str):
        if not dt_str:
            return ""
        try:
            from datetime import datetime
            dt = datetime.strptime(dt_str[:19], "%Y-%m-%dT%H:%M:%S")
            return dt.strftime("%b %d, %Y at %I:%M %p")
        except Exception:
            return dt_str

    def build_event_container(ev, is_cancelled_flag=False):
        subject = ev.get("subject") or "(No Subject)"
        start_time = (ev.get("start") or {}).get("dateTime", "")
        end_time = (ev.get("end") or {}).get("dateTime", "")
        location = (ev.get("location") or {}).get("displayName") or ""
        attendees = ev.get("attendees") or []
        
        time_str = f"{format_dt(start_time)} - {format_dt(end_time)}"
        
        attendee_names = []
        for att in attendees:
            name = att.get("emailAddress", {}).get("name")
            addr = att.get("emailAddress", {}).get("address")
            disp = name if (name and name.strip()) else addr
            if disp:
                attendee_names.append(disp)
        attendee_str = ", ".join(attendee_names) if attendee_names else "None"
        
        facts = [
            {"title": "Time", "value": time_str},
            {"title": "Location", "value": location or "None"},
            {"title": "Attendees", "value": attendee_str}
        ]
        
        icon = "❌ " if is_cancelled_flag else "🗓️ "
        ev_items = [
            {
                "type": "TextBlock",
                "text": f"{icon}{subject}",
                "weight": "Bolder",
                "wrap": True
            },
            {
                "type": "FactSet",
                "facts": facts,
                "spacing": "Small"
            }
        ]
        
        join_url = ev.get("onlineMeetingUrl") or (ev.get("onlineMeeting") or {}).get("joinUrl")
        if join_url:
            ev_items.append({
                "type": "ActionSet",
                "spacing": "Small",
                "actions": [
                    {
                        "type": "Action.OpenUrl",
                        "title": "Join Meeting",
                        "url": join_url,
                        "style": "positive"
                    }
                ]
            })
            
        ev_container = {
            "type": "Container",
            "spacing": "Medium",
            "separator": True,
            "items": ev_items
        }
        return ev_container

    if not active_events:
        body_elements.append({
            "type": "TextBlock",
            "text": "No upcoming meetings or events found.",
            "spacing": "Medium",
            "italic": True
        })
    else:
        for ev in active_events[:5]:
            body_elements.append(build_event_container(ev, is_cancelled_flag=False))
            
    if cancelled_events:
        body_elements.append({
            "type": "TextBlock",
            "text": "❌ Cancelled Meetings",
            "weight": "Bolder",
            "size": "Medium",
            "color": "Attention",
            "spacing": "Large",
            "separator": True
        })
        for ev in cancelled_events[:5]:
            body_elements.append(build_event_container(ev, is_cancelled_flag=True))
            
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": body_elements,
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))

async def send_meeting_mom_card(context: TurnContext, mom_data: dict):
    subject = mom_data.get("meeting_subject") or "Teams Sync"
    summary = mom_data.get("summary") or "No summary generated."
    discussion_topics = mom_data.get("discussion_topics") or []
    decisions = mom_data.get("decisions") or []
    action_items = mom_data.get("action_items") or []
    open_questions = mom_data.get("open_questions") or []
    next_steps = mom_data.get("next_steps") or []
    meeting_id = mom_data.get("meeting_id") or ""
    
    body = [
        {
            "type": "TextBlock",
            "text": "📋 Minutes of Meeting (MoM)",
            "weight": "Bolder",
            "size": "Large",
            "color": "Accent"
        },
        {
            "type": "FactSet",
            "facts": [
                {"title": "Meeting", "value": subject},
                {"title": "Document Type", "value": "Official Meeting Record"}
            ],
            "spacing": "Medium"
        },
        {
            "type": "TextBlock",
            "text": "Executive Summary",
            "weight": "Bolder",
            "size": "Medium",
            "spacing": "Medium"
        },
        {
            "type": "TextBlock",
            "text": summary,
            "wrap": True,
            "spacing": "Small"
        }
    ]
    
    if discussion_topics:
        body.append({
            "type": "TextBlock",
            "text": "Discussion & Key Topics",
            "weight": "Bolder",
            "size": "Medium",
            "spacing": "Medium"
        })
        for dt in discussion_topics:
            topic_title = dt.get("topic") or "General Discussion"
            topic_summary = dt.get("summary") or ""
            body.append({
                "type": "TextBlock",
                "text": f"• **{topic_title}**: {topic_summary}",
                "wrap": True,
                "spacing": "Small"
            })
            
    if decisions:
        body.append({
            "type": "TextBlock",
            "text": "Key Decisions & Agreements",
            "weight": "Bolder",
            "size": "Medium",
            "spacing": "Medium"
        })
        decisions_str = "\n".join([f"• {dec}" for dec in decisions])
        body.append({
            "type": "TextBlock",
            "text": decisions_str,
            "wrap": True,
            "spacing": "Small"
        })
        
    if action_items:
        body.append({
            "type": "TextBlock",
            "text": "Action Items & Deliverables",
            "weight": "Bolder",
            "size": "Medium",
            "spacing": "Medium"
        })
        table_lines = [
            "| Task / Action | Owner | Deadline | Priority |",
            "| :--- | :--- | :--- | :--- |"
        ]
        for item in action_items:
            task = (item.get("task") or item.get("action") or "Task").replace("|", "-")
            owner = (item.get("owner") or "Unassigned").replace("|", "-")
            deadline = (item.get("deadline") or "TBD").replace("|", "-")
            priority = (item.get("priority") or "Medium").replace("|", "-")
            table_lines.append(f"| {task} | {owner} | {deadline} | {priority} |")
            
        body.append({
            "type": "TextBlock",
            "text": "\n".join(table_lines),
            "wrap": True,
            "spacing": "Small"
        })
        
    if open_questions or next_steps:
        body.append({
            "type": "TextBlock",
            "text": "Open Items & Next Steps",
            "weight": "Bolder",
            "size": "Medium",
            "spacing": "Medium"
        })
        next_items = []
        for oq in open_questions:
            next_items.append(f"• **Open Item:** {oq}")
        for ns in next_steps:
            next_items.append(f"• **Next Step:** {ns}")
            
        body.append({
            "type": "TextBlock",
            "text": "\n".join(next_items),
            "wrap": True,
            "spacing": "Small"
        })
        
    actions = [
        {
            "type": "Action.Submit",
            "title": "Email MoM to Attendees",
            "style": "positive",
            "data": {
                "action": "email_mom_confirm_prompt",
                "meeting_id": meeting_id,
                "meeting_subject": subject,
                "summary": summary,
                "discussion_topics": discussion_topics,
                "decisions": decisions,
                "action_items": action_items,
                "open_questions": open_questions,
                "next_steps": next_steps
            }
        }
    ]
    
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": body,
        "actions": actions,
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))

async def send_calendar_conflict_card(context: TurnContext, conflict_data: dict):
    subject = conflict_data.get("subject") or "(No Subject)"
    start_time = conflict_data.get("start_time")
    end_time = conflict_data.get("end_time")
    description = conflict_data.get("description") or ""
    attendees = conflict_data.get("attendees") or []
    busy_list = conflict_data.get("busy_attendees") or []
    
    def format_dt(dt_str):
        if not dt_str:
            return ""
        try:
            from datetime import datetime
            dt = datetime.strptime(dt_str[:19], "%Y-%m-%dT%H:%M:%S")
            return dt.strftime("%b %d, %Y at %I:%M %p")
        except Exception:
            return dt_str
            
    formatted_time = f"{format_dt(start_time)} - {format_dt(end_time)}"
    busy_str = ", ".join(busy_list)
    
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": [
            {
                "type": "TextBlock",
                "text": "⚠️ Calendar Overlap Detected",
                "weight": "Bolder",
                "size": "Medium",
                "color": "Warning"
            },
            {
                "type": "TextBlock",
                "text": f"One or more attendees are busy during the requested slot for meeting **'{subject}'**.",
                "wrap": True
            },
            {
                "type": "FactSet",
                "facts": [
                    {"title": "Requested Time", "value": formatted_time},
                    {"title": "Busy Attendees", "value": busy_str}
                ],
                "spacing": "Medium"
            },
            {
                "type": "TextBlock",
                "text": "Option 1: Change the Time",
                "weight": "Bolder",
                "spacing": "Large"
            },
            {
                "type": "Container",
                "items": [
                    {
                        "type": "Input.Text",
                        "id": "new_start_time",
                        "label": "New Start Time (ISO format, e.g. 2026-07-28T16:00:00)",
                        "placeholder": start_time
                    },
                    {
                        "type": "Input.Text",
                        "id": "new_end_time",
                        "label": "New End Time (ISO format, e.g. 2026-07-28T17:00:00)",
                        "placeholder": end_time
                    }
                ]
            },
            {
                "type": "TextBlock",
                "text": "Option 2: Update Attendees",
                "weight": "Bolder",
                "spacing": "Large"
            },
            {
                "type": "Container",
                "items": [
                    {
                        "type": "Input.Text",
                        "id": "new_attendees",
                        "label": "New Attendees List (comma-separated emails)",
                        "placeholder": ", ".join(attendees)
                    }
                ]
            }
        ],
        "actions": [
            {
                "type": "Action.Submit",
                "title": "Reschedule Meeting",
                "style": "positive",
                "data": {
                    "action": "reschedule_meeting",
                    "submit_type": "change_time",
                    "subject": subject,
                    "description": description,
                    "orig_start_time": start_time,
                    "orig_end_time": end_time,
                    "orig_attendees": attendees
                }
            },
            {
                "type": "Action.Submit",
                "title": "Update Attendees",
                "style": "positive",
                "data": {
                    "action": "reschedule_meeting",
                    "submit_type": "change_attendees",
                    "subject": subject,
                    "description": description,
                    "orig_start_time": start_time,
                    "orig_end_time": end_time,
                    "orig_attendees": attendees
                }
            }
        ],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))


async def handle_generate_meeting_mom(turn, tool_call):
    import datetime
    import urllib.parse
    tool_result = {}
    meeting_subject = tool_call.get("meeting_subject")
    meeting_id = tool_call.get("meeting_id")

    if turn.current_user_email:
        token = await get_graph_token()
        if token:
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            matched_event = None
            if meeting_id:
                ev_url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/events/{meeting_id}"
                async with aiohttp.ClientSession() as session:
                    async with session.get(ev_url, headers=headers, timeout=15) as resp:
                        if resp.status == 200:
                            matched_event = await resp.json()
            else:
                import datetime
                device_now = turn.context.activity.local_timestamp
                now_dt = device_now if device_now else datetime.datetime.now()
                start_dt = now_dt - datetime.timedelta(days=14)
                end_dt = now_dt + datetime.timedelta(days=1)
                start_time = start_dt.strftime('%Y-%m-%dT00:00:00')
                end_time = end_dt.strftime('%Y-%m-%dT23:59:59')

                import urllib.parse
                start_enc = urllib.parse.quote(start_time)
                end_enc = urllib.parse.quote(end_time)

                url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/calendarView?startDateTime={start_enc}&endDateTime={end_enc}&$top=50&$select=id,subject,start,end,onlineMeetingUrl,onlineMeeting,attendees"
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers=headers, timeout=15) as resp:
                        if resp.status == 200:
                            event_data = await resp.json()
                            events = event_data.get("value", [])

                            if meeting_subject:
                                sub_lower = meeting_subject.strip().lower()
                                for ev in events:
                                    ev_subj = str(ev.get("subject", "")).lower()
                                    if sub_lower in ev_subj:
                                        matched_event = ev
                                        break
                            else:
                                online_meetings = []
                                for ev in events:
                                    join_url = ev.get("onlineMeetingUrl") or (ev.get("onlineMeeting") or {}).get("joinUrl")
                                    if join_url:
                                        online_meetings.append(ev)

                                if online_meetings:
                                    online_meetings.sort(key=lambda x: (x.get("end") or {}).get("dateTime", ""), reverse=True)
                                    matched_event = online_meetings[0]

            if not matched_event:
                print("[MoM] No calendar event matched the meeting asked for")
                tool_result = {"error": "Could not find any matching online meeting in your calendar."}
            else:
                print("[MoM] Found the calendar event")
                join_url = matched_event.get("onlineMeetingUrl") or (matched_event.get("onlineMeeting") or {}).get("joinUrl")
                print(f"[MoM] Event join URL: {join_url}")
                if not join_url:
                    tool_result = {"error": f"The meeting '{matched_event.get('subject')}' does not have an online Teams meeting link."}
                else:
                    user_guid = None
                    async with aiohttp.ClientSession() as session:
                        guid_url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}?$select=id"
                        async with session.get(guid_url, headers=headers, timeout=10) as resp:
                            if resp.status == 200:
                                guid_data = await resp.json()
                                user_guid = guid_data.get("id")
                                print(f"[MoM] Resolved {turn.current_user_email} to GUID: {user_guid}")
                            else:
                                print(f"[MoM] Failed to resolve GUID for {turn.current_user_email}: {resp.status}")

                    if not user_guid:
                        tool_result = {"error": "Failed to resolve your Entra ID Object GUID to fetch meeting details."}
                    else:
                        import urllib.parse
                        encoded_join_url = urllib.parse.quote(join_url)
                        meeting_filter_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings?$filter=JoinWebUrl eq '{encoded_join_url}'"
                        online_meeting_id = None
                        access_denied_message = (
                            "Access Denied (403 Forbidden from Microsoft Graph API): The application is missing the required permission 'OnlineMeetingTranscript.Read.All'. "
                            "Please ask your Azure AD / Microsoft 365 Administrator to grant and consent to the 'OnlineMeetingTranscript.Read.All' Application permission for VIRA in Azure Portal (Entra ID App Registrations -> API Permissions)."
                        )
                        async with aiohttp.ClientSession() as session:
                            async with session.get(meeting_filter_url, headers=headers, timeout=15) as resp:
                                print(f"[MoM] onlineMeetings status: {resp.status}")
                                if resp.status == 200:
                                    meeting_res = await resp.json()
                                    print(f"[MoM] onlineMeetings response: {meeting_res}")
                                    meetings_list = meeting_res.get("value", [])
                                    if meetings_list:
                                        online_meeting_id = meetings_list[0].get("id")
                                elif resp.status in [401, 403]:
                                    tool_result = {"error": access_denied_message}

                        print(f"[MoM] Resolved online_meeting_id: {online_meeting_id}")
                        if not online_meeting_id:
                            if "tool_result" not in locals():
                                tool_result = {"error": "Could not resolve the Teams online meeting ID."}
                        else:
                            transcripts_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings/{online_meeting_id}/transcripts"
                            transcript_id = None
                            async with aiohttp.ClientSession() as session:
                                async with session.get(transcripts_url, headers=headers, timeout=15) as resp:
                                    print(f"[MoM] transcripts list status: {resp.status}")
                                    if resp.status == 200:
                                        transcripts_res = await resp.json()
                                        print(f"[MoM] transcripts list response: {transcripts_res}")
                                        transcripts = transcripts_res.get("value", [])
                                        if transcripts:
                                            transcripts.sort(key=lambda t: t.get("createdDateTime", ""), reverse=True)
                                            transcript_id = transcripts[0].get("id")
                                    elif resp.status in [401, 403]:
                                        err_body = await resp.text()
                                        print(f"[MoM] transcripts list error body: {err_body}")
                                        tool_result = {"error": access_denied_message}

                            print(f"[MoM] Selected transcript_id: {transcript_id}")
                            if not transcript_id:
                                if "tool_result" not in locals():
                                    tool_result = {"error": f"No transcript found for the meeting '{matched_event.get('subject')}'. Please make sure transcription was turned on during the meeting."}
                            else:
                                content_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings/{online_meeting_id}/transcripts/{transcript_id}/content?$format=text/vtt"
                                raw_transcript = ""
                                content_headers = {
                                    "Authorization": f"Bearer {token}",
                                    "Accept": "text/vtt"
                                }
                                async with aiohttp.ClientSession() as session:
                                    async with session.get(content_url, headers=content_headers, timeout=15) as resp:
                                        if resp.status == 200:
                                            raw_transcript = await resp.text()
                                        elif resp.status in [401, 403]:
                                            tool_result = {"error": access_denied_message}

                            if not raw_transcript:
                                if "tool_result" not in locals():
                                    tool_result = {"error": "Failed to retrieve transcript content (content was empty)."}
                            else:
                                clean_transcript = re.sub(r'(\d{2}:\d{2}:\d{2}\.\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}\.\d{3}\n?)', '', raw_transcript)
                                clean_transcript = re.sub(r'<v\s+([^>]+)>', r'\1: ', clean_transcript)
                                clean_transcript = re.sub(r'</v>', '', clean_transcript)
                                clean_transcript = "\n".join([line.strip() for line in clean_transcript.split("\n") if line.strip()])

                                gemini_prompt = (
                                     "You are a professional corporate executive secretary.\n"
                                     "Analyze the following Teams meeting transcript and generate an organizational, highly structured, formal Minutes of Meeting (MoM).\n"
                                     "STRICT RULE: Do NOT use any emojis in your response. Adhere strictly to formal corporate business documentation standards.\n"
                                     "Synthesize the dialogue thoroughly, extracting core context, strategic themes, detailed discussion topics, concrete decisions, ownership, deadlines, priorities, and open follow-up questions.\n\n"
                                     "Structure your response strictly as a valid JSON object matching this schema:\n"
                                     "{\n"
                                     '  "executive_summary": "In-depth formal executive overview summarizing the primary purpose, key discussion highlights, and strategic outcomes.",\n'
                                     '  "discussion_topics": [\n'
                                     '    {\n'
                                     '      "topic": "Topic / Agenda Title",\n'
                                     '      "summary": "Detailed narrative of what was discussed, arguments or viewpoints raised, technical/business implications, and consensus reached."\n'
                                     '    }\n'
                                     '  ],\n'
                                     '  "decisions": [\n'
                                     '    "Clear formal decision or agreed outcome 1",\n'
                                     '    "Clear formal decision or agreed outcome 2"\n'
                                     '  ],\n'
                                     '  "action_items": [\n'
                                     '    {\n'
                                     '      "task": "Specific actionable deliverable",\n'
                                     '      "owner": "Specific Assignee Name (or Unassigned)",\n'
                                     '      "deadline": "Target deadline / timeline (or Next Sync / TBD)",\n'
                                     '      "priority": "High / Medium / Low"\n'
                                     '    }\n'
                                     '  ],\n'
                                     '  "open_questions": [\n'
                                     '    "Unresolved question, risk, or blocker requiring follow-up"\n'
                                     '  ],\n'
                                     '  "next_steps": [\n'
                                     '    "Next milestone, planned action, or scheduled follow-up meeting"\n'
                                     '  ]\n'
                                     "}\n\n"
                                     f"MEETING SUBJECT: {matched_event.get('subject', 'Teams Meeting')}\n"
                                     f"TRANSCRIPT:\n{clean_transcript[:60000]}"
                                 )

                                raw_mom_res = await call_gemini_chat([{"role": "user", "content": gemini_prompt}])

                                mom_json = {}
                                try:
                                    json_match = re.search(r'\{.*\}', raw_mom_res, re.DOTALL)
                                    if json_match:
                                        mom_json = json.loads(json_match.group(0))
                                except Exception as e_json:
                                    print(f"[MoM JSON Parse Error] {e_json}")

                                if not mom_json:
                                    mom_json = {
                                        "executive_summary": raw_mom_res,
                                        "discussion_topics": [],
                                        "decisions": [],
                                        "action_items": [],
                                        "open_questions": [],
                                        "next_steps": []
                                    }

                                mom_data = {
                                    "meeting_subject": matched_event.get("subject", "Sync"),
                                    "summary": mom_json.get("executive_summary") or mom_json.get("summary") or "No summary generated.",
                                    "discussion_topics": mom_json.get("discussion_topics") or [],
                                    "decisions": mom_json.get("decisions") or [],
                                    "action_items": mom_json.get("action_items") or [],
                                    "open_questions": mom_json.get("open_questions") or [],
                                    "next_steps": mom_json.get("next_steps") or [],
                                    "attendees": matched_event.get("attendees") or [],
                                    "meeting_id": matched_event.get("id")
                                }

                                tool_result = {"status": "Success", "mom": mom_data}
                                turn.cards_to_send.append(("meeting_mom", mom_data))
        else:
            tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
    else:
        tool_result = {"error": "Could not identify your corporate email address to retrieve transcripts."}
    return tool_result

BRIEF_SKIP_FOLDERS = ("sentitems", "deleteditems", "junkemail", "drafts", "outbox", "conversationhistory")
BRIEF_MAX_FOLDERS = 500
BRIEF_PAGES = 3


async def _get_json(session, url, headers):
    async with session.get(url, headers=headers, timeout=15) as resp:
        if resp.status == 200:
            return 200, await resp.json()
        return resp.status, {"details": await resp.text()}


async def _mail_folders(session, headers, base):
    folders, queue = {}, [f"{base}/mailFolders?$top=100&$select=id,displayName,parentFolderId,childFolderCount"]
    while queue and len(folders) < BRIEF_MAX_FOLDERS:
        url = queue.pop(0)
        while url and len(folders) < BRIEF_MAX_FOLDERS:
            status, data = await _get_json(session, url, headers)
            if status != 200:
                break
            for f in data.get("value", []):
                folders[f["id"]] = f
                if f.get("childFolderCount"):
                    queue.append(f"{base}/mailFolders/{f['id']}/childFolders?$top=100&$select=id,displayName,parentFolderId,childFolderCount")
            url = data.get("@odata.nextLink")
    return folders


def _folder_path(folders, folder_id):
    parts, seen = [], set()
    while folder_id in folders and folder_id not in seen:
        seen.add(folder_id)
        parts.append(folders[folder_id].get("displayName") or "")
        folder_id = folders[folder_id].get("parentFolderId")
    return " / ".join(reversed(parts))


async def _skipped_folder_ids(session, headers, base, folders):
    skip = set()
    for name in BRIEF_SKIP_FOLDERS:
        status, data = await _get_json(session, f"{base}/mailFolders/{name}?$select=id", headers)
        if status == 200 and data.get("id"):
            skip.add(data["id"])
    changed = True
    while changed:
        changed = False
        for fid, f in folders.items():
            if fid not in skip and f.get("parentFolderId") in skip:
                skip.add(fid)
                changed = True
    return skip


async def handle_generate_inbox_brief(turn, tool_call):
    import datetime
    import urllib.parse
    tool_result = {}
    if not turn.current_user_email:
        return {"error": "Could not identify your corporate email address."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    base = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}"
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%SZ')
    query = ("$filter=" + urllib.parse.quote(f"receivedDateTime ge {since}") + "&$orderby=receivedDateTime%20desc&$top=100"
             "&$select=id,subject,from,receivedDateTime,bodyPreview,isRead,flag,inferenceClassification,parentFolderId")
    wanted = str(tool_call.get("folder") or "").strip()
    async with aiohttp.ClientSession() as session:
        folders = await _mail_folders(session, headers, base)
        if wanted:
            norm = lambda v: re.sub(r"\s+", " ", str(v or "")).strip().lower()
            exact = [fid for fid, f in folders.items() if norm(f.get("displayName")) == norm(wanted)]
            matches = exact or [fid for fid, f in folders.items() if norm(wanted) in norm(f.get("displayName"))]
            if not matches:
                names = sorted({f.get("displayName") for f in folders.values() if f.get("displayName")})
                return {"error": f"No mail folder called '{wanted}' was found.",
                        "your_folders": names[:40], "instruction": "Tell the user and list their folders so they can pick one."}
            if len(matches) > 1:
                return {"error": f"More than one mail folder matches '{wanted}'.",
                        "matching_folders": [_folder_path(folders, fid) for fid in matches[:15]],
                        "instruction": "Ask the user which of these folders they mean."}
            url, scope, skip = f"{base}/mailFolders/{matches[0]}/messages?{query}", f"the folder '{_folder_path(folders, matches[0])}'", set()
        else:
            url, scope = f"{base}/messages?{query}", "all mail folders (except Sent, Deleted, Junk, Drafts and Outbox)"
            skip = await _skipped_folder_ids(session, headers, base, folders)
        raw_emails = []
        for _ in range(BRIEF_PAGES):
            status, data = await _get_json(session, url, headers)
            if status != 200:
                return {"error": f"Failed to retrieve emails: {status}", "details": str(data.get("details"))[:500]}
            raw_emails += [m for m in data.get("value", []) if m.get("parentFolderId") not in skip]
            url = data.get("@odata.nextLink")
            if not url or len(raw_emails) >= 80:
                break
        raw_emails = raw_emails[:80]

    filtered_emails = []
    block_senders = ["no-reply", "noreply", "newsletter", "alert", "donotreply", "notification", "support", "freshservice", "freshdesk"]
    block_keywords = ["receipt", "invoice", "payment success", "successfully processed", "your order", "bill", "transaction", "automatic notification"]

    for email in raw_emails:
        sender_info = email.get("from", {}).get("emailAddress", {})
        sender_address = str(sender_info.get("address", "")).lower()
        sender_name = str(sender_info.get("name", "")).lower()
        subject = str(email.get("subject", "")).lower()
        preview = str(email.get("bodyPreview", "")).lower()

        is_invite = ("eventMessage" in str(email.get("@odata.type", "")) or "invite" in subject or "calendar" in subject
                     or "scheduled" in subject)
        is_flagged = (email.get("flag", {}) or {}).get("flagStatus") == "flagged"

        is_blocked = False
        if not (is_invite or is_flagged):
            for kw in block_senders:
                if kw in sender_address or kw in sender_name:
                    is_blocked = True
                    break
            if not is_blocked:
                for kw in block_keywords:
                    if kw in subject or kw in preview:
                        is_blocked = True
                        break
        if not is_blocked:
            filtered_emails.append(email)

    emails_for_gemini = filtered_emails[:30]
    email_entries = []
    for em in emails_for_gemini:
        s_name = em.get("from", {}).get("emailAddress", {}).get("name", "Unknown")
        s_addr = em.get("from", {}).get("emailAddress", {}).get("address", "Unknown")
        is_flag = (em.get("flag", {}) or {}).get("flagStatus") == "flagged"
        email_entries.append({
            "sender": f"{s_name} ({s_addr})",
            "subject": em.get("subject", "(No Subject)"),
            "received": em.get("receivedDateTime"),
            "folder": _folder_path(folders, em.get("parentFolderId")) or "Unknown",
            "preview": em.get("bodyPreview", ""),
            "flagged": is_flag,
            "unread": not em.get("isRead", True)
        })

    if not email_entries:
        return {"status": "Success", "brief": f"No emails needing attention arrived in the last 24 hours in {scope}."}

    gemini_prompt = (
        "You are VIRA, an executive assistant compiling an 'Inbox Brief'.\n"
        f"Analyze the list of emails from the last 24 hours in {scope}, provided below.\n\n"
        "Generate a report matching the following rules exactly:\n"
        "1. Start with a one-sentence roll-up summarizing the count of emails, main themes, and calendar invites.\n"
        "2. Group the emails by action needed: 'Needs reply', 'Decision', 'FYI', and 'Read later'.\n"
        "3. If no email falls under one of these categories, do NOT include that category at all (redact it altogether).\n"
        "4. For each email entry within a group, list a bullet point formatted exactly as: `[Sender] — Subject — one-line gist with icons`. "
        "When an email's folder is not the Inbox, add the folder name in brackets at the end of its bullet.\n"
        "5. List at most 3–5 bullets per group.\n"
        "6. Finish with a section titled 'Suggested Next Actions' containing 3–5 actionable next steps for the user.\n\n"
        f"EMAILS:\n{json.dumps(email_entries, indent=2)}"
    )

    brief = await call_gemini_chat([{"role": "user", "content": gemini_prompt}])
    tool_result = {"status": "Success", "brief": brief, "covered": scope}
    return tool_result

# My Approval from mail lives in mail_approvals.py; its names stay importable from here (approvals.py, app.py, tests).
from mail_approvals import (  # noqa: F401,E402
    _APPROVAL_PATTERNS, _NOTICE, _ASKS_YOU, _is_notice, _TICKET_UPDATE,
    _looks_like_approval, approval_date_window, _DECISION_WORDS, _already_decided, APPROVALS_FOLDER,
    _approval_folder_ids, _folder_warned, _approvals_folder, _move_to_folder, _classify_approvals,
    _role, _only_copied, _owner_name, _pick_candidates, _ROLE_TEXT,
    _VERDICT_SECONDS, _verdicts, _verdict_key, _classify_cached, handle_list_mail_approvals,
)


async def handle_get_automatic_replies(turn, tool_call):
    tool_result = {}
    if turn.current_user_email:
        token = await get_graph_token()
        if token:
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/mailboxSettings/automaticRepliesSetting"
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=15) as resp:
                    if resp.status == 200:
                        res_data = await resp.json()
                        tool_result = {"status": "Success", "settings": res_data}
                    else:
                        err_txt = await resp.text()
                        tool_result = {"error": f"Failed to get automatic replies: {resp.status}", "details": err_txt}
        else:
            tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
    else:
        tool_result = {"error": "Could not identify your corporate email address."}
    return tool_result

OOF_STATUS = {"disabled": "disabled", "disable": "disabled", "off": "disabled", "false": "disabled", "none": "disabled",
              "alwaysenabled": "alwaysEnabled", "enabled": "alwaysEnabled", "enable": "alwaysEnabled", "on": "alwaysEnabled",
              "true": "alwaysEnabled", "always": "alwaysEnabled", "scheduled": "scheduled", "schedule": "scheduled"}
OOF_AUDIENCE = {"all": "all", "everyone": "all", "external": "all", "contactsonly": "contactsOnly", "contacts": "contactsOnly",
                "none": "none", "internal": "none", "internalonly": "none"}


async def handle_update_automatic_replies(turn, tool_call):
    """Turn automatic replies (out of office) on, off or on a schedule. Only what the user asked for changes: the saved
    reply messages and who gets external replies stay as they are unless new ones are given."""
    status = OOF_STATUS.get(re.sub(r"[\s_-]+", "", str(tool_call.get("status") or "")).lower())
    if not status:
        return {"error": "Missing or unknown status. Use disabled, alwaysEnabled or scheduled."}
    if not turn.current_user_email:
        return {"error": "Could not identify your corporate email address."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/mailboxSettings"

    setting = {"status": status}
    if tool_call.get("internal_reply"):
        setting["internalReplyMessage"] = plain_to_html(tool_call["internal_reply"])
    if tool_call.get("external_reply"):
        setting["externalReplyMessage"] = plain_to_html(tool_call["external_reply"])
    audience = OOF_AUDIENCE.get(re.sub(r"[\s_-]+", "", str(tool_call.get("external_audience") or "")).lower())
    if audience:
        setting["externalAudience"] = audience
    if status == "scheduled":
        start_time, end_time = tool_call.get("start_time"), tool_call.get("end_time")
        if not (start_time and end_time):
            return {"error": "start_time and end_time parameters are required when status is 'scheduled'."}
        user_tz = (normalize_timezone(tool_call.get("timezone")) if tool_call.get("timezone") else None) \
            or await get_user_timezone(turn.current_user_email, turn.context) or "UTC"
        setting["scheduledStartDateTime"] = {"dateTime": start_time, "timeZone": user_tz}
        setting["scheduledEndDateTime"] = {"dateTime": end_time, "timeZone": user_tz}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.patch(url, headers=headers, json={"automaticRepliesSetting": setting}, timeout=15) as resp:
                if resp.status == 200:
                    res_data = await resp.json()
                    return {"status": "Success", "settings": res_data.get("automaticRepliesSetting")}
                return {"error": f"Failed to update automatic replies: {resp.status}", "details": (await resp.text())[:500]}
    except Exception as e:
        return {"error": f"Could not reach your mailbox settings: {type(e).__name__}"}

async def handle_query_meeting_transcript(turn, tool_call):
    import datetime
    import urllib.parse
    tool_result = {}
    meeting_subject = tool_call.get("meeting_subject")
    meeting_id = tool_call.get("meeting_id")
    query = tool_call.get("query")

    if not query:
        tool_result = {"error": "Missing query parameter. Please specify what question you have about the meeting."}
    elif turn.current_user_email:
        token = await get_graph_token()
        if token:
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            matched_event = None
            if meeting_id:
                ev_url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/events/{meeting_id}"
                async with aiohttp.ClientSession() as session:
                    async with session.get(ev_url, headers=headers, timeout=15) as resp:
                        if resp.status == 200:
                            matched_event = await resp.json()
            else:
                import datetime
                device_now = turn.context.activity.local_timestamp
                now_dt = device_now if device_now else datetime.datetime.now()
                start_dt = now_dt - datetime.timedelta(days=14)
                end_dt = now_dt + datetime.timedelta(days=1)
                start_time = start_dt.strftime('%Y-%m-%dT00:00:00')
                end_time = end_dt.strftime('%Y-%m-%dT23:59:59')

                import urllib.parse
                start_enc = urllib.parse.quote(start_time)
                end_enc = urllib.parse.quote(end_time)

                url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/calendarView?startDateTime={start_enc}&endDateTime={end_enc}&$top=50&$select=id,subject,start,end,onlineMeetingUrl,onlineMeeting,attendees"
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers=headers, timeout=15) as resp:
                        if resp.status == 200:
                            event_data = await resp.json()
                            events = event_data.get("value", [])
                            if meeting_subject:
                                sub_lower = meeting_subject.strip().lower()
                                for ev in events:
                                    ev_subj = str(ev.get("subject", "")).lower()
                                    if sub_lower in ev_subj:
                                        matched_event = ev
                                        break
                            else:
                                online_meetings = []
                                for ev in events:
                                    join_url = ev.get("onlineMeetingUrl") or (ev.get("onlineMeeting") or {}).get("joinUrl")
                                    if join_url:
                                        online_meetings.append(ev)
                                if online_meetings:
                                    online_meetings.sort(key=lambda x: (x.get("end") or {}).get("dateTime", ""), reverse=True)
                                    matched_event = online_meetings[0]

            if not matched_event:
                tool_result = {"error": f"Could not find any matching online meeting in your calendar for subject '{meeting_subject}'."}
            else:
                join_url = matched_event.get("onlineMeetingUrl") or (matched_event.get("onlineMeeting") or {}).get("joinUrl")
                if not join_url:
                    tool_result = {"error": f"The meeting '{matched_event.get('subject')}' does not have an online Teams meeting link."}
                else:
                    user_guid = None
                    async with aiohttp.ClientSession() as session:
                        guid_url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}?$select=id"
                        async with session.get(guid_url, headers=headers, timeout=10) as resp:
                            if resp.status == 200:
                                guid_data = await resp.json()
                                user_guid = guid_data.get("id")

                    if not user_guid:
                        tool_result = {"error": "Failed to resolve your Entra ID Object GUID to fetch meeting details."}
                    else:
                        import urllib.parse
                        encoded_join_url = urllib.parse.quote(join_url)
                        meeting_filter_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings?$filter=JoinWebUrl eq '{encoded_join_url}'"
                        online_meeting_id = None
                        async with aiohttp.ClientSession() as session:
                            async with session.get(meeting_filter_url, headers=headers, timeout=15) as resp:
                                if resp.status == 200:
                                    meeting_res = await resp.json()
                                    meetings_list = meeting_res.get("value", [])
                                    if meetings_list:
                                        online_meeting_id = meetings_list[0].get("id")

                        if not online_meeting_id:
                            tool_result = {"error": "Could not resolve the Teams online meeting ID."}
                        else:
                            transcripts_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings/{online_meeting_id}/transcripts"
                            transcript_id = None
                            async with aiohttp.ClientSession() as session:
                                async with session.get(transcripts_url, headers=headers, timeout=15) as resp:
                                    if resp.status == 200:
                                        transcripts_res = await resp.json()
                                        transcripts = transcripts_res.get("value", [])
                                        if transcripts:
                                            transcripts.sort(key=lambda t: t.get("createdDateTime", ""), reverse=True)
                                            transcript_id = transcripts[0].get("id")

                            if not transcript_id:
                                tool_result = {"error": f"No transcript found for the meeting '{matched_event.get('subject')}'. Please make sure transcription was started during the meeting."}
                            else:
                                content_url = f"https://graph.microsoft.com/v1.0/users/{user_guid}/onlineMeetings/{online_meeting_id}/transcripts/{transcript_id}/content?$format=text/vtt"
                                raw_transcript = ""
                                content_headers = {
                                    "Authorization": f"Bearer {token}",
                                    "Accept": "text/vtt"
                                }
                                async with aiohttp.ClientSession() as session:
                                    async with session.get(content_url, headers=content_headers, timeout=15) as resp:
                                        if resp.status == 200:
                                            raw_transcript = await resp.text()

                                if not raw_transcript:
                                    tool_result = {"error": "Failed to retrieve transcript content."}
                                else:
                                    clean_transcript = re.sub(r'(\d{2}:\d{2}:\d{2}\.\d{3}\s+-->\s+\d{2}:\d{2}:\d{2}\.\d{3}.*?\n?)', '', raw_transcript)
                                    clean_transcript = re.sub(r'<v\s+([^>]+)>', r'\1: ', clean_transcript)
                                    clean_transcript = re.sub(r'</[^>]+>', '', clean_transcript)
                                    lines = [line.strip() for line in clean_transcript.split("\n") if line.strip() and not line.strip().isdigit()]
                                    deduped_lines = []
                                    for line in lines:
                                        if not deduped_lines or deduped_lines[-1] != line:
                                            deduped_lines.append(line)
                                    clean_transcript = "\n".join(deduped_lines)

                                    gemini_prompt = (
                                        "You are VIRA, an AI assistant. The user has a question about a Teams meeting transcript.\n"
                                        "Using the transcript provided below, please answer the user's question clearly, accurately, and politely.\n"
                                        "If the user asks about what a specific person said or mentioned, focus on their dialogue segments.\n\n"
                                        f"USER QUESTION: {query}\n\n"
                                        f"TRANSCRIPT:\n{clean_transcript[:8000]}"
                                    )

                                    answer = await call_gemini_chat([{"role": "user", "content": gemini_prompt}])
                                    tool_result = {"status": "Success", "answer": answer, "meeting_subject": matched_event.get("subject")}
        else:
            tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
    else:
        tool_result = {"error": "Could not identify your corporate email address."}
    return tool_result

async def handle_list_emails(turn, tool_call):
    """The user's newest Inbox emails (optionally unread only, from one sender, or with words in the subject)."""
    import urllib.parse
    try:
        limit = max(1, min(int(tool_call.get("limit") or 5), LIST_MAX))
    except (TypeError, ValueError):
        limit = 5
    if not turn.current_user_email:
        return {"error": "Could not identify your corporate email address to retrieve emails."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # Graph only sorts filtered mail when the sort field comes first in the filter, hence the receivedDateTime condition.
    filters = ["receivedDateTime ge 1900-01-01T00:00:00Z"]
    if str(tool_call.get("is_unread")).lower() in ("true", "1", "yes"):
        filters.append("isRead eq false")
    sender = str(tool_call.get("sender_email") or "").strip()
    if sender and not EMAIL_RE.match(sender):          # a name: look up their address
        from clients import resolve_name_to_email
        sender = await resolve_name_to_email(sender) or ""
        if not sender:
            return {"error": f"No one called '{tool_call.get('sender_email')}' was found in the company directory."}
    if sender:
        filters.append(f"from/emailAddress/address eq '{sender.replace(chr(39), chr(39) * 2)}'")
    subject = str(tool_call.get("subject_filter") or "").strip()
    if subject:
        filters.append(f"contains(subject, '{subject.replace(chr(39), chr(39) * 2)}')")
    url = (f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/mailFolders/inbox/messages"
           f"?$top={limit}&$orderby=receivedDateTime%20desc&$filter={urllib.parse.quote(' and '.join(filters))}"
           "&$select=id,subject,from,receivedDateTime,body,bodyPreview,isRead,hasAttachments,importance,webLink")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=20) as resp:
                if resp.status != 200:
                    return {"error": f"Failed to list emails: {resp.status}", "details": (await resp.text())[:500]}
                emails_list = (await resp.json()).get("value", [])
    except Exception as e:
        return {"error": f"Could not reach your mailbox: {type(e).__name__}"}
    what = "unread email" if "isRead eq false" in filters else "email"
    title = (f"📬 {len(emails_list)} {what}{'s' if len(emails_list) != 1 else ''}"
             + (f" from {tool_call.get('sender_email')}" if sender else "")
             + (f" about “{subject}”" if subject else ""))
    turn.cards_to_send.append(("emails_list", emails_list, {"title": title if (sender or subject or what != "email") else None}))
    # The AI gets each email's text (not its HTML), shortened; the cards show the whole email.
    summary = []
    for m in emails_list:
        sender_info = (m.get("from") or {}).get("emailAddress") or {}
        text = clean_html((m.get("body") or {}).get("content") or m.get("bodyPreview") or "")
        summary.append({"message_id": m.get("id"), "subject": m.get("subject") or "(No Subject)",
                        "from": f"{sender_info.get('name', '')} <{sender_info.get('address', '')}>",
                        "received": local_time(m.get("receivedDateTime"), turn.context), "unread": not m.get("isRead", True),
                        "has_attachments": bool(m.get("hasAttachments")),
                        "text": text[:AI_BODY_CHARS] + (" [...]" if len(text) > AI_BODY_CHARS else "")})
    return {"emails": summary, "count": len(summary), "folder": "Inbox",
            "instruction": ("The user already sees these emails in a card (sender, subject, a preview; they tap one to open it). "
                            "Do NOT list or repeat the emails. Reply with one or two short sentences, in plain text, about what "
                            "needs their attention: emails that ask them for a reply, a decision or an action, or look urgent, "
                            "named by sender and a few words of the subject. If nothing needs attention, say so in one sentence. "
                            "If there are no emails, say that.")}


async def handle_reply_to_email(turn, tool_call):
    message_id = str(tool_call.get("message_id") or "").strip()
    body = str(tool_call.get("body") or "").strip()
    if not message_id or not body:
        return {"error": "Missing message_id or body"}
    if not turn.current_user_email:
        return {"error": "Could not identify sender email."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    action = "replyAll" if str(tool_call.get("reply_all")).lower() in ("true", "1", "yes") else "reply"
    url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/messages/{message_id}/{action}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json={"comment": reply_comment(body)}, headers=headers, timeout=20) as resp:
                if resp.status in (200, 202):
                    return {"status": "Success", "message": "Reply successfully sent."}
                if resp.status in (400, 404):
                    return {"error": "That email wasn't found in your mailbox (it may have been moved or deleted). "
                                     "Ask the user to list their emails again and pick it from the list.",
                            "details": (await resp.text())[:300]}
                return {"error": f"Failed to reply to email: {resp.status}", "details": (await resp.text())[:500]}
    except Exception as e:
        return {"error": f"Could not reach your mailbox: {type(e).__name__}"}


async def handle_send_email(turn, tool_call):
    subject = str(tool_call.get("subject") or "").strip()
    body = str(tool_call.get("body") or "").strip()
    if not tool_call.get("to_email"):
        return {"error": "Missing to_email",
                "instruction": "Ask the user who the email is for (a name is enough), then call send_email again."}
    if is_protected([tool_call.get("to_email"), tool_call.get("cc_emails"), tool_call.get("bcc_emails")]):
        return {"error": PROTECTED_MESSAGE}
    if not turn.current_user_email:
        return {"error": "Could not identify sender email."}
    unclear = {}                                          # names that fit several people: the person picks, VIRA never guesses
    to_recipients, problems = await resolve_recipients(tool_call.get("to_email"), unclear)
    cc_recipients, cc_problems = await resolve_recipients(tool_call.get("cc_emails"), unclear)
    bcc_recipients, bcc_problems = await resolve_recipients(tool_call.get("bcc_emails"), unclear)
    problems += cc_problems + bcc_problems
    if problems:
        return {"error": "The email was NOT sent: " + "; ".join(problems) + ".",
                "instruction": "Tell the user what went wrong and ask for the right name or email address, then try again."}
    if unclear:
        turn.cards_to_send.append(("custom_adaptive_card", _pick_person_card(unclear)))
        return {"status": "ChooseRecipient",
                "message": "The email was NOT sent yet: " + "; ".join(f"{len(p)} people match '{n}'" for n, p in unclear.items()) + ".",
                "instruction": "A list of these people with a Choose button is already shown to the user: do NOT list them, their "
                               "details or their email addresses again, and never pick one yourself. Say in one short sentence that "
                               "they should choose who they mean"
                               + ("" if subject and body else ", and ask what the subject and message should be") + ". "
                               "When they choose, call send_email again with that person's exact email address in place of the "
                               "name, keeping everything else."}
    if not to_recipients:
        return {"error": "The email was NOT sent: no recipient.", "instruction": "Ask the user who the email is for."}
    if not (subject and body):
        return {"error": "The email was NOT sent yet: missing " + " and ".join(x for x, v in (("subject", subject), ("message", body)) if not v) + ".",
                "recipients_found": to_recipients,
                "instruction": "The recipient is fine. Ask the user only for what is missing, then call send_email again "
                               "with the same recipient."}
    if is_protected([to_recipients, cc_recipients, bcc_recipients]):     # a name that turned out to be a protected person
        return {"error": PROTECTED_MESSAGE}
    files = []
    if tool_call.get("attachments"):                     # the person's own files: sent in this chat, or in My documents
        import chat_files
        import mail_attachments
        await chat_files._settled(turn.context.activity, timeout=30)
        files, file_problems = await asyncio.to_thread(mail_attachments.find, turn.context.activity, tool_call.get("attachments"))
        if file_problems:
            have = await asyncio.to_thread(mail_attachments.names_list, turn.context.activity)
            return {"error": "The email was NOT sent: " + "; ".join(file_problems) + ".",
                    "files_you_can_attach": have,
                    "instruction": ("Tell the user which file couldn't be attached and, when several fit, ask which one they mean "
                                    "(use the names above), then call send_email again with the exact file name. "
                                    if have else "Ask the user to send the file here in the chat with the paperclip, then "
                                    "call send_email again with its name. ") + "Don't send the email without the file."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/sendMail"
    as_list = lambda addresses: [{"emailAddress": {"address": a}} for a in addresses]
    message = {
        "subject": subject,
        "body": {"contentType": "HTML",
                 "content": f"{plain_to_html(body)}<br><br><div style=\"font-family: Calibri, Arial, sans-serif; font-size: 11pt; "
                            "color: #575757; font-style: italic;\">Sent from VIRA</div>"},
        "toRecipients": as_list(to_recipients),
    }
    if cc_recipients:
        message["ccRecipients"] = as_list(cc_recipients)
    if bcc_recipients:
        message["bccRecipients"] = as_list(bcc_recipients)
    given = tool_call.get("to_email")                  # names stay names in the answer (a looked-up address isn't shown back)
    shown = ", ".join(given) if isinstance(given, list) else str(given)
    if files:
        import html as _html
        import mail_attachments
        room = mail_attachments.MAX_TOTAL if mail_attachments.can_draft(token) else mail_attachments.INLINE_TOTAL
        try:                                             # too big: compressed first, then OneDrive links for what still doesn't fit
            plan = await mail_attachments.prepare(files, room)
        except Exception as e:
            print(f"[Send email] Preparing attachments failed: {type(e).__name__}: {e}")
            return {"error": "The email was NOT sent: VIRA couldn't prepare the attachments.", "details": str(e)[:200]}
        if plan["link"] and not tool_call.get("share_links"):
            return {"status": "ConfirmLinks", "message": "The email was NOT sent yet.",
                    "compressed": plan["notes"],
                    "attached": [f["name"] for f in plan["attach"]],
                    "too_big_to_attach": [f["name"] + f" ({mail_attachments._size(f) / 1048576:.1f} MB)" for f in plan["link"]],
                    "instruction": "Tell the user briefly: which files were compressed (and by how much), which will be "
                                   "attached, and that the ones too big even after compressing will be put in their OneDrive "
                                   "(VIRA > Shared by email) and shared only with the recipients, with links in the email. "
                                   "Ask if that's OK. If they agree, call send_email again with everything the same plus "
                                   '"share_links": true. If not, offer to send without those files.'}
        try:
            if plan["link"]:
                shared = await mail_attachments.share_links(token, turn.current_user_email, plan["link"],
                                                            to_recipients + cc_recipients + bcc_recipients)
                block = "".join(f'<li><a href="{_html.escape(u, quote=True)}">{_html.escape(n)}</a></li>' for n, u in shared)
                message["body"]["content"] = message["body"]["content"].replace(
                    "<br><br><div style=", f"<p>Shared from OneDrive (too big to attach):</p><ul>{block}</ul><br><div style=", 1)
            if plan["attach"]:
                await mail_attachments.send(token, turn.current_user_email, message, plan["attach"])
            else:
                async with aiohttp.ClientSession() as session:
                    async with session.post(url, json={"message": message, "saveToSentItems": True}, headers=headers, timeout=20) as resp:
                        if resp.status not in (200, 202):
                            raise RuntimeError(f"Microsoft 365 answered {resp.status}: {(await resp.text())[:300]}")
        except mail_attachments.NeedsPermission:
            return {"error": "The email was NOT sent: Microsoft 365 refused the attachments (VIRA's app can't make drafts).",
                    "instruction": "Tell the user this in plain words and offer to send the big files as OneDrive links instead."}
        except Exception as e:
            print(f"[Send email] With attachments failed: {type(e).__name__}: {e}")
            return {"error": "The email was NOT sent: Microsoft 365 didn't accept it with the attachments.",
                    "details": str(e)[:300]}
        said = []
        if plan["attach"]:
            said.append(", ".join(f["name"] for f in plan["attach"]) + " attached")
        if plan["link"]:
            said.append(", ".join(f["name"] for f in plan["link"]) + " shared as OneDrive links")
        return {"status": "Success", "message": f"Email successfully sent to {shown} with " + " and ".join(said) + ".",
                "compressed": plan["notes"]}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json={"message": message, "saveToSentItems": True}, headers=headers, timeout=20) as resp:
                if resp.status in (200, 202):
                    return {"status": "Success", "message": f"Email successfully sent to {shown}."}
                return {"error": f"Failed to send email: {resp.status}", "details": (await resp.text())[:500]}
    except Exception as e:
        return {"error": f"Could not reach your mailbox: {type(e).__name__}"}

async def handle_list_calendar_events(turn, tool_call):
    import datetime
    import urllib.parse
    tool_result = {}
    limit = tool_call.get("limit") or 10
    start_time = tool_call.get("start_time")
    end_time = tool_call.get("end_time")

    if turn.current_user_email:
        token = await get_graph_token()
        if token:
            user_tz = await get_user_timezone(turn.current_user_email, turn.context) or "UTC"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Prefer": f'outlook.timezone="{user_tz}"'
            }

            import datetime
            device_now = turn.context.activity.local_timestamp
            now_dt = device_now if device_now else datetime.datetime.now()

            user_msg_lower = str(turn.context.activity.text or "").lower()
            is_pending_query = any(k in user_msg_lower for k in ["pending", "remaining", "upcoming", "left"])

            if is_pending_query:
                current_local_str = now_dt.strftime('%Y-%m-%dT%H:%M:%S')
                if not start_time or start_time < current_local_str:
                    start_time = current_local_str
            else:
                if not start_time:
                    start_time = now_dt.strftime('%Y-%m-%dT00:00:00')

            if not end_time:
                end_time = now_dt.strftime('%Y-%m-%dT23:59:59')

            import urllib.parse
            start_enc = urllib.parse.quote(start_time)
            end_enc = urllib.parse.quote(end_time)

            url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/calendarView?startDateTime={start_enc}&endDateTime={end_enc}&$top={limit}&$select=id,subject,start,end,location,attendees,webLink,isCancelled,onlineMeetingUrl,onlineMeeting"
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=15) as resp:
                    if resp.status == 200:
                        event_data = await resp.json()
                        events_list = event_data.get("value", [])
                        events_list.sort(key=lambda x: (x.get("start") or {}).get("dateTime", ""))
                        user_msg_lower = str(turn.context.activity.text or "").lower()
                        is_specific_query = any(k in user_msg_lower for k in ["did", "has", "have", "accept", "decline", "respond", "status of", "cancelled", "cancel", "delete", "remove"])
                        if not is_specific_query:
                            turn.cards_to_send.append(("calendar_events_list", events_list))
                        tool_result = {"events": events_list}
                    else:
                        err_txt = await resp.text()
                        tool_result = {"error": f"Failed to list calendar events: {resp.status}", "details": err_txt}
        else:
            tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
    else:
        tool_result = {"error": "Could not resolve your corporate email address to check calendar."}
    return tool_result

async def handle_create_calendar_event(turn, tool_call):
    tool_result = {}
    subject = tool_call.get("subject")
    start_time = tool_call.get("start_time")
    end_time = tool_call.get("end_time")
    timezone_param = tool_call.get("timezone")
    location = tool_call.get("location")
    if start_time:
        start_time = start_time[:19]
    if end_time:
        end_time = end_time[:19]
    attendees = tool_call.get("attendees") or []
    description = tool_call.get("description") or ""

    if not attendees:
        tool_result = {"error": "Missing attendees. You must specify at least one attendee to create a calendar meeting."}
    elif is_protected(attendees):
        tool_result = {"error": PROTECTED_MESSAGE}
    elif subject and start_time and end_time:
        if turn.current_user_email:
            token = await get_graph_token()
            if token:
                normalized_tz = normalize_timezone(timezone_param) if timezone_param else None
                user_tz = normalized_tz or await get_user_timezone(turn.current_user_email, turn.context) or "UTC"
                headers = {
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Prefer": f'outlook.timezone="{user_tz}"'
                }
                url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/events"

                formatted_attendees = []
                for att in attendees:
                    formatted_attendees.append({
                        "emailAddress": {
                            "address": att
                        },
                        "type": "required"
                    })

                payload = {
                    "subject": subject,
                    "body": {
                        "contentType": "HTML",
                        "content": description
                    },
                    "start": {
                        "dateTime": start_time,
                        "timeZone": user_tz
                    },
                    "end": {
                        "dateTime": end_time,
                        "timeZone": user_tz
                    },
                    "attendees": formatted_attendees,
                    "isOnlineMeeting": True,
                    "onlineMeetingProvider": "teamsForBusiness"
                }
                if location:
                    payload["location"] = {
                        "displayName": location
                    }
                async with aiohttp.ClientSession() as session:
                    schedule_url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/calendar/getSchedule"
                    schedule_payload = {
                        "schedules": [turn.current_user_email] + attendees,
                        "startTime": {
                            "dateTime": start_time,
                            "timeZone": user_tz
                        },
                        "endTime": {
                            "dateTime": end_time,
                            "timeZone": user_tz
                        },
                        "availabilityViewInterval": 30
                    }
                    busy_attendees = []
                    try:
                        async with session.post(schedule_url, json=schedule_payload, headers=headers, timeout=15) as sched_resp:
                            if sched_resp.status == 200:
                                sched_data = await sched_resp.json()
                                for item in sched_data.get("value", []):
                                    sched_id = item.get("scheduleId")
                                    sched_items = item.get("scheduleItems", [])
                                    if sched_items:
                                        busy_attendees.append(sched_id)
                    except Exception as sched_ex:
                        print(f"[Calendar Schedule Check Exception] {str(sched_ex)}")

                    if busy_attendees:
                        conflict_info = {
                            "subject": subject,
                            "start_time": start_time,
                            "end_time": end_time,
                            "description": description,
                            "attendees": attendees,
                            "busy_attendees": busy_attendees
                        }
                        turn.cards_to_send.append(("calendar_conflict", conflict_info))
                        tool_result = {"error": "Failed to schedule: Overlapping calendar schedule detected. Overlap resolution card has been sent to user."}
                    else:
                        async with session.post(url, json=payload, headers=headers, timeout=15) as resp:
                            if resp.status == 201:
                                created_event = await resp.json()
                                tool_result = {"status": "Success", "message": f"Calendar event '{subject}' created successfully."}
                                turn.cards_to_send.append(("calendar_event", created_event, "📅 Calendar Event Created Successfully!", "Good"))
                            else:
                                err_txt = await resp.text()
                                tool_result = {"error": f"Failed to create event: {resp.status}", "details": err_txt}
            else:
                tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
        else:
            tool_result = {"error": "Could not identify organizer email."}
    else:
        tool_result = {"error": "Missing subject, start_time, or end_time."}
    return tool_result

async def handle_update_calendar_event(turn, tool_call):
    tool_result = {}
    event_id = tool_call.get("event_id")
    fields = tool_call.get("fields")
    if isinstance(fields, dict) and is_protected(fields.get("attendees")):
        return {"error": PROTECTED_MESSAGE}
    if event_id and fields:
        if turn.current_user_email:
            token = await get_graph_token()
            if token:
                headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/events/{event_id}"
                user_tz = await get_user_timezone(turn.current_user_email, turn.context)
                payload = {
                    "isOnlineMeeting": True,
                    "onlineMeetingProvider": "teamsForBusiness"
                }
                for k, v in fields.items():
                    if k in ["start", "end"] and isinstance(v, str):
                        payload[k] = {"dateTime": v[:19], "timeZone": user_tz}
                    elif k in ["start_time", "end_time"] and isinstance(v, str):
                        real_key = "start" if k == "start_time" else "end"
                        payload[real_key] = {"dateTime": v[:19], "timeZone": user_tz}
                    elif k == "attendees" and isinstance(v, list):
                        payload[k] = [
                            {"emailAddress": {"address": att}, "type": "required"}
                            for att in v
                        ]
                    else:
                        payload[k] = v
                async with aiohttp.ClientSession() as session:
                    is_organizer = True
                    try:
                        async with session.get(url, headers=headers, timeout=10) as check_resp:
                            if check_resp.status == 200:
                                evt = await check_resp.json()
                                if not evt.get("isOrganizer", True):
                                    is_organizer = False
                    except Exception as e_check:
                        print(f"[Organizer Check Exception] {e_check}")

                    if not is_organizer:
                        tool_result = {"error": "Only the meeting organizer is allowed to modify or change this event."}
                    else:
                        async with session.patch(url, json=payload, headers=headers, timeout=15) as resp:
                            if resp.status == 200:
                                updated_event = await resp.json()
                                tool_result = {"status": "Success", "message": "Calendar event successfully updated."}
                                turn.cards_to_send.append(("calendar_event", updated_event, "📅 Calendar Event Updated Successfully!", "Good"))
                            else:
                                err_txt = await resp.text()
                                tool_result = {"error": f"Failed to update event: {resp.status}", "details": err_txt}
            else:
                tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
        else:
            tool_result = {"error": "Could not identify organizer email."}
    else:
        tool_result = {"error": "Missing event_id or fields."}
    return tool_result

async def handle_delete_calendar_event(turn, tool_call):
    tool_result = {}
    event_id = tool_call.get("event_id")
    if event_id:
        if turn.current_user_email:
            token = await get_graph_token()
            if token:
                headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                url = f"https://graph.microsoft.com/v1.0/users/{turn.current_user_email}/events/{event_id}"
                async with aiohttp.ClientSession() as session:
                    is_organizer = True
                    try:
                        async with session.get(url, headers=headers, timeout=10) as check_resp:
                            if check_resp.status == 200:
                                evt = await check_resp.json()
                                if not evt.get("isOrganizer", True):
                                    is_organizer = False
                    except Exception as e_check:
                        print(f"[Organizer Check Exception] {e_check}")

                    if not is_organizer:
                        tool_result = {"error": "Only the meeting organizer is allowed to modify or change this event."}
                    else:
                        async with session.delete(url, headers=headers, timeout=15) as resp:
                            if resp.status in [200, 204]:
                                tool_result = {"status": "Success", "message": "Calendar event successfully deleted."}
                            else:
                                err_txt = await resp.text()
                                tool_result = {"error": f"Failed to delete event: {resp.status}", "details": err_txt}
            else:
                tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
        else:
            tool_result = {"error": "Could not identify organizer email."}
    else:
        tool_result = {"error": "Missing event_id."}
    return tool_result
