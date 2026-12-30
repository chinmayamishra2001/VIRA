import aiohttp
import os
import re
import urllib.parse
from clients import freshservice_request, get_graph_token
from notifications import send_proactive_notification
from microsoft_agents.activity import Activity
from microsoft_agents.activity import ActivityTypes
from microsoft_agents.activity import Attachment


async def check_upn_available(upn: str) -> str:
    token = await get_graph_token()
    if not token:
        return upn
    
    headers = {"Authorization": f"Bearer {token}"}
    base_upn = upn.strip().lower()
    if "@" in base_upn:
        prefix, domain = base_upn.split("@", 1)
    else:
        prefix, domain = base_upn, "bqubeglobal.com"
        
    candidate_upn = f"{prefix}@{domain}"
    counter = 1
    
    async with aiohttp.ClientSession() as session:
        while counter <= 50:
            encoded_upn = urllib.parse.quote(candidate_upn)
            url = f"https://graph.microsoft.com/v1.0/users?$filter=userPrincipalName eq '{encoded_upn}' or mail eq '{encoded_upn}'&$select=id"
            try:
                async with session.get(url, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        users = data.get("value", [])
                        if not users:
                            return candidate_upn
                        counter += 1
                        candidate_upn = f"{prefix}{counter}@{domain}"
                    else:
                        return candidate_upn
            except Exception as ex:
                print(f"[check_upn_available Error] {ex}")
                return candidate_upn
    return candidate_upn

async def get_available_license_sku() -> str:
    wanted = [x.strip().upper() for x in os.getenv("PROVISIONING_LICENSE_SKUS", "EXCHANGESTANDARD,STANDARDPACK").split(",") if x.strip()]
    token = await get_graph_token()
    if not token:
        print("[Provisioning] License lookup failed: no Graph token")
        return None

    headers = {"Authorization": f"Bearer {token}"}
    url = "https://graph.microsoft.com/v1.0/subscribedSkus"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status != 200:
                    print(f"[Provisioning] License lookup failed: Graph HTTP {resp.status} {(await resp.text())[:200]}")
                    return None
                skus = {str(s.get("skuPartNumber", "")).upper(): s for s in (await resp.json()).get("value", [])}
        for part in wanted:
            sku = skus.get(part)
            if not sku or sku.get("capabilityStatus") != "Enabled":
                continue
            free = int((sku.get("prepaidUnits") or {}).get("enabled", 0)) - int(sku.get("consumedUnits", 0))
            if free > 0:
                print(f"[Provisioning] Selected License SKU: {part} (ID: {sku.get('skuId')}) | Free seats: {free}")
                return sku.get("skuId")
        print(f"[Provisioning] No free seats in configured licenses: {', '.join(wanted)}")
    except Exception as ex:
        print(f"[get_available_license_sku Error] {ex}")
    return None

async def create_entra_id_user(first_name: str, last_name: str, upn: str, department: str = None, job_title: str = None,
                               display_name: str = None, office_location: str = None, usage_location: str = None) -> tuple:
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to acquire Microsoft Graph Access Token"}, None

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }

    import secrets
    import string
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    temp_password = "Temp" + "".join(secrets.choice(alphabet) for _ in range(12)) + "1!"

    display_name = (display_name or f"{first_name} {last_name}").strip()
    clean_fn = re.sub(r"[^a-zA-Z0-9]", "", first_name.lower())
    clean_ln = re.sub(r"[^a-zA-Z0-9]", "", last_name.lower())
    mail_nickname = re.sub(r"[^a-z0-9._-]", "", upn.split("@", 1)[0].lower()) or (f"{clean_fn}.{clean_ln}" if clean_ln else clean_fn)

    payload = {
        "accountEnabled": True,
        "displayName": display_name,
        "givenName": first_name,
        "surname": last_name,
        "mailNickname": mail_nickname,
        "userPrincipalName": upn,
        "passwordProfile": {
            "forceChangePasswordNextSignIn": True,
            "password": temp_password
        }
    }
    if not last_name:
        payload.pop("surname")
    if office_location:
        payload["officeLocation"] = office_location
    if usage_location:
        payload["usageLocation"] = usage_location
    if department:
        payload["department"] = department
    if job_title:
        payload["jobTitle"] = job_title

    print(f"[Provisioning] Creating Entra ID user: UPN={upn}, DisplayName={display_name} | Password: [REDACTED]")

    url = "https://graph.microsoft.com/v1.0/users"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                res_json = await resp.json()
                if resp.status in [200, 201]:
                    print(f"[Provisioning] Entra ID User created successfully. AAD ID: {res_json.get('id')}")
                    return res_json, temp_password
                else:
                    err_msg = res_json.get("error", {}).get("message", f"HTTP {resp.status}")
                    print(f"[Provisioning Error] Failed to create Entra ID user: {err_msg}")
                    return {"error": err_msg}, None
    except Exception as ex:
        print(f"[create_entra_id_user Exception] {ex}")
        return {"error": str(ex)}, None

