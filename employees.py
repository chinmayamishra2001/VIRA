import os
import aiohttp
import re
import urllib.parse
from microsoft_agents.activity import Activity, ActivityTypes, Attachment
from microsoft_agents.hosting.core import TurnContext
from clients import get_graph_token
from executive_protection import is_protected
from bounded_cache import BoundedDict


async def fetch_employee_details(query: str) -> dict:
    token = await get_graph_token()
    if not token:
        print("[Graph API] Could not retrieve access token.")
        return {}
        
    import urllib.parse
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    
    is_email = "@" in query
    user_data = None
    
    try:
        async with aiohttp.ClientSession() as session:
            if is_email:
                encoded_query = urllib.parse.quote(query.strip())
                user_url = f"https://graph.microsoft.com/v1.0/users/{encoded_query}?$select=id,displayName,mail,userPrincipalName,mobilePhone,department,officeLocation,companyName,employeeId,jobTitle,businessPhones"
                async with session.get(user_url, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        user_data = await resp.json()
            
            if not user_data:
                escaped_query = query.replace("'", "''").strip()
                url = f"https://graph.microsoft.com/v1.0/users?$filter=employeeId eq '{escaped_query}'&$select=id,displayName,mail,userPrincipalName,mobilePhone,department,officeLocation,companyName,employeeId,jobTitle,businessPhones"
                async with session.get(url, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        res_json = await resp.json()
                        users = res_json.get("value", [])
                        if users:
                            user_data = users[0]
                
                if not user_data:
                    url = f"https://graph.microsoft.com/v1.0/users?$filter=startswith(displayName, '{escaped_query}') or displayName eq '{escaped_query}'&$select=id,displayName,mail,userPrincipalName,mobilePhone,department,officeLocation,companyName,employeeId,jobTitle,businessPhones"
                    async with session.get(url, headers=headers, timeout=10) as resp:
                        if resp.status == 200:
                            res_json = await resp.json()
                            users = res_json.get("value", [])
                            if users:
                                user_data = users[0]
                                
                if not user_data:
                    url = f"https://graph.microsoft.com/v1.0/users?$filter=startswith(jobTitle, '{escaped_query}') or jobTitle eq '{escaped_query}'&$select=id,displayName,mail,userPrincipalName,mobilePhone,department,officeLocation,companyName,employeeId,jobTitle,businessPhones"
                    async with session.get(url, headers=headers, timeout=10) as resp:
                        if resp.status == 200:
                            res_json = await resp.json()
                            users = res_json.get("value", [])
                            if users:
                                user_data = users[0]
                                
                if not user_data:
                    url = f"https://graph.microsoft.com/v1.0/users?$filter=startswith(department, '{escaped_query}') or department eq '{escaped_query}'&$select=id,displayName,mail,userPrincipalName,mobilePhone,department,officeLocation,companyName,employeeId,jobTitle,businessPhones"
                    async with session.get(url, headers=headers, timeout=10) as resp:
                        if resp.status == 200:
                            res_json = await resp.json()
                            users = res_json.get("value", [])
                            if users:
                                user_data = users[0]
                                
            if user_data:
                resolved_email = user_data.get("mail") or user_data.get("userPrincipalName") or query
                if is_protected([resolved_email, user_data.get("mail"), user_data.get("userPrincipalName")]):
                    return {}
                biz_phones = user_data.get("businessPhones") or []
                work_phone = biz_phones[0] if biz_phones else "N/A"
                emp_details = {
                    "employee_id": user_data.get("employeeId") or "",
                    "full_name": user_data.get("displayName") or "",
                    "company_email_id": resolved_email,
                    "primary_mobile_number": user_data.get("mobilePhone") or "",
                    "work_phone": work_phone,
                    "department_name": user_data.get("department") or "",
                    "office_location": user_data.get("officeLocation") or "",
                    "accounting_company": user_data.get("companyName") or "",
                    "job_title": user_data.get("jobTitle") or "",
                    "attendance_shift": "",
                    "hod_mail": "",
                    "manager_email": ""
                }
                
                encoded_resolved_email = urllib.parse.quote(resolved_email.strip())
                manager_url = f"https://graph.microsoft.com/v1.0/users/{encoded_resolved_email}/manager?$select=mail"
                async with session.get(manager_url, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        mgr_data = await resp.json()
                        mgr_email = mgr_data.get("mail") or ""
                        emp_details["manager_email"] = mgr_email
                        
                        if mgr_email:
                            try:
                                encoded_mgr_email = urllib.parse.quote(mgr_email.strip())
                                hod_url = f"https://graph.microsoft.com/v1.0/users/{encoded_mgr_email}/manager?$select=mail"
                                async with session.get(hod_url, headers=headers, timeout=10) as hod_resp:
                                    if hod_resp.status == 200:
                                        hod_data = await hod_resp.json()
                                        emp_details["hod_mail"] = hod_data.get("mail") or ""
                            except Exception as e_hod:
                                print(f"[Graph API HOD Fetch Exception] {e_hod}")
                        
                return emp_details
    except Exception as e:
        print(f"[Graph API User Search Exception] {str(e)}")
        
    return {}

_user_email_cache = BoundedDict(20000)

async def get_current_user_email(context: TurnContext, history: list) -> str:
    from_property = getattr(context.activity, "from_property", None)
    aad_id = getattr(from_property, "aad_object_id", None) if from_property else None
    # Agents Playground sends a fake AAD ID ("00000000-0000-0000-0000-0000000000020"), not all zeros.
    is_placeholder_id = (not aad_id) or str(aad_id).replace("-", "").lstrip("0") in ("", "20")
    test_email = os.getenv("TEST_USER_EMAIL", "").strip().lower()
    # Only the local Agents Playground may use TEST_USER_EMAIL: it calls in from localhost, real Teams always calls
    # in from Microsoft's servers, and web app users are signed in with a real Microsoft account (real AAD ID).
    service_host = (urllib.parse.urlparse(str(getattr(context.activity, "service_url", "") or "")).hostname or "").lower()
    if is_placeholder_id and test_email and service_host in ("localhost", "127.0.0.1", "::1"):
        print(f"[Local Test] Using TEST_USER_EMAIL: {test_email}")
        return test_email

    if aad_id:
        if aad_id in _user_email_cache:
            print(f"[Security Cache] Found cached email for AAD ID {aad_id}: {_user_email_cache[aad_id]}")
            return _user_email_cache[aad_id]
            
        token = await get_graph_token()
        if token:
            headers = {"Authorization": f"Bearer {token}"}
            url = f"https://graph.microsoft.com/v1.0/users/{aad_id}?$select=mail,userPrincipalName"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(url, headers=headers, timeout=10) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            email = data.get("mail") or data.get("userPrincipalName")
                            if email:
                                clean_email = email.lower().strip()
                                _user_email_cache[aad_id] = clean_email
                                print(f"[Security] Resolved and cached UPN/Email from Graph API: {clean_email}")
                                return clean_email
            except Exception as e:
                print(f"[Security] Graph UPN retrieval failed: {e}")
    if aad_id and not is_placeholder_id:
        # A signed-in Teams or web app user whose Graph lookup failed: never trust typed emails.
        return None

    email_pattern = r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}'
    for msg in reversed(history):
        if msg and isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content", "")
            matches = re.findall(email_pattern, content)
            if matches:
                print(f"[Security] Resolved Email from history fallback: {matches[-1]}")
                return matches[-1].lower().strip()
                
    return None

def is_verified_email(context: TurnContext, email: str) -> bool:
    """True only when the email came from Microsoft 365 (or the web sign-in) for this sender's account id,
    not from an address someone typed in the chat. Mailbox and approval tools need this."""
    from_property = getattr(context.activity, "from_property", None)
    aad_id = getattr(from_property, "aad_object_id", None) if from_property else None
    known = _user_email_cache.get(aad_id) if aad_id else None
    return bool(known and email and str(known).lower().strip() == str(email).lower().strip())

async def send_employee_details_card(context: TurnContext, employee_data: dict):
    facts = []
    
    hod = str(employee_data.get("hod_mail") or "").strip()
    mgr = str(employee_data.get("manager_email") or "").strip()
    
    field_mappings = [
        ("Employee ID", "employee_id"),
        ("Full Name", "full_name"),
        ("Job Title", "job_title"),
        ("Email", "company_email_id"),
        ("Mobile Number", "primary_mobile_number"),
        ("Work Phone", "work_phone"),
        ("Department", "department_name"),
        ("Location", "office_location"),
        ("Accounting Company", "accounting_company"),
        ("Shift", "attendance_shift")
    ]
    for title, key in field_mappings:
        val = employee_data.get(key)
        if val:
            facts.append({"title": title, "value": str(val).strip()})
            
    if hod and mgr and hod.lower() == mgr.lower():
        facts.append({"title": "HOD & Manager Email", "value": hod})
    else:
        if hod:
            facts.append({"title": "HOD Email", "value": hod})
        if mgr:
            facts.append({"title": "Manager Email", "value": mgr})
            
    card_payload = {
        "type": "AdaptiveCard",
        "version": "1.3",
        "body": [
            {
                "type": "TextBlock",
                "text": "👤 Employee Details",
                "weight": "Bolder",
                "size": "Medium",
                "color": "Accent"
            },
            {
                "type": "FactSet",
                "facts": facts,
                "spacing": "Medium"
            }
        ],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
    }
    card_attachment = Attachment(
        content_type="application/vnd.microsoft.card.adaptive",
        content=card_payload
    )
    await context.send_activity(Activity(type=ActivityTypes.message, attachments=[card_attachment]))


async def handle_get_employee_details(turn, tool_call):
    tool_result = {}
    search_query = tool_call.get("search_query") or tool_call.get("email")
    if not search_query and turn.current_user_email:
        search_query = turn.current_user_email
    if search_query:
        emp_details = await fetch_employee_details(search_query)
        if emp_details:
            tool_result = emp_details
            turn.card_employee_data = emp_details
            turn.cards_to_send.append(("employee", emp_details))
        else:
            tool_result = {"error": f"No employee details found for '{search_query}'."}
    else:
        tool_result = {"error": "Missing search_query"}
    return tool_result

async def handle_search_users(turn, tool_call):
    import urllib.parse
    tool_result = {}
    query = tool_call.get("search_query")
    job_title = tool_call.get("job_title")
    department = tool_call.get("department")

    if department:
        dep_lower = department.strip().lower()
        if dep_lower in ["ict", "it"]:
            department = "Information Communication & Technology"
        elif dep_lower == "hr":
            department = "Human Resources"
        elif dep_lower == "hse":
            department = "Health, Safety"

    token = await get_graph_token()
    if token:
        import urllib.parse
        filters = []
        if query:
            escaped_query = query.replace("'", "''")
            filters.append(f"(startswith(displayName,'{escaped_query}') or startswith(mail,'{escaped_query}') or startswith(userPrincipalName,'{escaped_query}'))")
        if job_title:
            escaped_jt = job_title.replace("'", "''")
            filters.append(f"startswith(jobTitle,'{escaped_jt}')")
        if department:
            escaped_dept = department.replace("'", "''")
            filters.append(f"startswith(department,'{escaped_dept}')")

        filter_clause = " and ".join(filters) if filters else "displayName ne null"
        encoded_filter = urllib.parse.quote(filter_clause)

        url = f"https://graph.microsoft.com/v1.0/users?$filter={encoded_filter}&$select=displayName,mail,userPrincipalName,department,jobTitle,officeLocation,city,country,companyName,mobilePhone,businessPhones&$top=999"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "ConsistencyLevel": "eventual"
        }
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=15) as resp:
                if resp.status == 200:
                    res_data = await resp.json()
                    users = []
                    for u in res_data.get("value", []):
                        if is_protected([u.get("mail"), u.get("userPrincipalName")]):
                            continue
                        users.append({
                            "displayName": u.get("displayName"),
                            "mail": u.get("mail") or u.get("userPrincipalName"),
                            "jobTitle": u.get("jobTitle"),
                            "department": u.get("department"),
                            "officeLocation": u.get("officeLocation"),
                            "city": u.get("city"),
                            "country": u.get("country"),
                            "companyName": u.get("companyName"),
                            "mobilePhone": u.get("mobilePhone"),
                            "businessPhones": u.get("businessPhones")
                        })
                    tool_result = {"users": users}
                else:
                    err_txt = await resp.text()
                    tool_result = {"error": f"Failed to search directory: {resp.status}", "details": err_txt}
    else:
        tool_result = {"error": "Failed to authenticate with Microsoft Graph API."}
    return tool_result
