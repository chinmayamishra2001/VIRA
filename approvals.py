import asyncio
import os
from microsoft_agents.activity import Activity, ActivityTypes, Attachment, ChannelAccount, ConversationAccount, ConversationReference
from microsoft_agents.hosting.core import TurnContext
from bot import AGENT_APP
from config import DOMAIN, bot_storage
from employees import fetch_employee_details
from clients import freshservice_request
from clients import get_graph_token
from employees import get_current_user_email
from executive_protection import MESSAGE as PROTECTED_MESSAGE, is_protected
from mail_calendar import _email_body_cache
from mail_calendar import get_user_timezone
from notifications import send_proactive_notification
from tickets import get_requester_email
import aiohttp
import json
import re


_approval_locks = {}

async def send_proactive_approval_card(email: str, ticket_id: str, subject: str, approval_id: str, requester: str = None):
    email = email.lower().strip()
    lock_key = f"approval_notified_{approval_id}"
    
    lock = _approval_locks.setdefault(approval_id, asyncio.Lock())
    async with lock:
        try:
            from microsoft_agents.hosting.core import StoreItem
            class SimpleStoreItem(StoreItem):
                def __init__(self, data=None):
                    self.data = data or {}
                def store_item_to_json(self):
                    return self.data
                @classmethod
                def from_json_to_store_item(cls, json_data):
                    return cls(json_data)
            existing = await bot_storage.read([lock_key], target_cls=SimpleStoreItem)
            if existing and lock_key in existing:
                print(f"[send_proactive_approval_card] Duplicate approval notification blocked for ID: {approval_id}")
                return True
            if approval_id and ticket_id:
                map_key = f"approval_ticket_map_{approval_id}"
                await bot_storage.write({map_key: SimpleStoreItem({"ticket_id": str(ticket_id)})})
        except Exception as ex:
            print(f"[send_proactive_approval_card] Error checking storage lock or saving mapping: {ex}")

        requester_email = None
        ticket_description = ""
        try:
            from base64 import b64encode
            import aiohttp
            api_key = os.getenv("FRESHSERVICE_API_KEY")
            domain = os.getenv("FRESHSERVICE_DOMAIN")
            if api_key and domain:
                clean_tid = "".join(filter(str.isdigit, str(ticket_id)))
                fs_headers = {
                    "Authorization": "Basic " + b64encode(f"{api_key}:X".encode()).decode(),
                    "Content-Type": "application/json"
                }
                url = f"https://{domain}/api/v2/tickets/{clean_tid}?include=requester"
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers=fs_headers) as fs_resp:
                        if fs_resp.status == 200:
                            t_data = await fs_resp.json()
                            req_obj = t_data.get("ticket", {}).get("requester", {})
                            requester_email = req_obj.get("email") or req_obj.get("primary_email")
                            requester_name = req_obj.get("first_name", "") + " " + req_obj.get("last_name", "")
                            requester_name = requester_name.strip() or req_obj.get("name")
                            if requester_name:
                                requester = requester_name
                            ticket_description = t_data.get("ticket", {}).get("description_text") or t_data.get("ticket", {}).get("description") or ""
        except Exception as ex:
            print(f"[send_proactive_approval_card] Error resolving requester details: {ex}")

        user_data = bot_storage.get_session(email)
        if not user_data or "reference" not in user_data:
            return False
            
        ref_dict = user_data["reference"]
        
        user_acc = ChannelAccount(
            id=ref_dict["user"]["id"],
            name=ref_dict["user"]["name"],
            aad_object_id=ref_dict["user"]["aad_object_id"],
            role=ref_dict["user"]["role"]
        )
        agent_acc = ChannelAccount(
            id=ref_dict["agent"]["id"],
            name=ref_dict["agent"]["name"],
            aad_object_id=ref_dict["agent"]["aad_object_id"],
            role=ref_dict["agent"]["role"]
        )
        conv_acc = ConversationAccount(
            id=ref_dict["conversation"]["id"],
            name=ref_dict["conversation"]["name"],
            is_group=ref_dict["conversation"]["is_group"]
        )
        
        reference = ConversationReference(
            activity_id=ref_dict["activity_id"],
            channel_id=ref_dict.get("channel_id", "msteams"),
            user=user_acc,
            agent=agent_acc,
            conversation=conv_acc,
            locale=ref_dict["locale"],
            service_url=ref_dict["service_url"]
        )
        
        facts_list = [
            {"title": "Subject", "value": subject}
        ]
        if requester:
            facts_list.append({"title": "Requester", "value": requester})
            
        query_val = requester_email or requester
        if query_val:
            try:
                req_details = await fetch_employee_details(query_val)
                if req_details:
                    job = req_details.get("job_title")
                    loc = req_details.get("office_location")
                    if job:
                        facts_list.append({"title": "Job Title", "value": job})
                    if loc:
                        facts_list.append({"title": "Location", "value": loc})
            except Exception as e:
                print(f"[Approval Card Resolver Error] {str(e)}")
            
        card_payload = {
            "type": "AdaptiveCard",
            "version": "1.3",
            "body": [
                {
                    "type": "TextBlock",
                    "text": "🛡️ VIRA Ticket Approval Request",
                    "weight": "Bolder",
                    "size": "Medium",
                    "color": "Warning"
                },
                {
                    "type": "TextBlock",
                    "text": f"Ticket [#{ticket_id}](https://{domain}/helpdesk/tickets/{clean_tid}) requires your approval.",
                    "weight": "Bolder",
                    "wrap": True
                },
                {
                    "type": "FactSet",
                    "spacing": "Medium",
                    "facts": facts_list
                },
                {
                    "type": "Input.Text",
                    "id": "approver_remarks",
                    "placeholder": "Add remarks or reason (optional for approvals, mandatory for rejections)...",
                    "isMultiline": True,
                    "spacing": "Medium"
                },
                {
                    "type": "ActionSet",
                    "spacing": "Medium",
                    "actions": [
                        {
                            "type": "Action.Submit",
                            "title": "Approve",
                            "style": "positive",
                            "data": {
                                "action": "approve",
                                "ticket_id": ticket_id,
                                "approval_id": approval_id
                            }
                        },
                        {
                            "type": "Action.Submit",
                            "title": "Reject",
                            "style": "destructive",
                            "data": {
                                "action": "reject",
                                "ticket_id": ticket_id,
                                "approval_id": approval_id
                            }
                        }
                    ]
                }
            ],
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
        }
        
        if ticket_description:
            import re
            import html
            desc_clean = re.sub(r'<br\s*/?>', '\n', str(ticket_description))
            desc_clean = re.sub(r'</div\s*>', '\n', desc_clean)
            desc_clean = re.sub(r'<div[^>]*>', '', desc_clean)
            desc_clean = re.sub(r'<[^>]+>', '', desc_clean)
            desc_clean = html.unescape(desc_clean)
            desc_clean = "\n".join([line.strip() for line in desc_clean.split("\n") if line.strip()])
            
            if desc_clean.strip():
                card_payload["body"].insert(3, {
                    "type": "Container",
                    "spacing": "Medium",
                    "items": [
                        {
                            "type": "TextBlock",
                            "text": "Description:",
                            "weight": "Bolder",
                            "spacing": "Small"
                        },
                        {
                            "type": "TextBlock",
                            "text": desc_clean.strip(),
                            "wrap": True
                        }
                    ]
                })
        
        card_attachment = Attachment(
            content_type="application/vnd.microsoft.card.adaptive",
            content=card_payload
        )
        continuation_activity = Activity(
            type=ActivityTypes.message,
            text="You have a new pending ticket approval.",
            attachments=[card_attachment]
        )
        TurnContext.apply_conversation_reference(continuation_activity, reference)
        
        app_id = os.getenv("MICROSOFT_APP_ID") or ""
        
        async def callback(turn_context: TurnContext):
            await turn_context.send_activity(continuation_activity)
            
        try:
            await AGENT_APP.adapter.continue_conversation(
                agent_app_id=app_id,
                continuation_activity=continuation_activity,
                callback=callback
            )
            try:
                await bot_storage.write({lock_key: SimpleStoreItem({"notified": True})})
                print(f"[send_proactive_approval_card] Saved notification lock for ID: {approval_id}")
            except Exception as lock_ex:
                print(f"[send_proactive_approval_card] Error saving storage lock: {lock_ex}")
            return True
        except Exception as e:
            print(f"[Proactive Approval Card Error] Failed for {email}: {e}")
            return False