async def assign_m365_license(user_id: str, sku_id: str) -> dict:
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to acquire Microsoft Graph Access Token"}

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    url = f"https://graph.microsoft.com/v1.0/users/{user_id}/assignLicense"
    payload = {
        "addLicenses": [{"skuId": sku_id}],
        "removeLicenses": []
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                res_json = await resp.json()
                if resp.status in [200, 201]:
                    print(f"[Provisioning] M365 License SKU {sku_id} assigned successfully to user {user_id}")
                    return res_json
                else:
                    err_msg = res_json.get("error", {}).get("message", f"HTTP {resp.status}")
                    print(f"[Provisioning License Error] Failed to assign license: {err_msg}")
                    return {"error": err_msg}
    except Exception as ex:
        print(f"[assign_m365_license Exception] {ex}")
        return {"error": str(ex)}

_EMAIL_RE = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
_MAILBOX_NAME_RE = r"[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?"

ACCOUNT_FORM_FIELDS = [
    ("requested_email", "Requested Email ID", True, "e.g. jane.doe@bqubeglobal.com"),
    ("first_name", "First Name", True, "e.g. Jane"),
    ("last_name", "Last Name", True, "e.g. Doe"),
    ("department", "Department", True, "e.g. Finance"),
    ("job_title", "Job Title", True, "e.g. Accountant"),
    ("office", "Office (Country)", True, "Search office"),
    ("building", "Building", False, "Search building (if the office has buildings)"),
    ("purpose", "Purpose / Description", True, "Why is this account needed?"),
]
CONFIRM_ACTION = "confirm_account_creation"
EDIT_ACTION = "edit_account_creation"


def allowed_mailbox_domains() -> list:
    return [d.strip().lower() for d in os.getenv("ALLOWED_MAILBOX_DOMAINS", "bqubeglobal.com").split(",") if d.strip()]


def requested_email_error(email: str) -> str:
    domains = allowed_mailbox_domains()
    allowed = ", ".join("@" + d for d in domains)
    local, at, domain = str(email or "").strip().lower().rpartition("@")
    if not at or not local:
        return f"Requested Email ID must be a full address ending with {allowed}"
    if domain not in domains:
        return f"Requested Email ID must use our company domain ({allowed}); '@{domain}' is not allowed"
    if not re.fullmatch(_MAILBOX_NAME_RE, local) or ".." in local:
        return ("Requested Email ID can only use letters, numbers, dots (.), hyphens (-) and underscores (_), "
                "and must start and end with a letter or number")
    return ""


_fs_locations_cache = {"data": None, "at": 0.0}

async def get_freshservice_locations() -> dict:
    import html
    import time
    if _fs_locations_cache["data"] and time.time() - _fs_locations_cache["at"] < 6 * 3600:
        return _fs_locations_cache["data"]
    workspace_id = os.getenv("FRESHSERVICE_WORKSPACE_ID", "55")
    res = await freshservice_request("GET", f"ticket_form_fields?workspace_id={workspace_id}")
    tree = {}
    for f in (res.get("ticket_fields") or []) if isinstance(res, dict) else []:
        if f.get("name") != "country":
            continue
        for c in f.get("choices") or []:
            offices = {}
            for o in c.get("nested_options") or []:
                offices[html.unescape(str(o.get("value")))] = [html.unescape(str(b.get("value"))) for b in (o.get("nested_options") or [])]
            tree[html.unescape(str(c.get("value")))] = offices
    if tree:
        _fs_locations_cache.update(data=tree, at=time.time())
    return tree or _fs_locations_cache["data"] or {}

def resolve_form_location(office_value: str, building_value: str, locations: dict) -> tuple:
    country, _, office = str(office_value or "").partition("|")
    if country in locations and not locations[country] and not office:
        return country, "", "", ""
    if not office or office not in (locations.get(country) or {}):
        return "", "", "", "Please choose an Office from the list"
    buildings = locations[country][office]
    b_office, _, building = str(building_value or "").partition("|")
    if buildings and not building:
        return country, office, "", f"Please choose a Building for {office}"
    if building and (b_office != office or building not in buildings):
        return country, office, "", f"The selected building is not in {office}; please choose a building of {office}"
    return country, office, building, ""

def build_account_creation_form(prefill: dict = None, error: str = "", locations: dict = None) -> dict:
    prefill = prefill or {}
    locations = locations or {}
    domains = allowed_mailbox_domains()
    allowed = ", ".join("@" + d for d in domains)
    body = [
        {"type": "TextBlock", "text": "📧 New Email ID Request", "weight": "Bolder", "size": "Medium", "color": "Accent"},
        {"type": "TextBlock", "text": "Fill in the details of the **new user**. Fields marked * are required. "
                                      "You can check everything before the ticket is created.", "wrap": True},
    ]
    if error:
        body.append({"type": "TextBlock", "text": f"⚠️ {error}", "wrap": True, "color": "Attention", "weight": "Bolder"})
    office_choices = [{"title": f"{office} ({country})", "value": f"{country}|{office}"}
                      for country, offices in locations.items() for office in offices]
    office_choices += [{"title": f"{country} (no office list)", "value": f"{country}|"} for country, offices in locations.items() if not offices]
    building_choices = [{"title": f"{building}, {office}", "value": f"{office}|{building}"}
                        for offices in locations.values() for office, buildings in offices.items() for building in buildings]
    for fid, label, required, placeholder in ACCOUNT_FORM_FIELDS:
        if fid in ("office", "building") and (office_choices if fid == "office" else building_choices):
            body.append({"type": "Input.ChoiceSet", "id": fid, "label": label, "style": "filtered", "placeholder": placeholder,
                         "isRequired": required, "errorMessage": f"{label} is required", "value": str(prefill.get(fid) or ""),
                         "choices": office_choices if fid == "office" else building_choices})
            continue
        field = {"type": "Input.Text", "id": fid, "label": label, "placeholder": placeholder, "value": str(prefill.get(fid) or ""),
                 "isRequired": required, "errorMessage": f"{label} is required", "maxLength": 200 if fid == "purpose" else 100}
        if fid == "purpose":
            field["isMultiline"] = True
        if fid == "requested_email":
            field["style"] = "Email"
            field["regex"] = (r"^\s*[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9])?@(?:"
                              + "|".join(re.escape(d) for d in domains) + r")\s*$")
            field["errorMessage"] = f"Use only letters, numbers, dots, hyphens or underscores, ending with {allowed}"
        body.append(field)
    body.append({"type": "TextBlock", "wrap": True, "isSubtle": True, "size": "Small", "spacing": "Medium",
                 "text": "🔒 No password needed: a secure temporary password is generated automatically after approval, "
                         "shared only with you, and must be changed at first sign-in."})
    return {
        "type": "AdaptiveCard", "version": "1.5", "body": body,
        "actions": [{"type": "Action.Submit", "title": "Review Request", "data": {"action": "submit_account_creation_form"}}],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
    }


def _account_facts(form: dict, place: tuple) -> list:
    country, office, building = place
    return ([{"title": label, "value": form[fid]} for fid, label, *_ in ACCOUNT_FORM_FIELDS if fid not in ("office", "building")]
            + [{"title": "Display Name", "value": f"{form['first_name']} {form['last_name']}"},
               {"title": "Country", "value": country}, {"title": "Office", "value": office or "N/A"},
               {"title": "Building", "value": building or "N/A"}])


def build_account_preview_card(form: dict, place: tuple) -> dict:
    data = {fid: form[fid] for fid, *_ in ACCOUNT_FORM_FIELDS}
    return {
        "type": "AdaptiveCard", "version": "1.5",
        "body": [
            {"type": "TextBlock", "text": "📧 Please confirm the New Email ID Request", "weight": "Bolder", "size": "Medium", "color": "Accent"},
            {"type": "TextBlock", "wrap": True, "text": f"**{form['requested_email']}** is available. Check the details below. "
                                                        "The ticket is created only after you confirm."},
            {"type": "FactSet", "facts": _account_facts(form, place)},
        ],
        "actions": [{"type": "Action.Submit", "title": "Confirm and Create Ticket", "style": "positive", "data": dict(data, action=CONFIRM_ACTION)},
                    {"type": "Action.Submit", "title": "Edit", "data": dict(data, action=EDIT_ACTION)}],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
    }

def extract_requested_account(ticket: dict, requester_email: str = "") -> tuple:
    import html
    subject = str(ticket.get("subject") or "")
    desc = str(ticket.get("description_text") or "") or re.sub(r"<[^>]+>", "\n", html.unescape(str(ticket.get("description") or "")))
    text = subject + "\n" + desc
    allowed_domains = allowed_mailbox_domains()

    m = re.search(r"requested\s+e-?mail(?:\s+id|\s+address)?\s*[:\-]\s*(" + _EMAIL_RE + ")", text, re.IGNORECASE)
    if m:
        email = m.group(1)
    else:
        requester = (requester_email or "").strip().lower()
        found = {e.lower() for e in re.findall(_EMAIL_RE, text)}
        found = {e for e in found if e != requester and e.split("@", 1)[1] in allowed_domains}
        if len(found) != 1:
            return None, ("no 'Requested Email ID:' line in the ticket and " +
                          ("no company address found" if not found else f"several addresses found {sorted(found)}"))
        email = found.pop()
    email = email.strip().strip(".").lower()
    local, domain = email.split("@", 1)
    if domain not in allowed_domains:
        return None, f"requested domain '{domain}' is not allowed (allowed: {', '.join(allowed_domains)})"
    if not re.fullmatch(_MAILBOX_NAME_RE, local) or ".." in local:
        return None, f"requested address '{email}' is not a valid mailbox name"

    def field(*labels):
        for label in labels:
            m = re.search(r"(?:^|\n)\s*" + label + r"\s*:\s*([^\n\r]*)", text, re.IGNORECASE)
            if m and m.group(1).strip():
                return re.sub(r"\s+", " ", m.group(1)).strip()[:100]
        return ""

    def clean_name(value):
        return re.sub(r"[^A-Za-z .'\-]", "", value).strip()

    first_name = clean_name(field(r"first\s+name"))
    last_name = clean_name(field(r"last\s+name", r"surname"))
    display_name = re.sub(r"[^A-Za-z0-9 .'()&\-]", "", field(r"display\s+name")).strip()
    if not first_name:
        name = clean_name(field(r"new\s+user\s+name")) or display_name
        if not name:
            name = " ".join(p.capitalize() for p in re.split(r"[._-]+", local) if p and not p.isdigit())
        parts = name.split()
        first_name = parts[0] if parts else local.capitalize()
        last_name = last_name or (" ".join(parts[1:]) if len(parts) > 1 else "")
    display_name = display_name or f"{first_name} {last_name}".strip()

    location = field(r"office\s+location", r"location")
    return {"email": email, "first_name": first_name, "last_name": last_name, "display_name": display_name,
            "department": field(r"department"), "job_title": field(r"job\s+title"),
            "office_location": location, "usage_location": usage_location_for(location),
            "purpose": field(r"purpose(?:\s*/\s*description)?")}, "ok"

_COUNTRY_CODES = {"nigeria": "NG", "lagos": "NG", "abuja": "NG", "port harcourt": "NG", "india": "IN", "guinea": "GN",
                  "conakry": "GN", "mauritania": "MR", "sierra leone": "SL", "congo": "CG", "nouakchott": "MR", "ghana": "GH", "united arab emirates": "AE",
                  "uae": "AE", "dubai": "AE", "united kingdom": "GB", "london": "GB", "united states": "US", "usa": "US"}

def usage_location_for(location: str) -> str:
    low = str(location or "").lower()
    for name, code in _COUNTRY_CODES.items():
        if re.search(r"\b" + re.escape(name) + r"\b", low):
            return code
    return os.getenv("PROVISIONING_DEFAULT_USAGE_LOCATION", "NG").strip().upper() or "NG"

async def mailbox_exists(address: str) -> tuple:
    token = await get_graph_token()
    if not token:
        return None, "Graph token unavailable"
    a = urllib.parse.quote(address.replace("'", "''"))
    url = (f"https://graph.microsoft.com/v1.0/users?$filter=userPrincipalName eq '{a}' or mail eq '{a}' "
           f"or proxyAddresses/any(p:p eq 'smtp:{a}')&$select=id&$count=true")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers={"Authorization": f"Bearer {token}", "ConsistencyLevel": "eventual"}, timeout=15) as resp:
                if resp.status != 200:
                    return None, f"Graph lookup HTTP {resp.status}"
                return bool((await resp.json()).get("value")), ""
    except Exception as ex:
        return None, str(ex)

