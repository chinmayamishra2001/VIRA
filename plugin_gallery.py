"""Ready-made MCP plugins an administrator can add to VIRA (Plugins > Manage > Add a plugin).

Unlike the default plugins (plugins_module.SEED), these are not added for everyone: an administrator adds one, finishes
its MCP connection, and switches it on for people, groups or departments. Server addresses come from each vendor's
MCP documentation; "YOUR-" marks a part the administrator fills in. Names describe what the plugin helps with; no
logos are used (monogram tiles in the product's colour).
"""

SAFE = (" Read what the user asks about. Before creating, changing, sending or deleting anything, say exactly what will "
        "happen and wait for the user to confirm. Never share data with people the user didn't name.")


def _item(slug, name, monogram, accent, icon, category, summary, instructions, starters, url, signin, help_text, auth="bearer"):
    return {"slug": slug, "name": name, "monogram": monogram, "accent": accent, "icon": icon, "category": category,
            "summary": summary, "description": summary, "instructions": instructions + SAFE, "starters": starters,
            "template": {"help": help_text, "connector": {"type": "mcp", "url": url, "signin": signin, "auth": auth,
                                                          "auth_header": "X-API-Key", "send_user": False}}}


# The Microsoft Entra app steps (Power BI, Microsoft 365): Entra has no dynamic client registration
ENTRA_APP = ("Leave 'OAuth app' empty to use VIRA's own Microsoft Entra app (MICROSOFT_APP_ID): in the Entra admin center open that app, add a Web redirect URI: the redirect URI below, and add the delegated API permissions listed here (grant admin consent if your tenant asks for it). Or register a separate app the same way and enter its client ID and "
             "secret under 'OAuth app'. Entra doesn't let VIRA register itself. VIRA signs people in on your own tenant "
             "(MICROSOFT_APP_TENANT_ID). ")

OAUTH = "Each person connects their own account on the Plugins page; VIRA sees only what they can see."
NO_KEY = "A public MCP server: no sign-in needed. Press Connect and find tools."

