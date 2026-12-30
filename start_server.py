from os import environ

from microsoft_agents.hosting.core import AgentApplication, AgentAuthConfiguration

from microsoft_agents.hosting.aiohttp import (

   start_agent_process,

   jwt_authorization_middleware,

   CloudAdapter,

)

from aiohttp.web import Request, Response, Application, run_app, middleware

import html
import json
import hmac

_provisioning_in_progress = set()


def _webhook_key_matches(req, expected_key: str) -> bool:
    import base64
    import hmac

    candidates = [req.headers.get(h, "") for h in ("X-VIRA-Key", "X-API-Key", "api-key", "apikey")]
    auth = req.headers.get("Authorization", "").strip()
    if auth:
        scheme, _, value = auth.partition(" ")
        if scheme.lower() == "bearer":
            candidates.append(value)
        elif scheme.lower() == "basic":
            try:
                user, _, password = base64.b64decode(value.strip()).decode("utf-8").partition(":")
                candidates.extend([user, password])
            except Exception:
                pass
        else:
            candidates.append(auth)
    expected = expected_key.encode()
    return any(c and hmac.compare_digest(c.strip().encode(), expected) for c in candidates)


def _webhook_authorised(req, body_key: str = "", what: str = "webhook") -> bool:
    """Every call to /api/notification and /api/approvals must carry VIRA_WEBHOOK_KEY (X-VIRA-Key / Authorization
    header; for /api/notification also "vira_key" in the JSON body, for older Freshservice workflows). No key set on
    the server: everything is refused."""
    from os import environ
    expected_key = environ.get("VIRA_WEBHOOK_KEY", "").strip()
    if not expected_key:
        print(f"[Webhook Security] VIRA_WEBHOOK_KEY is not configured: {what} call from {req.remote} refused.")
        return False
    if _webhook_key_matches(req, expected_key):
        return True
    if body_key and hmac.compare_digest(body_key.strip().encode(), expected_key.encode()):
        print(f"[Webhook Security] {what}: key sent in the request body. Send it in the X-VIRA-Key header instead "
              "(a key in the body can end up in logs).")
        return True
    print(f"[Webhook Security] {what}: missing or wrong key from {req.remote}. Refused.")
    return False



