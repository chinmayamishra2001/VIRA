import os
import re
import urllib.parse

import aiohttp

_deps = {}


def configure(**helpers) -> None:
    for name, func in helpers.items():
        _deps.setdefault(name, func)


async def freshservice_request(*args, **kwargs):
    return await _deps["freshservice_request"](*args, **kwargs)


async def get_graph_token():
    return await _deps["get_graph_token"]()


async def send_proactive_notification(*args, **kwargs):
    return await _deps["send_proactive_notification"](*args, **kwargs)


def usage_location_for(location: str) -> str:
    return _deps["usage_location_for"](location)


LICENSE_REQUEST_TYPES = {
    ("power bi", "access / permission", "license request"): (os.getenv("PROVISIONING_POWERBI_SKU", "POWER_BI_PRO"), "Power BI Pro"),
    ("software", "microsoft visio", "license request"): (os.getenv("PROVISIONING_VISIO_SKU", "VISIOONLINE_PLAN1"), "Visio Plan 1"),
}
LICENSE_DONE_MARKER = "[Automated License Assignment Successful]"
LICENSE_FOR_RE = re.compile(r"License\s+For\s*:\s*([A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.I)


async def _graph(method: str, path: str, json_data: dict = None) -> tuple:
    token = await get_graph_token()
    if not token:
        return None, {"error": {"message": "Graph token unavailable"}}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.request(method, f"https://graph.microsoft.com/v1.0/{path}", json=json_data, timeout=20,
                                       headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"}) as resp:
                body = await resp.json(content_type=None) if resp.content_length != 0 else {}
                return resp.status, body or {}
    except Exception as ex:
        return None, {"error": {"message": str(ex)}}


def _strip_html(text: str) -> str:
    import html as _html
    return _html.unescape(re.sub(r"<[^>]+>", " ", str(text or "")))


async def verify_license_request_ticket(ticket_id: str) -> tuple:
    numeric_id = "".join(filter(str.isdigit, str(ticket_id or "")))
    if not numeric_id:
        return False, "invalid ticket id", None
    ticket_res = await freshservice_request("GET", f"tickets/{numeric_id}?include=requester")
    ticket = ticket_res.get("ticket") if isinstance(ticket_res, dict) else None
    if not ticket:
        return False, "ticket lookup failed", None
    cf = ticket.get("custom_fields") or {}
    key = tuple(str(cf.get(k) or "").strip().lower() for k in ("tower", "towercategory", "towersubcategory"))
    if key not in LICENSE_REQUEST_TYPES:
        return False, "not a licence request", None
    sku_part, license_name = LICENSE_REQUEST_TYPES[key]

    approvals_res = await freshservice_request("GET", f"tickets/{numeric_id}/approvals")
    approvals = approvals_res.get("approvals") if isinstance(approvals_res, dict) else None
    states = [str((a.get("approval_status") or {}).get("name") or "").strip().lower() for a in approvals or []]
    if "approved" not in states or any(s in ("rejected", "requested", "pending", "cancelled") for s in states):
        return False, f"ticket is not fully approved (approval states: {states})", None

    conv_res = await freshservice_request("GET", f"tickets/{numeric_id}/conversations?per_page=100")
    if not isinstance(conv_res, dict) or "conversations" not in conv_res:
        return False, "could not read ticket conversations to check for an earlier assignment", None
    if any(LICENSE_DONE_MARKER in str(c.get("body") or "") for c in conv_res.get("conversations") or []):
        return False, "licence was already assigned for this ticket", None

    requester_email = str(((ticket.get("requester") or {}).get("email")) or "").strip()
    found = LICENSE_FOR_RE.search(_strip_html(ticket.get("description_text") or ticket.get("description")))
    target = (found.group(1) if found else requester_email).strip().lower()
    if not target:
        return False, "no person for the licence (no requester and no 'License For:' line)", None
    return True, "verified", {"ticket_id": numeric_id, "sku_part": sku_part, "license_name": license_name,
                              "user_email": target, "requester_email": requester_email,
                              "office": str(cf.get("office") or ""), "country": str(cf.get("country") or "")}


async def license_precheck(tower: str, towercategory: str, towersubcategory: str, description: str, email: str):
    key = tuple(str(x or "").strip().lower() for x in (tower, towercategory, towersubcategory))
    if key not in LICENSE_REQUEST_TYPES:
        return None
    sku_part, license_name = LICENSE_REQUEST_TYPES[key]
    found = LICENSE_FOR_RE.search(_strip_html(description))
    who = (found.group(1) if found else str(email or "")).strip().lower()
    if not who:
        return None
    status, user = await _graph("GET", f"users/{urllib.parse.quote(who)}?$select=id,accountEnabled,assignedLicenses")
    if status == 404:
        return {"status": "NotRaised", "message": f"{who} was not found in Microsoft 365, so no ticket was raised. "
                                                  "Ask the user to check the email address."}
    if status != 200:
        print(f"[License Precheck] Could not check {who} ({status}); raising the ticket as usual")
        return None
    status, skus = await _graph("GET", "subscribedSkus?$select=skuId,skuPartNumber")
    sku_id = next((s.get("skuId") for s in (skus.get("value") or []) if str(s.get("skuPartNumber", "")).upper() == sku_part.upper()),
                  None) if status == 200 else None
    if sku_id and any(l.get("skuId") == sku_id for l in user.get("assignedLicenses") or []):
        return {"status": "AlreadyLicensed", "message": f"{who} already has {license_name}, so no ticket was raised. If it is not "
                                                        "working in the app, they can sign out and back in, or raise an issue ticket."}
    return None


async def assign_requested_license(request: dict) -> None:
    import html as _html
    tid, part, name, who = request["ticket_id"], request["sku_part"], request["license_name"], request["user_email"]

    async def finish(ok: bool, detail: str):
        marker = LICENSE_DONE_MARKER if ok else "[Automated License Assignment Not Done]"
        action = "" if ok else "<br/><b>Action:</b> please handle this request manually."
        await freshservice_request("POST", f"tickets/{tid}/notes", {
            "body": f"<div><b>{marker}</b><br/><b>Licence:</b> {_html.escape(name)} ({_html.escape(part)})<br/>"
                    f"<b>User:</b> {_html.escape(who)}<br/><b>Result:</b> {_html.escape(detail)}{action}</div>", "private": True})
        if request.get("requester_email"):
            text = (f"✅ **{name}** has been assigned to **{who}** (ticket #{tid}). It can take up to an hour to appear in the apps."
                    if ok else f"⚠️ Your approved request for **{name}** for **{who}** (ticket #{tid}) could not be completed "
                               f"automatically: {detail}. IT has been notified on the ticket.")
            await send_proactive_notification(request["requester_email"], text)
        print(f"[License Provisioning] Ticket #{tid}: {'assigned' if ok else 'not done'} {part} for {who}: {detail}")

    status, user = await _graph("GET", f"users/{urllib.parse.quote(who)}?$select=id,accountEnabled,usageLocation,assignedLicenses")
    if status != 200:
        return await finish(False, f"{who} was not found in Microsoft 365")
    if user.get("accountEnabled") is False:
        return await finish(False, f"{who} is a disabled account")

    status, skus = await _graph("GET", "subscribedSkus?$select=skuId,skuPartNumber,prepaidUnits,consumedUnits,capabilityStatus")
    sku = next((s for s in (skus.get("value") or []) if str(s.get("skuPartNumber", "")).upper() == part.upper()), None) if status == 200 else None
    if not sku or sku.get("capabilityStatus") != "Enabled":
        return await finish(False, f"the {name} subscription ({part}) is not active in the tenant")
    if any(l.get("skuId") == sku["skuId"] for l in user.get("assignedLicenses") or []):
        return await finish(True, f"{who} already had {name}; nothing changed")
    free = int((sku.get("prepaidUnits") or {}).get("enabled", 0)) - int(sku.get("consumedUnits", 0))
    if free <= 0:
        return await finish(False, f"no free {name} licences ({sku.get('consumedUnits')} of {(sku.get('prepaidUnits') or {}).get('enabled', 0)} in use); a purchase is needed")

    if not user.get("usageLocation"):
        location = usage_location_for(f"{request.get('country')} {request.get('office')}")
        status, body = await _graph("PATCH", f"users/{user['id']}", {"usageLocation": location})
        if status not in (200, 204):
            return await finish(False, f"could not set the user's usage location: {(body.get('error') or {}).get('message', status)}")
    status, body = await _graph("POST", f"users/{user['id']}/assignLicense", {"addLicenses": [{"skuId": sku["skuId"]}], "removeLicenses": []})
    if status not in (200, 201):
        return await finish(False, f"Microsoft refused the assignment: {(body.get('error') or {}).get('message', status)}")
    await finish(True, f"assigned ({free - 1} {name} licences left)")