GALLERY = [
    _item("notion", "Notion", "N", "#191919", "book-open", "Knowledge & docs",
          "Search, read and update your Notion pages and databases from VIRA.",
          "Help the user find, read, summarise and update their Notion pages and databases. Search before answering, cite "
          "page titles, and keep the user's structure when editing.",
          ["Find my Notion notes about the Q3 launch", "Summarise the project roadmap page", "Add a task to my Notion to-do database"],
          "https://mcp.notion.com/mcp", "user", "Notion's MCP server. " + OAUTH),
    _item("linear", "Linear", "Li", "#5e6ad2", "list", "Project management",
          "Issues, projects and cycles in Linear.",
          "Help with Linear: find and summarise issues, projects and cycles, and create or update issues with a clear "
          "title, description, priority and assignee.",
          ["My open Linear issues", "What's in the current cycle?", "Create an issue: login page is slow"],
          "https://mcp.linear.app/mcp", "user", "Linear's MCP server. " + OAUTH),
    _item("sentry", "Sentry", "Se", "#362d59", "bug", "Developer",
          "Errors, issues and releases from Sentry, explained.",
          "Help developers with Sentry: find issues and errors, explain stack traces in plain words, suggest likely causes "
          "and fixes, and summarise release health.",
          ["What are the top errors this week?", "Explain this Sentry issue", "Is the latest release healthy?"],
          "https://mcp.sentry.dev/mcp", "user", "Sentry's MCP server. " + OAUTH),
    _item("stripe", "Stripe", "St", "#635bff", "calculator", "ERP & finance",
          "Customers, payments, invoices and subscriptions in Stripe.",
          "Help with Stripe: look up customers, payments, invoices, refunds and subscriptions and explain them clearly. "
          "Amounts are in the smallest currency unit (cents): convert them for the user.",
          ["Find the customer ann@example.com", "List this month's failed payments", "Create a payment link for £50"],
          "https://mcp.stripe.com", "shared",
          "Stripe's MCP server. Use a restricted API key (Stripe Dashboard > Developers > API keys) with only the access "
          "VIRA needs, as a bearer token. Stripe also supports each person signing in."),
    _item("paypal", "PayPal", "PP", "#003087", "calculator", "ERP & finance",
          "Invoices, orders and transactions in PayPal.",
          "Help with PayPal business tasks: invoices, orders, transactions, disputes and refunds; explain statuses clearly.",
          ["Show my recent PayPal transactions", "Create an invoice for consulting, £500", "Any open disputes?"],
          "https://mcp.paypal.com/mcp", "user", "PayPal's MCP server (check the address in PayPal's MCP documentation). " + OAUTH),
    _item("hubspot", "HubSpot", "Hs", "#ff7a59", "contact", "Sales & CRM",
          "Contacts, companies and deals in HubSpot CRM.",
          "Help with HubSpot CRM: find contacts, companies and deals, summarise a customer's history, and update records "
          "with the user's confirmation.",
          ["Find the deal with Acme", "Summarise everything about contact Jane Doe", "Which deals close this month?"],
          "https://mcp.hubspot.com/", "user", "HubSpot's MCP server (check the address in HubSpot's developer documentation). " + OAUTH),
    _item("salesforce", "Salesforce", "Sf", "#00a1e0", "contact", "Sales & CRM",
          "Accounts, opportunities and cases in Salesforce.",
          "Help with Salesforce: find accounts, contacts, opportunities and cases, summarise pipeline and customer "
          "history, and explain reports. Use SOQL only through the server's tools.",
          ["My open opportunities this quarter", "Summarise account Acme Ltd", "Open cases for customer Globex"],
          "https://YOUR-SALESFORCE-MCP-SERVER/mcp", "user", "Your Salesforce MCP server address (from Salesforce or your admin team). " + OAUTH),
    _item("intercom", "Intercom", "Ic", "#1f8ded", "message-square", "Customer support",
          "Conversations and customers in Intercom.",
          "Help support teams with Intercom: find conversations and contacts, summarise a customer's issues, and draft "
          "replies in a friendly, clear tone.",
          ["Summarise today's open conversations", "Find conversations from jane@acme.com", "Draft a reply about a late refund"],
          "https://mcp.intercom.com/mcp", "user", "Intercom's MCP server (check the address in Intercom's documentation). " + OAUTH),
    _item("zendesk", "Zendesk", "Zd", "#03363d", "ticket", "Customer support",
          "Tickets and customers in Zendesk.",
          "Help with Zendesk: find and summarise tickets, spot trends, and draft replies and internal notes.",
          ["My open Zendesk tickets", "Summarise ticket 4521", "What are customers complaining about this week?"],
          "https://YOUR-ZENDESK-MCP-SERVER/mcp", "user", "The address of your Zendesk MCP server. " + OAUTH),
    _item("monday", "monday.com", "Mo", "#ff3d57", "list", "Project management",
          "Boards, items and updates in monday.com.",
          "Help with monday.com: find boards and items, summarise status, and create or update items with the right "
          "columns.",
          ["What's overdue on my boards?", "Summarise the Marketing board", "Add an item: book venue for launch"],
          "https://mcp.monday.com/mcp", "user", "monday.com's MCP server (check the address in monday.com's documentation). " + OAUTH),
    _item("asana", "Asana", "As", "#f06a6a", "list", "Project management",
          "Tasks and projects in Asana.",
          "Help with Asana: find tasks and projects, summarise progress, and create or update tasks with due dates and assignees.",
          ["My Asana tasks due this week", "Summarise the website redesign project", "Create a task: review contract"],
          "https://YOUR-ASANA-MCP-SERVER/mcp", "user",
          "The address of an Asana MCP server that speaks Streamable HTTP (VIRA doesn't use the older SSE-only servers). " + OAUTH),
    _item("slack", "Slack", "Sl", "#4a154b", "message-square", "Communication",
          "Search and summarise Slack channels and messages.",
          "Help with Slack: search messages and channels, summarise discussions and decisions, and draft messages; only "
          "post after the user confirms the channel and text.",
          ["What did #marketing decide this week?", "Find messages about the server outage", "Draft a post for #general"],
          "https://YOUR-SLACK-MCP-SERVER/mcp", "user", "The address of your Slack MCP server (from Slack or your IT team). " + OAUTH),
    _item("zapier", "Zapier", "Za", "#ff4f00", "repeat", "Automation",
          "Run your Zapier actions across thousands of apps.",
          "Use the Zapier actions the administrator enabled to do tasks in other apps. Explain which app and action will "
          "run and with which details before running it.",
          ["What can you do with Zapier?", "Add this lead to our Google Sheet", "Create a Trello card for this request"],
          "https://YOUR-ZAPIER-MCP-SERVER/mcp", "shared",
          "In Zapier MCP, create a server, choose the actions VIRA may use, and copy its address (it contains a secret, so "
          "treat it like a password)."),
    _item("shopify", "Shopify store", "Sh", "#5e8e3e", "globe", "Sales & CRM",
          "Products, policies and carts from your Shopify store.",
          "Help with the company's Shopify store: find products, prices, stock and store policies, and answer customer "
          "questions about them.",
          ["Do we have the blue hoodie in medium?", "What's our returns policy?", "Show our best-selling products"],
          "https://YOUR-STORE.myshopify.com/api/mcp", "shared", "Your store's Storefront MCP address: replace YOUR-STORE with your shop name.", auth="none"),
    _item("supabase", "Supabase", "Sb", "#3ecf8e", "table-2", "Developer",
          "Projects, tables and queries in Supabase.",
          "Help developers with Supabase: explore tables and schemas, write and explain SQL, and check logs. Never run "
          "queries that change or delete data without the user's confirmation.",
          ["List the tables in my project", "Write SQL for monthly signups", "Why is this query slow?"],
          "https://mcp.supabase.com/mcp", "user", "Supabase's MCP server (check the address in Supabase's documentation). " + OAUTH),
    _item("vercel", "Vercel", "Ve", "#111111", "globe", "Developer",
          "Projects, deployments and logs in Vercel.",
          "Help with Vercel: check deployments and their status, read build logs, and explain failures with likely fixes.",
          ["Did the last deployment succeed?", "Why did the build fail?", "List my Vercel projects"],
          "https://mcp.vercel.com", "user", "Vercel's MCP server (check the address in Vercel's documentation). " + OAUTH),
    _item("cloudflare-docs", "Cloudflare docs", "Cf", "#f38020", "book-open", "Developer",
          "Answers from Cloudflare's documentation.",
          "Answer questions about Cloudflare products (DNS, Workers, Pages, Zero Trust, WAF) from the documentation, with "
          "steps and links.",
          ["How do I set up a Cloudflare Tunnel?", "Explain Workers KV vs D1", "How do I add a WAF rule?"],
          "https://docs.mcp.cloudflare.com/mcp", "shared", NO_KEY, auth="none"),
    _item("microsoft-learn", "Microsoft Learn", "ML", "#0078d4", "library", "Knowledge & docs",
          "Answers from Microsoft's official documentation (Azure, Microsoft 365, Power Platform).",
          "Answer questions about Microsoft products from Microsoft Learn: Azure, Microsoft 365, Entra, Intune, Power "
          "Platform, .NET. Give steps and link the docs you used.",
          ["How do I set up conditional access?", "Azure Functions vs Logic Apps", "Power Automate licensing for premium connectors"],
          "https://learn.microsoft.com/api/mcp", "shared", NO_KEY, auth="none"),
    _item("context7", "Context7 code docs", "C7", "#0f766e", "file-text", "Developer",
          "Up-to-date documentation for programming libraries and frameworks.",
          "When developers ask about a library or framework, look up its current documentation and give working examples "
          "for the version they use.",
          ["How do I use React Server Components?", "pandas: group by month and sum", "FastAPI dependency injection example"],
          "https://mcp.context7.com/mcp", "shared", NO_KEY + " A free API key raises the limits.", auth="none"),
    _item("deepwiki", "DeepWiki", "DW", "#2563eb", "search", "Developer",
          "Ask questions about public GitHub repositories.",
          "Answer questions about how public open-source repositories work, using their generated documentation; name the "
          "repository as owner/repo.",
          ["How does authentication work in fastapi/fastapi?", "Explain the architecture of vercel/next.js"],
          "https://mcp.deepwiki.com/mcp", "shared", NO_KEY, auth="none"),
    _item("hugging-face", "Hugging Face", "HF", "#ff9d00", "sparkles", "Data & analytics",
          "Find AI models, datasets and Spaces on Hugging Face.",
          "Help find and compare AI models, datasets and Spaces on Hugging Face, and explain how to use them.",
          ["Find a good model for Arabic speech-to-text", "Datasets for invoice extraction", "Compare small open LLMs"],
          "https://huggingface.co/mcp", "shared", NO_KEY + " A Hugging Face token adds your own resources.", auth="none"),
]