async def verify_account_creation_ticket(ticket_id: str) -> tuple:
    numeric_id = "".join(filter(str.isdigit, str(ticket_id or "")))
    if not numeric_id:
        return False, "invalid ticket id", None

    ticket_res = await freshservice_request("GET", f"tickets/{numeric_id}?include=requester")
    ticket = ticket_res.get("ticket") if isinstance(ticket_res, dict) else None
    if not ticket:
        return False, f"ticket lookup failed: {ticket_res.get('error') if isinstance(ticket_res, dict) else ticket_res}", None
    cf = ticket.get("custom_fields") or {}
    tower = (str(cf.get("tower") or "").strip().lower(), str(cf.get("towercategory") or "").strip().lower(),
             str(cf.get("towersubcategory") or "").strip().lower())
    if tower != ("m365", "exchange online", "account creation"):
        return False, f"ticket is not M365 > Exchange Online > Account Creation (got {' > '.join(tower)})", None

    approvals_res = await freshservice_request("GET", f"tickets/{numeric_id}/approvals")
    approvals = approvals_res.get("approvals") if isinstance(approvals_res, dict) else None
    if not approvals:
        return False, "no approvals found on the ticket", None
    states = [str((a.get("approval_status") or {}).get("name") or "").strip().lower() for a in approvals]
    if "approved" not in states or any(s in ("rejected", "requested", "pending", "cancelled") for s in states):
        return False, f"ticket is not fully approved (approval states: {states})", None

    page, note_bodies = 1, []
    while page <= 10:
        conv_res = await freshservice_request("GET", f"tickets/{numeric_id}/conversations?page={page}&per_page=100")
        if not isinstance(conv_res, dict) or "conversations" not in conv_res:
            return False, "could not read ticket conversations to check for earlier provisioning", None
        convs = conv_res.get("conversations") or []
        note_bodies.extend(str(c.get("body") or "") for c in convs)
        if any("[Automated Provisioning Successful]" in str(c.get("body") or "") for c in convs):
            return False, "account was already provisioned for this ticket", None
        if len(convs) < 100:
            break
        page += 1

    requester_email = str(((ticket.get("requester") or {}).get("email")) or "")
    account_request, reason = extract_requested_account(ticket, requester_email)
    if not account_request:
        await _note_provisioning_blocked(numeric_id, reason, note_bodies)
        return False, reason, None
    exists, err = await mailbox_exists(account_request["email"])
    if exists is None:
        return False, f"could not check whether {account_request['email']} exists: {err}", None
    if exists:
        reason = f"{account_request['email']} already exists in Microsoft 365; nothing was created"
        await _note_provisioning_blocked(numeric_id, reason, note_bodies)
        return False, reason, None
    return True, "verified", account_request

