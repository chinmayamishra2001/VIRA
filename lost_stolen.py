import os

SUBCATEGORY = "lost / stolen"
URGENT = 4
DEFAULT_GROUP = "L2 - ICT Cyber Security Team"

_deps = {}
_group_id = {}

PROMPT_RULE = (
    "- LOST OR STOLEN DEVICES: when a user reports a lost or stolen company laptop, mobile phone, IP phone or CUG SIM, "
    "raise an Incident with tower 'Hardware', towercategory 'Laptop', 'Mobile Phone', 'IP Phone' or 'CUG SIM' and "
    "towersubcategory exactly 'Lost / Stolen'. Before creating it, ask (in one message) for anything not yet given: which "
    "device (asset tag or serial number if known), and when and where it was last seen. Do not ask for a police report. "
    "Put these details in the description. VIRA makes the ticket Urgent and sends it to the "
    "security team automatically. After creating it, advise the user to change their Microsoft 365 password now if the "
    "device was signed in, and not to try to recover the device themselves.\n"
)


def configure(**helpers) -> None:
    for name, value in helpers.items():
        _deps.setdefault(name, value)


def is_lost_stolen(towersubcategory) -> bool:
    return str(towersubcategory or "").strip().lower() == SUBCATEGORY


async def security_group_id():
    name = (os.getenv("LOST_STOLEN_GROUP") or DEFAULT_GROUP).strip()
    if name in _group_id:
        return _group_id[name]
    ws = _deps.get("workspace_id")
    for path in ([f"groups?per_page=100&workspace_id={ws}"] if ws else []) + ["groups?per_page=100"]:
        res = await _deps["freshservice_request"]("GET", path)
        groups = res.get("groups") if isinstance(res, dict) else None
        if groups:
            match = next((g for g in groups if str(g.get("name") or "").strip().lower() == name.lower()), None)
            if match:
                _group_id[name] = match["id"]
                return match["id"]
    print(f"[Lost/Stolen] Freshservice group '{name}' not found; the ticket keeps Freshservice's normal assignment")
    return None


async def adjust(payload: dict, towersubcategory) -> dict:
    if not is_lost_stolen(towersubcategory):
        return payload
    payload["priority"] = URGENT
    payload["type"] = "Incident"
    try:
        group = await security_group_id()
    except Exception as e:
        print(f"[Lost/Stolen] Group lookup failed: {e}")
        group = None
    if group:
        payload["group_id"] = group
    print(f"[Lost/Stolen] Ticket for {payload.get('email')} set to Urgent, group {group}")
    return payload