async def send_approvals_list_card(context: TurnContext, approvals_list: list, current_user_email: str):
    display_approvals = approvals_list[:10]
    body_elements = [
        {
            "type": "TextBlock",
            "text": "🛡️ Ticket Approvals",
            "weight": "Bolder",
            "size": "Medium",
            "color": "Accent"
        }
    ]
    if not display_approvals:
        body_elements.append({
            "type": "TextBlock",
            "text": "No pending approval requests found.",
            "italic": True
        })
    else:
        for app_item in display_approvals:
            app_id = app_item.get("id")
            ticket_id = app_item.get("ticket_id")
            approver_obj = app_item.get("approver", {}) or {}
            approver_name = approver_obj.get("name") or "Unknown"
            approver_email = approver_obj.get("email") or "Unknown"
            
            app_status = app_item.get("approval_status")
            if isinstance(app_status, dict):
                status_id = app_status.get("id")
                status_name = app_status.get("name", "Unknown")
            else:
                status_id = app_status
                status_names = {0: "Requested", 1: "Approved", 2: "Rejected", 3: "Cancelled"}
                status_name = status_names.get(status_id, "Unknown")
                
            remarks = app_item.get("remarks") or "No remarks"
            facts = []
            if app_item.get("ticket_subject"):
                facts.append({"title": "Ticket ID", "value": f"[#{ticket_id}](https://{DOMAIN}/helpdesk/tickets/{ticket_id})"})
                facts.append({"title": "Subject", "value": app_item.get("ticket_subject")})
                
                req_val = app_item.get("requester_name", "Unknown")
                if app_item.get("requester_email") and app_item.get("requester_email") != "Unknown":
                    req_val += f" ({app_item.get('requester_email')})"
                facts.append({"title": "Requester", "value": req_val})
                facts.append({"title": "Job Title", "value": app_item.get("requester_job_title", "Unknown")})
                facts.append({"title": "Location", "value": app_item.get("requester_location", "Unknown")})
            else:
                facts.append({"title": "Approver", "value": f"{approver_name} ({approver_email})"})
                
            facts.append({"title": "Status", "value": status_name})
            
            is_pending = (status_id == 0 or str(status_name).lower() in ["requested", "pending"])
            if remarks and remarks != "No remarks" and not is_pending:
                facts.append({"title": "Remarks", "value": remarks})
            
            title_text = f"Approval Request #{app_id}" if app_item.get("ticket_subject") else f"Approval Request #{app_id} (Ticket #{ticket_id})"
            app_container = {
                "type": "Container",
                "separator": True,
                "spacing": "Medium",
                "items": [
                    {
                        "type": "TextBlock",
                        "text": title_text,
                        "weight": "Bolder"
                    },
                    {
                        "type": "FactSet",
                        "spacing": "Small",
                        "facts": facts
                    }
                ]
            }
            
            desc = app_item.get("ticket_description")
            if desc:
                import re
                import html
                clean_desc = re.sub(r'<[^>]+>', '', desc)
                clean_desc = html.unescape(clean_desc).strip()
                clean_desc = " ".join(clean_desc.split())
                if len(clean_desc) > 300:
                    clean_desc = clean_desc[:300] + "..."
                if clean_desc:
                    app_container["items"].append({
                        "type": "TextBlock",
                        "text": f"**Description:** {clean_desc}",
                        "wrap": True,
                        "spacing": "Small",
                        "size": "Small"
                    })
            
            is_pending = (status_id == 0 or str(status_name).lower() in ["requested", "pending"])
            is_current_user_approver = (
                current_user_email and 
                approver_email.lower().strip() == current_user_email.lower().strip()
            )
            if is_pending and is_current_user_approver:
                app_container["items"].append({
                    "type": "Input.Text",
                    "id": "approver_remarks",
                    "placeholder": "Enter remarks/comments here (mandatory for rejections)...",
                    "isMultiline": True,
                    "spacing": "Medium"
                })
                app_container["items"].append({
                    "type": "ActionSet",
                    "actions": [
                        {
                            "type": "Action.Submit",
                            "title": "Approve",
                            "style": "positive",
                            "data": {
                                "action": "approve",
                                "ticket_id": ticket_id,
                                "approval_id": app_id
                            }
                        },
                        {
                            "type": "Action.Submit",
                            "title": "Reject",
                            "style": "destructive",
                            "data": {
                                "action": "reject",
                                "ticket_id": ticket_id,
                                "approval_id": app_id
                            }
                        }
                    ]
                })
            body_elements.append(app_container)
            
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


# "My Approval": the user first picks where the approval is waiting, then the normal AI flow runs the right tool.
MY_APPROVAL_PHRASES = {"my approval", "my approvals", "approval", "approvals"}
_APPROVAL_SOURCE_PROMPTS = {
    "outlook": "Show the emails in my Outlook mailbox that are waiting for my approval",
    "freshservice": "Show my pending approvals in Freshservice",
}
_APPROVAL_SOURCE_NAMES = {"outlook": "Outlook", "freshservice": "Freshservice"}
_APPROVAL_RANGES = [(1, "1 day"), (2, "2 days"), (5, "5 days"), (7, "1 week")]


async def send_approval_range_card(context, source: str):
    import datetime
    today = datetime.date.today().isoformat()
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).isoformat()
    card = {
        "type": "AdaptiveCard", "version": "1.3",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [
            {"type": "TextBlock", "text": f"\U0001F4C5 {_APPROVAL_SOURCE_NAMES[source]} approvals",
             "weight": "Bolder", "size": "Medium", "color": "Accent"},
            {"type": "TextBlock", "wrap": True, "text": "Which period should I check?"},
        ],
        "actions": [{"type": "Action.Submit", "title": label,
                     "data": {"action": "approval_range", "source": source, "days": days}}
                    for days, label in _APPROVAL_RANGES] + [{
            "type": "Action.ShowCard", "title": "Custom",
            "card": {
                "type": "AdaptiveCard",
                "body": [
                    {"type": "TextBlock", "text": "From", "weight": "Bolder"},
                    {"type": "Input.Date", "id": "start_date", "value": week_ago, "max": today,
                     "isRequired": True, "errorMessage": "Choose a start date."},
                    {"type": "TextBlock", "text": "To", "weight": "Bolder"},
                    {"type": "Input.Date", "id": "end_date", "value": today, "max": today},
                ],
                "actions": [{"type": "Action.Submit", "title": "Check approvals", "style": "positive",
                             "data": {"action": "approval_range", "source": source, "custom": True}}],
            },
        }],
    }
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)]))


def is_my_approval_request(text) -> bool:
    return str(text or "").strip().lower().rstrip("!.?,") in MY_APPROVAL_PHRASES


async def send_approval_source_card(context):
    card = {
        "type": "AdaptiveCard", "version": "1.3",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [
            {"type": "TextBlock", "text": "\U0001F4DD My Approval", "weight": "Bolder", "size": "Medium", "color": "Accent"},
            {"type": "TextBlock", "wrap": True, "text": "Where is the approval waiting for you?"},
        ],
        "actions": [
            {"type": "Action.Submit", "title": "\U0001F4E7 Outlook (email)",
             "data": {"action": "approval_source", "source": "outlook"}},
            {"type": "Action.Submit", "title": "\U0001F3AB Freshservice (tickets)",
             "data": {"action": "approval_source", "source": "freshservice"}},
        ],
    }
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[
        Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)]))