async def _note_provisioning_blocked(ticket_id: str, reason: str, existing_bodies: list = None):
    import html
    if any(html.escape(reason) in b for b in (existing_bodies or [])):
        return
    try:
        await freshservice_request("POST", f"tickets/{ticket_id}/notes", {
            "body": f"<div><b>[Automated Provisioning Not Started]</b><br/><b>Reason:</b> {html.escape(reason)}<br/>"
                    f"<b>Action:</b> Add a line <i>Requested Email ID: name@bqubeglobal.com</i> (and optionally "
                    f"<i>New User Name: First Last</i>) to the ticket description, or create the account manually.</div>",
            "private": True})
    except Exception as ex:
        print(f"[Provisioning Note Error] {ex}")

async def provision_entra_user_and_license(
    first_name: str,
    last_name: str,
    proposed_upn: str,
    department: str = None,
    job_title: str = None,
    requester_email: str = None,
    ticket_id: str = None,
    display_name: str = None,
    office_location: str = None,
    usage_location: str = None
):
    try:
        user_label = (display_name or f"{first_name} {last_name}").strip()
        print(f"[Provisioning Pipeline] Triggered for Ticket #{ticket_id} | Name: {user_label}")
        
        unique_upn = await check_upn_available(proposed_upn)
        print(f"[Provisioning Pipeline] Resolved UPN: {unique_upn}")

        sku_id = await get_available_license_sku()
        if not sku_id:
            error_msg = "No free license available (" + os.getenv("PROVISIONING_LICENSE_SKUS", "EXCHANGESTANDARD,STANDARDPACK") + ") or the license lookup failed"
            print(f"[Provisioning Aborted] {error_msg}")
            
            if ticket_id:
                await freshservice_request("POST", f"tickets/{ticket_id}/notes", {
                    "body": f"<div><b>[Automated Provisioning Failed]</b> Unable to create account for {user_label}.<br/><b>Reason:</b> {error_msg}<br/><b>Action Required:</b> IT Administrator intervention required to allocate licenses.</div>",
                    "private": True
                })
            
            if requester_email:
                fail_card = {
                    "type": "AdaptiveCard",
                    "version": "1.3",
                    "body": [
                        {"type": "TextBlock", "text": "⚠️ Account Provisioning Alert", "weight": "Bolder", "size": "Medium", "color": "Attention"},
                        {"type": "TextBlock", "text": f"Your approved account creation request for **{user_label}** encountered an issue during setup: **{error_msg}**.", "wrap": True},
                        {"type": "TextBlock", "text": "IT Support has been alerted to allocate additional licenses and complete setup.", "wrap": True}
                    ],
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
                }
                await send_proactive_notification(requester_email, "", card_payload=fail_card)
            return

        user_res, temp_password = await create_entra_id_user(
            first_name=first_name,
            last_name=last_name,
            upn=unique_upn,
            department=department,
            job_title=job_title,
            display_name=display_name,
            office_location=office_location,
            usage_location=usage_location
        )

        if "error" in user_res or not temp_password:
            error_msg = user_res.get("error", "Unknown User Creation Failure")
            if ticket_id:
                await freshservice_request("POST", f"tickets/{ticket_id}/notes", {
                    "body": f"<div><b>[Automated Provisioning Failed]</b> Entra ID user creation failed.<br/><b>Reason:</b> {error_msg}</div>",
                    "private": True
                })
            if requester_email:
                await send_proactive_notification(requester_email, f"Account creation for {user_label} failed: {error_msg}")
            return

        user_id = user_res.get("id")

        lic_res = await assign_m365_license(user_id, sku_id)
        license_status_str = "Assigned Successfully" if "error" not in lic_res else f"License Assignment Warning: {lic_res.get('error')}"

        if ticket_id:
            note_body = f"""<div>
                <b>[Automated Provisioning Successful]</b><br/>
                <b>User Name:</b> {user_label}<br/>
                <b>Email ID / UPN:</b> {unique_upn}<br/>
                <b>License Status:</b> {license_status_str}<br/>
                <b>Force Password Change:</b> Enabled<br/>
                <i>Note: Temporary credentials delivered securely to requester via VIRA Teams notification.</i>
            </div>"""
            await freshservice_request("POST", f"tickets/{ticket_id}/notes", {
                "body": note_body,
                "private": True
            })

        if requester_email:
            success_card = {
                "type": "AdaptiveCard",
                "version": "1.3",
                "body": [
                    {
                        "type": "TextBlock",
                        "text": "🎉 Account Provisioning Completed",
                        "weight": "Bolder",
                        "size": "Medium",
                        "color": "Good"
                    },
                    {
                        "type": "TextBlock",
                        "text": f"The requested M365 account for **{user_label}** has been successfully created and licensed.",
                        "wrap": True
                    },
                    {
                        "type": "FactSet",
                        "facts": [
                            {"title": "User Name", "value": f"{user_label}"},
                            {"title": "New Email ID", "value": unique_upn},
                            {"title": "Temp Password", "value": temp_password},
                            {"title": "Ticket ID", "value": f"#{ticket_id}" if ticket_id else "N/A"}
                        ],
                        "spacing": "Medium"
                    },
                    {
                        "type": "TextBlock",
                        "text": "🔒 **Security Notice:** The user must change their temporary password upon their first sign-in at [https://login.microsoftonline.com](https://login.microsoftonline.com).",
                        "wrap": True,
                        "spacing": "Medium"
                    }
                ],
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json"
            }
            await send_proactive_notification(requester_email, "", card_payload=success_card)
            print(f"[Provisioning Pipeline Complete] Credentials sent securely to requester: {requester_email}")

    except Exception as ex:
        print(f"[Provisioning Pipeline Exception] {ex}")


