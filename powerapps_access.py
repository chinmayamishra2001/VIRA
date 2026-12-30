"""Power Apps access requests.

When a ticket is created under tower 'Power App / Power Automate', category
'Apps-Specific Access Requests / Permission', the sub-category names the app
(e.g. 'Access to Cashflow App'). powerapps_apps.json maps each sub-category to the
Power Apps application ID. VIRA then calls the Power Automate flow (HTTP trigger)
with the ticket ID and application ID; the flow adds the ticket's requester to the
app's security group and answers in the same HTTP call (Response action).

VIRA waits for the flow (up to POWERAPPS_FLOW_WAIT_SECONDS) and gives the result
in its reply in the same chat; it never sends a separate follow-up message. If the
flow is slower than that, the call keeps running and the result is saved on the
ticket as a private note, where VIRA reads it when the user asks about the ticket.
"""
import asyncio
import html
import json
import os
import re
import time

import aiohttp

_deps = {}
_tasks = set()

TOWER = "power app / power automate"
CATEGORY = "apps-specific access requests / permission"
APPS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "powerapps_apps.json")
FLOW_TIMEOUT_SECONDS = 130  # Power Automate's Response action must answer within 120 s
# How long VIRA waits for the flow before replying. Teams expects a reply within about 15 s,
# so keep this low; a slower flow still finishes and its result is saved on the ticket.
WAIT_SECONDS = float(os.getenv("POWERAPPS_FLOW_WAIT_SECONDS", "10") or 10)
DONE_MARKER = "[Automated Power App Access Granted]"
NOT_DONE_MARKER = "[Automated Power App Access Not Done]"
# The flow has no Response action: it answers 202 Accepted at once and updates the ticket itself when done.
SUBMITTED_MARKER = "[Power App Access Request Sent to Workflow]"

# JSON field names the flow's HTTP trigger expects. Change these if the flow's
# request body schema uses different names.
TICKET_FIELD = "ticketId"
APP_FIELD = "appCode"


def configure(**helpers) -> None:
    for name, func in helpers.items():
        _deps.setdefault(name, func)