async def reply_to_approval_email(approver_email: str, ticket_id, action: str, remarks: str = "") -> dict:
    """Approve or reject a Freshservice approval the way the approver would by email: find Freshservice's approval
    email in the approver's mailbox and reply to it from that mailbox with the approval token ([[TID]]) it carries.
    Freshservice's API cannot approve or reject (it only cancels), so this is how VIRA answers for the approver.
    Returns {"ok": True} or {"error": text}."""
    clean_ticket_id = "".join(filter(str.isdigit, str(ticket_id)))
    remarks = remarks or ""
    token = await get_graph_token()
    if not token:
        return {"error": "I could not reach Microsoft 365 to answer the approval email. Please try again."}
    search_query = f'"{clean_ticket_id}"'
    print(f"[Approval Flow] Searching mailbox of {approver_email} for query {search_query}")

    headers = {
        "Authorization": f"Bearer {token}",
        "ConsistencyLevel": "eventual",
        "Content-Type": "application/json"
    }
    url_search = f"https://graph.microsoft.com/v1.0/users/{approver_email}/mailFolders/inbox/messages"
    headers_direct = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    print(f"[Approval Flow] Scanning top 20 recent messages for ticket {clean_ticket_id}...")
    email_body = None
    original_subject = ""
    target_recipient_email = None
    try:
        params_recent = {
            "$orderby": "receivedDateTime desc",
            "$top": "20",
            "$select": "id,subject,body,from,replyTo"
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(url_search, headers=headers_direct, params=params_recent, timeout=15) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    messages = data.get("value", [])
                    print(f"[Approval Flow] Scanned {len(messages)} recent messages.")
                    for msg in messages:
                        subject = msg.get("subject", "") or ""
                        if clean_ticket_id in subject:
                            from_obj = msg.get("from", {}) or {}
                            email_address_obj = from_obj.get("emailAddress", {}) or {}
                            from_addr = email_address_obj.get("address")

                            if from_addr and from_addr.lower().strip() == approver_email.lower().strip():
                                continue

                            email_body = msg.get("body", {}).get("content", "")
                            original_subject = subject
                            target_recipient_email = from_addr

                            reply_to_list = msg.get("replyTo", [])
                            if reply_to_list:
                                reply_to_addr = reply_to_list[0].get("emailAddress", {}).get("address")
                                if reply_to_addr and reply_to_addr.lower().strip() != approver_email.lower().strip():
                                    target_recipient_email = reply_to_addr

                            print("[Approval Flow] Found the ticket in recent messages")
                            break
    except Exception as e_recent:
        print(f"[Approval Flow] Recent scan exception: {e_recent}")

    if not email_body:
        print(f"[Approval Flow] Ticket not found in recent scan. Falling back to search query for {search_query}...")
        headers_search = {
            "Authorization": f"Bearer {token}",
            "ConsistencyLevel": "eventual",
            "Content-Type": "application/json"
        }
        params_search = {
            "$search": search_query,
            "$top": "10",
            "$select": "id,subject,body,from,replyTo"
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url_search, headers=headers_search, params=params_search, timeout=15) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        messages = data.get("value", [])
                        print(f"[Approval Flow] Search query found {len(messages)} messages.")
                        for msg in messages:
                            subject = msg.get("subject", "") or ""
                            if clean_ticket_id in subject:
                                from_obj = msg.get("from", {}) or {}
                                email_address_obj = from_obj.get("emailAddress", {}) or {}
                                from_addr = email_address_obj.get("address")

                                if from_addr and from_addr.lower().strip() == approver_email.lower().strip():
                                    continue

                                email_body = msg.get("body", {}).get("content", "")
                                original_subject = subject
                                target_recipient_email = from_addr

                                reply_to_list = msg.get("replyTo", [])
                                if reply_to_list:
                                    reply_to_addr = reply_to_list[0].get("emailAddress", {}).get("address")
                                    if reply_to_addr and reply_to_addr.lower().strip() != approver_email.lower().strip():
                                        target_recipient_email = reply_to_addr

                                print("[Approval Flow Search] Matched a message")
                                break
        except Exception as e_search:
            print(f"[Approval Flow] Search exception: {e_search}")

    if not email_body:
        try:
            params_filter = {
                "$filter": f"contains(subject, '{clean_ticket_id}')",
                "$top": "10",
                "$select": "id,subject,body,from,replyTo"
            }
            async with aiohttp.ClientSession() as session:
                async with session.get(url_search, headers=headers_direct, params=params_filter, timeout=15) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        messages = data.get("value", [])
                        for msg in messages:
                            from_obj = msg.get("from", {}) or {}
                            email_address_obj = from_obj.get("emailAddress", {}) or {}
                            from_addr = email_address_obj.get("address")

                            if from_addr and from_addr.lower().strip() == approver_email.lower().strip():
                                continue

                            email_body = msg.get("body", {}).get("content", "")
                            original_subject = msg.get("subject", "") or ""
                            target_recipient_email = from_addr

                            reply_to_list = msg.get("replyTo", [])
                            if reply_to_list:
                                reply_to_addr = reply_to_list[0].get("emailAddress", {}).get("address")
                                if reply_to_addr and reply_to_addr.lower().strip() != approver_email.lower().strip():
                                    target_recipient_email = reply_to_addr

                            print("[Approval Flow Backup] Matched a message by subject filter")
                            break
        except Exception as e_filter:
            print(f"[Approval Flow Backup] Filter exception: {e_filter}")

    if not email_body:
        return {"error": f"I could not find the Freshservice approval email for ticket #{clean_ticket_id} in your mailbox."}

    if email_body:
        emails_in_body = re.findall(r'Email:\s*([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})', email_body, re.IGNORECASE)
        for e_match in emails_in_body:
            clean_match = e_match.strip().lower()
            if clean_match != approver_email.lower().strip():
                target_recipient_email = e_match.strip()
                break

    import urllib.parse
    import base64

    decoded_body = urllib.parse.unquote(email_body)

    tokens = re.findall(r'\[\[TID\]\]:([^\s<:]+):\[\[TID\]\]', decoded_body)
    if not tokens:
        return {"error": "I found the approval email, but the approval link inside it is missing, so I could not answer it."}

    tid_token = None
    target_action_id = 1 if action == "approve" else 2

    for t in tokens:
        try:
            parts = t.split('.')
            if len(parts) >= 2:
                payload_b64 = parts[1]
                payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
                payload_bytes = base64.b64decode(payload_b64)
                payload_str = payload_bytes.decode('utf-8', errors='ignore')
                payload_data = json.loads(payload_str)
                if isinstance(payload_data, list) and len(payload_data) >= 2:
                    if int(payload_data[1]) == target_action_id:
                        tid_token = t
                        break
        except Exception as e_tok:
            print(f"[Token Parse Warn] {e_tok}")

    if not tid_token:
        tid_token = tokens[0]

    print(f"[Approval Flow] Extracted TID Token: {tid_token[:40]}...")

    if action == "reject":
        body_content = (
            f"{remarks.strip()}\n"
            f"***---Approver remarks are mandatory for rejections. Add remarks above this line and click send to reject---***\n\n"
            f"***---Do not edit any prefilled mail content---***\n\n"
            f"[[TID]]:{tid_token}:[[TID]]"
        )
    else:
        body_content = (
            f"{remarks.strip()}\n"
            f"***---Add remarks above this line and click send to approve---***\n\n"
            f"***---Do not edit any prefilled mail content---***\n\n"
            f"[[TID]]:{tid_token}:[[TID]]"
        )

    send_url = f"https://graph.microsoft.com/v1.0/users/{approver_email}/sendMail"
    send_payload = {
        "message": {
            "subject": original_subject or f"SR-{clean_ticket_id} - Approval Request",
            "body": {
                "contentType": "Text",
                "content": body_content
            },
            "toRecipients": [
                {
                    "emailAddress": {
                        "address": target_recipient_email or "GlobalSupport@energy-mgt.com"
                    }
                }
            ]
        },
        "saveToSentItems": "true"
    }

    print(f"[Approval Flow] Replying to Freshservice support via Graph sendMail from {approver_email}...")
    email_sent = False
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(send_url, headers=headers_direct, json=send_payload, timeout=15) as resp:
                print(f"[Approval Flow] sendMail Response Status: {resp.status}")
                if resp.status in [200, 202]:
                    email_sent = True
                else:
                    err_details = await resp.text()
                    print(f"[Approval Flow] sendMail Error Details: {err_details}")
    except Exception as e_send:
        print(f"[Approval Flow] sendMail Exception: {e_send}")
    if not email_sent:
        return {"error": "I could not send the approval reply from your mailbox. Please try again."}
    return {"ok": True}


async def handle_approval_button(turn):
    import urllib.parse
    import base64
    import datetime
    if isinstance(turn.value_payload, dict):
        if turn.value_payload.get("action") == "approval_source":
            source = turn.value_payload.get("source")
            if source not in _APPROVAL_SOURCE_PROMPTS:
                return False
            await send_approval_range_card(turn.context, source)
            return True
        if turn.value_payload.get("action") == "approval_range":
            # Turn the choice into a plain request and let the normal AI flow (and its permission checks) handle it.
            import datetime
            source = turn.value_payload.get("source")
            prompt = _APPROVAL_SOURCE_PROMPTS.get(source)
            if not prompt:
                return False
            if turn.value_payload.get("custom"):
                def as_date(v):
                    try:
                        return datetime.date.fromisoformat(str(v or "").strip()[:10])
                    except ValueError:
                        return None
                start, end = as_date(turn.value_payload.get("start_date")), as_date(turn.value_payload.get("end_date"))
                end = end or datetime.date.today()
                if not start:
                    await turn.context.send_activity("❌ Please choose a start date for the custom range.")
                    return True
                if start > end:
                    start, end = end, start
                prompt += f" from {start.isoformat()} to {end.isoformat()} (start_date {start.isoformat()}, end_date {end.isoformat()})"
            else:
                try:
                    days = max(1, min(int(turn.value_payload.get("days")), 90))
                except (TypeError, ValueError):
                    days = 7
                prompt += f" for the last {days} day{'s' if days != 1 else ''} (days {days})"
            turn.context.activity.text = prompt
            turn.value_payload = None
            return False
        if turn.value_payload.get("action") == "email_open":       # a row of the inbox card
            from mail_calendar import handle_inbox_open
            return await handle_inbox_open(turn)
        if turn.value_payload.get("action") == "mail_approval":
            import access_module                       # the same permission as listing approval mails
            if not await access_module.allowed_in_turn(turn.context, "approvals", "mail approval button"):
                return True
            from mail_calendar import handle_mail_approval_action
            return await handle_mail_approval_action(turn)
        if turn.value_payload.get("action") in ["approve", "reject"]:
            action = turn.value_payload.get("action")
            ticket_id = turn.value_payload.get("ticket_id")
            approval_id = turn.value_payload.get("approval_id")
            remarks = turn.value_payload.get("approver_remarks") or ""

            if action == "reject" and not remarks.strip():
                await turn.context.send_activity("❌ Approver remarks are mandatory for rejections. Please add remarks before submitting.")
                return True

            if ticket_id and approval_id:
                clean_ticket_id = "".join(filter(str.isdigit, str(ticket_id)))
                clean_approval_id = "".join(filter(str.isdigit, str(approval_id)))

                aad_object_id = None
                approver_name = "User"
                from_property = getattr(turn.context.activity, "from_property", None)
                if from_property:
                    aad_object_id = getattr(from_property, "aad_object_id", None)
                    approver_email = getattr(from_property, "email", None)
                    approver_name = getattr(from_property, "name", "User")
                else:
                    approver_email = None

                print(f"[Approval Flow] Starting token-based flow: action={action}, ticket={clean_ticket_id}, aad_object_id={aad_object_id}, approver_email={approver_email}")

                token = await get_graph_token()
                if not token:
                    await turn.context.send_activity("❌ Failed to obtain Microsoft Graph token to process approval.")
                    return True

                if aad_object_id and not approver_email:
                    try:
                        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
                        url = f"https://graph.microsoft.com/v1.0/users/{aad_object_id}"
                        async with aiohttp.ClientSession() as session:
                            async with session.get(url, headers=headers, timeout=10) as resp:
                                if resp.status == 200:
                                    data = await resp.json()
                                    approver_email = data.get("mail") or data.get("userPrincipalName")
                    except Exception as e_email:
                        print(f"[Approval Flow] Email resolution exception: {e_email}")

                if not approver_email:
                    await turn.context.send_activity("❌ Could not resolve your email address from Microsoft Teams.")
                    return True

                sent = await reply_to_approval_email(approver_email, clean_ticket_id, action, remarks)
                if sent.get("error"):
                    await turn.context.send_activity("❌ " + sent["error"])
                    return True
                email_sent = True

                if not email_sent:
                    await turn.context.send_activity("❌ Failed to send approval response email via Microsoft Graph.")
                else:
                    import datetime
                    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S UTC")
                    status_str = "Approved" if action == "approve" else "Rejected"

                    updated_card = {
                        "type": "AdaptiveCard",
                        "version": "1.3",
                        "body": [
                            {
                                "type": "TextBlock",
                                "text": f"✅ Ticket {status_str} Successfully",
                                "weight": "Bolder",
                                "size": "Medium",
                                "color": "Good" if action == "approve" else "Attention"
                            },
                            {
                                "type": "FactSet",
                                "facts": [
                                    {"title": "Request ID", "value": f"[SR-{clean_ticket_id}](https://{DOMAIN}/helpdesk/tickets/{clean_ticket_id})"},
                                    {"title": "Approver", "value": f"{approver_name} ({approver_email})"},
                                    {"title": "Remarks", "value": remarks.strip() or "None"},
                                    {"title": "Time", "value": timestamp}
                                ]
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
                    try:
                        await turn.context.update_activity(activity)
                    except Exception as e_up:
                        print(f"[Approval Card Update Exception] {str(e_up)}")
                        try:
                            await turn.context.send_activity(Activity(
                                type=ActivityTypes.message,
                                attachments=[
                                    Attachment(
                                        content_type="application/vnd.microsoft.card.adaptive",
                                        content=updated_card
                                    )
                                ]
                            ))
                        except Exception as e_fallback:
                            print(f"[Approval Card Fallback Send Exception] {str(e_fallback)}")
                        success_msg = (
                            f"✅ **{status_str} Successfully**\n\n"
                            f"**Request ID:** SR-{clean_ticket_id}\n"
                            f"**Approved by:** {approver_name} ({approver_email})\n"
                            f"**Time:** {timestamp}"
                        )
                        await turn.context.send_activity(success_msg)

                    try:
                        ticket_res = await freshservice_request("GET", f"tickets/{clean_ticket_id}?include=requester")
                        if isinstance(ticket_res, dict) and "ticket" in ticket_res:
                            t_obj = ticket_res["ticket"]
                            req_obj = t_obj.get("requester", {})
                            req_email = req_obj.get("email") or req_obj.get("primary_email")
                            t_subject = t_obj.get("subject", "")
                            if req_email:
                                subject_str = f" ({t_subject})" if t_subject else ""
                                status_display = "Approved" if action == "approve" else "Rejected"
                                status_card = {
                                    "type": "AdaptiveCard",
                                    "version": "1.3",
                                    "body": [
                                        {
                                            "type": "TextBlock",
                                            "text": "🛡️ Ticket Approval Update",
                                            "weight": "Bolder",
                                            "size": "Medium",
                                            "color": "Accent"
                                        },
                                        {
                                            "type": "TextBlock",
                                            "text": f"[SR-{clean_ticket_id}](https://{DOMAIN}/helpdesk/tickets/{clean_ticket_id})",
                                            "weight": "Bolder",
                                            "size": "Large"
                                        },
                                        {
                                            "type": "TextBlock",
                                            "text": f"Your ticket approval status has been updated to: **{status_display}**{subject_str}.",
                                            "wrap": True
                                        }
                                    ],
                                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
                                }
                                await send_proactive_notification(req_email, "", card_payload=status_card)
                    except Exception as e_notify_req:
                        print(f"[Approval Status Notify Requester Error] {e_notify_req}")
                return True

        elif turn.value_payload.get("action") == "reply_to_ticket_submit":
            ticket_id = turn.value_payload.get("ticket_id")
            reply_body = turn.value_payload.get("reply_body")
            if ticket_id and reply_body:
                user_email = await get_current_user_email(turn.context, [])
                user_id = None
                if user_email:
                    import urllib.parse
                    encoded_email = urllib.parse.quote(user_email.strip())
                    agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
                    if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
                        user_id = agent_res["agents"][0].get("id")

                    if not user_id:
                        req_res = await freshservice_request("GET", f"requesters?email={encoded_email}")
                        if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                            user_id = req_res["requesters"][0].get("id")

                payload = {"body": reply_body, "private": False}
                if user_id:
                    payload["user_id"] = user_id
                res = await freshservice_request("POST", f"tickets/{ticket_id}/notes", payload)
                if isinstance(res, dict) and "error" in res:
                    await turn.context.send_activity(f"❌ Failed to submit reply: {res.get('error')}")
                else:
                    await turn.context.send_activity(f"✅ Your reply has been successfully added to Ticket #{ticket_id}!")
            return True

        elif turn.value_payload.get("action") == "email_mom_confirm_prompt":
            import access_module
            if not await access_module.allowed_in_turn(turn.context, "minutes", "email minutes button"):
                return True
            meeting_id = turn.value_payload.get("meeting_id")
            meeting_subject = turn.value_payload.get("meeting_subject")
            summary = turn.value_payload.get("summary")
            discussion_topics = turn.value_payload.get("discussion_topics") or []
            decisions = turn.value_payload.get("decisions") or []
            action_items = turn.value_payload.get("action_items") or []
            open_questions = turn.value_payload.get("open_questions") or []
            next_steps = turn.value_payload.get("next_steps") or []

            confirm_card = {
                "type": "AdaptiveCard",
                "version": "1.3",
                "body": [
                    {
                        "type": "TextBlock",
                        "text": "Send Minutes of Meeting (MoM)?",
                        "weight": "Bolder",
                        "size": "Medium",
                        "color": "Accent"
                    },
                    {
                        "type": "TextBlock",
                        "text": f"Would you like to email this executive-grade MoM summary to the attendees of the meeting **'{meeting_subject}'**?",
                        "wrap": True,
                        "spacing": "Medium"
                    }
                ],
                "actions": [
                    {
                        "type": "Action.Submit",
                        "title": "Yes, Send Email",
                        "style": "positive",
                        "data": {
                            "action": "email_mom_confirmed",
                            "meeting_id": meeting_id,
                            "meeting_subject": meeting_subject,
                            "summary": summary,
                            "discussion_topics": discussion_topics,
                            "decisions": decisions,
                            "action_items": action_items,
                            "open_questions": open_questions,
                            "next_steps": next_steps
                        }
                    }
                ],
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
            }

            await turn.context.send_activity(Activity(
                type=ActivityTypes.message,
                attachments=[
                    Attachment(
                        content_type="application/vnd.microsoft.card.adaptive",
                        content=confirm_card
                    )
                ]
            ))
            return True

        elif turn.value_payload.get("action") == "email_mom_confirmed":
            import html as _html
            import access_module
            if not await access_module.allowed_in_turn(turn.context, "minutes", "email minutes"):
                return True
            esc = lambda v: _html.escape(str(v or ""))          # the minutes come from the card: never raw HTML in the email
            meeting_id = turn.value_payload.get("meeting_id")
            meeting_subject = turn.value_payload.get("meeting_subject") or "Meeting"
            summary = turn.value_payload.get("summary")
            listed = lambda key: [x for x in (turn.value_payload.get(key) or []) if x] if isinstance(turn.value_payload.get(key) or [], list) else []
            discussion_topics = [d for d in listed("discussion_topics") if isinstance(d, dict)]
            decisions = listed("decisions")
            action_items = [i for i in listed("action_items") if isinstance(i, dict)]
            open_questions = listed("open_questions")
            next_steps = listed("next_steps")

            user_email = await get_current_user_email(turn.context, [])
            if not user_email:
                await turn.context.send_activity("❌ Failed to resolve your corporate email address to send the email.")
                return True

            token = await get_graph_token()
            if not token:
                await turn.context.send_activity("❌ Failed to obtain Microsoft Graph token.")
                return True

            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            attendees, attendees_loaded = [], False
            if meeting_id:
                try:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(f"https://graph.microsoft.com/v1.0/users/{user_email}/events/{meeting_id}",
                                               headers=headers, timeout=15) as resp:
                            if resp.status == 200:
                                attendees = (await resp.json()).get("attendees") or []
                                attendees_loaded = True
                            else:
                                print(f"[MoM Email] Couldn't load the attendees: {resp.status}")
                except Exception as e_ev:
                    print(f"[MoM Email] Couldn't load the attendees: {e_ev}")

            recipient_emails = []
            for att in attendees:
                email_addr = (att.get("emailAddress") or {}).get("address")
                if email_addr and email_addr.lower().strip() != user_email.lower().strip() \
                        and email_addr.lower() not in (r.lower() for r in recipient_emails) \
                        and not is_protected(email_addr):
                    recipient_emails.append(email_addr)
            only_me = not recipient_emails
            if only_me:
                recipient_emails = [user_email]

            h3 = "<h3 style='color: #1e293b; margin-top: 24px; border-bottom: 2px solid #e2e8f0; padding-bottom: 6px;'>"
            topics_html = [f"<li style='margin-bottom: 10px;'><b>{esc(dt.get('topic') or 'Discussion Topic')}:</b> {esc(dt.get('summary'))}</li>"
                           for dt in discussion_topics]
            topics_section = f"{h3}Discussion & Key Topics</h3><ul style='color: #334155; line-height: 1.6;'>{''.join(topics_html)}</ul>" if topics_html else ""

            decisions_html = "".join(f"<li style='margin-bottom: 8px;'><b>•</b> {esc(dec)}</li>" for dec in decisions)
            dec_section = f"{h3}Key Decisions & Agreements</h3><ul style='list-style-type: none; padding-left: 0; color: #334155; line-height: 1.6;'>{decisions_html}</ul>" if decisions else ""

            table_rows = []
            for item in action_items:
                task = item.get("task") or item.get("action") or "Action Item"
                owner = item.get("owner") or "Unassigned"
                deadline = item.get("deadline") or "TBD"
                priority = str(item.get("priority") or "Medium")
                p_lower = priority.lower()
                p_bg = "#fee2e2" if "high" in p_lower else ("#fef3c7" if "medium" in p_lower else "#dcfce7")
                p_fg = "#991b1b" if "high" in p_lower else ("#92400e" if "medium" in p_lower else "#166534")
                table_rows.append(
                    f"<tr>"
                    f"<td style='padding: 10px 12px; border: 1px solid #e2e8f0; font-size: 13px; color: #1e293b;'>{esc(task)}</td>"
                    f"<td style='padding: 10px 12px; border: 1px solid #e2e8f0; font-size: 13px; font-weight: 600; color: #0f172a;'>{esc(owner)}</td>"
                    f"<td style='padding: 10px 12px; border: 1px solid #e2e8f0; font-size: 13px; color: #64748b;'>{esc(deadline)}</td>"
                    f"<td style='padding: 10px 12px; border: 1px solid #e2e8f0; font-size: 12px;'><span style='background-color: {p_bg}; color: {p_fg}; padding: 3px 8px; border-radius: 4px; font-weight: 600;'>{esc(priority)}</span></td>"
                    f"</tr>"
                )
            act_section = (
                f"{h3}Action Items & Deliverables</h3>"
                f"<table style='width: 100%; border-collapse: collapse; margin-top: 10px; font-family: Segoe UI, Arial, sans-serif;'>"
                f"<thead><tr style='background-color: #f8fafc; color: #475569; text-align: left; font-size: 12px; text-transform: uppercase;'>"
                f"<th style='padding: 10px 12px; border: 1px solid #cbd5e1;'>Task / Deliverable</th>"
                f"<th style='padding: 10px 12px; border: 1px solid #cbd5e1; width: 140px;'>Assignee</th>"
                f"<th style='padding: 10px 12px; border: 1px solid #cbd5e1; width: 120px;'>Deadline</th>"
                f"<th style='padding: 10px 12px; border: 1px solid #cbd5e1; width: 90px;'>Priority</th>"
                f"</tr></thead><tbody>{''.join(table_rows)}</tbody></table>"
            ) if table_rows else ""

            next_html = [f"<li style='margin-bottom: 6px;'><b>Open Item:</b> {esc(oq)}</li>" for oq in open_questions]
            next_html += [f"<li style='margin-bottom: 6px;'><b>Next Step:</b> {esc(ns)}</li>" for ns in next_steps]
            next_section = f"{h3}Open Items & Next Steps</h3><ul style='list-style-type: none; padding-left: 0; color: #334155; line-height: 1.6;'>{''.join(next_html)}</ul>" if next_html else ""

            email_body_html = f"""
            <div style="font-family: 'Segoe UI', Helvetica, Arial, sans-serif; max-width: 750px; margin: 0 auto; padding: 24px; background-color: #ffffff; border: 1px solid #e2e8f0; border-radius: 8px;">
                <div style="background: linear-gradient(135deg, #1e3a8a 0%, #3b82f6 100%); padding: 18px 24px; border-radius: 6px; color: #ffffff; margin-bottom: 20px;">
                    <h2 style="margin: 0; font-size: 20px; font-weight: 700;">Minutes of Meeting (MoM)</h2>
                    <p style="margin: 4px 0 0 0; font-size: 14px; opacity: 0.9;"><b>Meeting:</b> {esc(meeting_subject)}</p>
                </div>
                <div style="background-color: #f8fafc; border-left: 4px solid #3b82f6; padding: 14px 18px; border-radius: 0 6px 6px 0; margin-bottom: 20px;">
                    <h3 style="margin: 0 0 8px 0; color: #1e40af; font-size: 15px;">Executive Summary</h3>
                    <p style="margin: 0; color: #334155; font-size: 14px; line-height: 1.6;">{esc(summary)}</p>
                </div>
                {topics_section}
                {dec_section}
                {act_section}
                {next_section}
                <div style="margin-top: 32px; padding-top: 16px; border-top: 1px solid #e2e8f0; font-size: 12px; color: #64748b; font-style: italic; text-align: right;">
                    Generated by VIRA (Virtual Intelligent Responsive Assistant)
                </div>
            </div>
            """

            payload = {
                "message": {
                    "subject": f"Minutes of Meeting: {meeting_subject}",
                    "body": {"contentType": "HTML", "content": email_body_html},
                    "toRecipients": [{"emailAddress": {"address": r_email}} for r_email in recipient_emails],
                },
                "saveToSentItems": True,
            }
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(f"https://graph.microsoft.com/v1.0/users/{user_email}/sendMail", json=payload,
                                            headers=headers, timeout=20) as resp:
                        sent = resp.status in (200, 202)
                        err_txt = "" if sent else (await resp.text())[:300]
            except Exception as e_send:
                sent, err_txt = False, type(e_send).__name__
            if not sent:
                await turn.context.send_activity(f"❌ Failed to email the minutes: {err_txt}")
                return True
            if only_me:
                who = ("only to you: the meeting has no other attendees" if attendees_loaded
                       else "only to you, because I couldn't load the meeting's attendees")
            else:
                who = f"to {len(recipient_emails)} attendee{'s' if len(recipient_emails) != 1 else ''}"
            success_card = {
                "type": "AdaptiveCard", "version": "1.3", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "body": [
                    {"type": "TextBlock", "text": "✅ MoM Sent Successfully!", "weight": "Bolder", "size": "Medium", "color": "Good"},
                    {"type": "TextBlock", "wrap": True, "spacing": "Medium",
                     "text": f"The Minutes of Meeting (MoM) for **'{meeting_subject}'** was emailed {who}."},
                ],
            }
            done = Activity(type=ActivityTypes.message, attachments=[
                Attachment(content_type="application/vnd.microsoft.card.adaptive", content=success_card)])
            try:                                          # replace the "Send?" card, so the button can't send it twice
                done.id = turn.context.activity.reply_to_id or turn.context.activity.id
                await turn.context.update_activity(done)
            except Exception:
                done.id = None
                await turn.context.send_activity(done)
            return True

        elif turn.value_payload.get("action") == "email_reply":
            message_id = turn.value_payload.get("message_id")
            reply_type = turn.value_payload.get("reply_type")
            # the inbox card has a box per email, so it names the box it used (reply_body_field: "rb_2")
            field = lambda key: turn.value_payload.get(str(turn.value_payload.get(key + "_field") or key))
            reply_body = field("reply_body")
            forward_to = field("forward_to")
            forward_body = field("forward_body")

            import access_module                       # Reply needs "Read and reply to email"; Forward sends to someone new
            if not await access_module.allowed_in_turn(turn.context, "send" if reply_type == "forward" else "emails",
                                                       "email card " + str(reply_type)):
                return True
            from mail_calendar import reply_comment, resolve_recipients
            if reply_type in ("reply", "reply_all") and not str(reply_body or "").strip():
                await turn.context.send_activity("❌ Your reply is empty. Type your reply, then press Send.")
                return True
            if not message_id:
                await turn.context.send_activity("❌ This email card is incomplete. Ask me to list your emails again.")
                return True

            user_email = await get_current_user_email(turn.context, [])
            if not user_email:
                await turn.context.send_activity("❌ Failed to identify your corporate email address to send the response.")
                return True

            token = await get_graph_token()
            if not token:
                await turn.context.send_activity("❌ Microsoft Graph token error.")
                return True

            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            if reply_type == "reply":
                url = f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{message_id}/reply"
                payload = {"comment": reply_comment(reply_body)}
            elif reply_type == "reply_all":
                url = f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{message_id}/replyAll"
                payload = {"comment": reply_comment(reply_body)}
            elif reply_type == "forward":
                if is_protected(forward_to):
                    await turn.context.send_activity(PROTECTED_MESSAGE)
                    return True
                recipients, problems = await resolve_recipients(forward_to)
                if problems or not recipients:
                    await turn.context.send_activity("❌ I didn't forward it: " + ("; ".join(problems) or
                                                     "please enter the recipient's email address") + ".")
                    return True
                if is_protected(recipients):                 # a name that turned out to be a protected person
                    await turn.context.send_activity(PROTECTED_MESSAGE)
                    return True
                url = f"https://graph.microsoft.com/v1.0/users/{user_email}/messages/{message_id}/forward"
                payload = {"comment": reply_comment(forward_body),
                           "toRecipients": [{"emailAddress": {"address": a}} for a in recipients]}
            else:
                await turn.context.send_activity("❌ Invalid email action type.")
                return True

            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(url, headers=headers, json=payload, timeout=15) as resp:
                        if resp.status in [200, 202]:
                            action_label = "replied" if reply_type == "reply" else ("replied to all" if reply_type == "reply_all" else "forwarded")

                            cached = _email_body_cache.get(message_id) or {}
                            orig_subject = cached.get("subject") or "(No Subject)"
                            orig_sender_name = cached.get("sender_name") or "Unknown"
                            orig_sender_email = cached.get("sender_email") or ""
                            orig_formatted_time = cached.get("formatted_time") or ""
                            orig_clean_body = cached.get("clean_body") or ""

                            updated_card = {
                                "type": "AdaptiveCard",
                                "version": "1.3",
                                "body": [
                                    {
                                        "type": "TextBlock",
                                        "text": "📧 Email Details",
                                        "weight": "Bolder",
                                        "size": "Medium",
                                        "color": "Accent"
                                    },
                                    {
                                        "type": "TextBlock",
                                        "text": orig_subject,
                                        "weight": "Bolder",
                                        "size": "Large",
                                        "wrap": True
                                    },
                                    {
                                        "type": "FactSet",
                                        "facts": [
                                            {"title": "From", "value": f"{orig_sender_name} ({orig_sender_email})"},
                                            {"title": "Date", "value": orig_formatted_time}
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
                                                "text": orig_clean_body,
                                                "wrap": True,
                                                "maxLines": 15,
                                                "spacing": "Small"
                                            }
                                        ]
                                    },
                                    {
                                        "type": "TextBlock",
                                        "text": f"✅ Email {action_label.capitalize()} Successfully",
                                        "weight": "Bolder",
                                        "color": "Good",
                                        "spacing": "Medium"
                                    },
                                    {
                                        "type": "Container",
                                        "style": "good",
                                        "bleed": True,
                                        "items": [
                                            {
                                                "type": "TextBlock",
                                                "text": f"To: {forward_to}\n\n{forward_body}" if reply_type == "forward" else str(reply_body or ""),
                                                "wrap": True,
                                                "italic": True
                                            }
                                        ]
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
                            try:
                                await turn.context.update_activity(activity)
                            except Exception as e_up:
                                print(f"[Email Card Update Exception] {str(e_up)}")
                                await turn.context.send_activity(f"✅ Your email has been successfully {action_label}!")
                        else:
                            err_txt = await resp.text()
                            await turn.context.send_activity(f"❌ Failed to send email action: {resp.status} - {err_txt}")
            except Exception as e:
                await turn.context.send_activity(f"❌ Error sending email action: {str(e)}")
            return True

        elif turn.value_payload.get("action") == "reschedule_meeting":
            submit_type = turn.value_payload.get("submit_type")
            subject = turn.value_payload.get("subject")
            description = turn.value_payload.get("description")
            orig_start_time = turn.value_payload.get("orig_start_time")
            orig_end_time = turn.value_payload.get("orig_end_time")
            orig_attendees = turn.value_payload.get("orig_attendees") or []

            new_start = turn.value_payload.get("new_start_time")
            new_end = turn.value_payload.get("new_end_time")
            new_att_str = turn.value_payload.get("new_attendees")

            start_time = new_start.strip() if (new_start and new_start.strip()) else orig_start_time
            end_time = new_end.strip() if (new_end and new_end.strip()) else orig_end_time
            if start_time:
                start_time = start_time[:19]
            if end_time:
                end_time = end_time[:19]

            if submit_type == "change_attendees" and new_att_str and new_att_str.strip():
                attendees = [a.strip() for a in new_att_str.split(",") if a.strip()]
            else:
                attendees = orig_attendees
            if is_protected(attendees):
                await turn.context.send_activity(PROTECTED_MESSAGE)
                return True

            user_email = await get_current_user_email(turn.context, [])
            if not user_email:
                await turn.context.send_activity("❌ Failed to identify your email address.")
                return True

            token = await get_graph_token()
            if not token:
                await turn.context.send_activity("❌ Graph token authentication failed.")
                return True

            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            user_tz = await get_user_timezone(user_email, turn.context)

            schedule_url = f"https://graph.microsoft.com/v1.0/users/{user_email}/calendar/getSchedule"
            schedule_payload = {
                "schedules": [user_email] + attendees,
                "startTime": {"dateTime": start_time, "timeZone": user_tz},
                "endTime": {"dateTime": end_time, "timeZone": user_tz},
                "availabilityViewInterval": 30
            }

            busy_attendees = []
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(schedule_url, json=schedule_payload, headers=headers, timeout=15) as sched_resp:
                        if sched_resp.status == 200:
                            sched_data = await sched_resp.json()
                            for item in sched_data.get("value", []):
                                sched_id = item.get("scheduleId")
                                sched_items = item.get("scheduleItems", [])
                                if sched_items:
                                    busy_attendees.append(sched_id)
            except Exception as ex:
                await turn.context.send_activity(f"❌ Error checking schedules: {str(ex)}")
                return True

            if busy_attendees:
                busy_str = ", ".join(busy_attendees)

                def format_dt(dt_str):
                    try:
                        from datetime import datetime
                        dt = datetime.strptime(dt_str[:19], "%Y-%m-%dT%H:%M:%S")
                        return dt.strftime("%b %d, %Y at %I:%M %p")
                    except Exception:
                        return dt_str
                formatted_time = f"{format_dt(start_time)} - {format_dt(end_time)}"

                updated_conflict_card = {
                    "type": "AdaptiveCard",
                    "version": "1.3",
                    "body": [
                        {
                            "type": "TextBlock",
                            "text": "⚠️ Calendar Overlap Detected (Retry)",
                            "weight": "Bolder",
                            "size": "Medium",
                            "color": "Warning"
                        },
                        {
                            "type": "TextBlock",
                            "text": f"One or more attendees are still busy during the requested slot for **'{subject}'**.",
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
                                    "label": "New Start Time (ISO format)",
                                    "value": start_time
                                },
                                {
                                    "type": "Input.Text",
                                    "id": "new_end_time",
                                    "label": "New End Time (ISO format)",
                                    "value": end_time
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
                                    "label": "New Attendees List",
                                    "value": ", ".join(attendees)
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

                activity = Activity(
                    id=turn.context.activity.reply_to_id or turn.context.activity.id,
                    type=ActivityTypes.message,
                    attachments=[
                        Attachment(
                            content_type="application/vnd.microsoft.card.adaptive",
                            content=updated_conflict_card
                        )
                    ]
                )
                try:
                    await turn.context.update_activity(activity)
                except Exception as e_up:
                    print(f"[Conflict Card Update Exception] {str(e_up)}")
                    await turn.context.send_activity(Activity(
                        type=ActivityTypes.message,
                        attachments=[
                            Attachment(
                                content_type="application/vnd.microsoft.card.adaptive",
                                content=updated_conflict_card
                            )
                        ]
                    ))
            else:
                url = f"https://graph.microsoft.com/v1.0/users/{user_email}/events"
                formatted_attendees = []
                for att in attendees:
                    formatted_attendees.append({
                        "emailAddress": {"address": att},
                        "type": "required"
                    })
                payload = {
                    "subject": subject,
                    "body": {"contentType": "HTML", "content": description},
                    "start": {"dateTime": start_time, "timeZone": user_tz},
                    "end": {"dateTime": end_time, "timeZone": user_tz},
                    "attendees": formatted_attendees
                }

                async with aiohttp.ClientSession() as session:
                    async with session.post(url, json=payload, headers=headers, timeout=15) as resp:
                        if resp.status == 201:
                            created_event = await resp.json()

                            def format_dt(dt_str):
                                try:
                                    from datetime import datetime
                                    dt = datetime.strptime(dt_str[:19], "%Y-%m-%dT%H:%M:%S")
                                    return dt.strftime("%b %d, %Y at %I:%M %p")
                                except Exception:
                                    return dt_str

                            formatted_start = format_dt(start_time)
                            formatted_end = format_dt(end_time)
                            attendee_str = ", ".join(attendees) if attendees else "None"
                            location = created_event.get("location", {}).get("displayName") or "No Location"

                            success_card = {
                                "type": "AdaptiveCard",
                                "version": "1.3",
                                "body": [
                                    {
                                        "type": "TextBlock",
                                        "text": "📅 Calendar Event Created Successfully!",
                                        "weight": "Bolder",
                                        "size": "Medium",
                                        "color": "Good"
                                    },
                                    {
                                        "type": "FactSet",
                                        "facts": [
                                            {"title": "Subject", "value": subject},
                                            {"title": "Starts", "value": formatted_start},
                                            {"title": "Ends", "value": formatted_end},
                                            {"title": "Attendees", "value": attendee_str}
                                        ],
                                        "spacing": "Medium"
                                    }
                                ],
                                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
                            }

                            event_id = created_event.get("id")
                            if event_id:
                                import urllib.parse
                                encoded_id = urllib.parse.quote(event_id)
                                success_card["actions"] = [
                                    {
                                        "type": "Action.OpenUrl",
                                        "title": "📅 Open in Teams",
                                        "url": f"https://teams.microsoft.com/l/calendar/0/0?eventId={encoded_id}"
                                    }
                                ]

                            activity = Activity(
                                id=turn.context.activity.reply_to_id or turn.context.activity.id,
                                type=ActivityTypes.message,
                                attachments=[
                                    Attachment(
                                        content_type="application/vnd.microsoft.card.adaptive",
                                        content=success_card
                                    )
                                ]
                            )
                            try:
                                await turn.context.update_activity(activity)
                            except Exception as e_up:
                                print(f"[Success Card Update Exception] {str(e_up)}")
                                await turn.context.send_activity(Activity(
                                    type=ActivityTypes.message,
                                    attachments=[
                                        Attachment(
                                            content_type="application/vnd.microsoft.card.adaptive",
                                            content=success_card
                                        )
                                    ]
                                ))
                        else:
                            err_txt = await resp.text()
                            await turn.context.send_activity(f"❌ Failed to create event: {resp.status} - {err_txt}")
            return True
    return False

async def handle_get_ticket_approvals(turn, tool_call):
    tool_result = {}
    ticket_id = "".join(filter(str.isdigit, str(tool_call.get("ticket_id") or "")))
    if ticket_id:
        user_email = (turn.current_user_email or "").strip().lower()
        ticket_res = await freshservice_request("GET", f"tickets/{ticket_id}")
        ticket = ticket_res.get("ticket") if isinstance(ticket_res, dict) else None
        if not user_email or not ticket:
            return {"error": "I could not verify this ticket for you, so its approvals are not shown."}
        res = await freshservice_request("GET", f"tickets/{ticket_id}/approvals")
        if isinstance(res, dict) and "approvals" in res:
            approvals_list = res["approvals"]
        elif isinstance(res, list):
            approvals_list = res
        else:
            approvals_list = []
        allowed = await get_requester_email(ticket.get("requester_id")) == user_email
        for item in approvals_list if not allowed else []:
            if item.get("approver_id") and await get_requester_email(item["approver_id"]) == user_email:
                allowed = True
                break
        if not allowed:
            return {"error": "Access Denied: You can only view approvals for your own tickets or tickets you are an approver on."}
        tool_result = {"approvals": approvals_list}
        turn.card_approvals_list = approvals_list
        turn.cards_to_send.append(("approvals_list", approvals_list))
    else:
        tool_result = {"error": "Missing ticket_id."}
    return tool_result

async def handle_list_pending_approvals(turn, tool_call):
    import urllib.parse
    tool_result = {}
    email = tool_call.get("email")
    if email and turn.current_user_email and email.strip().lower() != turn.current_user_email.strip().lower():
        tool_result = {"error": "Access Denied: You are not authorized to view pending approvals for other users. You can only view your own pending approvals."}
        email = None
    else:
        if not email and turn.current_user_email:
            email = turn.current_user_email

    if email:
        import urllib.parse
        encoded_email = urllib.parse.quote(email.strip())
        user_id = None
        agent_res = await freshservice_request("GET", f"agents?email={encoded_email}")
        if isinstance(agent_res, dict) and "agents" in agent_res and agent_res["agents"]:
            user_id = agent_res["agents"][0].get("id")
        if not user_id:
            req_res = await freshservice_request("GET", f"requesters?email={encoded_email}")
            if isinstance(req_res, dict) and "requesters" in req_res and req_res["requesters"]:
                user_id = req_res["requesters"][0].get("id")

        if user_id:
            res = await freshservice_request("GET", f"approvals?parent=ticket&approver_id={user_id}&status=requested")
            raw_approvals = []
            if isinstance(res, dict) and "approvals" in res:
                raw_approvals = res["approvals"]
            elif isinstance(res, list):
                raw_approvals = res
            # only approvals this person must decide (the query asks for that; never trust it to show someone else's)
            raw_approvals = [a for a in raw_approvals if isinstance(a, dict) and str(a.get("approver_id") or user_id) == str(user_id)]

            # Optional date range (days or start_date/end_date): keep approvals requested inside it.
            period = None
            if tool_call.get("days") or tool_call.get("start_date") or tool_call.get("end_date"):
                from mail_calendar import approval_date_window
                import datetime as _dt
                w_start, w_end, period = approval_date_window(tool_call)

                def _in_window(item):
                    stamp = item.get("created_at") or item.get("updated_at")
                    try:
                        when = _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    except (TypeError, ValueError):
                        return True  # no usable date: keep it rather than hide an approval
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=_dt.timezone.utc)
                    return when >= w_start and (w_end is None or when < w_end)
                raw_approvals = [a for a in raw_approvals if _in_window(a)]

            async def fetch_full_approval_item(item):
                app_id = item.get("id")
                ticket_id = item.get("parent_id") or item.get("ticket_id")
                approver_name = item.get("approver_name") or "Unknown"
                approver_email = "Unknown"
                approver_id = item.get("approver_id")
                if approver_id:
                    approver_email = await get_requester_email(approver_id)

                ticket_subject = "Unknown"
                ticket_description = ""
                req_name = "Unknown"
                req_email = "Unknown"
                job_title = "Unknown"
                location = "Unknown"

                if ticket_id:
                    try:
                        t_res = await freshservice_request("GET", f"tickets/{ticket_id}?include=requester")
                        if isinstance(t_res, dict) and "ticket" in t_res:
                            t_obj = t_res["ticket"]
                            ticket_subject = t_obj.get("subject") or "No Subject"
                            ticket_description = t_obj.get("description") or ""
                            req_obj = t_obj.get("requester", {}) or {}
                            req_email = req_obj.get("email") or req_obj.get("primary_email") or "Unknown"
                            req_name = f'{req_obj.get("first_name", "")} {req_obj.get("last_name", "")}'.strip() or req_obj.get("name") or "Unknown"

                            if req_email and req_email != "Unknown":
                                emp_details = await fetch_employee_details(req_email)
                                if emp_details:
                                    job_title = emp_details.get("job_title") or emp_details.get("jobTitle") or "Unknown"
                                    location = emp_details.get("office_location") or emp_details.get("officeLocation") or "Unknown"
                                    if emp_details.get("display_name"):
                                        req_name = emp_details.get("display_name")
                                    elif emp_details.get("displayName"):
                                        req_name = emp_details.get("displayName")
                    except Exception as e_t:
                        print(f"[Pending Approvals Ticket Fetch Error] {e_t}")

                return {
                    "id": app_id,
                    "ticket_id": ticket_id,
                    "approval_status": item.get("approval_status"),
                    "remarks": item.get("latest_remark") or item.get("remarks") or "No remarks",
                    "approver": {
                        "name": approver_name,
                        "email": approver_email
                    },
                    "ticket_subject": ticket_subject,
                    "ticket_description": ticket_description,
                    "requester_name": req_name,
                    "requester_email": req_email,
                    "requester_job_title": job_title,
                    "requester_location": location,
                    "created_at": item.get("created_at") or item.get("updated_at")
                }

            normalized_approvals = await asyncio.gather(*(fetch_full_approval_item(item) for item in raw_approvals))

            tool_result = {"approvals": normalized_approvals}
            if period:
                tool_result["period"] = period
                if not normalized_approvals:
                    tool_result["message"] = f"No Freshservice approvals are waiting for you in {period}."
            turn.card_approvals_list = normalized_approvals
            turn.cards_to_send.append(("approvals_list", normalized_approvals))
        else:
            tool_result = {"error": f"Could not find a Freshservice user/agent for email: {email}"}
    else:
        tool_result = {"error": "Missing user email. Please ask the user to provide their email first."}
    return tool_result

def _ticket_link(ticket_id) -> str:
    domain = (os.getenv("FRESHSERVICE_DOMAIN") or "").strip().rstrip("/")
    clean_tid = "".join(filter(str.isdigit, str(ticket_id)))
    return f"https://{domain}/a/tickets/{clean_tid}" if domain and clean_tid else ""


def _approval_refused(res: dict, ticket_id, action: str) -> str:
    """Freshservice's own reason for refusing an approve/reject, in words a person can act on."""
    reasons = []
    try:
        details = json.loads(res.get("details") or "{}")
        reasons = [str(e.get("message") or "").strip() for e in details.get("errors") or [] if isinstance(e, dict)]
        reasons = [r for r in reasons if r] or [str(details.get("description") or details.get("message") or "").strip()]
    except (ValueError, TypeError, AttributeError):
        pass
    reason = "; ".join(r for r in reasons if r) or str(res.get("error") or "no reason given")
    verb = "approval" if action == "approve" else "rejection"
    return (f"Freshservice did not accept the {verb} for ticket #{ticket_id} ({reason}). "
            f"Please {action} it in Freshservice instead.")


async def handle_update_ticket_approval(turn, tool_call):
    tool_result = {}
    ticket_id = tool_call.get("ticket_id")
    approval_id = tool_call.get("approval_id")
    action = tool_call.get("action")
    remarks = (tool_call.get("remarks") or "").strip()
    user_email = (turn.current_user_email or "").lower().strip()

    if action == "reject" and not remarks:
        return {"error": "Approver remarks/comments are mandatory for rejections. Please ask the user to provide remarks before calling the tool."}
    if not (ticket_id and approval_id and action):
        return {"error": "Missing ticket_id, approval_id, or action."}

    is_authorized = False
    try:
        app_res = await freshservice_request("GET", f"tickets/{ticket_id}/approvals")
        if isinstance(app_res, dict) and "approvals" in app_res:
            for app_item in app_res["approvals"]:
                if str(app_item.get("id")) == str(approval_id):
                    approver_id = app_item.get("approver_id")
                    if approver_id:
                        approver_email = await get_requester_email(approver_id)
                        if approver_email and user_email and approver_email.lower().strip() == user_email:
                            is_authorized = True
                    break
    except Exception as e_auth:
        print(f"[Approval Security Check Exception] {str(e_auth)}")
    if not is_authorized:
        return {"error": "Access Denied: You are not authorized to approve, reject, or cancel this approval request. Only the assigned approver can perform this action."}

    # Freshservice's API only cancels approvals (setting approved or rejected gives HTTP 400), so answer the way the
    # approver would: reply to Freshservice's approval email from their mailbox, as the Teams card buttons do.
    by_mail = await reply_to_approval_email(user_email, ticket_id, action, remarks) if action in ("approve", "reject") else {"error": "no email reply for this action"}
    if by_mail.get("ok"):
        tool_result = {"status": "Success", "message": f"Ticket #{ticket_id} has been successfully {action}d. "
                       "Freshservice updates the approval when it receives the reply, usually within a minute."}
    else:
        # No approval email to answer (deleted, or older than the search reaches): try the API as the last resort.
        status_id = {"approve": 1, "reject": 2}.get(action, 3)
        res = await freshservice_request("PUT", f"tickets/{ticket_id}/approvals/{approval_id}", {"approval_status": {"id": status_id}})
        if isinstance(res, dict) and "error" in res and not ("approval" in res or "approval_status" in res):
            print(f"[Approval] email reply failed ({by_mail.get('error')}); API refused too: {_approval_refused(res, ticket_id, action)}")
            link = _ticket_link(ticket_id)
            tool_result = {"error": f"{by_mail.get('error')} Freshservice only accepts {'an approval' if action == 'approve' else 'a rejection'} through that email, "
                                    f"so please {action} ticket #{ticket_id} in Freshservice" + (f": {link}" if link else "."), "link": link}
        else:
            if remarks:
                try:
                    await freshservice_request("POST", f"tickets/{ticket_id}/notes",
                                               {"body": f"<b>Approval Remarks:</b> {remarks}", "private": True})
                except Exception as e_note:
                    print(f"[Approval Note Error] {e_note}")
            tool_result = {"status": "Success", "message": f"Ticket #{ticket_id} has been successfully {action}d."}
    if action in ("approve", "reject"):
        import approvals_page
        approvals_page.log_decision(user_email, "freshservice", f"{ticket_id}/{approval_id}",
                                    tool_call.get("subject") or f"Ticket #{ticket_id}", tool_call.get("requester") or "",
                                    action, remarks, "error" not in tool_result, str(tool_result.get("error") or ""),
                                    tool_call.get("channel") or "chat")
    return tool_result