def _card_activity(card: dict, activity_id: str = None) -> Activity:
    return Activity(id=activity_id, type=ActivityTypes.message,
                    attachments=[Attachment(content_type="application/vnd.microsoft.card.adaptive", content=card)])


async def _show_account_card(turn, card: dict) -> None:
    try:
        await turn.context.update_activity(_card_activity(card, turn.context.activity.reply_to_id or turn.context.activity.id))
    except Exception as e_up:
        print(f"[Account Form Card Update Exception] {e_up}")
        await turn.context.send_activity(_card_activity(card))


async def _account_form_error(form: dict, locations: dict) -> tuple:
    missing = [label for fid, label, required, _ in ACCOUNT_FORM_FIELDS if required and not form[fid]]
    if missing:
        return "Please fill in: " + ", ".join(missing) + ".", None
    email_error = requested_email_error(form["requested_email"])
    if email_error:
        return email_error, None
    country, office, building, location_error = resolve_form_location(form["office"], form["building"], locations)
    if location_error:
        return location_error, None
    exists, err = await mailbox_exists(form["requested_email"])
    if exists is None:
        print(f"[Account Form] Could not check {form['requested_email']}: {err}")
        return "I could not check whether this email ID already exists, so no ticket was created. Please try again in a few minutes.", None
    if exists:
        return (f"{form['requested_email']} already exists in Microsoft 365, so no ticket was created. "
                "Please choose a different email ID."), None
    return "", (country, office, building)