def start_server(

   agent_application: AgentApplication, auth_configuration: AgentAuthConfiguration

):

   async def entry_point(req: Request) -> Response:

      agent: AgentApplication = req.app["agent_app"]

      adapter: CloudAdapter = req.app["adapter"]

      return await start_agent_process(

            req,

            agent,

            adapter,

      )



   async def notification_handler(req: Request) -> Response:

       try:

           payload = await req.json()

           body_key = str(payload.pop("vira_key", "") or "") if isinstance(payload, dict) else ""
           if not _webhook_authorised(req, body_key, "notification"):    # nothing below runs without the key
               return Response(status=401, text="Unauthorized")
           if not isinstance(payload, dict):
               return Response(status=400, text="Expected a JSON object")

           print(f"[Webhook Payload Received]: {payload}")

           email = payload.get("email") or payload.get("approver_email")

           ticket_id = payload.get("ticket_id")

           subject = payload.get("subject") or payload.get("ticket_subject")

           status = payload.get("status")

           approval_status = payload.get("approval_status")

           if isinstance(approval_status, dict):

               approval_status = approval_status.get("name")

           approval_id = payload.get("approval_id")

           comment = payload.get("comment") or payload.get("remarks")

           if comment:
               import re
               import html
               comment_clean = str(comment).strip()
               if comment_clean.startswith("Vira :"):
                   comment_clean = comment_clean[len("Vira :"):].strip()
               elif comment_clean.startswith("Vira:"):
                   comment_clean = comment_clean[len("Vira:"):].strip()
               
               comment_clean = re.sub(r'<br\s*/?>', '\n', comment_clean)
               comment_clean = re.sub(r'</div\s*>', '\n', comment_clean)
               comment_clean = re.sub(r'<div[^>]*>', '', comment_clean)
               comment_clean = re.sub(r'<[^>]+>', '', comment_clean)
               comment_clean = html.unescape(comment_clean)
               comment_clean = "\n".join([line.strip() for line in comment_clean.split("\n") if line.strip()])
               comment = comment_clean

           requester = payload.get("requestor")
           commenter = (
               payload.get("comment_sender")
               or payload.get("commenter_name")
               or payload.get("comment_author")
               or payload.get("note_author")
               or payload.get("updated_by")
               or payload.get("user_name")
               or payload.get("commenter")
           )

           

           if not email and ticket_id:

                try:

                    from os import getenv

                    from base64 import b64encode

                    import aiohttp

                    api_key = getenv("FRESHSERVICE_API_KEY")

                    domain = getenv("FRESHSERVICE_DOMAIN")

                    if api_key and domain:

                        numeric_ticket_id = "".join(filter(str.isdigit, str(ticket_id)))

                        if numeric_ticket_id:

                            fs_headers = {

                                "Authorization": "Basic " + b64encode(f"{api_key}:X".encode()).decode(),

                                "Content-Type": "application/json"

                            }

                            async with aiohttp.ClientSession() as session:


                                app_url = f"https://{domain}/api/v2/tickets/{numeric_ticket_id}/approvals"

                                approvals_list = []

                                import asyncio

                                for attempt in range(4):

                                    async with session.get(app_url, headers=fs_headers) as app_resp:

                                        if app_resp.status == 200:

                                            app_data = await app_resp.json()

                                            approvals_list = app_data.get("approvals", [])

                                            if any(str(a.get("approval_status", {}).get("name", "")).lower() in ["requested", "pending"] for a in approvals_list):

                                                break

                                    await asyncio.sleep(2)

                                    

                                pending_app = None

                                for app_item in approvals_list:

                                    if str(app_item.get("approval_status", {}).get("name", "")).lower() in ["requested", "pending"]:

                                        pending_app = app_item

                                        break

                                

                                if pending_app:

                                    approval_id = str(pending_app.get("id"))

                                    app_email = pending_app.get("approver_email")

                                    if not app_email:

                                        approver_uid = pending_app.get("approver_id")

                                        if approver_uid:

                                            req_url = f"https://{domain}/api/v2/requesters/{approver_uid}"

                                            async with session.get(req_url, headers=fs_headers) as req_resp:

                                                if req_resp.status == 200:

                                                    req_data = await req_resp.json()

                                                    app_email = req_data.get("requester", {}).get("primary_email") or req_data.get("requester", {}).get("email")

                                            if not app_email:

                                                ag_url = f"https://{domain}/api/v2/agents/{approver_uid}"

                                                async with session.get(ag_url, headers=fs_headers) as ag_resp:

                                                    if ag_resp.status == 200:

                                                        ag_data = await ag_resp.json()

                                                        app_email = ag_data.get("agent", {}).get("primary_email") or ag_data.get("agent", {}).get("email")

                                    if app_email:

                                        email = app_email

                                        print(f"[Webhook Approvals Fallback] Successfully resolved email: {email}, approval_id: {approval_id}")

                                


                                if not email:

                                    url = f"https://{domain}/api/v2/tickets/{numeric_ticket_id}?include=requester"

                                    async with session.get(url, headers=fs_headers) as fs_resp:

                                        if fs_resp.status == 200:

                                            t_data = await fs_resp.json()

                                            requester_email = t_data.get("ticket", {}).get("requester", {}).get("email")

                                            if requester_email:

                                                email = requester_email

                                                print(f"[Webhook Ticket Fallback] Successfully resolved requester email: {email}")

                except Exception as ex:

                    print(f"[Webhook Fallback Exception] {str(ex)}")

           

           if not email or not ticket_id:

               return Response(status=400, text="Missing email/approver_email or ticket_id")

               

           is_completed = False
           if approval_status:
               status_str = str(approval_status).lower().strip()
               if status_str in ["approved", "rejected", "cancelled"]:
                   is_completed = True

           if approval_status and str(approval_status).lower().strip() == "approved":
               subj_lower = str(subject or "").lower()
               comment_lower = str(comment or "").lower()
               desc_lower = str(payload.get("description") or "").lower()
               
               is_account_creation = any(k in subj_lower or k in comment_lower or k in desc_lower for k in [
                   "account creation", "email id", "email creation", "new user account", "mailbox provisioning", "new email", "create email"
               ])
               
               provisioning_allowed = False
               if is_account_creation:
                   expected_key = environ.get("VIRA_WEBHOOK_KEY", "").strip()
                   if not expected_key:
                       print(f"[Webhook Security] VIRA_WEBHOOK_KEY is not configured. Account provisioning for ticket #{ticket_id} refused.")
                   elif not (_webhook_key_matches(req, expected_key)
                             or (body_key and hmac.compare_digest(body_key.strip().encode(), expected_key.encode()))):
                       print(f"[Webhook Security] Missing/invalid webhook key from {req.remote}. Account provisioning for ticket #{ticket_id} refused. "
                             f"Headers received: {sorted(req.headers.keys())}")
                   else:
                       numeric_tid = "".join(filter(str.isdigit, str(ticket_id)))
                       if numeric_tid in _provisioning_in_progress:
                           print(f"[Webhook Approval] Provisioning already running for ticket #{numeric_tid}. Duplicate call ignored.")
                       else:
                           _provisioning_in_progress.add(numeric_tid)
                           try:
                               from accounts import verify_account_creation_ticket
                               ok, reason, account_request = await verify_account_creation_ticket(numeric_tid)
                           except Exception as v_ex:
                               ok, reason, account_request = False, f"verification error: {v_ex}", None
                           if ok:
                               provisioning_allowed = True
                           else:
                               _provisioning_in_progress.discard(numeric_tid)
                               print(f"[Webhook Approval] Account provisioning for ticket #{numeric_tid} skipped: {reason}")

               if provisioning_allowed:
                   print(f"[Webhook Approval] Approved Account Creation Ticket #{ticket_id} verified. Triggering automated Entra ID provisioning...")
                   first_name = account_request["first_name"]
                   last_name = account_request["last_name"]
                   proposed_upn = account_request["email"]
                   dept = account_request.get("department") or None
                   j_title = account_request.get("job_title") or None
                   req_email = payload.get("requester_email") or payload.get("email") or email

                   from accounts import provision_entra_user_and_license
                   import asyncio
                   provisioning_task = asyncio.create_task(provision_entra_user_and_license(
                       first_name=first_name,
                       last_name=last_name,
                       proposed_upn=proposed_upn,
                       department=dept,
                       job_title=j_title,
                       requester_email=req_email,
                       ticket_id="".join(filter(str.isdigit, str(ticket_id))),
                       display_name=account_request.get("display_name") or None,
                       office_location=account_request.get("office_location") or None,
                       usage_location=account_request.get("usage_location") or None
                   ))
                   provisioning_task.add_done_callback(
                       lambda _t, tid="".join(filter(str.isdigit, str(ticket_id))): _provisioning_in_progress.discard(tid))

               if not is_account_creation:
                   expected_key = environ.get("VIRA_WEBHOOK_KEY", "").strip()
                   key_ok = bool(expected_key) and (_webhook_key_matches(req, expected_key)
                                                    or bool(body_key and hmac.compare_digest(body_key.strip().encode(), expected_key.encode())))
                   lic_tid = "".join(filter(str.isdigit, str(ticket_id)))
                   if key_ok and lic_tid and lic_tid not in _provisioning_in_progress:
                       _provisioning_in_progress.add(lic_tid)
                       try:
                           from license_provisioning import verify_license_request_ticket, assign_requested_license
                           lic_ok, lic_reason, lic_request = await verify_license_request_ticket(lic_tid)
                       except Exception as l_ex:
                           lic_ok, lic_reason, lic_request = False, f"verification error: {l_ex}", None
                       if lic_ok:
                           import asyncio as _asyncio
                           print(f"[Webhook Approval] Approved licence request #{lic_tid} verified: {lic_request['license_name']} for {lic_request['user_email']}")
                           lic_task = _asyncio.create_task(assign_requested_license(lic_request))
                           lic_task.add_done_callback(lambda _t, tid=lic_tid: _provisioning_in_progress.discard(tid))
                       else:
                           _provisioning_in_progress.discard(lic_tid)
                           if lic_reason != "not a licence request":
                               print(f"[Webhook Approval] Licence request #{lic_tid} skipped: {lic_reason}")

                   # Power App access that needs approval first (e.g. ITWMS): call the app's flow now
                   pa_key = f"powerapp-{lic_tid}"
                   if key_ok and lic_tid and pa_key not in _provisioning_in_progress:
                       _provisioning_in_progress.add(pa_key)
                       try:
                           from powerapps_access import verify_approved_ticket, grant_after_approval
                           pa_ok, pa_reason, pa_request = await verify_approved_ticket(lic_tid)
                       except Exception as pa_ex:
                           pa_ok, pa_reason, pa_request = False, f"verification error: {pa_ex}", None
                       if pa_ok:
                           import asyncio as _asyncio
                           print(f"[Webhook Approval] Approved Power App access #{lic_tid} verified: {pa_request['app_name']} for {pa_request['user_email']}")
                           pa_task = _asyncio.create_task(grant_after_approval(pa_request))
                           pa_task.add_done_callback(lambda _t, k=pa_key: _provisioning_in_progress.discard(k))
                       else:
                           _provisioning_in_progress.discard(pa_key)
                           if not pa_reason.startswith("not a Power App access request"):
                               print(f"[Webhook Approval] Power App access #{lic_tid} skipped: {pa_reason}")

           if approval_id and not is_completed:
               from approvals import send_proactive_approval_card
               success = await send_proactive_approval_card(email, ticket_id, subject, approval_id, requester=requester)
           else:
               numeric_ticket_id = "".join(filter(str.isdigit, str(ticket_id)))

               fresh_domain = environ.get("FRESHSERVICE_DOMAIN", "bqubeglobalitsolution.freshservice.com")
               ticket_link = f"https://{fresh_domain}/helpdesk/tickets/{numeric_ticket_id}"

               prefix = "INC"
               ticket_str = str(ticket_id).lower()
               if "sr-" in ticket_str or "service request" in str(subject).lower():
                   prefix = "SR"
               elif "case-" in ticket_str or "case" in str(subject).lower():
                   prefix = "CASE"
               else:
                   try:
                       import os
                       from base64 import b64encode
                       import aiohttp
                       api_key = os.getenv("FRESHSERVICE_API_KEY")
                       domain = os.getenv("FRESHSERVICE_DOMAIN")
                       if api_key and domain:
                           fs_headers = {
                               "Authorization": "Basic " + b64encode(f"{api_key}:X".encode()).decode(),
                               "Content-Type": "application/json"
                           }
                           url = f"https://{domain}/api/v2/tickets/{numeric_ticket_id}"
                           async with aiohttp.ClientSession() as session:
                               async with session.get(url, headers=fs_headers, timeout=10) as fs_resp:
                                   if fs_resp.status == 200:
                                       t_data = await fs_resp.json()
                                       t_type = t_data.get("ticket", {}).get("type")
                                       if t_type:
                                           t_type_lower = str(t_type).lower().strip()
                                           if "service request" in t_type_lower:
                                               prefix = "SR"
                                           elif "case" in t_type_lower:
                                               prefix = "CASE"
                                           elif "incident" in t_type_lower:
                                               prefix = "INC"
                   except Exception as ex:
                       print(f"[Webhook Prefix Resolution Error] {ex}")

               display_id = f"{prefix}-{numeric_ticket_id}"

               if approval_status:

                   subject_str = f" ({subject})" if subject else ""

                   card_payload = {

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

                               "text": f"[{display_id}]({ticket_link})",

                               "weight": "Bolder",

                               "size": "Large"

                           },

                           {

                               "type": "TextBlock",

                               "text": f"Your ticket approval status has been updated to: **{approval_status}**{subject_str}.",

                               "wrap": True

                           }

                       ],

                       "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"

                   }

                   if comment:

                       card_payload["body"].append({

                           "type": "TextBlock",

                           "text": "Remarks:",

                           "weight": "Bolder",

                           "spacing": "Medium"

                       })

                       card_payload["body"].append({

                           "type": "TextBlock",

                           "text": str(comment),

                           "wrap": True,

                           "italic": True

                       })

               elif comment:

                   card_payload = {

                       "type": "AdaptiveCard",

                       "version": "1.3",

                       "body": [

                           {

                               "type": "TextBlock",

                               "text": "🔔 New Comment on Ticket",

                               "weight": "Bolder",

                               "size": "Medium",

                               "color": "Accent"

                           },

                           {

                               "type": "TextBlock",

                               "text": f"[{display_id}]({ticket_link})",

                               "weight": "Bolder",

                               "size": "Large"

                           },

                           {

                               "type": "TextBlock",

                               "text": str(subject),

                               "weight": "Bolder",

                               "wrap": True

                           },

                           {

                                "type": "TextBlock",

                                "text": f"Comment from {commenter}:" if commenter else "Comment:",

                                "weight": "Bolder",

                                "spacing": "Medium"

                            },

                           {

                               "type": "TextBlock",

                               "text": str(comment),

                               "wrap": True,

                               "italic": True

                           }

                       ],

                       "actions": [

                           {

                               "type": "Action.ShowCard",

                               "title": "Reply to ticket",

                               "card": {
                                    "type": "AdaptiveCard",
                                    "version": "1.3",
                                    "body": [

                                       {

                                           "type": "Input.Text",

                                           "id": "reply_body",

                                           "placeholder": "Type your reply here...",

                                           "isMultiline": True

                                       }

                                   ],

                                   "actions": [

                                       {

                                           "type": "Action.Submit",

                                           "title": "Send Reply",

                                           "style": "positive",

                                           "data": {

                                               "action": "reply_to_ticket_submit",

                                               "ticket_id": numeric_ticket_id

                                           }

                                       }

                                   ]

                               }

                           }

                       ],

                       "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"

                   }

               else:

                   subject_str = f" ({subject})" if subject else ""

                   card_payload = {

                       "type": "AdaptiveCard",

                       "version": "1.3",

                       "body": [

                           {

                               "type": "TextBlock",

                               "text": "🔔 Ticket Update Notification",

                               "weight": "Bolder",

                               "size": "Medium",

                               "color": "Accent"

                           },

                           {

                               "type": "TextBlock",

                               "text": f"[{display_id}]({ticket_link})",

                               "weight": "Bolder",

                               "size": "Large"

                           },

                           {

                               "type": "TextBlock",

                               "text": f"Your ticket status has been updated to: **{status}**{subject_str}.",

                               "wrap": True

                           }

                       ],

                       "actions": [

                           {

                               "type": "Action.ShowCard",

                               "title": "Reply to ticket",

                               "card": {
                                    "type": "AdaptiveCard",
                                    "version": "1.3",
                                    "body": [

                                       {

                                           "type": "Input.Text",

                                           "id": "reply_body",

                                           "placeholder": "Type your reply here...",

                                           "isMultiline": True

                                       }

                                   ],

                                   "actions": [

                                       {

                                           "type": "Action.Submit",

                                           "title": "Send Reply",

                                           "style": "positive",

                                           "data": {

                                               "action": "reply_to_ticket_submit",

                                               "ticket_id": numeric_ticket_id

                                           }

                                       }

                                   ]

                               }

                           }

                       ],

                       "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"

                   }

                               

               from notifications import send_proactive_notification

               success = await send_proactive_notification(email, "", card_payload=card_payload)

               

           if success:

               return Response(status=200, text="Notification sent successfully")

           else:

               return Response(status=404, text="User session not found")

       except Exception as e:

           import traceback

           traceback.print_exc()

           return Response(status=500, text="Internal server error")   # details stay in the server log (VAPT A3)



   async def approvals_action_handler(req: Request) -> Response:
       import json
       # Approving or rejecting acts on Freshservice as VIRA: only callers holding VIRA_WEBHOOK_KEY, in a header
       # (never in the link: a key in a URL ends up in browser history and logs).
       if not _webhook_authorised(req, "", "approvals"):
           return Response(status=401, content_type="application/json",
                           text=json.dumps({"status": "Error", "message": "Unauthorized"}))
       try:
           action = req.match_info.get("action")
           approval_id = req.match_info.get("approval_id")
           
           ticket_id = req.query.get("ticket_id") or req.query.get("ticket")
           remarks = req.query.get("remarks") or req.query.get("comment") or ""
           
           if req.method == "POST":
               if req.content_type == "application/json":
                   try:
                       body = await req.json()
                       if body:
                           if not ticket_id:
                               ticket_id = body.get("ticket_id") or body.get("ticket")
                           if not remarks:
                               remarks = body.get("remarks") or body.get("comment") or ""
                   except Exception:
                       pass
               else:
                   try:
                       form = await req.post()
                       if not ticket_id:
                           ticket_id = form.get("ticket_id") or form.get("ticket")
                       if not remarks:
                           remarks = form.get("remarks") or form.get("comment") or ""
                   except Exception:
                       pass
           
           from config import bot_storage
           if not ticket_id and approval_id:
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
                   map_key = f"approval_ticket_map_{approval_id}"
                   existing = await bot_storage.read([map_key], target_cls=SimpleStoreItem)
                   if existing and map_key in existing:
                       ticket_id = existing[map_key].store_item_to_json().get("ticket_id")
               except Exception as db_ex:
                   print(f"[approvals_action_handler] Database mapping check failed: {db_ex}")

           if not ticket_id:
               if req.method == "GET":
                   return Response(
                       status=400,
                       content_type="text/html",
                       text=f"""<!DOCTYPE html>
<html>
<head>
    <title>VIRA Approval Error</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: #f3f4f6; color: #1f2937; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
        .card {{ background: white; padding: 40px; border-radius: 12px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); text-align: center; max-width: 400px; }}
        h1 {{ color: #ef4444; margin-top: 0; }}
        p {{ color: #4b5563; font-size: 16px; line-height: 1.5; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>❌ Missing Ticket ID</h1>
        <p>Please provide the ticket ID using the query parameter (e.g. ?ticket_id=123) or verify the mapping.</p>
    </div>
</body>
</html>"""
                   )
               return Response(
                   status=400,
                   content_type="application/json",
                   text=json.dumps({
                       "status": "Error",
                       "message": "Missing ticket_id. Please pass it as a query parameter (e.g. ?ticket_id=123) or in the request body."
                   })
               )
               
           clean_ticket_id = "".join(filter(str.isdigit, str(ticket_id)))
           clean_approval_id = "".join(filter(str.isdigit, str(approval_id)))
           
           if action == "reject" and req.method == "GET" and not remarks.strip():
               return Response(
                   status=200,
                   content_type="text/html",
                   text=f"""<!DOCTYPE html>
<html>
<head>
    <title>VIRA Rejection Remarks</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: #f3f4f6; color: #1f2937; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
        .card {{ background: white; padding: 40px; border-radius: 12px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); text-align: left; width: 400px; }}
        h1 {{ color: #ef4444; margin-top: 0; text-align: center; }}
        p {{ color: #4b5563; font-size: 14px; line-height: 1.5; }}
        textarea {{ width: 100%; height: 100px; padding: 10px; border: 1px solid #d1d5db; border-radius: 6px; box-sizing: border-box; resize: none; font-size: 14px; }}
        .btn {{ display: block; width: 100%; margin-top: 20px; padding: 12px; background: #ef4444; color: white; border: none; border-radius: 6px; font-size: 16px; font-weight: 600; cursor: pointer; text-align: center; }}
        .btn:hover {{ background: #dc2626; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>❌ Reject Ticket #{clean_ticket_id}</h1>
        <p>Remarks or reason for rejection are <b>mandatory</b> to complete this request.</p>
        <form method="POST">
            <textarea name="remarks" required placeholder="Type the rejection remarks/comments here..."></textarea>
            <button type="submit" class="btn">Confirm Rejection</button>
        </form>
    </div>
</body>
</html>"""
               )
               
           if action == "reject" and not remarks.strip():
               return Response(
                   status=400,
                   content_type="application/json",
                   text=json.dumps({
                       "status": "Error",
                       "message": "Approver remarks/comments are mandatory for rejections."
                   })
               )
               
           status_id = 1 if action == "approve" else 2
           payload = {
               "approval_status": status_id
           }
           
           from clients import freshservice_request
           res = await freshservice_request("PUT", f"tickets/{clean_ticket_id}/approvals/{clean_approval_id}", payload)
           if not (isinstance(res, dict) and "error" in res):
               if remarks.strip():
                   try:
                       note_payload = {
                           "body": f"<b>Approval Remarks:</b> {html.escape(remarks.strip())}",   # VAPT A4
                           "private": True
                       }
                       await freshservice_request("POST", f"tickets/{clean_ticket_id}/notes", note_payload)
                   except Exception as e_note:
                       print(f"[API Approval Note Error] {e_note}")
           if isinstance(res, dict) and "error" in res:
               err_msg = res.get('error')
               if req.method == "GET" or (req.method == "POST" and req.content_type != "application/json"):
                   return Response(
                       status=400,
                       content_type="text/html",
                       text=f"""<!DOCTYPE html>
<html>
<head>
    <title>VIRA Approval Error</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: #f3f4f6; color: #1f2937; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
        .card {{ background: white; padding: 40px; border-radius: 12px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); text-align: center; max-width: 400px; }}
        h1 {{ color: #ef4444; margin-top: 0; }}
        p {{ color: #4b5563; font-size: 16px; line-height: 1.5; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>❌ Action Failed</h1>
        <p>Freshservice API returned: <b>{html.escape(str(err_msg))}</b></p>
    </div>
</body>
</html>"""
                   )
               return Response(
                   status=400,
                   content_type="application/json",
                   text=json.dumps({
                       "status": "Error",
                       "message": f"Freshservice API rejected action: {err_msg}",
                       "details": res.get("details")
                   })
               )
               
           if req.method == "GET" or (req.method == "POST" and req.content_type != "application/json"):
               color = "#10b981" if action == "approve" else "#ef4444"
               status_title = "Approved Successfully" if action == "approve" else "Rejected Successfully"
               return Response(
                   status=200,
                   content_type="text/html",
                   text=f"""<!DOCTYPE html>
<html>
<head>
    <title>VIRA Success</title>
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: #f3f4f6; color: #1f2937; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
        .card {{ background: white; padding: 40px; border-radius: 12px; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1); text-align: center; max-width: 400px; }}
        h1 {{ color: {color}; margin-top: 0; }}
        p {{ color: #4b5563; font-size: 16px; line-height: 1.5; }}
    </style>
</head>
<body>
    <div class="card">
        <h1>✅ {status_title}</h1>
        <p>Ticket #<b>{clean_ticket_id}</b> has been successfully {action}d.</p>
        <p>You can close this tab now.</p>
    </div>
</body>
</html>"""
               )
               
           return Response(
               status=200,
               content_type="application/json",
               text=json.dumps({
                   "status": "Success",
                   "message": f"Ticket #{clean_ticket_id} has been successfully {action}d."
               })
           )
       except Exception as e:
           print(f"[approvals_action_handler] {type(e).__name__}: {e}")   # details stay in the server log (VAPT A3)
           return Response(
               status=500,
               content_type="application/json",
               text=json.dumps({
                   "status": "Error",
                   "message": "Internal server error"
               })
           )


   @middleware

   async def custom_auth_middleware(request, handler):

       if request.path.startswith("/api/messages"):

           return await jwt_authorization_middleware(request, handler)

       return await handler(request)



   async def security_headers(request, response):
       """Browser security headers on every response (VAPT A9), added just before it is sent: pages, files, live chat
       streams, redirects and errors alike. Nothing embeds VIRA's pages from another site, so framing is same-origin only.
       A Content-Security-Policy for scripts comes later, once tested against every page."""
       response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
       response.headers.setdefault("X-Content-Type-Options", "nosniff")
       response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
       response.headers.setdefault("Content-Security-Policy", "frame-ancestors 'self'")
       response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
       response.headers["Server"] = "VIRA"     # instead of "Python/3.x aiohttp/3.x": no versions for an attacker to target

   APP = Application(middlewares=[custom_auth_middleware])
   APP.on_response_prepare.append(security_headers)

   async def start_poller(app):
       import asyncio
       try:
           from notifications import notification_poller_task
           app['poller_task'] = asyncio.create_task(notification_poller_task())
       except Exception as e:
           print(f"[Poller Startup Error] {e}")

   async def clean_poller(app):
       if 'poller_task' in app:
           app['poller_task'].cancel()

   APP.on_startup.append(start_poller)

   async def start_password_reminders(app):
       import asyncio
       try:
           import password_reminder
           app['password_reminder_task'] = asyncio.create_task(password_reminder.daily_loop())
       except Exception as e:
           print(f"[Password Reminder Startup Error] {e}")

   APP.on_startup.append(start_password_reminders)

   async def start_daily_greetings(app):
       import asyncio
       try:
           import daily_greeting
           app['daily_greeting_task'] = asyncio.create_task(daily_greeting.daily_loop())
       except Exception as e:
           print(f"[Daily Greeting Startup Error] {e}")

   APP.on_startup.append(start_daily_greetings)

   async def start_sharepoint_group_sync(app):
       import asyncio
       try:
           import sharepoint_group_sync
           app['sharepoint_group_sync_task'] = asyncio.create_task(sharepoint_group_sync.loop())
       except Exception as e:
           print(f"[SharePoint Sync Startup Error] {e}")

   APP.on_startup.append(start_sharepoint_group_sync)

   async def start_sign_reminders(app):
       import asyncio
       try:
           import sign_module
           app['sign_reminder_task'] = asyncio.create_task(sign_module.reminder_loop())
       except Exception as e:
           print(f"[VIRA Sign Startup Error] {e}")

   APP.on_startup.append(start_sign_reminders)
   APP.on_cleanup.append(clean_poller)

   APP.router.add_post("/api/messages", entry_point)

   APP.router.add_get("/api/messages", lambda _: Response(status=200))

   APP.router.add_post("/api/notification", notification_handler)

   APP.router.add_post("/api/approvals/{approval_id}/{action:(approve|reject)}", approvals_action_handler)

   APP.router.add_get("/api/approvals/{approval_id}/{action:(approve|reject)}", approvals_action_handler)

   import web_auth
   import flipbook_module
   import webchat_module
   web_auth.add_routes(APP)                                    # Microsoft sign-in for the web pages
   flipbook_module.add_routes(APP)
   webchat_module.add_routes(APP, agent_application)           # VIRA web app at /app
   import idp_mcp
   idp_mcp.setup(APP)                                          # IDP MCP server at /mcp/idp

   

   APP["agent_configuration"] = auth_configuration

   APP["agent_app"] = agent_application

   APP["adapter"] = agent_application.adapter



   try:

      run_app(APP, host=environ.get("HOST", "0.0.0.0"), port=int(environ.get("PORT", 3978)))

   except Exception as error:

      raise error