def _app_configs() -> dict:
    """powerapps_apps.json 'apps', keyed by sub-category as written. Each value is either the app code
    (a string: the flow is called as soon as the ticket is raised) or an object:
      {"code": "...",            app code sent to the flow and written in the description
       "name": "...",            optional: name shown on the access card instead of the sub-category
       "approval": "freshservice",  optional: Freshservice runs the HOD approval first; the flow is
                                 called only when Freshservice reports the ticket as approved
       "flow_url_setting": "X",  optional: .env setting holding this app's flow URL
                                 (default POWERAPPS_ACCESS_FLOW_URL)
       "approval_for": "accountants",  optional: approval only when the person getting access is an
                                 accountant; everyone else's request goes to the flow straight away
       "account_leads_list": {...}}  optional: the card asks 'accountant?' and, for accountants, the
                                 account lead, read from this SharePoint list (see account_leads())"""
    try:
        with open(APPS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print(f"[PowerApps Access] {APPS_FILE} not found; no apps are set up for automatic access.")
        return {}
    except Exception as ex:
        print(f"[PowerApps Access] Could not read {APPS_FILE}: {ex}")
        return {}
    apps = {}
    for k, v in (data.get("apps") or {}).items():
        cfg = dict(v) if isinstance(v, dict) else {"code": v}
        cfg["code"] = str(cfg.get("code") or "").strip()
        apps[str(k).strip()] = cfg
    return apps


def app_config(towersubcategory) -> dict:
    wanted = _norm(towersubcategory)
    return next((cfg for k, cfg in _app_configs().items() if k.lower() == wanted), {})


def _load_apps() -> dict:
    """Sub-category (lower case) -> app code."""
    return {k.lower(): cfg["code"] for k, cfg in _app_configs().items()}


def _norm(value) -> str:
    # Freshservice stores '&' as '&amp;' in some choices, so compare the unescaped text.
    return html.unescape(str(value or "")).strip().lower()


def app_id_for(tower, towercategory, towersubcategory) -> str:
    """Application ID for this ticket classification, or '' when it is not an automated Power Apps access request."""
    if _norm(tower) != TOWER or _norm(towercategory) != CATEGORY:
        return ""
    return _load_apps().get(_norm(towersubcategory), "")


async def request_access(ticket: dict, app_id: str, app_name: str, target_email: str, requested_by: str = "") -> dict:
    """Calls the flow and waits for its answer. Returns the result for the tool result, so Gemini tells the user in its reply."""
    flow_url = os.getenv("POWERAPPS_ACCESS_FLOW_URL", "").strip()
    if not flow_url:
        print("[PowerApps Access] POWERAPPS_ACCESS_FLOW_URL is not set; ticket raised without automatic access.")
        return {"status": "NotAutomated",
                "message": "Automatic access is not set up, so IT will grant access manually from the ticket."}
    task = asyncio.get_running_loop().create_task(_call_flow(flow_url, ticket.get("id"), app_id, app_name, target_email, requested_by))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    try:
        ok, detail = await asyncio.wait_for(asyncio.shield(task), timeout=WAIT_SECONDS)
    except asyncio.TimeoutError:
        print(f"[PowerApps Access] Ticket #{ticket.get('id')}: flow still running after {WAIT_SECONDS:.0f}s; result will be saved on the ticket.")
        return {"status": "StillProcessing",
                "message": f"Access to {app_name} is still being processed. The result will be recorded on the ticket; "
                           "the user can ask VIRA about the ticket later to see whether access was granted."}
    who = "The user now has" if not target_email else f"{target_email} now has"
    if ok is None:
        return {"status": "Submitted", "message": f"The access request for {app_name} was sent to the access workflow, which "
                                                  "processes it and updates the ticket. The user gets a ticket status update "
                                                  "from VIRA when that happens. Access is not granted yet."}
    if ok:
        return {"status": "Granted", "message": f"{who} access to {app_name}. If the app still says there is no access, "
                                                "close it and open it again in a few minutes. Workflow said: " + detail}
    return {"status": "Failed", "message": f"Access to {app_name} could not be granted automatically: {detail}. "
                                           "IT has been notified on the ticket and will complete it manually."}


# ---------------------------------------------------------------------------
# Apps that need approval first ("approval": "freshservice" in powerapps_apps.json, e.g. ITWMS).
# Freshservice runs the approval with its own workflows ('ICT Towers - HOD Approval Workflow':
# the user's HOD, approval email, VIRA's approval card); VIRA does not request it. When the
# approval webhook reports the ticket as approved, VIRA calls the app's flow.
# ---------------------------------------------------------------------------
def needs_approval(towersubcategory, accountant=None) -> bool:
    """accountant: for apps with "approval_for": "accountants" (e.g. Invoice Submission), approval is needed
    only when the person getting access is an accountant."""
    cfg = app_config(towersubcategory)
    if not str(cfg.get("approval") or "").strip():
        return False
    if str(cfg.get("approval_for") or "").strip().lower() == "accountants":
        return bool(accountant)
    return True


async def awaiting_approval(ticket: dict, towersubcategory, target_email: str, requested_by: str = "") -> dict:
    """Result for the user when the ticket is raised. Records who asked when it was for someone else,
    because the fixed description has no room for it."""
    name = display_name(towersubcategory)
    if requested_by and str(requested_by).strip().lower() != str(target_email or "").strip().lower():
        try:
            await _deps["freshservice_request"]("POST", f"tickets/{ticket.get('id')}/notes", {
                "body": f"<div><b>Power App access request</b><br/><b>App:</b> {html.escape(name)}<br/>"
                        f"<b>User:</b> {html.escape(str(target_email))}<br/><b>Requested by:</b> {html.escape(str(requested_by))}</div>",
                "private": True})
        except Exception as ex:
            print(f"[PowerApps Access] Could not add note to ticket #{ticket.get('id')}: {ex}")
    return {"status": "AwaitingApproval",
            "message": f"The request for {name} has been sent to the user's HOD for approval. Once it is approved, access is "
                       "granted automatically and the ticket is updated. Access is not granted yet."}


# Description written by access_description(), also used in tickets raised by hand:
# 'Kindly grant user (jane@x.com) access to Power Apps  |  C&F Shipping Tracker.'
# Accountants' Invoice Submission requests add the account lead after another '|':
# '...  |  Invoice Submission App  |  Accountant  |  Account Lead: John Doe (john@x.com).'
_DESCRIPTION_RE = re.compile(r"kindly\s+grant\s+user\s*\(?\s*([A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\s*\)?"
                             r"\s+access\s+to\s+power\s+apps\s*\|\s*([^|]+?)\s*(?:\|.*)?\.?\s*$", re.I | re.S)
_LEAD_RE = re.compile(r"\|\s*account\s+lead\s*:", re.I)


def _plain(text) -> str:
    plain = html.unescape(re.sub(r"<[^>]+>", " ", str(text or ""))).replace(chr(160), " ")
    return re.sub(r"\s+", " ", plain).strip()


def parse_description(text) -> tuple:
    """(user email, app code) from an access ticket's description, or ('', '') when it is not in that format."""
    m = _DESCRIPTION_RE.search(_plain(text))
    return (m.group(1).strip().lower(), m.group(2).strip()) if m else ("", "")


async def verify_approved_ticket(ticket_id) -> tuple:
    """Checks an approved ticket before the flow is called. Returns (ok, reason, request).
    The app is read from the description, because the Freshservice workflow 'DiGi - Tower Support'
    clears category and sub-category after the ticket is raised."""
    numeric_id = "".join(filter(str.isdigit, str(ticket_id or "")))
    if not numeric_id:
        return False, "invalid ticket id", None
    fs = _deps["freshservice_request"]
    ticket = (await fs("GET", f"tickets/{numeric_id}?include=requester") or {}).get("ticket")
    if not ticket:
        return False, "ticket lookup failed", None
    if _norm((ticket.get("custom_fields") or {}).get("tower")) != TOWER:
        return False, "not a Power App access request", None
    description = ticket.get("description_text") or ticket.get("description")
    user_email, code = parse_description(description)
    subcat = next((k for k, cfg in _app_configs().items() if code and cfg["code"].lower() == code.lower()), None)
    if not subcat or not needs_approval(subcat, accountant=bool(_LEAD_RE.search(_plain(description)))):
        return False, "not a Power App access request that needs approval", None

    approvals = (await fs("GET", f"tickets/{numeric_id}/approvals") or {}).get("approvals") or []
    states = [str((a.get("approval_status") or {}).get("name") or "").strip().lower() for a in approvals]
    if "approved" not in states or any(s in ("rejected", "requested", "pending", "cancelled") for s in states):
        return False, f"ticket is not fully approved (approval states: {states})", None

    conv = await fs("GET", f"tickets/{numeric_id}/conversations?per_page=100")
    if not isinstance(conv, dict) or "conversations" not in conv:
        return False, "could not read the ticket's notes to check for an earlier request", None
    if any(m in str(c.get("body") or "") for c in conv["conversations"] for m in (SUBMITTED_MARKER, DONE_MARKER)):
        return False, "already sent to the access workflow", None

    requester = str(((ticket.get("requester") or {}).get("email")) or "").strip().lower()
    return True, "verified", {"ticket_id": numeric_id, "subcategory": subcat, "app_code": app_config(subcat)["code"],
                              "app_name": display_name(subcat), "user_email": user_email or requester}


async def grant_after_approval(request: dict) -> None:
    """Calls the app's flow for a verified, approved ticket. The outcome is recorded as a private note."""
    setting = str(app_config(request["subcategory"]).get("flow_url_setting") or "POWERAPPS_ACCESS_FLOW_URL").strip()
    flow_url = os.getenv(setting, "").strip()
    tid, name, who = request["ticket_id"], request["app_name"], request["user_email"]
    if not flow_url:
        await _finish(False, tid, name, who, f"automatic access is not set up ({setting} is empty in .env)")
        return
    await _call_flow(flow_url, tid, request["app_code"], name, who)


async def _call_flow(flow_url: str, ticket_id, app_id: str, app_name: str, target_email: str, requested_by: str = "") -> tuple:
    payload = {TICKET_FIELD: str(ticket_id), APP_FIELD: app_id}  # the flow's schema types ticketId as a string
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(flow_url, json=payload, timeout=aiohttp.ClientTimeout(total=FLOW_TIMEOUT_SECONDS)) as resp:
                status = resp.status
                raw = await resp.text()
    except asyncio.TimeoutError:
        return await _finish(False, ticket_id, app_name, target_email,
                             f"the access workflow did not answer within {FLOW_TIMEOUT_SECONDS} seconds", requested_by=requested_by)
    except Exception as ex:
        return await _finish(False, ticket_id, app_name, target_email, f"could not reach the access workflow ({type(ex).__name__})",
                             requested_by=requested_by)

    if status == 202:
        # No Response action in the flow: Power Automate accepted the request and runs the flow on its own.
        return await _finish(None, ticket_id, app_name, target_email,
                             "sent to the access workflow, which updates the ticket when it is done", requested_by=requested_by)
    detail = _flow_message(raw)
    http_ok = 200 <= status < 300
    ok = http_ok and not _flow_says_failed(raw)
    if not http_ok:
        detail = f"the access workflow returned HTTP {status}" + (f": {detail}" if detail else "")
    elif not ok:
        detail = detail or "the access workflow reported a failure"
    return await _finish(ok, ticket_id, app_name, target_email, detail or "access granted", requested_by=requested_by)


def _flow_message(raw: str) -> str:
    """Pulls a readable message out of the flow's response body (JSON or plain text)."""
    try:
        body = json.loads(raw)
    except Exception:
        return (raw or "").strip()[:500]
    if isinstance(body, dict):
        for key in ("message", "Message", "detail", "result", "status", "Status"):
            if body.get(key):
                return str(body[key])[:500]
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:500]
    return str(body)[:500]


