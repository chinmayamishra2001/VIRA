"""The user's own VIRA data (tickets, assets) as sources for charts and Excel workbooks.

"Draw a chart of my tickets by status" or "make an Excel of my assets" names data VIRA looks up itself, not data in the
message or in a file. The chart and Excel modules call sources_for() to fetch it with the same tools the chat uses (so
the same rules apply: only the user's own tickets and assets), as one table per kind of data.
"""
import hashlib
import re
from types import SimpleNamespace

TICKETS_RE = re.compile(r"\b(my|our)\s+(\w+\s+){0,2}(tickets?|requests?|incidents?)\b", re.I)
ASSETS_RE = re.compile(r"\b(my|our)\s+(\w+\s+){0,2}(assets?|devices?|laptops?|equipment)\b", re.I)
STATUS = {2: "Open", 3: "Pending", 4: "Resolved", 5: "Closed", 15: "Work In Progress", 21: "On Hold", 23: "Re-Assign",
          26: "Project"}
PRIORITY = {1: "Low", 2: "Medium", 3: "High", 4: "Urgent"}
MAX_ROWS = 300


def wanted(text: str) -> list:
    """Which of the user's own data the request names: "tickets", "assets"."""
    text = text or ""
    return [kind for kind, pattern in (("tickets", TICKETS_RE), ("assets", ASSETS_RE)) if pattern.search(text)]


def _source(name: str, header: list, rows: list) -> dict:
    lines = ["\t".join(header)] + ["\t".join(str(v if v is not None else "") for v in row) for row in rows[:MAX_ROWS]]
    text = "\n".join(lines) if rows else f"{name}: none found."
    return {"name": name, "text": text, "size": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}


def _ticket_rows(tickets: list) -> list:
    from tickets import format_ticket_display_id
    return [[format_ticket_display_id(t), t.get("subject"), STATUS.get(t.get("status"), t.get("status")),
             PRIORITY.get(t.get("priority"), t.get("priority")), t.get("type"), str(t.get("created_at") or "")[:10],
             str(t.get("due_by") or "")[:10]] for t in tickets]


TICKET_HEADER = ["Ticket", "Subject", "Status", "Priority", "Type", "Created", "Due by"]
ASSET_HEADER = ["Asset", "Asset tag", "Description", "Added on"]


def _asset_rows(assets: list) -> list:
    return [[a.get("name"), a.get("asset_tag"), " ".join(str(a.get("description") or "").split())[:120],
             str(a.get("created_at") or "")[:10]] for a in assets]


# data shown by these chat tools is remembered with the answer, so "make a chart of that" or "give me this in Excel"
# right after works on the data itself, not only on the sentence VIRA wrote above the card
SHOWN_DATA_TOOLS = {"list_tickets", "list_assets", "list_pending_approvals", "list_calendar_events", "list_emails",
                    "list_mail_approvals", "team_service_performance", "recurring_incidents"}
MAX_PASSAGE = 12000


def shown_data(tool_name: str, result) -> dict:
    """{"name", "text"} for the data a chat tool showed, or None."""
    if tool_name not in SHOWN_DATA_TOOLS or not isinstance(result, dict) or result.get("error"):
        return None
    if tool_name == "list_tickets" and isinstance(result.get("tickets"), list):
        source = _source("Your tickets (Freshservice)", TICKET_HEADER, _ticket_rows(result["tickets"]))
    elif tool_name == "list_assets" and isinstance(result.get("assets"), list):
        source = _source("Your assets (Freshservice)", ASSET_HEADER, _asset_rows(result["assets"]))
    else:
        import json
        source = {"text": json.dumps(result, default=str, ensure_ascii=False)}
    return {"name": tool_name.replace("_", " ").capitalize(), "text": source["text"][:MAX_PASSAGE]}


async def sources_for(text: str, email: str) -> list:
    """Sources (name, text as a tab-separated table) for the data the request names; [] when it names none or the lookup
    fails (the module then asks for the data as before)."""
    kinds = wanted(text)
    if not kinds or not email:
        return []
    turn = SimpleNamespace(current_user_email=email, cards_to_send=[], card_tickets_list=None, card_assets_list=None)
    sources = []
    try:
        if "tickets" in kinds:
            from tickets import handle_list_tickets
            result = await handle_list_tickets(turn, {"status": "all"})
            tickets = result.get("tickets") if isinstance(result, dict) else None
            if tickets is not None:
                sources.append(_source("Your tickets (Freshservice)", TICKET_HEADER, _ticket_rows(tickets)))
        if "assets" in kinds:
            from tickets import handle_list_assets
            result = await handle_list_assets(turn, {"silent": True})
            assets = result.get("assets") if isinstance(result, dict) else None
            if assets is not None:
                sources.append(_source("Your assets (Freshservice)", ASSET_HEADER, _asset_rows(assets)))
    except Exception as ex:
        print(f"[VIRA data] Looking up {kinds} failed: {type(ex).__name__}: {ex}")
        return []
    return sources
