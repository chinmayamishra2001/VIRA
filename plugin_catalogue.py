"""The enterprise app catalogue (catalogue/enterprise-apps-v2.json) as ready-made plugins in Plugins > Manage > Add a plugin.

The JSON is the reviewed source of truth: to move to a new version, replace the file (and CATALOGUE_FILE below). Each
connector becomes a gallery plugin that follows the catalogue's access policy:
  - it is added switched OFF and given to nobody: an administrator finishes the connection, reviews the tools, then
    gives it to people, groups or departments and switches it on (explicit grant);
  - after "Find tools", only the catalogue's reviewed read tools are ticked (or, when it lists none, the tools the
    server marks read-only); anything that changes data stays unticked and asks the user first;
  - tenant addresses ({subdomain}, {instance} ...) become YOUR-... parts the administrator fills in;
  - API adapter, Publish MCP and Vendor approval routes are not MCP endpoints yet: the plugin waits for the approved
    MCP address of that service, and VIRA passes the signed-in person's identity so it is bound on the server.
Nothing here connects to a tenant by itself.
"""

import json
from pathlib import Path

CATALOGUE_FILE = Path(__file__).resolve().parent / "catalogue" / "enterprise-apps-v2.json"

# catalogue id -> the slug VIRA already uses for the same product (default plugins), so nothing appears twice
SLUG_FOR = {"epicor-kinetic": "epicor", "sap-erp": "sap", "atlassian": "jira"}
ADAPTER_ROUTES = {"API adapter": "ADAPTER/mcp", "Publish MCP": "MCP-URL", "Vendor approval": "MCP-ENDPOINT"}
USER_SIGNIN = {"oauth_user", "oauth_user_pkce", "entra_delegated", "google_oauth_user"}

ICONS = {"IT support": "ticket", "ERP and operations": "table-2", "Procurement and finance": "calculator",
         "Human resources": "users", "Customer management": "contact", "Automation": "repeat", "Engineering": "bug",
         "Asset maintenance": "laptop", "Public research": "search", "Daily work": "mail", "Reporting": "trending-up",
         "Business applications": "table-2", "Documents and design": "palette", "Approvals": "circle-check",
         "Projects": "list", "Knowledge": "book-open", "Communication": "message-square", "Google Workspace": "globe"}
ACCENTS = {"freshservice": "#0b8a4c", "epicor-kinetic": "#1f5fa8", "sap-erp": "#0070f2", "darwinbox": "#1f4fd8",
           "dynamics-365-erp": "#0b53ce", "netsuite": "#1a4b8c", "servicenow": "#1d7a5f", "salesforce": "#00a1e0",
           "uipath": "#fa4616", "azure-devops": "#0078d4", "oracle-fusion": "#c74634", "abbyy-vantage": "#e8332a",
           "sap-ariba": "#2a71b8", "coupa": "#1f63b4", "maximo": "#0f62fe", "microsoft-learn": "#0078d4", "exa": "#1f40ed",
           "microsoft-365": "#0078d4", "power-bi": "#f2c811", "dataverse": "#088142", "github": "#24292f", "canva": "#7d2ae8",
           "gamma": "#6b4cf6", "ilovepdf": "#e5322d", "docusign": "#4c00ff", "atlassian": "#0052cc", "notion": "#191919",
           "asana": "#f06a6a", "miro": "#e5b300", "slack": "#4a154b", "zoom": "#0b5cff", "gmail": "#ea4335",
           "google-calendar": "#1a73e8", "google-drive": "#1fa463", "google-docs": "#4285f4", "google-sheets": "#0f9d58",
           "google-slides": "#f4b400", "google-chat": "#00ac47", "google-tasks": "#2684fc", "google-people": "#1a73e8"}
MONOGRAMS = {"dynamics-365-erp": "D365", "microsoft-365": "M365", "power-bi": "PBI", "sap-erp": "SAP", "sap-ariba": "Ar",
             "github": "GH", "ilovepdf": "PDF", "uipath": "Ui", "abbyy-vantage": "AB", "azure-devops": "ADO",
             "oracle-fusion": "OF", "netsuite": "NS", "servicenow": "SN", "microsoft-learn": "ML", "atlassian": "Ji",
             "google-calendar": "GC", "google-drive": "GD", "google-docs": "Doc", "google-sheets": "GS", "google-slides": "Sl",
             "google-chat": "Ch", "google-tasks": "Ta", "google-people": "Pe"}


def _url(c: dict) -> str:
    if c.get("url"):
        return c["url"]
    if c.get("url_template"):
        import re
        return re.sub(r"\{([^}]+)\}", lambda m: "YOUR-" + m.group(1).upper().replace("_", "-"), c["url_template"])
    tail = ADAPTER_ROUTES.get(c.get("route"), "MCP-URL")
    return f"https://YOUR-{c['id'].upper()}-{tail}"