def _flow_says_failed(raw: str) -> bool:
    """True when the flow answered 2xx but its body reports a failure, e.g. {"status": "Failed"} or {"success": false}."""
    try:
        body = json.loads(raw)
    except Exception:
        return False
    if not isinstance(body, dict):
        return False
    if body.get("success") is False:
        return True
    status = str(body.get("status") or body.get("Status") or "").strip().lower()
    return status in ("failed", "failure", "error")


async def _finish(ok: bool, ticket_id, app_name: str, target_email: str, detail: str, requested_by: str = "") -> tuple:
    # ok: True = granted, False = failed, None = handed to the workflow (result comes later on the ticket)
    marker = SUBMITTED_MARKER if ok is None else DONE_MARKER if ok else NOT_DONE_MARKER
    action = "<br/><b>Action:</b> please grant access manually." if ok is False else ""
    user_line = f"<br/><b>User:</b> {html.escape(str(target_email))}" if target_email else ""
    if requested_by and str(requested_by).strip().lower() != str(target_email or "").strip().lower():
        user_line += f"<br/><b>Requested by:</b> {html.escape(str(requested_by))}"
    try:
        await _deps["freshservice_request"]("POST", f"tickets/{ticket_id}/notes", {
            "body": f"<div><b>{marker}</b><br/><b>App:</b> {html.escape(app_name)}<br/>"
                    f"<b>Result:</b> {html.escape(detail)}{user_line}{action}</div>", "private": True})
    except Exception as ex:
        print(f"[PowerApps Access] Could not add note to ticket #{ticket_id}: {ex}")
    print(f"[PowerApps Access] Ticket #{ticket_id}: {'sent to workflow' if ok is None else 'granted' if ok else 'not done'} access to {app_name} for {target_email}: {detail}")
    return ok, detail


