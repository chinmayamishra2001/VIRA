import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from microsoft_agents.activity import Activity, ActivityTypes, Attachment
from microsoft_agents.hosting.core import TurnContext
from clients import freshservice_request
from config import DOMAIN
from clients import find_people_by_name
from config import FRESHSERVICE_WORKSPACE_ID
from config import bot_storage
from employees import fetch_employee_details
from locations import canonical_building
from locations import get_country_for_location
from locations import map_official_to_dropdown_office
from locations import match_location
from locations import resolve_office_from_building
import license_provisioning
import lost_stolen
import powerapps_access


agent_names_cache = {}

async def get_agent_name(agent_id: int) -> str:
    if not agent_id:
        return "Unassigned"
    if agent_id in agent_names_cache:
        return agent_names_cache[agent_id]
    
    res = await freshservice_request("GET", f"agents/{agent_id}")
    if isinstance(res, dict) and "agent" in res:
        agent_info = res["agent"]
        first_name = agent_info.get("first_name") or ""
        last_name = agent_info.get("last_name") or ""
        name = f"{first_name} {last_name}".strip() or agent_info.get("email") or "Unknown Agent"
        agent_names_cache[agent_id] = name
        return name
        
    return "Unknown Agent"

def format_ticket_display_id(ticket: dict) -> str:
    t_id = ticket.get("id")
    if not t_id:
        return ""
    t_type = ticket.get("type") or ""
    if "service request" in t_type.lower():
        return f"SR-{t_id}"
    else:
        return f"INC-{t_id}"

async def get_requester_email(requester_id: int) -> str:
    if not requester_id:
        return ""
    agent_res = await freshservice_request("GET", f"agents/{requester_id}")
    if isinstance(agent_res, dict) and "agent" in agent_res:
        email = agent_res["agent"].get("contact", {}).get("email", "")
        if email:
            return email.lower().strip()
            
    req_res = await freshservice_request("GET", f"requesters/{requester_id}")
    if isinstance(req_res, dict) and "requester" in req_res:
        email = req_res["requester"].get("primary_email", "")
        if email:
            return email.lower().strip()
            
    return ""

async def send_ticket_card(context: TurnContext, ticket_data: dict, title: str, color: str):
    STATUS_MAP = {
        2: "Open", 3: "Pending", 4: "Resolved", 5: "Closed",
        15: "Work In Progress", 21: "On Hold", 23: "Re-Assign", 26: "Project"
    }
    PRIORITY_MAP = {1: "Low", 2: "Medium", 3: "High", 4: "Urgent"}
    
    custom_fields = ticket_data.get("custom_fields", {}) or {}
    tower = custom_fields.get("tower")
    cat = custom_fields.get("towercategory")
    subcat = custom_fields.get("towersubcategory")
    
    status_val = ticket_data.get("status")
    status_str = STATUS_MAP.get(status_val, str(status_val))
    priority_val = ticket_data.get("priority")
    priority_str = PRIORITY_MAP.get(priority_val, str(priority_val))
    
    responder_id = ticket_data.get("responder_id")
    assigned_to = await get_agent_name(responder_id)
    
    display_id = format_ticket_display_id(ticket_data)
    
    facts = [
        {"title": "Ticket ID", "value": f"[{display_id}](https://{DOMAIN}/helpdesk/tickets/{ticket_data.get('id')})"},
        {"title": "Subject", "value": str(ticket_data.get('subject'))},
        {"title": "Status", "value": status_str},
        {"title": "Created At", "value": str(ticket_data.get('created_at'))}
    ]
    if "created successfully" not in title.lower():
        facts.insert(3, {"title": "Assigned To", "value": assigned_to})
    approval_summary = ticket_data.get("approval_summary")
    if approval_summary:
        facts.append({"title": "Approval", "value": approval_summary["approval_status"]})
        for a in approval_summary["approvals"]:
            facts.append({"title": f"Approver: {a['approver']}", "value": a["status"] + (f" ({a['remarks']})" if a["remarks"] else "")})
    category_parts = [p for p in [tower, cat, subcat] if p]
    if category_parts:
        category_str = " > ".join(category_parts)
        facts.append({"title": "Category", "value": category_str})
        
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": [
            {
                "type": "TextBlock",
                "text": title,
                "weight": "Bolder",
                "size": "Medium",
                "color": color
            },
            {
                "type": "FactSet",
                "facts": facts,
                "spacing": "Medium"
            }
        ],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    
    desc_text = ticket_data.get("description_text") or ticket_data.get("description")
    if desc_text:
        clean_desc = re.sub(r"<[^>]+>", "", desc_text).strip()
        if clean_desc:
            if len(clean_desc) > 150:
                clean_desc = clean_desc[:147] + "..."
            card_payload["body"].append({
                "type": "TextBlock",
                "text": clean_desc,
                "wrap": True,
                "spacing": "Small",
                "italic": True
            })
            
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))