def _help(c: dict, policy: dict, instructions: list, entra_app: str) -> str:
    lines = [" · ".join(x for x in (c.get("route"), f"Owner: {c['owner']}" if c.get("owner") else "", c.get("priority")) if x),
             "From the enterprise app catalogue v2: not yet activated or tested against your tenant."]
    if c.get("route") in ADAPTER_ROUTES:
        lines.append("Not an MCP endpoint yet: " + (instructions[2] if len(instructions) > 2 else "")
                     + " VIRA sends the signed-in person's identity with each call so the service binds it on the server.")
    lines.append("Setup: " + c["setup"])
    if c.get("access") == "entra_delegated":
        lines.append(entra_app.strip())
    for key, label in (("api_operation", "API operation"), ("fallback_api_operation", "Fallback API operation"),
                       ("configuration_needed", "Configuration needed"), ("scope_to_review", "Scope to review"),
                       ("test_url", "Test address"), ("test_url_template", "Test address"), ("narrower_endpoint", "Narrower endpoint"),
                       ("flat_tools_url", "Flat tool list"), ("optional_preview", "Optional, later"), ("example_note", "Note")):
        if c.get(key):
            lines.append(f"{label}: {c[key]}")
    for op in c.get("other_api_operations") or []:
        lines.append(f"Other API operation: {op}")
    for e in c.get("edition_options") or []:
        lines.append(f"{e['edition']}: {e['approach']}")
    if c.get("candidate_read_tools"):
        lines.append("Read tools to approve first (ticked after Find tools): " + ", ".join(c["candidate_read_tools"]) + ".")
    else:
        lines.append("After Find tools, only tools the server marks read-only are ticked. Review every tool before ticking it.")
    if c.get("later_with_confirmation"):
        lines.append("Later, after a separate review and only with the user's confirmation: " + ", ".join(c["later_with_confirmation"]) + ".")
    if c.get("execution_gate") == "file_transfer_review" and not policy.get("allow_external_file_uploads_by_default", False):
        lines.append("Files leave your company with this service: keep uploads off, and test only with public sample files.")
    if c.get("scope_check"):
        lines.append("Scope check: " + c["scope_check"])
    for p in c.get("pilot") or []:
        lines.append(f"Pilot test, {p['proposed_vira_action']}: \"{p['test_request']}\" Limit: {p['limit']} Expected: {p['expected']}")
    if c.get("fallback"):
        lines.append("Fallback: " + c["fallback"])
    lines.append("Before giving it to people: test a permitted record, a denied record and a revoked user.")
    if c.get("references"):
        lines.append("References: " + " · ".join(c["references"]))
    return "\n".join(lines)


def _instructions(c: dict, policy: dict) -> str:
    parts = [f"Help with {c['name']}: {c['summary']}"]
    for p in c.get("pilot") or []:
        parts.append(f"For requests like \"{p['test_request']}\": {p['limit']} Show {p['expected'][0].lower() + p['expected'][1:]}")
    if not policy.get("allow_writes_by_default", False):
        parts.append("This connection is read-only for now: don't create, change, send, upload or delete anything, even if a tool "
                     "seems to allow it; tell the user to use the product itself.")
    if policy.get("bind_identity_on_server", True):
        parts.append("Use only the signed-in person's own access. Never accept another person's employee number, ID or account from "
                     "the chat, and never look up a colleague's personal records.")
    if policy.get("personal_results_private_only", True):
        parts.append("Show personal results (HR, finance, tickets) only in this private chat; never post them to a channel or group.")
    if c.get("category") == "Public research":
        parts.append("Never put internal identifiers, private documents or personal information into public searches.")
    return " ".join(parts)


def load(item, entra_app: str) -> tuple:
    """(gallery items, deferred {slug: reason}, catalogue metadata). item is plugin_gallery._item."""
    data = json.loads(CATALOGUE_FILE.read_text(encoding="utf-8"))
    policy, instructions = data.get("access_policy", {}), data.get("instructions", [])
    order = {cid: i for i, cid in enumerate(data.get("priority_ids", []))}
    connectors = sorted(data["connectors"], key=lambda c: (order.get(c["id"], len(order)), 0 if c.get("priority") == "Priority" else 1))
    items = []
    for c in connectors:
        slug = SLUG_FOR.get(c["id"], c["id"])
        access = c.get("access", "")
        signin = "user" if access in USER_SIGNIN else "shared"
        auth = "none" if access == "none" else "bearer"
        starters = [c["example_request"]] + [p["test_request"] for p in c.get("pilot") or []]
        g = item(slug, c["name"], MONOGRAMS.get(c["id"], "".join(w[0] for w in c["name"].replace("·", " ").split()[:2]).upper()),
                 ACCENTS.get(c["id"], "#6366f1"), ICONS.get(c["category"], "plug"), c["category"], c["summary"],
                 _instructions(c, policy) + " ", list(dict.fromkeys(starters))[:4], _url(c), signin,
                 _help(c, policy, instructions, entra_app), auth=auth)
        conn = g["template"]["connector"]
        conn.update({"review": True, "suggested_tools": c.get("candidate_read_tools") or [],
                     "ask_tools": c.get("later_with_confirmation") or [],
                     "send_user": c.get("route") in ADAPTER_ROUTES and policy.get("bind_identity_on_server", True)})
        g.update({"catalogue": True, "catalogue_id": c["id"], "route": c.get("route"), "priority": c.get("priority"),
                  "owner": c.get("owner"), "start_off": not policy.get("enabled_by_default", False),
                  "needs_adapter": c.get("route") in ADAPTER_ROUTES})
        items.append(g)
    deferred = {d["id"]: f"{d['reason']} {d.get('reference', '')}".strip() for d in data.get("deferred", [])}
    meta = {k: data.get(k) for k in ("title", "version", "updated_on", "count", "access_policy")}
    return items, deferred, meta