async def access_result_on_ticket(ticket: dict) -> dict:
    """For a Power Apps access ticket, the flow's result saved on the ticket (if any), so VIRA can report it when asked."""
    cf = ticket.get("custom_fields") or {}
    # Only the tower is checked: the Freshservice workflow 'DiGi - Tower Support' clears category and
    # sub-category right after the ticket is raised. The result notes identify these tickets anyway.
    if _norm(cf.get("tower")) != TOWER:
        return {}
    res = await _deps["freshservice_request"]("GET", f"tickets/{ticket.get('id')}/conversations?per_page=100")
    for c in reversed((res or {}).get("conversations") or [] if isinstance(res, dict) else []):
        body = str(c.get("body") or "")
        if SUBMITTED_MARKER in body and DONE_MARKER not in body and NOT_DONE_MARKER not in body:
            return {"status": "Submitted", "detail": "Sent to the access workflow; the ticket status shows its progress."}
        if DONE_MARKER in body or NOT_DONE_MARKER in body:
            text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip()
            return {"status": "Granted" if DONE_MARKER in body else "Failed", "detail": text[:500]}
    return {}  # a Power App ticket that never went through the access workflow


# ---------------------------------------------------------------------------
# Adaptive Card: the user picks the app from a list instead of typing its name.
# Shows app names only; the application IDs stay in powerapps_apps.json.
# ---------------------------------------------------------------------------
FORM_ACTION = "submit_powerapp_access_form"
_EMAIL_RE = r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"


def _app_subcategories() -> list:
    """Sub-category names exactly as written in powerapps_apps.json, in file order."""
    try:
        with open(APPS_FILE, encoding="utf-8") as f:
            return [str(k).strip() for k in (json.load(f).get("apps") or {})]
    except Exception as ex:
        print(f"[PowerApps Access] Could not read {APPS_FILE} for the form: {ex}")
        return []