async def send_tickets_list_card(context: TurnContext, tickets_list: list):
    STATUS_MAP = {
        2: "Open", 3: "Pending", 4: "Resolved", 5: "Closed",
        15: "Work In Progress", 21: "On Hold", 23: "Re-Assign", 26: "Project"
    }
    display_tickets = tickets_list[:10]
    body_elements = [
        {
            "type": "TextBlock",
            "text": "🎫 Your Tickets",
            "weight": "Bolder",
            "size": "Medium",
            "color": "Accent"
        }
    ]
    if not display_tickets:
        body_elements.append({
            "type": "TextBlock",
            "text": "No tickets found.",
            "italic": True
        })
    else:
        for t in display_tickets:
            t_id = t.get("id")
            subject = t.get("subject") or "No Subject"
            status_val = t.get("status")
            status_str = STATUS_MAP.get(status_val, str(status_val))
            responder_id = t.get("responder_id")
            assigned_to = await get_agent_name(responder_id)
            
            ticket_container = {
                "type": "Container",
                "separator": True,
                "spacing": "Medium",
                "items": [
                    {
                        "type": "ColumnSet",
                        "columns": [
                            {
                                "type": "Column",
                                "width": "auto",
                                "items": [
                                    {
                                        "type": "TextBlock",
                                        "text": f"[{format_ticket_display_id(t)}](https://{DOMAIN}/helpdesk/tickets/{t_id})",
                                        "weight": "Bolder",
                                        "color": "Accent"
                                    }
                                ]
                            },
                            {
                                "type": "Column",
                                "width": "stretch",
                                "items": [
                                    {
                                        "type": "TextBlock",
                                        "text": subject,
                                        "weight": "Bolder",
                                        "wrap": True
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "type": "FactSet",
                        "spacing": "Small",
                        "facts": [
                            {"title": "Status", "value": status_str},
                            {"title": "Assigned To", "value": assigned_to}
                        ]
                    }
                ]
            }
            
            desc_text = t.get("description_text") or t.get("description")
            if desc_text:
                clean_desc = re.sub(r"<[^>]+>", "", desc_text).strip()
                if clean_desc:
                    if len(clean_desc) > 100:
                        clean_desc = clean_desc[:97] + "..."
                    ticket_container["items"].append({
                        "type": "TextBlock",
                        "text": clean_desc,
                        "wrap": True,
                        "spacing": "Small",
                        "italic": True
                    })
            body_elements.append(ticket_container)
            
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

async def send_assets_list_card(context: TurnContext, assets_list: list):
    display_assets = assets_list
    body_elements = [
        {
            "type": "TextBlock",
            "text": "💻 Your Assigned Assets",
            "weight": "Bolder",
            "size": "Medium",
            "color": "Accent"
        }
    ]
    if not display_assets:
        body_elements.append({
            "type": "TextBlock",
            "text": "No assigned assets found.",
            "italic": True
        })
    else:
        for asset in display_assets:
            name = asset.get("name") or "Unnamed Asset"
            asset_tag = asset.get("asset_tag") or "N/A"
            desc = asset.get("description")
            facts = [{"title": "Asset Tag", "value": str(asset_tag)}]
            if desc:
                clean_desc = re.sub(r"<[^>]+>", "", str(desc)).strip()
                if clean_desc:
                    facts.append({"title": "Description", "value": clean_desc})
            
            asset_container = {
                "type": "Container",
                "separator": True,
                "spacing": "Medium",
                "items": [
                    {
                        "type": "ColumnSet",
                        "columns": [
                            {
                                "type": "Column",
                                "width": "stretch",
                                "items": [
                                    {
                                        "type": "TextBlock",
                                        "text": name,
                                        "weight": "Bolder",
                                        "wrap": True
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        "type": "FactSet",
                        "spacing": "Small",
                        "facts": facts
                    }
                ]
            }
            body_elements.append(asset_container)
            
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


async def handle_asset_request_type_button(turn):
    if isinstance(turn.value_payload, dict) and turn.value_payload.get("action") == "asset_request_type":
        choice = turn.value_payload.get("choice")
        asset_info = turn.value_payload.get("asset_info") or ""

        try:
            updated_card = {
                "type": "AdaptiveCard",
                "version": "1.3",
                "body": [
                    {
                        "type": "TextBlock",
                        "text": "💻 Asset Request Selected",
                        "weight": "Bolder",
                        "size": "Medium",
                        "color": "Accent"
                    },
                    {
                        "type": "TextBlock",
                        "text": f"Selected request type: **{choice}** for **{asset_info}**.",
                        "wrap": True
                    }
                ],
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
            }
            activity = Activity(
                id=turn.context.activity.reply_to_id or turn.context.activity.id,
                type=ActivityTypes.message,
                attachments=[
                    Attachment(
                        content_type="application/vnd.microsoft.card.adaptive",
                        content=updated_card
                    )
                ]
            )
            await turn.context.update_activity(activity)
        except Exception as e_up:
            print(f"[Asset Card Update Exception] {e_up}")

        turn.context.activity.text = f"I choose: {choice} for my asset {asset_info}"
        turn.context.activity.value = None
        turn.value_payload = None
    return False

async def handle_list_tickets(turn, tool_call):
    import urllib.parse
    tool_result = {}
    email = tool_call.get("email")
    status_filter = tool_call.get("status", "all")

    if turn.current_user_email:
        email = turn.current_user_email

    if email:
        import urllib.parse
        encoded_email = urllib.parse.quote(email.strip())

        query_param = urllib.parse.quote(f"primary_email:'{email.strip()}'")
        req_res = await freshservice_request("GET", f"requesters?query={query_param}")

        user_id = None
        if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
            user_id = req_res["requesters"][0].get("id")

        if not user_id:
            agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
            if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                user_id = agent_res["agents"][0].get("id")

        if user_id:
            path = f"tickets?requester_id={user_id}&workspace_id={FRESHSERVICE_WORKSPACE_ID}"
            tool_result = await freshservice_request("GET", path)
        else:
            tool_result = {"tickets": []}
    else:   # never list tickets without knowing whose they are: that would show other people's tickets
        return {"error": "I couldn't confirm your email address, so I can't look up your tickets. Please sign in again or try once more."}

    if isinstance(tool_result, dict) and "tickets" in tool_result:
        tickets = tool_result["tickets"]
        if status_filter == "open":
            tickets = [t for t in tickets if t.get("status") == 2]
        elif status_filter == "closed":
            tickets = [t for t in tickets if t.get("status") == 5]
        elif status_filter == "resolved":
            tickets = [t for t in tickets if t.get("status") == 4]
        elif status_filter == "on_hold":
            tickets = [t for t in tickets if t.get("status") == 21]
        elif status_filter == "pending":
            tickets = [t for t in tickets if t.get("status") == 3]
        elif status_filter == "work_in_progress":
            tickets = [t for t in tickets if t.get("status") == 15]
        elif status_filter == "re_assigned":
            tickets = [t for t in tickets if t.get("status") == 23]
        elif status_filter == "project":
            tickets = [t for t in tickets if t.get("status") == 26]
        tool_result["tickets"] = tickets
        turn.card_tickets_list = tickets
        turn.cards_to_send.append(("tickets_list", tickets))
    return tool_result

async def handle_list_assets(turn, tool_call):
    import urllib.parse
    tool_result = {}
    email = tool_call.get("email")
    silent = tool_call.get("silent")
    if email and turn.current_user_email and email.strip().lower() != turn.current_user_email.strip().lower():
        tool_result = {"error": "You can only view your own assets. Accessing other users' asset information is not permitted."}
        turn.card_assets_list = []
    else:
        if turn.current_user_email:
            email = turn.current_user_email
        if email:
            import urllib.parse
            encoded_email = urllib.parse.quote(email)

            user_id = None
            agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
            if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                user_id = agent_res["agents"][0].get("id")

            if not user_id:
                req_res = await freshservice_request("GET", f"requesters?email={encoded_email}")
                if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                    user_id = req_res["requesters"][0].get("id")

            if user_id:
                filter_str = f'user_id:{user_id}'
                encoded_filter = urllib.parse.quote(f'"{filter_str}"')
                path = f"assets?filter={encoded_filter}"
                tool_result = await freshservice_request("GET", path)
            else:
                tool_result = {"assets": []}
        else:
            tool_result = {"error": "Missing email"}

        if isinstance(tool_result, dict) and "assets" in tool_result:
            turn.card_assets_list = tool_result["assets"]
            if not silent:
                turn.cards_to_send.append(("assets_list", tool_result["assets"]))
        else:
            turn.card_assets_list = []
    return tool_result

APPROVAL_STATUS_NAMES = {0: "Requested", 1: "Approved", 2: "Rejected", 3: "Cancelled"}


async def get_ticket_approval_summary(ticket_id) -> dict:
    res = await freshservice_request("GET", f"tickets/{ticket_id}/approvals")
    if isinstance(res, dict) and isinstance(res.get("approvals"), list):
        items = res["approvals"]
    elif isinstance(res, list):
        items = res
    else:
        return {"approval_status": "Could not be checked", "approvals": []}
    approvals = []
    for item in items:
        status = item.get("approval_status")
        name = status.get("name") if isinstance(status, dict) else APPROVAL_STATUS_NAMES.get(status)
        approver = item.get("approver_name") or (item.get("approver") or {}).get("name") or await get_agent_name(item.get("approver_id"))
        approvals.append({"approver": approver, "status": str(name or "Unknown").capitalize(),
                          "remarks": item.get("latest_remark") or item.get("remarks") or "", "updated_at": item.get("updated_at") or ""})
    states = {a["status"].lower() for a in approvals}
    if not approvals:
        overall = "No approval needed"
    elif "rejected" in states:
        overall = "Rejected"
    elif states & {"requested", "pending"}:
        overall = "Waiting for approval"
    elif states <= {"approved"}:
        overall = "Approved"
    else:
        overall = ", ".join(sorted(a["status"] for a in approvals))
    return {"approval_status": overall, "approvals": approvals}


async def handle_get_ticket(turn, tool_call):
    tool_result = {}
    ticket_id = tool_call.get("ticket_id")
    if ticket_id:
        ticket_res = await freshservice_request("GET", f"tickets/{ticket_id}")
        if isinstance(ticket_res, dict) and "ticket" in ticket_res:
            ticket_obj = ticket_res["ticket"]
            owner_email = await get_requester_email(ticket_obj.get("requester_id"))
            if turn.current_user_email and owner_email and owner_email != turn.current_user_email:
                tool_result = {"error": "Access Denied: You are not authorized to view this ticket. You can only view your own tickets."}
            else:
                ticket_obj["approval_summary"] = await get_ticket_approval_summary(ticket_obj.get("id") or ticket_id)
                tool_result = ticket_res
                access_result = await powerapps_access.access_result_on_ticket(ticket_obj)
                if access_result:
                    tool_result["powerapp_access"] = access_result
                turn.card_ticket_data = ticket_obj
                turn.card_title = "🔍 Ticket Details"
                turn.card_color = "Accent"
                turn.cards_to_send.append(("ticket", ticket_obj, "🔍 Ticket Details", "Accent"))
        else:
            tool_result = ticket_res
    else:
         tool_result = {"error": "Missing ticket_id"}
    return tool_result

# The access request types VIRA handles under InfoSec > Security Service Request > Access Management are configured by
# administrators on /admin/access-requests (platform_access.py, dbo.PlatformAccessTypes); it starts with LinkedIn,
# YouTube, Job Portal, Media Team and HOD Access. Each name must be a choice of the Freshservice "Security Access
# Request Type" field. The functions below read that configuration (cached; the five defaults if the database is down).

def access_types() -> dict:
    """Keyword -> access type name, for the enabled types other than the Head of Department type."""
    import platform_access
    hod = platform_access.hod_type()
    return {k: v for k, v in platform_access.keyword_map().items() if v != hod}


def hod_access_type() -> str:
    """A Head of Department's request for any other type is raised as this type ("HOD Access", key CP_HOD_ACCESS)."""
    import platform_access
    return platform_access.hod_type()


def hr_only_types() -> set:
    """Only raised for HR department beneficiaries. (A Head of Department asking for one gets HOD Access instead.)"""
    import platform_access
    return platform_access.hr_only()


def hr_date_exempt_types() -> set:
    """HR department beneficiaries need no start/expiration dates for these; anyone else does."""
    import platform_access
    return platform_access.hr_no_dates()


_HOD_ACCESS_WORDS = re.compile(r"\b(cp[_ ]?)?hod[_ ]access\b", re.I)


def asks_for_hod_access(access_type, text):
    """True when the user explicitly asked for the Head of Department type (by name, its CP_HOD_ACCESS key or its keywords)."""
    import platform_access
    hod = next((t for t in platform_access.types() if t["is_hod"]), None)
    words = [w.strip().lower() for w in ((hod or {}).get("keywords") or "").split(",") if w.strip()] + [platform_access.hod_type().lower()]
    for value in (str(access_type or ""), str(text or "")):
        low = value.lower()
        if _HOD_ACCESS_WORDS.search(value) or any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in words):
            return True
    return False


def is_access_management(tower, category, subcategory):
    return (
        str(tower or "").strip().lower() == "infosec"
        and str(category or "").strip().lower() == "security service request"
        and str(subcategory or "").strip().lower() == "access management"
    )


def detect_access_type(access_type, text):
    types_by_word = access_types()
    given = str(access_type or "").strip().lower()
    if given in types_by_word:
        return types_by_word[given]
    low = str(text or "").lower()
    for keyword in sorted(types_by_word, key=len, reverse=True):     # "job portal" before "portal"
        if re.search(r"(?<![a-z0-9])" + re.escape(keyword) + r"(?![a-z0-9])", low):
            return types_by_word[keyword]
    return None


def is_hr_department(department):
    d = str(department or "").strip().lower()
    return d in ("hr", "human resources") or d.startswith("hr ") or "human resource" in d


_HOD_TITLE = re.compile(r"\b(head|hod)\b", re.I)
_NOT_HOD_TITLE = re.compile(r"\b(deputy|dy|asst|assistant)\b|well\s*head", re.I)


def is_head_of_department(job_title):
    """True for titles like 'Head - ICT', 'Business Development-Head', 'HOD medicals'.
    Deputies and assistants ('Deputy Head - Civil', 'Dy HOD') and 'Well Head Operator' are not HODs."""
    t = str(job_title or "")
    return bool(_HOD_TITLE.search(t)) and not _NOT_HOD_TITLE.search(t)


def validate_access_dates(start_date, expiration_date, dates_optional=False):
    """Returns an error message, or None if the dates are fine."""
    if dates_optional and not start_date and not expiration_date:
        return None
    if not start_date or not expiration_date:
        return "Both the Start Date and the Expiration Date are required. Ask the user for the missing date(s). Do not guess."
    try:
        start = datetime.strptime(str(start_date).strip(), "%Y-%m-%d").date()
        end = datetime.strptime(str(expiration_date).strip(), "%Y-%m-%d").date()
    except ValueError:
        return "The dates are not valid. Ask the user to give real dates (for example 2026-12-01)."
    today = datetime.now(timezone(timedelta(hours=1))).date()  # Lagos time
    if start < today:
        return "The Start Date cannot be in the past. It can be today or a future date. Ask the user for a new Start Date."
    if end <= today:
        return "The Expiration Date must be in the future (after today). Ask the user for a new Expiration Date."
    if start >= end:
        return "The Start Date must be earlier than the Expiration Date. Ask the user to correct the dates."
    return None

async def get_user_id_by_email(email):
    import urllib.parse
    if not email:
        return None
    clean = email.strip()
    query_param = urllib.parse.quote(f"primary_email:'{clean}'")
    req_res = await freshservice_request("GET", f"requesters?query={query_param}")
    if isinstance(req_res, dict) and req_res.get("requesters"):
        return req_res["requesters"][0].get("id")
    agent_res = await freshservice_request("GET", f"agents?email={urllib.parse.quote(clean)}")
    if isinstance(agent_res, dict) and agent_res.get("agents"):
        return agent_res["agents"][0].get("id")
    return None

# Fields VIRA fills in from the employee record. If Freshservice rejects one, the ticket can go without it.
OPTIONAL_ENRICHMENT_FIELDS = {"employee_id_number", "mobile_no", "requester_department", "impacted_locations"}


def _is_field_validation_error(result):
    return isinstance(result, dict) and result.get("error") == "HTTP 400" and "details" in result


def _drop_rejected_optional_fields(payload, result):
    """Returns (new_payload, dropped_fields). Only optional enrichment fields are ever dropped."""
    try:
        errors = json.loads(result.get("details") or "{}").get("errors") or []
    except (ValueError, AttributeError):
        return payload, []
    rejected = {str(e.get("field") or "").split(".")[-1] for e in errors if isinstance(e, dict)}
    if not rejected or not rejected <= OPTIONAL_ENRICHMENT_FIELDS:
        return payload, []  # a field that matters was rejected: do not paper over it
    new_payload = dict(payload)
    new_payload["custom_fields"] = {k: v for k, v in (payload.get("custom_fields") or {}).items() if k not in rejected}
    return new_payload, sorted(rejected)


# At most this many tickets per conversation session (the session ends after 30 minutes of inactivity or once
# feedback is collected; see app.py). Never shown to the user as a number.
SESSION_TICKET_LIMIT = 10
# Tickets are raised in batches of this size within one message; each batch is shown before the next starts.
TICKET_BATCH_SIZE = 5


def session_ticket_count(user_email):
    sess = bot_storage.get_session(user_email) or {}
    rec = sess.get("session_tickets") or {}
    return rec.get("count", 0) if rec.get("conv_id") == sess.get("current_conversation_id") else 0


def add_session_ticket(user_email):
    sess = bot_storage.get_session(user_email) or {}
    sess["session_tickets"] = {"conv_id": sess.get("current_conversation_id"),
                               "count": session_ticket_count(user_email) + 1}
    bot_storage.save_session(user_email, sess)


def freshservice_choice(value):
    """A tower / category / sub-category as Freshservice stores it. Freshservice keeps '&' as '&amp;'
    (e.g. 'C&amp;F', 'Keyboard &amp; Mouse') and silently drops both category fields when the text does not match."""
    import html as _html
    if not value:
        return value
    return _html.escape(_html.unescape(str(value)).strip(), quote=False)


# Words too common to tell offices apart ("Head Office" is not "Abuja Jabi Office").
GENERIC_PLACE_WORDS = {"office", "offices", "base", "site", "sites", "head", "house", "station", "flow", "the", "main", "branch"}


def _find_office(tree: dict, text: str) -> tuple:
    """(country, office) of Freshservice's Current Location list for what someone wrote. office "" = the country has no
    offices listed, None = which office of the country is not clear. (None, None) = not found."""
    low = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if not low:
        return None, None
    matched = match_location(low)
    words = lambda t: set(re.findall(r"\w+", str(t).lower())) - GENERIC_PLACE_WORDS
    if matched and low != "vi" and not words(low) & words(matched):
        matched = None
    for name in (low, str(map_official_to_dropdown_office(matched) or "").lower()):
        for country, offices in tree.items():
            office = next((o for o in offices if o.lower() == name), None)
            if office:
                return country, office
            if country.lower() == name:
                return country, "" if not offices else next(iter(offices)) if len(offices) == 1 else None
    return None, None


async def access_location(email: str, me: str, location: str, building: str, emp_details: dict = None) -> tuple:
    """The "Current Location" of an access request: ({"country", "office", "building"}, error).

    What was given, else the office saved from the person's earlier tickets, else the one in the staff directory. When
    none is known, or the office needs a building, the error says what to ask: an access ticket is never raised without
    its location. Used by create_ticket and by the Access Request page."""
    from accounts import get_freshservice_locations
    tree = await get_freshservice_locations()
    saved = bot_storage.get_session(email) or {}
    own = str(email or "").strip().lower() == str(me or "").strip().lower()
    who, is_ = ("you", "you are") if own else (email, f"{email} is")
    given = str(location or "").strip()
    if not tree:                                          # Freshservice's list can't be read now: use what is known
        office = given or saved.get("office") or (emp_details or {}).get("office_location")
        if not office:
            return None, f"The current location is needed: which office {is_} in. Ask the user for the office, and the building if it is Lagos or SPFL."
        office = map_official_to_dropdown_office(match_location(office) or office)
        return {"country": get_country_for_location(office), "office": office, "building": str(building or saved.get("building") or "").strip()}, ""
    saved_country, saved_office = _find_office(tree, saved.get("office"))
    country = office = None
    if given:
        country, office = _find_office(tree, given)
        if country and office is None:
            return None, f"{country} has several offices, and the one {is_} in is needed. Ask the user to choose: {', '.join(list(tree[country])[:12])}."
        if not country:
            return None, f"'{given[:60]}' is not in the list of offices. Ask the user which office {is_} in."
    elif saved_office is not None:
        country, office = saved_country, saved_office
    else:
        country, office = _find_office(tree, (emp_details or {}).get("office_location"))
    if not country or office is None:
        return None, f"The current location is needed: which office {is_} in. Ask the user for the office, and the building if it is Lagos or SPFL."
    buildings = tree[country].get(office) or []
    if not buildings:
        return {"country": country, "office": office, "building": ""}, ""
    wanted = str(building or "").strip() or (str(saved.get("building") or "").strip() if office == saved_office else "")
    exact = canonical_building(wanted, office)[1] or wanted
    found = next((b for b in buildings if b.lower() == exact.lower()), None)
    if found:
        return {"country": country, "office": office, "building": found}, ""
    choices = f" Ask the user to choose: {', '.join(buildings)}." if len(buildings) <= 10 else " Ask the user for the building's number or name."
    return None, (f"'{wanted[:40]}' is not in the list of buildings of {office}." if wanted else f"Which building of {office} {is_} in is also needed.") + choices


async def handle_create_ticket(turn, tool_call):
    import urllib.parse
    tool_result = {}
    turn.create_ticket_count += 1
    if turn.current_user_email and session_ticket_count(turn.current_user_email) >= SESSION_TICKET_LIMIT:
        return {
            "error": "No more tickets can be raised in this conversation.",
            "instruction": "Tell the user which of their requests were NOT raised, and that they can send those again "
                           "in a new conversation later. Do not mention any number or limit.",
        }
    subject = tool_call.get("subject")
    description = tool_call.get("description")
    email = tool_call.get("email")
    location = tool_call.get("location")
    building = tool_call.get("building")

    if building and (not location or location.strip() == ""):
        resolved_office = resolve_office_from_building(building)
        if resolved_office:
            location = resolved_office

    ticket_type = tool_call.get("ticket_type") or "Incident"
    tower = freshservice_choice(tool_call.get("tower"))
    towercategory = freshservice_choice(tool_call.get("towercategory"))
    towersubcategory = freshservice_choice(tool_call.get("towersubcategory"))
    if (not email or email.strip() == "") and turn.current_user_email:
        email = turn.current_user_email
    elif email and "@" not in email:
        # A name was given: never guess between people who share it.
        people = await find_people_by_name(email)
        if people is None:
            return {"error": f"I could not look up '{email}' in the company directory right now.",
                    "instruction": "Ask the user for the person's email address, then call create_ticket again with it."}
        if not people:
            return {"error": f"No one named '{email}' was found in the company directory.",
                    "instruction": "Ask the user to check the name or give the person's email address. Do NOT raise the "
                                   "ticket for the current user instead."}
        if len(people) > 1:
            return {
                "status": "MultipleMatches",
                "message": f"{len(people)} people match '{email}', so the ticket was NOT raised yet.",
                "matches": people,
                "instruction": "List these people to the user with their job title, department, office and email, and ask "
                               "which one the ticket is for. Once they choose, call create_ticket again with that person's "
                               "exact email in 'email' and the same other details. Never pick one yourself.",
            }
        email = people[0]["email"]
    # If an on-behalf attempt failed earlier in this turn, a retry must not silently switch to "Self".
    failed_beneficiary = getattr(turn, "failed_beneficiary", None)
    if failed_beneficiary and turn.current_user_email and (
            not email or email.lower().strip() == turn.current_user_email.lower().strip()):
        print(f"[Create Ticket] Keeping beneficiary {failed_beneficiary} from the earlier failed attempt")
        email = failed_beneficiary
    powerapp_details = {}
    if subject and description and email:
        if not turn.current_user_email:
            return {"error": "I could not verify who you are, so I cannot raise this ticket. Please sign in to VIRA (in Microsoft Teams or the web app) and try again."}
        raised_by_other = bool(turn.current_user_email) and email.lower().strip() != turn.current_user_email.lower().strip()
        if powerapps_access.is_access_request(tower, towercategory, towersubcategory):
            # Answers from the access card (e.g. Invoice Submission: accountant? account lead?)
            powerapp_details = powerapps_access.form_details(turn, towersubcategory)
            if powerapp_details is None:
                app_name = powerapps_access.display_name(towersubcategory)
                return {"error": f"The {app_name} request must come from the Power App access form, which asks whether the "
                                 f"person is an accountant. Call show_powerapp_access_form with app '{app_name}' now, and "
                                 "raise the ticket after the user submits it."}
            # Fixed format read by the Power Apps access flow; who asked goes in VIRA's ticket note instead.
            description = powerapps_access.access_description(towersubcategory, email, powerapp_details)
        elif raised_by_other:
            description += (
                f"<br><br><b>RAISED ON BEHALF OF ANOTHER USER</b><br>"
                f"Raised by: {turn.current_user_email}<br>"
                f"Access needed for: {email}"
            )

        ignore_duplicate = tool_call.get("ignore_duplicate")
        tool_result = {}
        tool_result = await license_provisioning.license_precheck(tower, towercategory, towersubcategory, description, email) or {}
        emp_details = await fetch_employee_details(email)
        is_hr = is_hr_department(emp_details.get("department_name") if emp_details else "")
        is_hod = is_head_of_department(emp_details.get("job_title") if emp_details else "")
        access_type = None
        access_place = None
        requested_access_type = None
        start_date = tool_call.get("start_date")
        expiration_date = tool_call.get("expiration_date")
        if is_access_management(tower, towercategory, towersubcategory):
            access_type = detect_access_type(tool_call.get("access_request_type"), f"{subject} {description}")
            wants_hod_access = asks_for_hod_access(tool_call.get("access_request_type"), f"{subject} {description}")
            if access_type or wants_hod_access:
                # Its own module in Roles and permissions, so it can be locked to certain roles. Checked for the person
                # raising the request (Teams or web app), not the beneficiary; shows the 403 card when refused.
                import access_module
                denied = await access_module.module_allowed(turn, "platform_access", "create_ticket")
                if denied:
                    return denied
            if wants_hod_access:
                if not is_hod:
                    # Only a Head of Department can be the beneficiary of HOD Access.
                    return {
                        "error": f"HOD Access is only for Heads of Department, and {email} is not a Head of Department.",
                        "instruction": "Tell the user HOD Access can only be raised for a Head of Department, but anyone can "
                                       "raise it on behalf of one: ask for the Head of Department's name or email. Do NOT ask for dates. "
                                       "If they need access for themselves instead, ask which one: " + ", ".join(sorted(set(access_types().values()))) + ".",
                    }
                access_type = access_type or hod_access_type()
        if access_type and is_hod and access_type != hod_access_type():
            # The beneficiary is a Head of Department: any security access request is raised as HOD Access.
            requested_access_type, access_type = access_type, hod_access_type()
            description += (f"<br><br><b>HOD ACCESS</b><br>Access requested: {requested_access_type}<br>"
                            f"Raised as HOD Access because {email} is a Head of Department.")
        if access_type in hr_only_types() and not is_hr:
            # Job Portal can only be raised for someone in the HR department.
            return {
                "error": f"{access_type} access can only be raised for someone in the HR department, "
                         f"and {email} is not in HR.",
                "instruction": f"Tell the user {access_type} access is only for HR staff, so it was not raised. "
                               "Anyone can raise it on behalf of an HR employee: ask for their name or email if that "
                               "is what they meant. Do NOT ask for dates.",
            }
        dates_optional = is_hod or (is_hr and access_type in hr_date_exempt_types())
        if access_type and not tool_result:
            access_error = validate_access_dates(start_date, expiration_date, dates_optional=dates_optional)
            access_place, place_error = await access_location(email, turn.current_user_email, location, building, emp_details)
            if access_error or place_error:                   # both are asked for in one go
                tool_result = {"error": " ".join(x for x in (access_error, place_error) if x)}
            else:
                location, building = access_place["office"] or access_place["country"], access_place["building"]
        if not tool_result and not ignore_duplicate:
            import urllib.parse
            encoded_email = urllib.parse.quote(email.strip())
            query_param = urllib.parse.quote(f"primary_email:'{email.strip()}'")
            req_res = await freshservice_request("GET", f"requesters?query={query_param}")

            user_id = None
            if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                user_id = req_res["requesters"][0].get("id")
            if not user_id:
                agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
                if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                    user_id = agent_res["agents"][0].get("id")

            if user_id:
                path = f"tickets?requester_id={user_id}&workspace_id={FRESHSERVICE_WORKSPACE_ID}"
                user_tickets_res = await freshservice_request("GET", path)
                if isinstance(user_tickets_res, dict) and "tickets" in user_tickets_res:
                    open_tickets = user_tickets_res["tickets"]
                    duplicate_ticket = None
                    for ticket in open_tickets:
                        if ticket.get("status") in [4, 5]:
                            continue
                        t_fields = ticket.get("custom_fields", {})
                        t_category = t_fields.get("towercategory")
                        t_subcategory = t_fields.get("towersubcategory")
                        if access_type and str(t_fields.get("access_request_type") or "").strip().lower() != access_type.lower():
                            continue
                        # HOD Access covers every platform: only the same platform counts as a duplicate.
                        if requested_access_type and requested_access_type.split(" /")[0].lower() not in str(ticket.get("subject") or "").lower():
                            continue
                        if (t_category and towercategory and str(t_category).strip().lower() == str(towercategory).strip().lower() and
                            t_subcategory and towersubcategory and str(t_subcategory).strip().lower() == str(towersubcategory).strip().lower()):
                            duplicate_ticket = ticket
                            break
                    if duplicate_ticket:
                        tool_result = {
                            "status": "DuplicateFound",
                            "existing_ticket_id": duplicate_ticket.get("id"),
                            "existing_ticket_subject": duplicate_ticket.get("subject"),
                            "existing_ticket_status": duplicate_ticket.get("status"),
                            "message": "An open ticket with the same classification already exists."
                        }

        if not tool_result:
            custom_fields = {}
            if emp_details:
                emp_id = emp_details.get("employee_id")
                dept_name = emp_details.get("department_name")
                mobile = emp_details.get("primary_mobile_number")
                if emp_id:
                    custom_fields["employee_id_number"] = emp_id
                if dept_name:
                    custom_fields["requester_department"] = dept_name
                if mobile:
                    try:
                        clean_mobile = re.sub(r"\D", "", str(mobile))
                        if clean_mobile:
                            custom_fields["mobile_no"] = int(clean_mobile)
                    except Exception:
                        pass

            target_loc = None
            if location:
                matched_loc = match_location(location)
                target_loc = matched_loc if matched_loc else location
            elif emp_details and emp_details.get("office_location"):
                matched_loc = match_location(emp_details.get("office_location"))
                if matched_loc:
                    target_loc = matched_loc

            if target_loc:
                country_val = get_country_for_location(target_loc)
                dropdown_office = map_official_to_dropdown_office(target_loc)

                custom_fields["country"] = country_val
                custom_fields["office"] = dropdown_office
                if building:
                    _, exact_building = canonical_building(building, dropdown_office)
                    building = exact_building or str(building).strip()
                    custom_fields["building"] = building

                custom_fields["impacted_locations"] = f"{dropdown_office}, Building {building}" if building else dropdown_office
                if access_place:                              # already exactly as in Freshservice's list
                    custom_fields["country"] = access_place["country"]
                    if access_place["office"]:
                        custom_fields["office"] = access_place["office"]
                    else:
                        custom_fields.pop("office", None)     # a country without offices in the list

                user_session = bot_storage.get_session(email) or {}
                user_session["office"] = target_loc
                if building:
                    user_session["building"] = str(building).strip()
                bot_storage.save_session(email, user_session)

            if tower:
                custom_fields["tower"] = tower
            if towercategory:
                custom_fields["towercategory"] = towercategory
            if towersubcategory:
                custom_fields["towersubcategory"] = towersubcategory
            if access_type:
                custom_fields["access_request_type"] = access_type
                if start_date:
                    custom_fields["start_date"] = start_date
                if expiration_date:
                    custom_fields["expiration_date"] = expiration_date

            payload = {
                "subject": subject,
                "description": description,
                "email": email,
                "priority": 1,
                "status": 2,
                "source": 1002,
                "type": ticket_type,
                "workspace_id": int(FRESHSERVICE_WORKSPACE_ID)
            }
            if custom_fields:
                payload["custom_fields"] = custom_fields
            if raised_by_other:
                payload["email"] = turn.current_user_email
                beneficiary_id = await get_user_id_by_email(email)
                if not beneficiary_id:
                    turn.failed_beneficiary = email
                    return {
                        "error": f"{email} was not found in Freshservice, so the ticket cannot be raised on their behalf.",
                        "instruction": f"Do NOT raise this ticket for the current user instead. Tell the user {email} "
                                       "was not found in Freshservice and ask them to check the name or email.",
                    }
            payload = await lost_stolen.adjust(payload, towersubcategory)
            tool_result = await freshservice_request("POST", "tickets", payload)
            if _is_field_validation_error(tool_result):
                retry_payload, dropped = _drop_rejected_optional_fields(payload, tool_result)
                if dropped:
                    print(f"[Create Ticket] Freshservice rejected {dropped}; retrying without them")
                    tool_result = await freshservice_request("POST", "tickets", retry_payload)
            if raised_by_other and isinstance(tool_result, dict) and "ticket" in tool_result:
                # POST /tickets rejects requested_for_id, but PUT accepts it: set "Requested for" right after creating.
                new_id = tool_result["ticket"]["id"]
                upd = await freshservice_request("PUT", f"tickets/{new_id}", {"requested_for_id": beneficiary_id})
                if isinstance(upd, dict) and (upd.get("ticket") or {}).get("requested_for_id") == beneficiary_id:
                    tool_result = upd
                else:
                    # Never leave it raised as "Self": remove the ticket and report the failure.
                    await freshservice_request("DELETE", f"tickets/{new_id}")
                    tool_result = {"error": "HTTP error", "details": (upd or {}).get("details") if isinstance(upd, dict) else str(upd)}
            if raised_by_other and not (isinstance(tool_result, dict) and "ticket" in tool_result):
                turn.failed_beneficiary = email
                tool_result = {
                    "error": f"Freshservice rejected the ticket raised on behalf of {email}.",
                    "details": tool_result.get("details") if isinstance(tool_result, dict) else str(tool_result),
                    "instruction": f"Do NOT raise this ticket for the current user instead. It must stay for {email}. "
                                   "Tell the user it could not be created and show the details.",
                }
            elif raised_by_other:
                turn.failed_beneficiary = None
            if raised_by_other and isinstance(tool_result, dict) and "ticket" in tool_result:
                await freshservice_request("POST", f"tickets/{tool_result['ticket']['id']}/notes", {
                    "body": f"Ticket raised through VIRA by {turn.current_user_email} on behalf of {email}.",
                    "private": True
                })           
            if isinstance(tool_result, dict) and "ticket" in tool_result:
                add_session_ticket(turn.current_user_email)
                if access_place:
                    tool_result["current_location"] = ", ".join(x for x in (access_place["building"], access_place["office"], access_place["country"]) if x)
                if access_type:
                    # The Access Request page's history (chat, Teams and the page alike).
                    import platform_access
                    activity = getattr(getattr(turn, "context", None), "activity", None)
                    reason = tool_call.get("reason") or tool_call.get("description") or ""
                    await asyncio.to_thread(platform_access.record, tool_result["ticket"], turn.current_user_email, email, access_type,
                                            requested_access_type, start_date, expiration_date, reason,
                                            getattr(activity, "channel_id", "") or "")
                turn.tickets_created_this_turn = getattr(turn, "tickets_created_this_turn", 0) + 1
                turn.card_ticket_data = tool_result["ticket"]
                turn.card_title = "🎫 Ticket Created Successfully!"
                turn.card_color = "Good"
                turn.cards_to_send.append(("ticket", tool_result["ticket"], "🎫 Ticket Created Successfully!", "Good"))
                powerapp_id = powerapps_access.app_id_for(tower, towercategory, towersubcategory)
                if powerapp_details:
                    powerapps_access.clear_form_details(turn)
                if powerapp_id and powerapps_access.needs_approval(towersubcategory, powerapp_details.get("accountant")):
                    # e.g. ITWMS, or Invoice Submission for accountants: Freshservice's HOD approval runs first;
                    # the flow is called when the approval webhook reports 'approved'
                    tool_result["powerapp_access"] = await powerapps_access.awaiting_approval(
                        tool_result["ticket"], towersubcategory, email, turn.current_user_email or "")
                elif powerapp_id:
                    app_name = powerapps_access.display_name(towersubcategory)
                    tool_result["powerapp_access"] = await powerapps_access.request_access(
                        tool_result["ticket"], powerapp_id, app_name, email, turn.current_user_email or "")
    else:
        tool_result = {"error": "Missing subject, description, or email"}
    return tool_result

async def handle_update_ticket(turn, tool_call):
    import urllib.parse
    tool_result = {}
    ticket_id = tool_call.get("ticket_id")
    fields = tool_call.get("fields")
    if ticket_id and fields:
        ticket_res = await freshservice_request("GET", f"tickets/{ticket_id}")
        if isinstance(ticket_res, dict) and "ticket" in ticket_res:
            ticket_obj = ticket_res["ticket"]
            owner_email = await get_requester_email(ticket_obj.get("requester_id"))
            if turn.current_user_email and owner_email and owner_email != turn.current_user_email:
                tool_result = {"error": "Access Denied: You are not authorized to update this ticket. You can only update your own tickets."}
            else:
                tool_result = await freshservice_request("PUT", f"tickets/{ticket_id}", fields)
                if isinstance(tool_result, dict) and "ticket" in tool_result:
                     turn.card_ticket_data = tool_result["ticket"]
                     turn.card_title = "🔄 Ticket Updated/Closed!"
                     turn.card_color = "Warning" if fields.get("status") != 5 else "Good"
                     turn.cards_to_send.append(("ticket", tool_result["ticket"], turn.card_title, turn.card_color))
                     if fields.get("status") == 5:
                         user_id = None
                         if turn.current_user_email:
                             import urllib.parse
                             encoded_email = urllib.parse.quote(turn.current_user_email.strip())
                             agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
                             if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                                 user_id = agent_res["agents"][0].get("id")
                             if not user_id:
                                 req_res = await freshservice_request("GET", f"requesters?email={encoded_email}")
                                 if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                                     user_id = req_res["requesters"][0].get("id")
                         note_payload = {"body": "Closed by the requester", "private": False}
                         if user_id:
                             note_payload["user_id"] = user_id
                         await freshservice_request("POST", f"tickets/{ticket_id}/notes", note_payload)
        else:
            tool_result = ticket_res
    else:
        tool_result = {"error": "Missing ticket_id or fields"}
    return tool_result

async def handle_reply_to_ticket(turn, tool_call):
    import urllib.parse
    tool_result = {}
    ticket_id = tool_call.get("ticket_id")
    body = tool_call.get("body")
    if ticket_id and body:
        ticket_res = await freshservice_request("GET", f"tickets/{ticket_id}")
        if isinstance(ticket_res, dict) and "ticket" in ticket_res:
            ticket_obj = ticket_res["ticket"]
            owner_email = await get_requester_email(ticket_obj.get("requester_id"))
            if turn.current_user_email and owner_email and owner_email != turn.current_user_email:
                tool_result = {"error": "Access Denied: You are not authorized to reply to this ticket. You can only comment on your own tickets."}
            else:
                user_id = None
                if turn.current_user_email:
                    import urllib.parse
                    encoded_email = urllib.parse.quote(turn.current_user_email.strip())
                    agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
                    if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                        user_id = agent_res["agents"][0].get("id")
                    if not user_id:
                        req_res = await freshservice_request("GET", f"requesters?email={encoded_email}")
                        if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                            user_id = req_res["requesters"][0].get("id")
                payload = {"body": body, "private": False}
                if user_id:
                    payload["user_id"] = user_id
                tool_result = await freshservice_request("POST", f"tickets/{ticket_id}/notes", payload)
        else:
            tool_result = ticket_res
    else:
        tool_result = {"error": "Missing ticket_id or body"}
    return tool_result

async def handle_ask_asset_request_type(turn, tool_call):
    tool_result = {}
    asset_name = tool_call.get("asset_name")
    asset_tag = tool_call.get("asset_tag")
    asset_category = tool_call.get("asset_category") or "asset"
    if asset_name and asset_tag:
        confirm_card = {
            "type": "AdaptiveCard",
            "version": "1.3",
            "body": [
                {
                    "type": "TextBlock",
                    "text": f"💻 Your Assigned {asset_category.upper()}",
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": "Accent"
                },
                {
                    "type": "TextBlock",
                    "text": f"You currently have the following {asset_category} assigned to you:",
                    "wrap": True
                },
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": "Asset Name", "value": str(asset_name)},
                        {"title": "Asset Tag", "value": str(asset_tag)}
                    ]
                },
                {
                    "type": "TextBlock",
                    "text": "Please confirm what type of request you would like to submit:",
                    "wrap": True,
                    "spacing": "Medium"
                }
            ],
            "actions": [
                {
                    "type": "Action.Submit",
                    "title": f"Repair this {asset_category}",
                    "data": {
                        "action": "asset_request_type",
                        "choice": f"Repair for my existing {asset_category}",
                        "asset_info": f"{asset_name} ({asset_tag})"
                    }
                },
                {
                    "type": "Action.Submit",
                    "title": f"Replace this {asset_category}",
                    "data": {
                        "action": "asset_request_type",
                        "choice": f"Replacement of my existing {asset_category}",
                        "asset_info": f"{asset_name} ({asset_tag})"
                    }
                },
                {
                    "type": "Action.Submit",
                    "title": f"Additional {asset_category} request",
                    "data": {
                        "action": "asset_request_type",
                        "choice": f"Additional {asset_category} request",
                        "asset_info": f"{asset_name} ({asset_tag})"
                    }
                }
            ],
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
        }
        turn.cards_to_send.append(("custom_adaptive_card", confirm_card))
        tool_result = {"status": "Success", "message": "Displayed request type selection card to user."}
    else:
        tool_result = {"error": "Missing asset_name or asset_tag"}
    return tool_result