GALLERY += [
    _item("power-bi-authoring", "Power BI model authoring", "PBI", "#f2c811", "trending-up", "Data & analytics",
          "Build and change Power BI semantic models: measures, relationships, documentation.",
          "Help build and improve Power BI semantic models in Fabric workspaces: connect to the model the user names (workspace "
          "and model), explain its tables, measures and relationships, write and validate DAX, check best practices and write "
          "documentation. Creating, changing, renaming or deleting model objects changes a shared model: list exactly what will "
          "change and wait for the user to confirm.",
          ["Connect to the Sales model in the Finance workspace", "Document the measures in this model", "Add a year-to-date sales measure"],
          "https://api.fabric.microsoft.com/v1/mcp/powerbi/authoring", "user",
          "Microsoft's hosted Power BI Authoring MCP server (preview), for semantic models in Fabric workspaces. Each person "
          "signs in with their work account and needs Build and Write access to the model. Your Power BI admin turns on the "
          "tenant setting 'Users can use the Power BI Model Context Protocol server endpoint'. " + ENTRA_APP +
          "Permissions: Power BI Service > Workspace.Read.All and SemanticModel.ReadWrite.All. Mark every tool that changes "
          "the model as 'asks first'. Models open in Power BI Desktop can't be reached from VIRA."),
    _item("microsoft-365", "Microsoft 365 (Work IQ)", "M365", "#0078d4", "mail", "Productivity",
          "Ask about your Microsoft 365 work: email, meetings, chats and files, through Microsoft Work IQ.",
          "Answer questions about the user's own Microsoft 365 work (emails, meetings, Teams chats, documents and people) with "
          "the Work IQ tools, and say where each answer comes from. VIRA's own mail, calendar and SharePoint features stay "
          "the first choice for sending email or booking meetings.",
          ["What did I agree to in this week's meetings?", "Summarise the latest on the budget across my email and chats", "Which files did Ahmed share with me recently?"],
          "https://workiq.svc.cloud.microsoft/mcp", "user",
          "Microsoft's Work IQ MCP server (preview). It works only as the signed-in person (no app-only access) and sees only "
          "what they can see. A Global Administrator first creates the Work IQ service principal (Microsoft's Work IQ API "
          "quickstart, step 1). " + ENTRA_APP + "Permissions: Work IQ > WorkIQAgent.Ask. Check Microsoft's Work IQ "
          "licensing for your users first."),
]

# The enterprise app catalogue (catalogue/enterprise-apps-v2.json) comes first, Priority systems at the top; the plugins
# above that it doesn't cover follow as "More plugins", so nothing administrators already added loses its template.
import plugin_catalogue
CATALOGUE, DEFERRED, CATALOGUE_META = plugin_catalogue.load(_item, ENTRA_APP)
_covered = {g["slug"] for g in CATALOGUE}
GALLERY = CATALOGUE + [dict(g, priority="More plugins") for g in GALLERY if g["slug"] not in _covered]

BY_SLUG = {g["slug"]: g for g in GALLERY}