def is_access_request(tower, towercategory, towersubcategory) -> bool:
    """True for any app listed in powerapps_apps.json, with or without an app code."""
    return (_norm(tower) == TOWER and _norm(towercategory) == CATEGORY
            and _norm(towersubcategory) in _load_apps())


def access_description(towersubcategory, user_email: str, details: dict = None) -> str:
    """Ticket description in the exact format the access flow reads, as an HTML line, e.g.
    'Kindly grant user (jane@x.com) access to Power Apps  |  C&F Shipping Tracker.'
    The text after '|' is the app code from powerapps_apps.json (the app name when no code is set).
    For an accountant (details from the access form), the account lead follows:
    '...  |  Invoice Submission App  |  Accountant  |  Account Lead: John Doe (john@x.com).'
    The two spaces each side of '|' are a space plus a non-breaking space, as in tickets raised by hand,
    so Freshservice's plain-text description keeps both."""
    app = _load_apps().get(_norm(towersubcategory)) or display_name(towersubcategory)
    nb = chr(160)
    parts = [app]
    if (details or {}).get("accountant"):
        lead = details.get("lead_name") or ""
        if details.get("lead_email"):
            lead += f" ({details['lead_email']})"
        parts += ["Accountant", f"Account Lead: {lead.strip()}"]
    return (f"<div>Kindly grant user ({html.escape(str(user_email).strip())}) access to Power Apps "
            + "".join(f"{nb}| {nb}{html.escape(p)} " for p in parts).rstrip() + ".</div>")


# ---------------------------------------------------------------------------
# Apps whose card asks "accountant?" and the account lead ("account_leads_list" in powerapps_apps.json,
# e.g. Invoice Submission). The answers are kept per Teams user between the card's Submit and the
# ticket being raised, because they decide the description and whether approval is needed.
# ---------------------------------------------------------------------------
FORM_DETAILS_SECONDS = 2 * 3600
_form_details = {}
_leads_cache = {}
LEADS_CACHE_SECONDS = 900


def asks_accountant(subcategory) -> bool:
    return bool(app_config(subcategory).get("account_leads_list"))


def _user_key(turn) -> str:
    user = getattr(turn.context.activity, "from_property", None)
    return str(getattr(user, "aad_object_id", None) or getattr(user, "id", None) or "").strip().lower()


def form_details(turn, subcategory):
    """Card answers for this user and app: {} for apps that do not ask, None when the app asks but the
    card was not used (the ticket must not be raised then)."""
    if not asks_accountant(subcategory):
        return {}
    saved = _form_details.get(_user_key(turn))
    if saved and saved["subcategory"] == _norm(subcategory) and time.time() - saved["at"] < FORM_DETAILS_SECONDS:
        return saved
    return None


def clear_form_details(turn) -> None:
    _form_details.pop(_user_key(turn), None)


async def account_leads(subcategory) -> list:
    """Account leads from the app's SharePoint list, as [{"name", "email"}]. Settings in powerapps_apps.json:
    "account_leads_list": {"site_url": "https://<tenant>.sharepoint.com/sites/<site>", "list": "<list name>",
                           "name_column": "Title", "email_column": "<column with the email, optional>"}"""
    cfg = app_config(subcategory).get("account_leads_list") or {}
    site_url, list_name = str(cfg.get("site_url") or "").strip(), str(cfg.get("list") or "").strip()
    if not site_url or not list_name:
        print(f"[PowerApps Access] account_leads_list for '{subcategory}' needs site_url and list in {APPS_FILE}.")
        return []
    name_col = str(cfg.get("name_column") or "Title").strip()
    email_col = str(cfg.get("email_column") or "").strip()
    key = (site_url.lower(), list_name.lower(), name_col, email_col)
    cached = _leads_cache.get(key)
    if cached and time.time() - cached[0] < LEADS_CACHE_SECONDS:
        return cached[1]

    from urllib.parse import quote, urlparse
    from clients import get_graph_token
    url = urlparse(site_url)
    leads = []
    try:
        token = await get_graph_token()
        headers = {"Authorization": f"Bearer {token}"}
        async with aiohttp.ClientSession() as session:
            async with session.get(f"https://graph.microsoft.com/v1.0/sites/{url.netloc}:{url.path.rstrip('/')}?$select=id",
                                   headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"site lookup returned HTTP {resp.status}: {(await resp.text())[:200]}")
                site_id = (await resp.json())["id"]
            next_url = f"https://graph.microsoft.com/v1.0/sites/{site_id}/lists/{quote(list_name)}/items?expand=fields&$top=500"
            while next_url:
                async with session.get(next_url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"list read returned HTTP {resp.status}: {(await resp.text())[:200]}")
                    data = await resp.json()
                for item in data.get("value") or []:
                    fields = item.get("fields") or {}
                    name = str(fields.get(name_col) or "").strip()
                    if name:
                        leads.append({"name": name, "email": str(fields.get(email_col) or "").strip() if email_col else ""})
                next_url = data.get("@odata.nextLink")
    except Exception as ex:
        print(f"[PowerApps Access] Could not read the account leads list '{list_name}': {ex}")
        return []
    # The list can hold one row per record (e.g. per invoice), so each lead is shown once,
    # keeping the first email found for them.
    unique = {}
    for lead in leads:
        known = unique.get(lead["name"].lower())
        if not known or (not known["email"] and lead["email"]):
            unique[lead["name"].lower()] = lead
    leads = sorted(unique.values(), key=lambda lead: lead["name"].lower())
    _leads_cache[key] = (time.time(), leads)
    return leads