async def handle_account_form_button(turn):
    payload = turn.value_payload if isinstance(turn.value_payload, dict) else {}
    action = payload.get("action")
    if action not in ("submit_account_creation_form", CONFIRM_ACTION, EDIT_ACTION):
        return False
    form = {fid: re.sub(r"\s+", " ", str(payload.get(fid) or "")).strip() for fid, *_ in ACCOUNT_FORM_FIELDS}
    form["requested_email"] = form["requested_email"].replace(" ", "").lower()
    locations = await get_freshservice_locations()
    if action == EDIT_ACTION:
        await _show_account_card(turn, build_account_creation_form(form, locations=locations))
        return True
    error, place = await _account_form_error(form, locations)
    if error:
        await _show_account_card(turn, build_account_creation_form(form, error=error, locations=locations))
        return True
    if action == "submit_account_creation_form":
        await _show_account_card(turn, build_account_preview_card(form, place))
        return True

    await _show_account_card(turn, {
        "type": "AdaptiveCard", "version": "1.3",
        "body": [{"type": "TextBlock", "text": "📧 New Email ID Request: Confirmed", "weight": "Bolder", "size": "Medium", "color": "Good"},
                 {"type": "FactSet", "facts": _account_facts(form, place)}],
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
    })
    turn.context.activity.text = (
        "Please raise the new email ID / account creation request with these details of the new user:\n"
        f"Requested Email ID: {form['requested_email']}\nFirst Name: {form['first_name']}\nLast Name: {form['last_name']}\n"
        f"Display Name: {form['first_name']} {form['last_name']}\nDepartment: {form['department']}\nJob Title: {form['job_title']}\n"
        f"Location: {', '.join(x for x in reversed(place) if x)}\nPurpose: {form['purpose']}"
    )
    turn.context.activity.value = None
    turn.value_payload = None
    return False

async def handle_show_account_creation_form(turn, tool_call):
    prefill = {fid: tool_call.get(fid) for fid, *_ in ACCOUNT_FORM_FIELDS if tool_call.get(fid)}
    turn.cards_to_send.append(("custom_adaptive_card", build_account_creation_form(prefill, locations=await get_freshservice_locations())))
    return {"status": "Success", "message": "Displayed the new email ID request form to the user. "
            "Tell them in one short sentence to fill in and submit the form. Do not list the fields."}