def _lead_value(lead: dict) -> str:
    return f"{lead['name']}|{lead['email']}"


def display_name(subcategory: str) -> str:
    """Name shown to users: the app's 'name' in powerapps_apps.json, else the sub-category without 'Access to'."""
    name = str(app_config(subcategory).get("name") or "").strip()
    return name or re.sub(r"^(grant\s+)?access\s+to\s+", "", html.unescape(str(subcategory or "")).strip(), flags=re.I)


def _match_app(wanted, subcats: list = None) -> str:
    """The sub-category for an app name, code or sub-category the user or Gemini gave, or ''."""
    subcats = _app_subcategories() if subcats is None else subcats
    wanted = str(wanted or "").strip().lower()
    return next((s for s in subcats if wanted and (wanted in (s.lower(), display_name(s).lower(), app_config(s).get("code", "").lower())
                                                   or (len(wanted) >= 4 and wanted in display_name(s).lower()))), "")


def _accountant_app(chosen: str = "", subcats: list = None) -> str:
    """The app whose 'accountant?' questions the card shows: the chosen app if it asks them, else the first
    app that does. Teams cards cannot add fields when the dropdown changes, so they are always on the card."""
    if chosen and asks_accountant(chosen):
        return chosen
    subcats = _app_subcategories() if subcats is None else subcats
    return next((s for s in subcats if asks_accountant(s)), "")


def build_access_form(prefill: dict = None, error: str = "", locations: dict = None, leads: list = None) -> dict:
    """leads: account leads for the app that asks 'accountant?' (see _accountant_app)."""
    prefill = prefill or {}
    locations = locations or {}
    subcats = _app_subcategories()
    body = [
        {"type": "TextBlock", "text": "🔑 Power App Access Request", "weight": "Bolder", "size": "Medium", "color": "Accent"},
        {"type": "TextBlock", "text": "Choose the app you need access to. Fields marked * are required.", "wrap": True},
    ]
    if error:
        body.append({"type": "TextBlock", "text": f"⚠️ {error}", "wrap": True, "color": "Attention", "weight": "Bolder"})
    chosen = _match_app(prefill.get("app"), subcats)
    body += [
        {"type": "TextBlock", "text": "App *", "weight": "Bolder", "spacing": "Medium"},
        {"type": "Input.ChoiceSet", "id": "app", "style": "compact", "placeholder": "Select an app", "value": chosen,
         "choices": [{"title": display_name(s), "value": s} for s in subcats]},
        {"type": "TextBlock", "text": "Access for someone else? (optional)", "weight": "Bolder", "spacing": "Medium"},
        {"type": "Input.Text", "id": "for_email", "placeholder": "Their work email. Leave empty if the access is for you",
         "value": str(prefill.get("for_email") or "")},
    ]
    accountant_app = _accountant_app(chosen, subcats)
    if accountant_app:
        name = display_name(accountant_app)
        body += [
            {"type": "TextBlock", "text": f"{name} only", "weight": "Bolder", "color": "Accent", "spacing": "Large",
             "separator": True, "wrap": True},
            {"type": "TextBlock", "text": f"Is the person getting access an accountant? *", "weight": "Bolder",
             "spacing": "Small", "wrap": True},
            {"type": "Input.ChoiceSet", "id": "accountant", "style": "expanded", "value": str(prefill.get("accountant") or ""),
             "choices": [{"title": "Yes", "value": "yes"}, {"title": "No", "value": "no"}]},
            {"type": "TextBlock", "text": "Account lead (if an accountant) *", "weight": "Bolder", "spacing": "Medium"},
        ]
        if leads:
            body.append({"type": "Input.ChoiceSet", "id": "account_lead", "style": "filtered", "placeholder": "Select the account lead",
                         "value": str(prefill.get("account_lead") or ""),
                         "choices": [{"title": lead["name"], "value": _lead_value(lead)} for lead in leads]})
        else:
            body.append({"type": "TextBlock", "wrap": True, "color": "Attention",
                         "text": "The list of account leads could not be loaded. Accountants: please try again later or contact IT."})
    # Office / building, so VIRA does not have to ask for the location before raising the ticket.
    # Same lists and value format as the new email ID form: office 'Country|Office', building 'Office|Building'.
    office_choices = [{"title": f"{office} ({country})", "value": f"{country}|{office}"}
                      for country, offices in locations.items() for office in offices]
    office_choices += [{"title": f"{country} (no office list)", "value": f"{country}|"}
                       for country, offices in locations.items() if not offices]
    building_choices = [{"title": f"{building}, {office}", "value": f"{office}|{building}"}
                        for offices in locations.values() for office, buildings in offices.items() for building in buildings]
    if office_choices:
        body += [
            {"type": "TextBlock", "text": "Your office *", "weight": "Bolder", "spacing": "Medium"},
            {"type": "Input.ChoiceSet", "id": "office", "style": "filtered", "placeholder": "Select your office",
             "value": str(prefill.get("office") or ""), "choices": office_choices},
        ]
        if building_choices:
            body += [
                {"type": "TextBlock", "text": "Your building (if your office has buildings)", "weight": "Bolder", "spacing": "Medium"},
                {"type": "Input.ChoiceSet", "id": "building", "style": "filtered", "placeholder": "Select your building",
                 "value": str(prefill.get("building") or ""), "choices": building_choices},
            ]
    body += [
        {"type": "TextBlock", "text": "Reason (optional)", "weight": "Bolder", "spacing": "Medium"},
        {"type": "Input.Text", "id": "reason", "isMultiline": True, "placeholder": "Why is access needed?",
         "value": str(prefill.get("reason") or "")},
    ]
    return {"type": "AdaptiveCard", "version": "1.5", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": body, "actions": [{"type": "Action.Submit", "title": "Submit request", "data": {"action": FORM_ACTION}}]}


def _saved_location(email: str, locations: dict) -> dict:
    """The office / building the user gave on an earlier ticket, as card values, when they are still in the lists."""
    if not email:
        return {}
    try:
        from config import bot_storage
        from locations import map_official_to_dropdown_office
        session = bot_storage.get_session(str(email).lower().strip()) or {}
        office = map_official_to_dropdown_office(session.get("office")) if session.get("office") else None
        country = next((c for c, offices in locations.items() if office in offices), None) if office else None
        if not country:
            return {}
        values = {"office": f"{country}|{office}"}
        building = str(session.get("building") or "").strip().lower()
        match = next((b for b in locations[country][office] if b.lower() == building), None)
        if match:
            values["building"] = f"{office}|{match}"
        return values
    except Exception as ex:
        print(f"[PowerApps Access] Could not read the saved location: {ex}")
        return {}


async def handle_show_access_form(turn, tool_call):
    prefill = {k: tool_call.get(k) for k in ("app", "for_email", "reason") if tool_call.get(k)}
    if not _app_subcategories():
        return {"status": "Error", "message": "No Power Apps are set up for access requests. Raise a normal ticket instead."}
    from accounts import get_freshservice_locations
    locations = await get_freshservice_locations()
    prefill.update(_saved_location(turn.current_user_email, locations))
    accountant_app = _accountant_app(_match_app(prefill.get("app")))
    leads = await account_leads(accountant_app) if accountant_app else None
    turn.cards_to_send.append(("custom_adaptive_card", build_access_form(prefill, locations=locations, leads=leads)))
    return {"status": "Success", "message": "Displayed the Power App access form. Tell the user in one short sentence "
                                            "to choose the app and submit the form. Do not list the apps."}


async def handle_access_form_button(turn) -> bool:
    """Handles the form's Submit. Returns True when VIRA has answered (form shown again with an error);
    otherwise rewrites the message into a normal request so the usual ticket flow continues."""
    value = turn.value_payload
    if not (isinstance(value, dict) and value.get("action") == FORM_ACTION):
        return False
    from microsoft_agents.activity import Activity, ActivityTypes, Attachment

    form = {k: re.sub(r"\s+", " ", str(value.get(k) or "")).strip()
            for k in ("app", "for_email", "reason", "office", "building", "accountant", "account_lead")}
    subcats = _app_subcategories()
    errors = []
    if form["app"] not in subcats:
        errors.append("Please choose an app.")
    if form["for_email"] and not re.fullmatch(_EMAIL_RE, form["for_email"]):
        errors.append("Please enter a valid email address, or leave it empty if the access is for you.")

    # Apps that ask 'accountant?' (e.g. Invoice Submission). The questions are on every card and only
    # count when that app is chosen; a card from before they were added comes back with them.
    accountant_app = _accountant_app(form["app"] if form["app"] in subcats else "", subcats)
    leads = await account_leads(accountant_app) if accountant_app else None
    details = {}
    if form["app"] in subcats and asks_accountant(form["app"]):
        lead = next((x for x in leads if _lead_value(x) == form["account_lead"]), None)
        if "accountant" not in value:
            errors.append(f"For {display_name(form['app'])}, please say whether the person getting access is an accountant "
                          "and, if they are, choose their account lead.")
        elif form["accountant"] not in ("yes", "no"):
            errors.append("Please say whether the person getting access is an accountant.")
        elif form["accountant"] == "yes" and not leads:
            errors.append("The list of account leads could not be loaded, so the request cannot be sent yet. "
                          "Please try again later or contact IT.")
        elif form["accountant"] == "yes" and not lead:
            errors.append("Please choose the account lead.")
        else:
            details = {"subcategory": _norm(form["app"]), "accountant": form["accountant"] == "yes", "at": time.time()}
            if details["accountant"]:
                details.update(lead_name=lead["name"], lead_email=lead["email"])
    from accounts import get_freshservice_locations, resolve_form_location
    locations = await get_freshservice_locations()
    country = office = building = ""
    if locations:
        country, office, building, location_error = resolve_form_location(form["office"], form["building"], locations)
        if location_error:
            errors.append(location_error + ".")
    if errors:
        await turn.context.send_activity(Activity(type=ActivityTypes.message, attachments=[Attachment(
            content_type="application/vnd.microsoft.card.adaptive",
            content=build_access_form(form, " ".join(errors), locations=locations, leads=leads))]))
        return True
    location_text = ", ".join(x for x in (building, office, country) if x)
    if details:
        _form_details[_user_key(turn)] = details
    accountant_lines = ""
    accountant_facts = []
    if details:
        lead_text = details.get("lead_name", "") + (f" ({details['lead_email']})" if details.get("lead_email") else "")
        accountant_lines = f"Accountant: {'Yes' if details['accountant'] else 'No'}\n" + (
            f"Account lead: {lead_text}\n" if details["accountant"] else "")
        accountant_facts = [{"title": "Accountant", "value": "Yes" if details["accountant"] else "No"}] + (
            [{"title": "Account lead", "value": lead_text}] if details["accountant"] else [])

    app = display_name(form["app"])
    who = form["for_email"] or "Me"
    try:
        summary = {"type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                   "body": [{"type": "TextBlock", "text": "🔑 Power App Access Request: Submitted", "weight": "Bolder",
                             "size": "Medium", "color": "Good"},
                            {"type": "FactSet", "facts": [{"title": "App", "value": app}, {"title": "Access for", "value": who}]
                             + accountant_facts
                             + [{"title": "Location", "value": location_text or "Not given"},
                                {"title": "Reason", "value": form["reason"] or "Not given"}]}]}
        await turn.context.update_activity(Activity(
            id=turn.context.activity.reply_to_id or turn.context.activity.id, type=ActivityTypes.message,
            attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=summary)]))
    except Exception as ex:
        print(f"[PowerApps Access] Could not update the form card: {ex}")

    turn.context.activity.text = (
        "Please raise the Power Apps access request from the access form:\n"
        f"App: {app}\nFreshservice sub-category: {form['app']}\n"
        f"Access for: {form['for_email'] or 'me (the requester)'}\n"
        + accountant_lines
        + (f"Location: {office or country}\n" if (office or country) else "")
        + (f"Building: {building}\n" if building else "")
        + f"Reason: {form['reason'] or 'Not given'}")
    turn.context.activity.value = None
    turn.value_payload = None
    return False
