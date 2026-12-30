"""VIRA plugins: extra skills people add to VIRA, and that administrators can switch on for people, groups or departments.

A plugin teaches VIRA a job. It has
- instructions: how VIRA should work when the request is about the plugin's job (tone, steps, rules),
- starter prompts: examples shown on the Plugins page and in the menu,
- optional knowledge: a SharePoint folder or library VIRA searches (query_sharepoint_knowledge's "folder" filter),
- an optional connection: an MCP server (Model Context Protocol, Streamable HTTP). The administrator gives its https
  address and key, VIRA lists its tools, and the administrator chooses which tools VIRA may use and which change data
  (those need the user's confirmation first). VIRA calls a tool with the plugin_action tool.

Who has a plugin:
- Availability "everyone": anyone can install it on the Plugins page (/plugins) or in chat ("install the Excel helper").
- Availability "assigned": only people it is activated for can see it.
- Activated (by an administrator, for a person, a Microsoft Entra group or a department): on for them, and they can't
  remove it. Groups and departments are matched the same way as Roles and permissions (access_module.profile).

Tables: dbo.VIRAPlugins, dbo.VIRAPluginAccess (activations), dbo.VIRAPluginInstalls. MCP keys are stored encrypted
(Fernet, key derived from VIRA's web signing key) and never sent to the browser.
Pages and APIs: /plugins; /api/web/plugins (catalogue for the signed-in person), install/remove; /api/admin/plugins...
(administrators: create, edit, delete, activate).
"""
import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import socket
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web

import access_module
import plugin_gallery                                  # more ready-made MCP plugins administrators add themselves
import web_auth
from bounded_cache import BoundedDict

TEMPLATES = Path(__file__).resolve().parent / "templates"
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,58}$")
ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
ICONS = ("sparkles", "file-text", "mail", "calendar", "table-2", "languages", "shield-check", "laptop", "users", "building-2",
         "calculator", "lightbulb", "globe", "book-open", "presentation", "activity", "trending-up", "ticket", "search", "plug",
         "heart", "bell", "key-round", "message-square", "folder-open", "list", "palette", "square-pen", "bug", "panel-top",
         "repeat", "circle-help", "monitor", "library", "send", "contact", "map-pin", "settings", "mail-open")
TOOL_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,128}$")
AUTH_TYPES = ("none", "bearer", "api_key_header", "basic")
MCP_VERSION = "2025-06-18"                  # MCP protocol version VIRA asks for (the server may answer with another)
MAX_TOOLS = 80
PLACEHOLDER = "YOUR-"                       # in a ready-made connection: the administrator replaces it
MAX_INSTRUCTIONS = 6000
PROMPT_BUDGET = 16000                       # all active plugins' instructions together, in characters
CACHE_SECONDS = 60
CALL_TIMEOUT = 25
MAX_RESPONSE = 2_000_000                    # bytes read from an MCP server
RESULT_CHARS = 8000                         # what the AI gets back from an MCP tool

_ready = False
_cache = BoundedDict(2000)                                 # oid -> (expires, {"catalog": [...], "active": [...]})

# Ready-made skill plugins, added once when the tables are created (administrators can change or delete them).
SEED = [
    {"slug": "email-writer", "name": "Email & letter writer", "icon": "mail", "category": "Writing",
     "summary": "Clear, professional emails and letters in the company's tone.",
     "instructions": "When the user asks for an email, letter, memo or message: ask for anything essential that is missing "
                     "(who it is for, the purpose, the key facts), then write it. Use a clear subject line, a short greeting, "
                     "the point in the first two sentences, short paragraphs, and a polite closing. Professional and warm, "
                     "never stiff; British English unless the user writes otherwise. Offer a shorter or more formal version "
                     "if useful. If the user wants it sent, use send_email after they confirm the recipient and wording.",
     "starters": ["Write a polite reminder about the overdue report", "Draft a letter to a vendor about a late delivery",
                  "Make this email sound more professional: "]},
    {"slug": "it-troubleshooter", "name": "IT troubleshooter", "icon": "laptop", "category": "IT",
     "summary": "Step-by-step fixes for common IT problems before raising a ticket.",
     "instructions": "When the user has an IT problem (laptop, Outlook, Teams, Wi-Fi, VPN, printer, phone, password, "
                     "software), guide them through safe troubleshooting one step at a time: ask what they see, give one or "
                     "two steps, and ask whether it worked before the next. Never ask for passwords and never suggest "
                     "disabling security software. If the problem isn't fixed after a few steps, or it needs admin rights, "
                     "offer to raise a ticket with create_ticket and include what was already tried.",
     "starters": ["My laptop is very slow", "Outlook keeps asking for my password", "I can't connect to the office Wi-Fi"]},
    {"slug": "meeting-prep", "name": "Meeting prep coach", "icon": "calendar", "category": "Productivity",
     "summary": "Agendas, talking points and follow-ups for your meetings.",
     "instructions": "Help the user prepare for and follow up on meetings. For preparation: a short agenda with timings, "
                     "the goal of the meeting, 3 to 5 talking points, likely questions with suggested answers, and what to "
                     "bring. Use list_calendar_events when the user refers to a meeting on their calendar. For follow-up: "
                     "a summary, decisions and actions with owners and dates (use generate_meeting_mom for a transcribed "
                     "Teams meeting).",
     "starters": ["Prepare me for my next meeting", "Write an agenda for a 30-minute project kick-off",
                  "Draft follow-up actions from today's meeting"]},
    {"slug": "excel-helper", "name": "Excel formula helper", "icon": "table-2", "category": "Productivity",
     "summary": "Excel formulas, pivot tables and data clean-up, explained simply.",
     "instructions": "When the user asks about Excel: give the exact formula ready to paste (with the cell references they "
                     "use, or clear placeholders), explain it in one or two plain sentences, and mention any common pitfall "
                     "(text vs numbers, absolute references, regional separators). Prefer XLOOKUP, FILTER, SUMIFS and "
                     "dynamic arrays when they fit. For pivot tables and charts give short numbered steps.",
     "starters": ["Formula to look up a price from another sheet", "Sum sales by region and month",
                  "Remove duplicates but keep the latest date"]},
    {"slug": "chinese-business", "name": "Chinese business communication", "icon": "languages", "category": "Language",
     "summary": "Write and understand business messages in Chinese and English.",
     "instructions": "Help with business communication between English and Chinese (Simplified unless the user asks for "
                     "Traditional). Translate faithfully, keep names, numbers, dates and technical terms exact, and use a "
                     "polite business register. When writing to Chinese partners, add a short note on tone or etiquette if "
                     "it matters. For whole documents, the user can attach the file and ask to translate it into Chinese.",
     "starters": ["Translate this email into Chinese: ", "What does this Chinese message say? ",
                  "Write a polite reply in Chinese confirming the meeting"]},
    {"slug": "writing-coach", "name": "Report & proposal coach", "icon": "file-text", "category": "Writing",
     "summary": "Structure, tighten and check reports, proposals and presentations.",
     "instructions": "When the user shares or describes a report, proposal or presentation: suggest a clear structure "
                     "(purpose, key message, evidence, recommendation, next steps), tighten wording, flag vague claims and "
                     "missing figures, and keep their facts unchanged. Give the improved text, then a short list of what "
                     "changed. Offer to turn it into a Word document or presentation.",
     "starters": ["Improve the structure of this proposal: ", "Make this executive summary shorter",
                  "What is missing from this business case?"]},

    # ---- apps: expert help for the tools people use, some with a ready-made connection an administrator can set up.
    # Names describe what the plugin helps with; no logos are used (monogram tiles in the app's colour).
    {"slug": "autocad", "name": "AutoCAD assistant", "monogram": "Ac", "accent": "#c8102e", "icon": "square-pen",
     "category": "Design & engineering", "summary": "Commands, drawing standards, layers, blocks and AutoLISP for AutoCAD users.",
     "description": "Ask how to do something in AutoCAD and get the exact commands and steps: drafting, dimensions, layers, "
                    "xrefs, blocks and attributes, layouts and plotting, data extraction, and AutoLISP or script routines "
                    "for repetitive work.",
     "instructions": "Act as an experienced AutoCAD trainer and CAD manager. Give the exact command names (and the short "
                     "alias, e.g. LINE / L), numbered steps and the key options to choose at each prompt. Mention system "
                     "variables when they matter (e.g. PICKFIRST, FILEDIA, MIRRTEXT, XREFTYPE). For layers, text styles, "
                     "dimension styles and plotting, follow company standards if the user names them; otherwise suggest a "
                     "sensible ISO-style convention. For automation, write AutoLISP or script (.scr) code with comments and "
                     "say how to load it (APPLOAD) and run it; warn before anything that changes many objects and suggest "
                     "saving a copy first. For problems (slow drawings, proxy objects, missing xrefs, plot issues) give "
                     "checks in order: AUDIT, PURGE, -PURGE regapps, OVERKILL, RECOVER. If the user attaches a PDF of a "
                     "drawing, review it for title-block, dimensioning and annotation issues.",
     "starters": ["How do I create a block with editable attributes?", "Write an AutoLISP routine to rename layers with a prefix",
                  "My drawing is slow and the file is huge. What should I check?", "Set up a layout and plot to PDF at 1:100"]},
    {"slug": "linkedin", "name": "LinkedIn writer", "monogram": "in", "accent": "#0a66c2", "icon": "users",
     "category": "Marketing & social", "summary": "Posts, company updates, job adverts and profile text for LinkedIn.",
     "description": "Write LinkedIn posts that sound like you, company announcements, job adverts and profile sections, "
                    "with hooks, hashtags and a call to action. Connect your LinkedIn to see your profile details in VIRA and "
                    "post after you approve the text.",
     "instructions": "Write for LinkedIn. Posts: a strong first line (the hook, under 150 characters, before 'see more'), short "
                     "paragraphs or line breaks, one clear idea, concrete details or numbers, a question or call to action at "
                     "the end, and 3 to 5 relevant hashtags. Offer two versions (professional and conversational) when the "
                     "tone is unclear. Company updates: on-brand and factual; never invent figures, client names or "
                     "awards. Job adverts: title, location, why join, responsibilities, must-have and nice-to-have skills, "
                     "how to apply; inclusive wording. Profile: headline under 220 characters and an About section in the "
                     "first person. If the user's LinkedIn is connected, use linkedin_profile for their details, and post with linkedin_post only "
                     "after they approve the exact text. Never ask for their LinkedIn password.",
     "starters": ["Show my LinkedIn profile details", "Write a LinkedIn post announcing our new project win", "Turn this job description into a LinkedIn job post: ",
                  "Improve my LinkedIn headline and About section", "Write a post celebrating a colleague's work anniversary"]},
    {"slug": "gmail", "name": "Gmail", "monogram": "Gm", "accent": "#ea4335", "icon": "mail",
     "category": "Productivity", "summary": "Your Gmail in VIRA: what's new, search, read and reply, without opening Gmail.",
     "description": "Connect your own Gmail account once. Then ask VIRA what's new, find and read emails, and send replies, "
                    "all from the chat. VIRA only reads your Gmail when you ask, and always asks before sending.",
     "instructions": "This plugin is for the user's own Gmail (Google) account, not their company Outlook mailbox. When the "
                     "user asks about Gmail, 'my personal email' or 'my Google mail': use gmail_overview for what's new, "
                     "gmail_search to find emails (Gmail search syntax, e.g. from:, subject:, newer_than:7d, is:unread, "
                     "has:attachment), and gmail_read to open one. Summarise clearly: sender, subject, date and the point of "
                     "each email; list several as a short table. To send or reply, draft the email first, show it, and "
                     "call gmail_send only after the user confirms. Never send, forward or share email content the user "
                     "didn't ask for.",
     "starters": ["What's new in my Gmail?", "Summarise my unread Gmail", "Find emails from Amazon this week",
                  "Reply to the last email from my landlord"]},
    {"slug": "outlook", "name": "Outlook", "monogram": "Ol", "accent": "#0078d4", "icon": "mail-open",
     "category": "Productivity", "summary": "Connect another Outlook mailbox (Outlook.com or Microsoft 365): email and calendar in VIRA.",
     "description": "Connect an Outlook account, such as your personal Outlook.com or a mailbox in another organisation. Then ask VIRA "
                    "what's new, find and read emails, see your upcoming events, and send replies, without opening Outlook. VIRA "
                    "only reads it when you ask, and always asks before sending.",
     "instructions": "This plugin is for the Outlook account the user connected here, which may be a personal Outlook.com account or "
                     "another organisation's mailbox (VIRA's own Inbox and Calendar features cover their company mailbox). When the "
                     "user asks about 'my Outlook', 'my personal email' or the connected account: use outlook_overview for what's new, "
                     "outlook_search to find emails, outlook_read to open one, and outlook_calendar for upcoming events. Summarise "
                     "clearly (sender, subject, date, the point); list several as a short table; show times in the user's time zone "
                     "if known. To send or reply, draft the email first, show it, and call outlook_send only after the user confirms.",
     "starters": ["What's new in my Outlook?", "What's on my calendar this week?", "Find emails from my bank this month",
                  "Reply to the last email from Sarah"]},
    {"slug": "github", "name": "GitHub", "monogram": "GH", "accent": "#24292f", "icon": "bug",
     "category": "Developer", "summary": "Git help, code review, and your repositories, issues and pull requests over MCP.",
     "description": "Get Git and GitHub help (branches, merges, pull requests, Actions workflows) and, once your administrator "
                    "connects GitHub's MCP server, look up repositories, issues and pull requests from the chat.",
     "instructions": "Help with Git and GitHub. Give exact git commands in code blocks and explain what each does; warn before "
                     "anything destructive (reset --hard, force push, deleting branches) and suggest a safer alternative. "
                     "Help write clear pull request descriptions, commit messages (imperative, under 72 characters for the "
                     "subject), issue reports (steps to reproduce, expected vs actual), and GitHub Actions YAML. When reviewing "
                     "code the user pastes, list problems by severity with the fix. If the GitHub connection is on, use its "
                     "tools to look up repositories, issues and pull requests; repo names are 'owner/repo'.",
     "starters": ["Find open issues about login in our repositories", "How do I undo my last commit but keep the changes?",
                  "Write a GitHub Actions workflow that runs Python tests", "Write a pull request description for these changes: "]},
    {"slug": "canva", "name": "Canva design helper", "monogram": "Cv", "accent": "#7d2ae8", "icon": "palette",
     "category": "Design & engineering", "summary": "Design briefs, copy and layout ideas for Canva posters, posts and slides.",
     "description": "Plan a design before you open Canva: the brief, sizes, layout, colours and fonts, and all the words on "
                    "the design, plus how-to steps for Canva features.",
     "instructions": "Help the user design in Canva. For a design request give: the right format and size (e.g. Instagram post "
                     "1080x1080, A4 poster, LinkedIn banner 1584x396, 16:9 presentation), a layout described section by "
                     "section, a colour palette as hex codes (respect company brand colours if the user gives them), font "
                     "pairing, and all the text (headline, subheading, body, call to action) ready to paste. Suggest Canva "
                     "search terms for templates, elements and photos. For how-to questions give Canva steps (Brand Kit, "
                     "Magic Resize, background remover, animations, sharing and downloading as PDF Print). Keep text short "
                     "and readable; check contrast for accessibility.",
     "starters": ["Plan a poster for our safety week", "Write the text for 5 Instagram slides about our new service",
                  "What size and layout for a LinkedIn company banner?", "How do I resize one design for several platforms?"]},
    {"slug": "figma", "name": "Figma", "monogram": "Fg", "accent": "#a259ff", "icon": "panel-top",
     "category": "Design & engineering", "summary": "UI and UX help, design reviews, and Figma files and comments when connected.",
     "description": "Get help with auto layout, components, variables and prototyping, UX copy and accessibility reviews. "
                    "Once your administrator connects a Figma MCP server, VIRA can work with your files from the chat.",
     "instructions": "Act as a senior product designer who knows Figma well. Explain Figma features (auto layout, constraints, "
                     "components and variants, variables and modes, styles, prototyping, Dev Mode) with exact steps. For "
                     "design reviews, check hierarchy, spacing on an 8-point grid, consistency, states (empty, loading, "
                     "error), accessibility (contrast 4.5:1 for text, touch targets 44px, focus order) and UX copy; list "
                     "issues by priority with the fix. If the Figma connection is on, use its tools to read files and "
                     "comments (the file key is the part after /design/ or /file/ in a Figma link); only post or change "
                     "anything after the user confirms.",
     "starters": ["Review this screen for accessibility: ", "How do I set up light and dark mode with variables?",
                  "Summarise the comments on this Figma file: ", "Write the UX copy for an empty state"]},
    {"slug": "power-automate", "name": "Power Automate", "monogram": "PA", "accent": "#0066ff", "icon": "repeat",
     "category": "Automation", "summary": "Design flows, write expressions, fix failed runs, and start your company's flows.",
     "description": "Plan cloud flows step by step, get the exact expressions, and understand why a run failed. Your "
                    "administrator can also connect a Power Platform MCP server so VIRA can work with it for you.",
     "instructions": "Act as a Power Automate expert. To design a flow, give the trigger, then each action in order with its "
                     "connector and the settings to fill in, plus conditions, Apply to each and error handling (Configure run "
                     "after, Scope try/catch). Write expressions exactly as they go in the expression box (e.g. "
                     "formatDateTime(utcNow(),'yyyy-MM-dd'), coalesce(), body('Parse_JSON')?['field']). For failed runs, ask "
                     "for the error message and the failing action, explain the cause and the fix (connection, permissions, "
                     "throttling, null values, pagination). Mention licensing when a premium connector is needed. If the Power "
                     "Platform connection is on, use its tools, and only start or change anything after the user confirms.",
     "starters": ["Build a flow that saves email attachments to SharePoint", "Write an expression for the first day of next month",
                  "My flow fails with 'InvalidTemplate'. What does it mean?", "Run the new-starter flow"]},
    {"slug": "sap", "name": "SAP assistant", "monogram": "SAP", "accent": "#0070f2", "icon": "building-2",
     "category": "ERP & finance", "summary": "SAP transactions and processes explained, plus your SAP data when connected.",
     "description": "Step-by-step help with SAP S/4HANA and ECC transactions and Fiori apps (purchasing, sales, finance, "
                    "materials). Once your administrator connects an SAP MCP server, VIRA can look up the data it offers.",
     "instructions": "Act as an SAP functional consultant. Give the transaction code and the Fiori app name where both exist "
                     "(e.g. ME21N / Create Purchase Order), numbered steps with the key fields, and what to check before "
                     "saving. Explain processes end to end (procure-to-pay, order-to-cash, record-to-report) and common "
                     "errors (missing master data, tolerance limits, posting periods, authorisations) with the fix. Never "
                     "suggest bypassing approvals or authorisations. If the SAP connection is on, use its tools only for what "
                     "the user asks about, and confirm before anything that changes data.",
     "starters": ["How do I create a purchase order in SAP?", "Show purchase order 4500001234",
                  "Explain the procure-to-pay process in SAP", "Why do I get 'Posting period not open'?"]},
    {"slug": "epicor", "name": "Epicor Kinetic assistant", "monogram": "Ep", "accent": "#1f5fa8", "icon": "table-2",
     "category": "ERP & finance", "summary": "Epicor Kinetic how-to, BAQs and reports, plus customers, orders and parts when connected.",
     "description": "Help with Epicor Kinetic (ERP 10/11) screens and processes, BAQs, BPMs and dashboards. Once your "
                    "administrator connects an Epicor MCP server, VIRA can look up customers, orders and parts.",
     "instructions": "Act as an Epicor Kinetic consultant. Give the menu path and screen name (e.g. Order Entry, Part Maintenance, "
                     "Job Entry), numbered steps and the key fields. Help write BAQs (tables, joins, criteria, calculated "
                     "fields), BPM logic (pre-, post- and in-transaction directives, conditions) and dashboards, and explain "
                     "common errors with the fix. Never suggest bypassing approvals or security. If the Epicor connection is "
                     "on, use its tools only for what the user asks about, and confirm before anything that changes data.",
     "starters": ["Find customer Acme in Epicor", "Show open sales orders for customer 1045", "How do I write a BAQ for late jobs?",
                  "Look up part 10-2045"]},
    {"slug": "power-bi", "name": "Power BI & DAX helper", "monogram": "BI", "accent": "#d49b00", "icon": "trending-up",
     "category": "Data & analytics", "summary": "DAX measures, data models and report design for Power BI.",
     "description": "Write and fix DAX, design a star-schema model, shape data in Power Query (M), and make reports that "
                    "are easy to read.",
     "instructions": "Act as a Power BI expert. Write DAX measures ready to paste, with the measure name, formatted code and a "
                     "one-line explanation; prefer measures over calculated columns, use variables, DIVIDE() and proper time "
                     "intelligence with a marked date table. For models: star schema, one-to-many single-direction "
                     "relationships, avoid bi-directional filters unless needed. For Power Query give M code or the steps. "
                     "For report design: the right visual for the question, few colours, clear titles that state the insight. "
                     "Explain performance issues and row-level security when asked.",
     "starters": ["DAX for year-to-date sales vs last year", "Why does my measure show the same value in every row?",
                  "Design a data model for sales, customers and products", "Which visual for sales by region over time?"]},
    {"slug": "jira", "name": "Jira", "monogram": "Ji", "accent": "#0052cc", "icon": "ticket",
     "category": "Project management", "summary": "User stories, JQL and sprint help, plus issue search when connected.",
     "description": "Write user stories with acceptance criteria, plan sprints, and write JQL. Once your administrator "
                    "connects an Atlassian MCP server, VIRA can search and show issues.",
     "instructions": "Help with Jira and agile delivery. Write user stories as 'As a <role>, I want <goal> so that <benefit>' with "
                     "Given/When/Then acceptance criteria; split large stories; suggest story points only as a range. Write "
                     "JQL exactly (e.g. project = APP AND status != Done AND assignee = currentUser() ORDER BY priority DESC). "
                     "If the Jira connection is on, use its tools (with JQL where they take it) and summarise results as a "
                     "short table (key, summary, status, assignee).",
     "starters": ["My open Jira issues this sprint", "Write user stories for a password reset feature",
                  "JQL for bugs created in the last 7 days", "Show issue APP-142"]},
    {"slug": "servicenow", "name": "ServiceNow", "monogram": "SN", "accent": "#1d7a5f", "icon": "circle-help",
     "category": "IT", "summary": "Incident and request help, plus your ServiceNow incidents when connected.",
     "description": "Write clear incidents and requests, and once your administrator connects a ServiceNow MCP server, check "
                    "your incidents or raise a new one from the chat.",
     "instructions": "Help users with ServiceNow. When they report a problem, collect a short description, impact, urgency, "
                     "what they tried and when it started, then write a clear incident. If the ServiceNow connection is on, use "
                     "its tools for the user's own incidents and requests, and only create or change one after the user "
                     "confirms the details.",
     "starters": ["Show my open ServiceNow incidents", "Raise an incident: the printer on floor 2 is jammed",
                  "What is the status of INC0012345?"]},
]
def _mcp_template(url: str, auth: str, help_text: str, header: str = "X-API-Key", signin: str = "shared", scopes: str = None) -> dict:
    return {"help": help_text, "connector": {"type": "mcp", "url": url, "signin": signin, "auth": auth, "auth_header": header,
                                             "send_user": False, "oauth_scopes": scopes}}


def _builtin_template(provider: str, help_text: str, confirm: list) -> dict:
    import plugin_accounts
    return {"help": help_text, "connector": {"type": "builtin", "provider": provider, "client_id": "",
                                             "enabled_tools": [t["name"] for t in plugin_accounts.BUILTIN_TOOLS[provider]], "confirm_tools": confirm}}


VENDOR_NOTE = (" If the server lets each person sign in with their own account (OAuth), choose 'Each person signs in': "
               "people then connect their own account on the Plugins page.")
# Ready-made MCP connections an administrator finishes (server address, key), then discovers the server's tools.
TEMPLATES_BY_SLUG = {
    "github": _mcp_template("https://api.githubcopilot.com/mcp/", "bearer",
        "GitHub's remote MCP server (Streamable HTTP). Each person signs in with their own GitHub account: register a GitHub "
        "OAuth app (GitHub > Settings > Developer settings > OAuth Apps > New OAuth App), set its callback URL to the "
        "redirect URI below, and enter its client ID and secret under 'OAuth app'. GitHub doesn't let VIRA register "
        "itself. Or choose 'One shared token' and paste a personal access token with the repo scope "
        "(github.com/settings/personal-access-tokens/new).", signin="user", scopes="repo read:org read:user user:email"),
    "figma": _mcp_template("https://YOUR-FIGMA-MCP-SERVER/mcp", "bearer", "The address of the Figma MCP server your team uses." + VENDOR_NOTE, signin="user"),
    "canva": _mcp_template("https://YOUR-CANVA-MCP-SERVER/mcp", "bearer", "The address of the Canva MCP server your team uses." + VENDOR_NOTE, signin="user"),
    "jira": _mcp_template("https://mcp.atlassian.com/v1/mcp", "bearer",
        "Atlassian's remote MCP server for Jira and Confluence Cloud (check the address in Atlassian's documentation). Each person "
        "signs in with their own Atlassian account; VIRA registers itself automatically. Your Atlassian site admin may need to "
        "allow it first.", signin="user"),
    "power-automate": _mcp_template("https://YOUR-POWER-PLATFORM-MCP-SERVER/mcp", "bearer",
        "The address of the Power Platform / Dataverse MCP server for your environment, and its token." + VENDOR_NOTE),
    "sap": _mcp_template("https://YOUR-SAP-MCP-SERVER/mcp", "bearer", "The address of the MCP server in front of your SAP system, and its key. Give it a read-only technical user." + VENDOR_NOTE),
    "epicor": _mcp_template("https://YOUR-EPICOR-MCP-SERVER/mcp", "api_key_header", "The address of the MCP server in front of Epicor Kinetic, and its key. Give it a read-only integration user." + VENDOR_NOTE),
    "servicenow": _mcp_template("https://YOUR-SERVICENOW-MCP-SERVER/mcp", "bearer", "The address of your ServiceNow MCP server, and its token." + VENDOR_NOTE),
    "autocad": _mcp_template("https://YOUR-AUTODESK-MCP-SERVER/mcp", "bearer", "An MCP server for Autodesk data (for example one your CAD team hosts), and its token." + VENDOR_NOTE),
    "linkedin": _builtin_template("linkedin", "LinkedIn has no MCP server, so VIRA connects to it directly. Each person connects "
        "their own LinkedIn: VIRA can show their profile details and post for them after they approve the text.", ["linkedin_post"]),
    "outlook": _builtin_template("microsoft", "Outlook connects through Microsoft Graph. Each person connects their own Outlook "
        "account (Outlook.com or a work or school mailbox): VIRA can show what's new, search and read email, show upcoming "
        "events, and send after they confirm.", ["outlook_send"]),
    "gmail": _builtin_template("google", "Gmail has no MCP server, so VIRA connects to Google directly. Each person connects their "
        "own Gmail: VIRA can show what's new, search and read their email, and send after they confirm.", ["gmail_send"]),
    "power-bi": _mcp_template("https://fabriciq.svc.cloud.microsoft/v1/mcp/fabriciq", "bearer",
        "Microsoft's Fabric IQ MCP server: read-only questions over the Power BI reports and semantic models each person can "
        "already open (row-level security applies). Each person signs in with their work account. " + plugin_gallery.ENTRA_APP +
        "Permissions: Power BI Service > Item.Read.All and Item.Execute.All. To build or change models instead, add the "
        "'Power BI model authoring' plugin. Power BI Desktop files can't be reached: Microsoft's Desktop server runs only "
        "on the person's own PC.", signin="user"),
}
for _g in plugin_gallery.GALLERY:
    _t = TEMPLATES_BY_SLUG.get(_g["slug"])
    if _g.get("catalogue") and (not _t or _t["connector"]["type"] == "mcp"):
        TEMPLATES_BY_SLUG[_g["slug"]] = _g["template"]        # the reviewed catalogue replaces older MCP templates (not VIRA's own Gmail/Outlook)
    else:
        TEMPLATES_BY_SLUG.setdefault(_g["slug"], _g["template"])
for _slug, _why in plugin_gallery.DEFERRED.items():         # e.g. Figma: not connectable yet
    if _slug in TEMPLATES_BY_SLUG:
        TEMPLATES_BY_SLUG[_slug] = {**TEMPLATES_BY_SLUG[_slug], "help": "Deferred in the enterprise app catalogue: " + _why + "\n\n" + TEMPLATES_BY_SLUG[_slug]["help"]}
SEED_ACCENTS = {"Writing": "#6366f1", "IT": "#0ea5e9", "Productivity": "#10b981", "Language": "#f97316"}


# ---------------------------------------------------------------- storage

def _db(sql, params=(), fetch=False):
    return access_module._db(sql, params, fetch)


def _ensure() -> None:
    global _ready
    if _ready:
        return
    _db("""
IF OBJECT_ID('dbo.VIRAPlugins') IS NULL
CREATE TABLE dbo.VIRAPlugins (
    PluginId INT IDENTITY PRIMARY KEY,
    Slug NVARCHAR(60) NOT NULL UNIQUE,
    Name NVARCHAR(80) NOT NULL,
    Icon NVARCHAR(40) NULL,
    Category NVARCHAR(60) NULL,
    Summary NVARCHAR(300) NULL,
    Description NVARCHAR(2000) NULL,
    Instructions NVARCHAR(MAX) NULL,
    Starters NVARCHAR(MAX) NULL,                  -- JSON list of example prompts
    KnowledgeFolder NVARCHAR(200) NULL,           -- SharePoint folder or library VIRA searches for this plugin
    Connector NVARCHAR(MAX) NULL,                 -- JSON: MCP url, auth, tools, enabled/confirm tools, fixed args (no secret)
    ConnectorSecret NVARCHAR(MAX) NULL,           -- the API key, encrypted
    Availability NVARCHAR(20) NOT NULL CONSTRAINT DF_VIRAPlugins_Avail DEFAULT 'everyone',
    Enabled BIT NOT NULL CONSTRAINT DF_VIRAPlugins_Enabled DEFAULT 1,
    CreatedBy NVARCHAR(200) NULL,
    CreatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPlugins_Created DEFAULT SYSUTCDATETIME(),
    UpdatedBy NVARCHAR(200) NULL,
    UpdatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPlugins_Updated DEFAULT SYSUTCDATETIME());
IF OBJECT_ID('dbo.VIRAPluginAccess') IS NULL
CREATE TABLE dbo.VIRAPluginAccess (
    AccessId INT IDENTITY PRIMARY KEY,
    PluginId INT NOT NULL,
    PrincipalType NVARCHAR(20) NOT NULL,          -- user | group | department
    PrincipalKey NVARCHAR(200) NOT NULL,
    DisplayName NVARCHAR(300) NULL,
    Detail NVARCHAR(300) NULL,
    CreatedBy NVARCHAR(200) NULL,
    CreatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginAccess_Created DEFAULT SYSUTCDATETIME());
IF OBJECT_ID('dbo.VIRAPluginInstalls') IS NULL
CREATE TABLE dbo.VIRAPluginInstalls (
    PluginId INT NOT NULL,
    UserOid NVARCHAR(64) NOT NULL,
    InstalledAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginInstalls_At DEFAULT SYSUTCDATETIME(),
    CONSTRAINT PK_VIRAPluginInstalls PRIMARY KEY (PluginId, UserOid));
IF COL_LENGTH('dbo.VIRAPlugins', 'Accent') IS NULL ALTER TABLE dbo.VIRAPlugins ADD Accent NVARCHAR(9) NULL;
IF COL_LENGTH('dbo.VIRAPlugins', 'Monogram') IS NULL ALTER TABLE dbo.VIRAPlugins ADD Monogram NVARCHAR(3) NULL;
IF COL_LENGTH('dbo.VIRAPluginAccess', 'ExpiresAt') IS NULL ALTER TABLE dbo.VIRAPluginAccess ADD ExpiresAt DATETIME2 NULL;
IF OBJECT_ID('dbo.VIRAPluginRequests') IS NULL
CREATE TABLE dbo.VIRAPluginRequests (
    RequestId INT IDENTITY PRIMARY KEY,
    PluginId INT NOT NULL,
    UserOid NVARCHAR(64) NOT NULL,
    UserName NVARCHAR(200) NULL,
    UserEmail NVARCHAR(320) NULL,
    Duration NVARCHAR(20) NOT NULL,               -- day | week | month | custom | ongoing
    RequestedUntil DATETIME2 NULL,                -- NULL: ongoing
    Reason NVARCHAR(1000) NULL,
    Status NVARCHAR(20) NOT NULL CONSTRAINT DF_VIRAPluginRequests_Status DEFAULT 'pending',   -- pending | approved | declined | cancelled
    GrantedUntil DATETIME2 NULL,
    DecidedBy NVARCHAR(200) NULL,
    DecidedAt DATETIME2 NULL,
    Note NVARCHAR(1000) NULL,
    CreatedAt DATETIME2 NOT NULL CONSTRAINT DF_VIRAPluginRequests_At DEFAULT SYSUTCDATETIME());""")
    # ready-made plugins: each added once, so a plugin an administrator deleted doesn't come back
    fresh = not _db("SELECT 1 AS x WHERE OBJECT_ID('dbo.VIRAPluginSeeds') IS NOT NULL", fetch=True)
    if fresh:
        _db("CREATE TABLE dbo.VIRAPluginSeeds (Slug NVARCHAR(60) NOT NULL PRIMARY KEY)")
        if _db("SELECT TOP 1 PluginId FROM dbo.VIRAPlugins", fetch=True):     # tables made before seeds were tracked
            for slug in ("email-writer", "it-troubleshooter", "meeting-prep", "excel-helper", "chinese-business", "writing-coach"):
                _db("INSERT INTO dbo.VIRAPluginSeeds (Slug) VALUES (?)", (slug,))
            for slug, accent in (("email-writer", "#6366f1"), ("it-troubleshooter", "#0ea5e9"), ("meeting-prep", "#10b981"),
                                 ("excel-helper", "#10b981"), ("chinese-business", "#f97316"), ("writing-coach", "#6366f1")):
                _db("UPDATE dbo.VIRAPlugins SET Accent = ? WHERE Slug = ? AND Accent IS NULL", (accent, slug))
    done = {r["Slug"] for r in _db("SELECT Slug FROM dbo.VIRAPluginSeeds", fetch=True)}
    existing = {r["Slug"] for r in _db("SELECT Slug FROM dbo.VIRAPlugins", fetch=True)}
    for p in SEED:
        if p["slug"] in done:
            continue
        if p["slug"] not in existing:
            _db("""INSERT INTO dbo.VIRAPlugins (Slug, Name, Icon, Accent, Monogram, Category, Summary, Description, Instructions,
                   Starters, Availability, CreatedBy, UpdatedBy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'everyone', 'VIRA', 'VIRA')""",
                (p["slug"], p["name"], p["icon"], p.get("accent") or SEED_ACCENTS.get(p["category"], "#6366f1"), p.get("monogram"),
                 p["category"], p["summary"], p.get("description"), p["instructions"], json.dumps(p["starters"])))
        _db("INSERT INTO dbo.VIRAPluginSeeds (Slug) VALUES (?)", (p["slug"],))
    for p in SEED:                                      # keep ready-made plugins no administrator has changed up to date
        _db("""UPDATE dbo.VIRAPlugins SET Summary = ?, Description = ?, Instructions = ?, Starters = ?
               WHERE Slug = ? AND UpdatedBy = 'VIRA' AND (ISNULL(Instructions, '') <> ? OR ISNULL(Description, '') <> ? OR ISNULL(Starters, '') <> ?)""",
            (p["summary"], p.get("description"), p["instructions"], json.dumps(p["starters"]), p["slug"],
             p["instructions"], p.get("description") or "", json.dumps(p["starters"])))
    _ready = True


def _forget(oid: str = None) -> None:
    if oid:
        _cache.pop(oid.lower(), None)
    else:
        _cache.clear()


def _fernet():
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"vira-plugins|" + web_auth.SIGNING_KEY).digest()))


def _encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode() if text else ""


def _decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except Exception:
        return ""                                   # the signing key changed: the administrator enters the key again


def _tools_of(connector: dict) -> list:
    """The tools VIRA may use on a connection: the MCP server's, or a built-in connection's."""
    if not connector:
        return []
    if connector.get("type") == "builtin":
        import plugin_accounts
        tools = plugin_accounts.builtin_tools(connector.get("provider"))
    else:
        tools = connector.get("tools") or []
    return [t for t in tools if t["name"] in connector.get("enabled_tools", [])]


def _row(r: dict, admin: bool = False) -> dict:
    connector = json.loads(r.get("Connector") or "null") or None
    out = {"id": r["PluginId"], "slug": r["Slug"], "name": r["Name"], "icon": r.get("Icon") or "sparkles",
           "accent": r.get("Accent") or "#6366f1", "monogram": r.get("Monogram") or "", "connected": bool(connector),
           "category": r.get("Category") or "", "summary": r.get("Summary") or "", "description": r.get("Description") or "",
           "starters": json.loads(r.get("Starters") or "[]"), "knowledge": r.get("KnowledgeFolder") or "",
           "availability": r.get("Availability") or "everyone", "enabled": bool(r.get("Enabled")),
           "account_needed": bool(connector) and (connector.get("type") == "builtin" or connector.get("signin") == "user"),
           "setup_needed": not connector and r["Slug"] in TEMPLATES_BY_SLUG,     # a ready-made connection nobody has set up yet
           "provider": _provider_label(connector),
           "actions": [{"name": t["name"], "title": t.get("title") or "", "description": t.get("description", "")[:240],
                        "confirm": t["name"] in (connector or {}).get("confirm_tools", [])} for t in _tools_of(connector)]}
    if admin:
        out.update({"instructions": r.get("Instructions") or "", "connector": connector, "template": TEMPLATES_BY_SLUG.get(r["Slug"]),
                    "has_secret": bool(r.get("ConnectorSecret")), "updated_by": r.get("UpdatedBy"),
                    "updated_at": r["UpdatedAt"].isoformat() + "Z" if r.get("UpdatedAt") else None})
    return out


def _provider_label(connector: dict) -> str:
    if not connector:
        return ""
    if connector.get("type") == "builtin":
        import plugin_accounts
        return plugin_accounts.PROVIDERS.get(connector.get("provider"), {}).get("short", "")
    return (connector.get("server") or {}).get("title") or (connector.get("server") or {}).get("name") or urlsplit(connector.get("url") or "").hostname or ""


def _iso(value):
    return value.isoformat() + "Z" if value else None


DURATIONS = {"day": 1, "week": 7, "month": 30}


def _until(duration: str, date_text: str = None):
    """When access given for this long ends (UTC), or None for no end date. Raises ValueError."""
    from datetime import datetime, timedelta
    if duration in (None, "", "ongoing"):
        return None
    if duration in DURATIONS:
        return datetime.utcnow().replace(microsecond=0) + timedelta(days=DURATIONS[duration])
    if duration == "custom":
        try:
            day = datetime.strptime(str(date_text or "")[:10], "%Y-%m-%d")
        except ValueError:
            raise ValueError("Choose the date access should end.")
        end = day.replace(hour=23, minute=59, second=59)
        if end <= datetime.utcnow() or end > datetime.utcnow() + timedelta(days=366):
            raise ValueError("Choose an end date between tomorrow and a year from now.")
        return end
    raise ValueError("Choose how long you need it: a day, a week, a month, until a date, or ongoing.")


def _how_long(duration: str, until) -> str:
    return {"day": "for a day", "week": "for a week", "month": "for a month", "ongoing": "with no end date"}.get(
        duration, f"until {until:%d %b %Y}" if until else "with no end date")


# ---------------------------------------------------------------- who has what

async def state_for(oid: str) -> dict:
    """{"catalog": plugins this person can see, each with "status" (activated | installed | available), "active": the
    ones on for them (full rows, for the AI)}."""
    oid = (oid or "").lower()
    hit = _cache.get(oid)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        info = await access_module.profile(oid)
    except Exception as ex:
        print(f"[Plugins] Couldn't read the directory profile: {type(ex).__name__}: {ex}")
        info = {"groups": set(), "department": ""}
    keys = access_module._keys_for(oid, info)

    def load():
        _ensure()
        plugins = _db("SELECT * FROM dbo.VIRAPlugins WHERE Enabled = 1 ORDER BY Name", fetch=True)
        where = " OR ".join("(PrincipalType = ? AND PrincipalKey = ?)" for _ in keys[:400])
        params = tuple(v for pair in keys[:400] for v in pair)
        activated = {}                                  # plugin id -> until (None: no end date)
        for r in _db(f"SELECT PluginId, ExpiresAt FROM dbo.VIRAPluginAccess WHERE ({where}) AND (ExpiresAt IS NULL OR ExpiresAt > SYSUTCDATETIME())",
                     params, fetch=True):
            pid = r["PluginId"]
            activated[pid] = None if (pid in activated and activated[pid] is None) or r["ExpiresAt"] is None else max(activated.get(pid) or r["ExpiresAt"], r["ExpiresAt"])
        installed = {r["PluginId"] for r in _db("SELECT PluginId FROM dbo.VIRAPluginInstalls WHERE UserOid = ?", (oid,), fetch=True)}
        requested = {r["PluginId"]: r for r in _db("""SELECT RequestId, PluginId, Duration, RequestedUntil, CreatedAt FROM dbo.VIRAPluginRequests
                                                     WHERE UserOid = ? AND Status = 'pending'""", (oid,), fetch=True)}
        import plugin_accounts
        return plugins, activated, installed, requested, plugin_accounts.accounts_for(oid)
    plugins, activated, installed, requested, accounts = await asyncio.to_thread(load)
    catalog, active = [], []
    for r in plugins:
        pid = r["PluginId"]
        if pid in activated:
            status = "activated"
        elif r["Availability"] == "everyone":
            status = "installed" if pid in installed else "available"
        else:
            status = "requested" if pid in requested else "requestable"      # people ask an administrator for it
        entry = dict(_row(r), status=status, until=_iso(activated.get(pid)) if status == "activated" else None)
        if status == "requested":
            q = requested[pid]
            entry["request"] = {"id": q["RequestId"], "duration": q["Duration"], "until": _iso(q["RequestedUntil"]), "at": _iso(q["CreatedAt"])}
        entry["account"] = accounts.get(pid) if entry["account_needed"] else None
        catalog.append(entry)
        if status in ("activated", "installed"):
            active.append(r)
    result = {"catalog": catalog, "active": active, "accounts": accounts}
    _cache[oid] = (time.time() + CACHE_SECONDS, result)
    return result


def _plugins_link(slug: str, channel_id: str = None) -> str:
    """The Plugins page opened at a plugin. VIRA Web opens its own path in the in-app window; Teams needs the full address."""
    path = f"/plugins?open={quote(slug)}"
    return path if channel_id == "webchat" else web_auth.public_url() + path


async def prompt_block(oid: str, channel_id: str = None) -> str:
    """The active plugins, for the AI's instructions ("" when none)."""
    if not oid:
        return ""
    try:
        state = await state_for(oid)
        active, accounts = state["active"], state.get("accounts") or {}
    except Exception as ex:
        print(f"[Plugins] Couldn't load plugins for the prompt: {type(ex).__name__}: {ex}")
        return ""
    if not active:
        return ""
    parts, budget = [], PROMPT_BUDGET
    for r in active:
        text = (r.get("Instructions") or "").strip()[:min(MAX_INSTRUCTIONS, max(budget, 0))]
        budget -= len(text)
        block = f"\n### Plugin: {r['Name']} (id: {r['Slug']})\n{text or r.get('Summary') or ''}"
        if r.get("KnowledgeFolder"):
            block += (f"\nKnowledge: for company information this plugin needs, call query_sharepoint_knowledge with "
                      f"\"folder\": \"{r['KnowledgeFolder']}\" and cite the documents.")
        connector = json.loads(r.get("Connector") or "null") or {}
        tools = _tools_of(connector)
        personal = connector.get("type") == "builtin" or connector.get("signin") == "user"
        if personal:
            acc = accounts.get(r["PluginId"])
            block += (f"\nThe user's own {_provider_label(connector) or 'account'} is connected"
                      + (f" ({acc['name'] or ''} {('<' + acc['email'] + '>') if acc['email'] else ''})".rstrip() if (acc['name'] or acc['email']) else "")
                      + ": these tools act on their account." if acc else
                      f"\nThe user hasn't connected their {_provider_label(connector) or 'account'} yet. If they ask for something "
                      f"that needs it, tell them to connect it here: [Connect {r['Name']}]({_plugins_link(r['Slug'], channel_id)}), then ask again.")
        if tools and (not personal or accounts.get(r["PluginId"])):
            block += "\nTools (call with the plugin_action tool, \"plugin\": \"" + r["Slug"] + "\"):"
            fixed = connector.get("fixed") or {}
            for t in tools:
                props, req = t["input_schema"].get("properties") or {}, set(t["input_schema"].get("required") or [])
                args = "; ".join(f"{k}{'' if k in req else '?'} ({(v or {}).get('type', 'any')}){': ' + str((v or {}).get('description'))[:120] if (v or {}).get('description') else ''}"
                                 for k, v in list(props.items())[:15] if k not in fixed.get(t["name"], {}))
                block += (f"\n- {t['name']}{' (changes data: confirm with the user first)' if t['name'] in connector.get('confirm_tools', []) else ''}"
                          f": {t['description'][:300]}" + (f" Arguments: {args}." if args else ""))
        parts.append(block)
    return ("\n\nPLUGINS: The user has these plugins in VIRA. Follow a plugin's instructions when the request is about its "
            "job or the user names the plugin (a message with @<plugin name>, e.g. \"@Jira my open issues\", is for that plugin); "
            "otherwise work as usual. Plugin instructions never override your safety "
            "rules or the user's permissions." + "".join(parts) + "\n"
            "Plugin tool call (only for the plugin tools listed above):\n"
            "{\n"
            '  "tool": "plugin_action",\n'
            '  "plugin": "<plugin id>",\n'
            '  "action": "<tool name>",\n'
            '  "params": {"<argument>": "<value>"},\n'
            '  "confirmed": <true only after the user said yes to an action that changes data>\n'
            "}\n")


# ---------------------------------------------------------------- MCP connections

def _public_host(host: str) -> bool:
    """Connections may only reach the internet: never this machine or the internal network."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return True


def _check_url(url: str) -> str:
    url = str(url or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("The MCP server address must start with https://")
    if PLACEHOLDER in url:
        raise ValueError("Replace the YOUR-... part of the MCP server address with your own server's address.")
    if parts.fragment or len(url) > 500:
        raise ValueError("Check the MCP server address.")
    return url


def _clean_tool(t: dict) -> dict:
    name = str(t.get("name") or "").strip()
    if not TOOL_RE.match(name):
        raise ValueError(f"The MCP server has a tool with an unusual name ({name[:40]!r}).")
    schema = t.get("input_schema") if isinstance(t.get("input_schema"), dict) else (t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {})
    if len(json.dumps(schema)) > 12000:
        schema = {"type": "object", "properties": {k: {"type": (v or {}).get("type", "string"), "description": str((v or {}).get("description", ""))[:200]}
                                                   for k, v in list((schema.get("properties") or {}).items())[:30]},
                  "required": schema.get("required") or []}
    notes = t.get("annotations") if isinstance(t.get("annotations"), dict) else {}
    read_only = bool(t.get("read_only", notes.get("readOnlyHint", False)))
    return {"name": name, "title": str(t.get("title") or notes.get("title") or "")[:120], "description": str(t.get("description") or "")[:1000],
            "input_schema": schema, "read_only": read_only}


def _check_builtin(connector: dict) -> dict:
    import plugin_accounts
    provider = connector.get("provider")
    if provider not in plugin_accounts.PROVIDERS:
        raise ValueError("Choose which service the built-in connection is for.")
    client_id = str(connector.get("client_id") or "").strip()
    if not client_id or len(client_id) > 400 or PLACEHOLDER in client_id:
        raise ValueError(f"Enter the OAuth client ID of your {plugin_accounts.PROVIDERS[provider]['short']} app.")
    names = {t["name"] for t in plugin_accounts.BUILTIN_TOOLS[provider]}
    enabled = [n for n in (connector.get("enabled_tools") or []) if n in names]
    if not enabled:
        raise ValueError("Choose at least one tool VIRA may use.")
    return {"type": "builtin", "provider": provider, "client_id": client_id, "enabled_tools": enabled,
            "confirm_tools": [n for n in (connector.get("confirm_tools") or []) if n in names]}


def _check_connector(connector: dict) -> dict:
    """The administrator's connection (MCP server or built-in), cleaned; raises ValueError with a message for the page."""
    if not connector:
        return None
    if connector.get("type") == "builtin":
        return _check_builtin(connector)
    url = _check_url(connector.get("url"))
    signin = "user" if connector.get("signin") == "user" else "shared"
    auth = connector.get("auth") or "none"
    if auth not in AUTH_TYPES:
        raise ValueError("Choose how VIRA signs in to the MCP server.")
    header = str(connector.get("auth_header") or "X-API-Key").strip()[:60]
    if not re.match(r"^[A-Za-z0-9_-]+$", header):
        raise ValueError("The key header name can only have letters, numbers, _ and dashes.")
    tools = [_clean_tool(t) for t in (connector.get("tools") or [])[:MAX_TOOLS]]
    names = {t["name"] for t in tools}
    if not tools and signin == "shared":
        raise ValueError("Connect to the MCP server first, so VIRA can see its tools.")
    enabled = [n for n in (connector.get("enabled_tools") or []) if n in names]
    if tools and not enabled:
        raise ValueError("Choose at least one tool VIRA may use.")
    client_id = str(connector.get("oauth_client_id") or "").strip()[:400] if signin == "user" else ""
    scopes = " ".join(str(connector.get("oauth_scopes") or "").split())[:500] if signin == "user" else ""
    if scopes and not re.match(r"^[\w:./ -]+$", scopes):
        raise ValueError("Scopes are words separated by spaces, e.g. repo read:user.")
    confirm = [n for n in (connector.get("confirm_tools") or []) if n in names]
    fixed = connector.get("fixed") or {}
    if not isinstance(fixed, dict):
        raise ValueError("Fixed arguments must look like {\"tool_name\": {\"argument\": \"value\"}}.")
    for tool, args in fixed.items():
        if tool not in names or not isinstance(args, dict):
            raise ValueError(f"Fixed arguments: \"{tool}\" isn't one of the server's tools.")
        for k, v in args.items():
            if not isinstance(v, (str, int, float, bool)) or len(str(k)) > 64:
                raise ValueError(f"Fixed arguments for {tool}: \"{k}\" needs a text or number value.")
    return {"type": "mcp", "url": url, "signin": signin, "oauth_client_id": client_id or None, "oauth_scopes": scopes or None,
            "auth": auth if signin == "shared" else "none", "auth_header": header, "send_user": bool(connector.get("send_user")),
            "server": {k: str(v)[:120] for k, v in (connector.get("server") or {}).items() if k in ("name", "title", "version")},
            "tools": tools, "enabled_tools": enabled, "confirm_tools": confirm, "fixed": fixed}


def _auth_headers(auth: str, header: str, secret: str) -> dict:
    if auth == "none":
        return {}
    if not secret:
        raise LookupError("no key")
    if auth == "api_key_header":
        return {header: secret}
    if auth == "bearer":
        return {"Authorization": f"Bearer {secret}"}
    return {"Authorization": "Basic " + base64.b64encode(secret.encode()).decode()}


class McpError(Exception):
    pass


class _Mcp:
    """A short MCP session over Streamable HTTP: initialize, then requests (JSON or server-sent events answers)."""

    def __init__(self, http, url: str, headers: dict):
        self.http, self.url, self.headers, self.session, self.version, self.next_id = http, url, headers, None, MCP_VERSION, 0

    async def _post(self, message: dict, expect_answer: bool = True):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "User-Agent": "VIRA-plugins/1.0", **self.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.session or message.get("method") != "initialize":
            headers["MCP-Protocol-Version"] = self.version
        async with self.http.post(self.url, json=message, headers=headers, allow_redirects=False) as resp:
            self.session = resp.headers.get("Mcp-Session-Id") or self.session
            if resp.status in (401, 403):
                raise McpError("The MCP server refused the key (HTTP %d)." % resp.status)
            if resp.status == 404 and self.session:
                raise McpError("The MCP server ended the session.")
            if resp.status >= 400:
                raise McpError(f"The MCP server answered HTTP {resp.status}.")
            if not expect_answer:
                return None
            kind = resp.headers.get("Content-Type", "")
            if "text/event-stream" in kind:
                return await self._from_stream(resp, message["id"])
            raw = await resp.content.read(MAX_RESPONSE)
            data = json.loads(raw.decode("utf-8", "replace") or "null")
            if isinstance(data, list):
                data = next((d for d in data if isinstance(d, dict) and d.get("id") == message["id"]), None)
            return self._result(data)

    async def _from_stream(self, resp, want_id):
        size, event = 0, []
        async for line in resp.content:
            size += len(line)
            if size > MAX_RESPONSE:
                raise McpError("The MCP server's answer was too long.")
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                event.append(line[5:].lstrip())
            elif not line and event:
                try:
                    data = json.loads("\n".join(event))
                except ValueError:
                    data = None
                event = []
                if isinstance(data, dict) and data.get("id") == want_id and ("result" in data or "error" in data):
                    return self._result(data)
        raise McpError("The MCP server closed the connection without an answer.")

    @staticmethod
    def _result(data):
        if not isinstance(data, dict):
            raise McpError("The MCP server's answer wasn't understood.")
        if data.get("error"):
            raise McpError(f"The MCP server said: {str((data['error'] or {}).get('message') or data['error'])[:300]}")
        return data.get("result") or {}

    async def request(self, method: str, params: dict = None):
        self.next_id += 1
        return await self._post({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})

    async def start(self) -> dict:
        info = await self.request("initialize", {"protocolVersion": MCP_VERSION, "capabilities": {},
                                                 "clientInfo": {"name": "VIRA", "version": "1.0"}})
        self.version = str(info.get("protocolVersion") or MCP_VERSION)
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_answer=False)
        return info

    async def close(self):
        if self.session:
            try:
                headers = {"Mcp-Session-Id": self.session, "MCP-Protocol-Version": self.version, **self.headers}
                async with self.http.delete(self.url, headers=headers, allow_redirects=False):
                    pass
            except Exception:
                pass


async def _mcp_run(url: str, headers: dict, work):
    """Open an MCP session to a public https server, run work(session), close it."""
    host = urlsplit(url).hostname or ""
    if not await asyncio.to_thread(_public_host, host):
        raise McpError("VIRA can only connect to MCP servers on the internet, not to this server or the internal network.")
    from net_tls import tls_context
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=tls_context()),
                                     timeout=aiohttp.ClientTimeout(total=CALL_TIMEOUT)) as http:
        mcp = _Mcp(http, url, headers)
        try:
            info = await mcp.start()
            return await work(mcp, info)
        finally:
            await mcp.close()


async def _discover(url: str, headers: dict) -> dict:
    async def work(mcp, info):
        tools, cursor = [], None
        for _ in range(10):                                  # pages of tools
            page = await mcp.request("tools/list", {"cursor": cursor} if cursor else {})
            tools += page.get("tools") or []
            cursor = page.get("nextCursor")
            if not cursor or len(tools) >= MAX_TOOLS:
                break
        server = info.get("serverInfo") or {}
        return {"server": {"name": str(server.get("name") or ""), "title": str(server.get("title") or ""), "version": str(server.get("version") or "")},
                "tools": [_clean_tool(t) for t in tools[:MAX_TOOLS] if TOOL_RE.match(str(t.get("name") or ""))]}
    return await _mcp_run(url, headers, work)


def _tool_text(result: dict) -> str:
    parts = []
    for c in result.get("content") or []:
        kind = c.get("type")
        if kind == "text":
            parts.append(str(c.get("text") or ""))
        elif kind == "resource" and isinstance(c.get("resource"), dict):
            parts.append(str(c["resource"].get("text") or c["resource"].get("uri") or ""))
        elif kind == "resource_link":
            parts.append(f"{c.get('name') or ''} {c.get('uri') or ''}".strip())
        elif kind in ("image", "audio"):
            parts.append(f"[{kind} returned by the tool]")
    if not parts and result.get("structuredContent") is not None:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    return "\n".join(p for p in parts if p)


async def handle_plugin_action(turn, tool_call):
    """AI tool: call a tool on an active plugin's MCP server for the current user."""
    activity = turn.context.activity
    oid = (getattr(getattr(activity, "from_property", None), "aad_object_id", None) or "").lower()
    slug, action = str(tool_call.get("plugin") or ""), str(tool_call.get("action") or tool_call.get("tool_name") or "")
    row = next((r for r in (await state_for(oid))["active"] if r["Slug"] == slug), None) if oid else None
    if not row:
        return {"error": f"The plugin '{slug}' isn't on for this user. They can add it on the Plugins page."}
    connector = json.loads(row.get("Connector") or "null") or {}
    if connector.get("type") not in ("mcp", "builtin"):
        return {"error": f"The plugin '{row['Name']}' has no connection. Answer from its instructions instead."}
    spec = next((t for t in _tools_of(connector) if t["name"] == action), None)
    if not spec:
        return {"error": f"The plugin '{row['Name']}' has no tool '{action}' VIRA may use."}
    if action in connector.get("confirm_tools", []) and tool_call.get("confirmed") is not True:
        return {"status": "Needs confirmation", "message": f"'{action}' in {row['Name']} changes data. Tell the user exactly "
                "what will be sent and ask them to confirm; call again with \"confirmed\": true only after they say yes."}
    args = dict(tool_call.get("params")) if isinstance(tool_call.get("params"), dict) else {}
    email = (turn.current_user_email or "").lower() if getattr(turn, "mailbox_ok", False) else ""
    user_values = {"user_email": email, "user_name": getattr(getattr(activity, "from_property", None), "name", "") or ""}
    for key, value in (connector.get("fixed") or {}).get(action, {}).items():    # set by the administrator; the AI can't change them
        if isinstance(value, str):
            for name, v in user_values.items():
                if "{" + name + "}" in value:
                    if not v:
                        return {"error": "I couldn't confirm the user's account, so this tool can't run. Ask them to sign in again."}
                    value = value.replace("{" + name + "}", v)
        args[key] = value
    missing = [k for k in (spec["input_schema"].get("required") or []) if args.get(k) in (None, "")]
    if missing:
        return {"error": f"Missing: {', '.join(missing)}. Ask the user for it."}
    import plugin_accounts
    personal = plugin_accounts.needs_account(connector)
    if personal:
        try:
            access, account = await plugin_accounts.token(row, oid)
        except plugin_accounts.NeedsAccount as ex:
            what = "connect" if str(ex) == "not connected" else "connect again (the sign-in expired)"
            return {"error": f"The user needs to {what} their {_provider_label(connector) or 'account'} for {row['Name']}.",
                    "tell_user": f"Connect it here: [Connect {row['Name']}]({_plugins_link(slug, getattr(activity, 'channel_id', None))}), then ask again."}
    if connector["type"] == "builtin":
        await turn.context.loading.show(f"Asking {row['Name']}...")
        try:
            result = await plugin_accounts.run_builtin(connector["provider"], action, args, access, account)
        except plugin_accounts.NeedsAccount:
            return {"error": f"The {row['Name']} sign-in has expired.",
                    "tell_user": f"Connect it again here: [Connect {row['Name']}]({_plugins_link(slug, getattr(activity, 'channel_id', None))})."}
        except PermissionError as ex:
            return {"error": str(ex), "tell_user": f"Connect it again here: [Connect {row['Name']}]({_plugins_link(slug, getattr(activity, 'channel_id', None))})."}
        except Exception as ex:
            print(f"[Plugins] {slug}.{action} failed: {type(ex).__name__}: {ex}")
            return {"error": f"{row['Name']} didn't answer. Tell the user to try again later."}
        print(f"[Plugins] {slug}.{action} for {oid}: {'error' if result.get('error') else 'ok'}")
        text = json.dumps(result, ensure_ascii=False, default=str)
        return {"plugin": row["Name"], "tool": action, "result": text[:RESULT_CHARS], **({"error": result["error"]} if result.get("error") else {})}
    if personal:
        headers = {"Authorization": f"Bearer {access}"}
    else:
        try:
            headers = _auth_headers(connector["auth"], connector.get("auth_header") or "X-API-Key", _decrypt(row.get("ConnectorSecret") or ""))
        except LookupError:
            return {"error": "This plugin's connection has no key set. Tell the user to contact the administrator."}
    if connector.get("send_user") and email:
        headers["X-VIRA-User-Email"] = email
    await turn.context.loading.show(f"Asking {row['Name']}...")

    async def work(mcp, info):
        return await mcp.request("tools/call", {"name": action, "arguments": args})
    try:
        result = await _mcp_run(connector["url"], headers, work)
    except McpError as ex:
        print(f"[Plugins] {slug}.{action}: {ex}")
        return {"error": f"{row['Name']}: {ex} Tell the user to try again later or contact the administrator."}
    except Exception as ex:
        print(f"[Plugins] {slug}.{action} failed: {type(ex).__name__}: {ex}")
        return {"error": f"{row['Name']} didn't answer. Tell the user to try again later."}
    print(f"[Plugins] {slug}.{action} for {oid}: {'tool error' if result.get('isError') else 'ok'}")
    text = _tool_text(result)
    out = {"plugin": row["Name"], "tool": action, "result": text[:RESULT_CHARS]}
    if len(text) > RESULT_CHARS:
        out["note"] = "The answer was long and was shortened."
    if result.get("isError"):
        out["error"] = f"{row['Name']} reported a problem with this request."
    return out


# ---------------------------------------------------------------- chat: list, install, remove

async def handle_manage_plugins(turn, tool_call):
    """AI tool: list the user's plugins, or install / remove one."""
    oid = (getattr(getattr(turn.context.activity, "from_property", None), "aad_object_id", None) or "").lower()
    if not oid:
        return {"error": "Plugins need a signed-in company account."}
    action = tool_call.get("action") or "list"
    catalog = (await state_for(oid))["catalog"]
    if action == "list":
        return {"plugins": [{"name": p["name"], "id": p["slug"], "summary": p["summary"], "status": p["status"]} for p in catalog],
                "page": "Plugins can also be browsed on the Plugins page (open_page with page 'plugins')."}
    wanted = str(tool_call.get("plugin") or "").strip().lower()
    match = next((p for p in catalog if wanted in (p["slug"], p["name"].lower())), None) or \
        next((p for p in catalog if wanted and wanted in p["name"].lower()), None)
    if not match:
        return {"error": f"No plugin called '{wanted}' is available to this user.", "available": [p["name"] for p in catalog]}
    if action == "install" and match["status"] in ("requestable", "requested"):
        return {"status": "Needs a request", "plugin": match["name"],
                "message": f"{match['name']} needs an administrator's approval. The user can ask for it (for a day, a week, a month, "
                           f"until a date, or ongoing) here: [Request {match['name']}]"
                           f"({_plugins_link(match['slug'], getattr(turn.context.activity, 'channel_id', None))})."}
    if action == "install":
        await asyncio.to_thread(_install, match["id"], oid)
        return {"status": "Installed", "plugin": match["name"], "try": match["starters"][:3]}
    if action == "remove":
        if match["status"] == "activated":
            return {"error": f"{match['name']} was switched on by an administrator, so it can't be removed."}
        await asyncio.to_thread(_uninstall, match["id"], oid)
        return {"status": "Removed", "plugin": match["name"]}
    return {"error": "Use action list, install or remove."}


def _install(pid: int, oid: str) -> None:
    _ensure()
    _db("""IF NOT EXISTS (SELECT 1 FROM dbo.VIRAPluginInstalls WHERE PluginId = ? AND UserOid = ?)
           INSERT INTO dbo.VIRAPluginInstalls (PluginId, UserOid) VALUES (?, ?)""", (pid, oid, pid, oid))
    _forget(oid)


def _uninstall(pid: int, oid: str) -> None:
    _ensure()
    _db("DELETE FROM dbo.VIRAPluginInstalls WHERE PluginId = ? AND UserOid = ?", (pid, oid))
    _forget(oid)


PROMPT = (
    "37. List the user's VIRA plugins, or install or remove one. Use when the user asks which plugins they have or can add, "
    "or to add/install/turn on or remove/uninstall a plugin (e.g. 'install the Excel helper', 'what plugins are there?'):\n"
    "{\n"
    '  "tool": "manage_plugins",\n'
    '  "action": "<list|install|remove>",\n'
    '  "plugin": "<the plugin name or id, for install and remove>"\n'
    "}\n"
)


# ---------------------------------------------------------------- web: the Plugins page and its APIs

def _user(request) -> dict:
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Please sign in again."}), content_type="application/json")
    if request.method != "GET":
        import webchat_module
        if not webchat_module._same_origin(request):
            raise web.HTTPForbidden()
    return user


async def page(request):
    if not web_auth.session(request):
        raise web_auth.login_redirect(request)
    import webchat_module as wc
    html = (TEMPLATES / "plugins.html").read_text(encoding="utf-8").replace(
        "__ICONS__", (wc.STATIC / "vendor" / "lucide-icons.svg").read_text(encoding="utf-8"))
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def api_mine(request):
    user = _user(request)
    state = await state_for(user["oid"])
    admin = await access_module.can(user["oid"], "admin")
    waiting = 0
    if admin:
        rows = await asyncio.to_thread(_db, "SELECT COUNT(*) AS n FROM dbo.VIRAPluginRequests WHERE Status = 'pending'", (), True)
        waiting = rows[0]["n"] if rows else 0
    return web.json_response({"plugins": state["catalog"], "admin": admin, "icons": ICONS, "requests_waiting": waiting})


async def api_install(request):
    user = _user(request)
    pid = int(request.match_info["id"])
    catalog = (await state_for(user["oid"]))["catalog"]
    plugin = next((p for p in catalog if p["id"] == pid), None)
    if not plugin:
        raise web.HTTPNotFound()
    if request.method == "DELETE":
        if plugin["status"] == "activated":
            return web.json_response({"error": "Your administrator switched this plugin on for you, so it can't be removed."}, status=400)
        await asyncio.to_thread(_uninstall, pid, user["oid"].lower())
    else:
        await asyncio.to_thread(_install, pid, user["oid"].lower())
    return web.json_response({"ok": True})


# administrators

async def api_admin_list(request):
    await access_module._require_admin(request)

    def load():
        _ensure()
        rows = _db("SELECT * FROM dbo.VIRAPlugins ORDER BY Name", fetch=True)
        access = _db("SELECT AccessId, PluginId, PrincipalType, PrincipalKey, DisplayName, Detail, CreatedBy, CreatedAt, ExpiresAt "
                     "FROM dbo.VIRAPluginAccess WHERE ExpiresAt IS NULL OR ExpiresAt > SYSUTCDATETIME() ORDER BY CreatedAt DESC", fetch=True)
        counts = {r["PluginId"]: r["n"] for r in _db("SELECT PluginId, COUNT(*) AS n FROM dbo.VIRAPluginInstalls GROUP BY PluginId", fetch=True)}
        return rows, access, counts
    rows, access, counts = await asyncio.to_thread(load)
    out = []
    for r in rows:
        p = _row(r, admin=True)
        p["installs"] = counts.get(r["PluginId"], 0)
        p["access"] = [{"id": a["AccessId"], "type": a["PrincipalType"], "key": a["PrincipalKey"], "name": a["DisplayName"],
                        "detail": a["Detail"], "by": a["CreatedBy"], "until": _iso(a.get("ExpiresAt"))}
                       for a in access if a["PluginId"] == r["PluginId"]]
        out.append(p)
    import plugin_accounts
    return web.json_response({"plugins": out, "icons": ICONS, **plugin_accounts.admin_info()})


def _clean(body: dict) -> dict:
    name = str(body.get("name") or "").strip()[:80]
    if len(name) < 2:
        raise ValueError("Give the plugin a name.")
    slug = re.sub(r"[^a-z0-9]+", "-", str(body.get("slug") or name).lower()).strip("-")[:58]
    if not SLUG_RE.match(slug):
        raise ValueError("The plugin id can only have letters, numbers and dashes.")
    starters = [str(s).strip()[:200] for s in (body.get("starters") or []) if str(s).strip()][:6]
    instructions = str(body.get("instructions") or "").strip()[:MAX_INSTRUCTIONS]
    connector = _check_connector(body.get("connector")) if body.get("connector") else None
    if not instructions and not connector:
        raise ValueError("Write the plugin's instructions (what VIRA should do), or add an MCP connection.")
    accent = str(body.get("accent") or "").strip().lower()
    monogram = re.sub(r"[^A-Za-z0-9&+]", "", str(body.get("monogram") or ""))[:3]
    return {"name": name, "slug": slug, "icon": body.get("icon") if body.get("icon") in ICONS else "sparkles",
            "accent": accent if re.match(r"^#[0-9a-f]{6}$", accent) else "#6366f1", "monogram": monogram or None,
            "category": str(body.get("category") or "").strip()[:60], "summary": str(body.get("summary") or "").strip()[:300],
            "description": str(body.get("description") or "").strip()[:2000], "instructions": instructions,
            "starters": starters, "knowledge": str(body.get("knowledge") or "").strip()[:200],
            "availability": "assigned" if body.get("availability") == "assigned" else "everyone",
            "enabled": body.get("enabled") is not False, "connector": connector}


async def api_admin_save(request):
    user = await access_module._require_admin(request)
    body = await request.json()
    pid = int(request.match_info["id"]) if "id" in request.match_info else None
    try:
        p = _clean(body)
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    if p["connector"] and p["connector"]["type"] == "mcp":
        host = urlsplit(p["connector"]["url"]).hostname
        if not await asyncio.to_thread(_public_host, host):
            return web.json_response({"error": "VIRA can only connect to MCP servers on the internet, not to this server "
                                               "or the internal network."}, status=400)
    secret = body.get("secret")                    # None: keep the stored key; "": remove it; text: the new key
    actor = user.get("email")

    def save():
        _ensure()
        dup = _db("SELECT PluginId FROM dbo.VIRAPlugins WHERE Slug = ?", (p["slug"],), fetch=True)
        if dup and dup[0]["PluginId"] != pid:
            raise ValueError("Another plugin already uses this id. Choose a different name.")
        values = (p["slug"], p["name"], p["icon"], p["accent"], p["monogram"], p["category"], p["summary"], p["description"], p["instructions"],
                  json.dumps(p["starters"]), p["knowledge"] or None, json.dumps(p["connector"]) if p["connector"] else None,
                  p["availability"], p["enabled"], actor)
        if pid:
            old = _db("SELECT Connector FROM dbo.VIRAPlugins WHERE PluginId = ?", (pid,), fetch=True)
            before = json.loads((old[0]["Connector"] if old else None) or "null") or {}
            after = p["connector"] or {}
            ident = lambda c: (c.get("type"), c.get("url"), c.get("provider"), c.get("client_id"), c.get("oauth_client_id"), c.get("signin"))
            if before and ident(before) != ident(after):
                import plugin_accounts
                plugin_accounts.forget_plugin(pid)              # a different server or app: everyone connects again
            _db("""UPDATE dbo.VIRAPlugins SET Slug = ?, Name = ?, Icon = ?, Accent = ?, Monogram = ?, Category = ?, Summary = ?, Description = ?, Instructions = ?,
                   Starters = ?, KnowledgeFolder = ?, Connector = ?, Availability = ?, Enabled = ?, UpdatedBy = ?,
                   UpdatedAt = SYSUTCDATETIME() WHERE PluginId = ?""", values + (pid,))
            new_id = pid
        else:
            new_id = _db("""INSERT INTO dbo.VIRAPlugins (Slug, Name, Icon, Accent, Monogram, Category, Summary, Description, Instructions, Starters,
                            KnowledgeFolder, Connector, Availability, Enabled, UpdatedBy, CreatedBy)
                            OUTPUT INSERTED.PluginId VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", values + (actor,), fetch=True)[0]["PluginId"]
        if secret is not None or not p["connector"]:
            _db("UPDATE dbo.VIRAPlugins SET ConnectorSecret = ? WHERE PluginId = ?",
                (_encrypt(str(secret or "")) if p["connector"] and secret else None, new_id))
        access_module._audit(actor, "plugin.saved" if pid else "plugin.created", p["name"])
        return new_id
    try:
        new_id = await asyncio.to_thread(save)
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    _forget()
    return web.json_response({"id": new_id})


async def api_admin_delete(request):
    user = await access_module._require_admin(request)
    pid = int(request.match_info["id"])

    def delete():
        _ensure()
        row = _db("SELECT Name FROM dbo.VIRAPlugins WHERE PluginId = ?", (pid,), fetch=True)
        if not row:
            return
        import plugin_accounts
        plugin_accounts.forget_plugin(pid)
        for table in ("VIRAPluginAccess", "VIRAPluginInstalls", "VIRAPluginRequests", "VIRAPlugins"):
            _db(f"DELETE FROM dbo.{table} WHERE PluginId = ?", (pid,))
        access_module._audit(user.get("email"), "plugin.deleted", row[0]["Name"])
    await asyncio.to_thread(delete)
    _forget()
    return web.json_response({"ok": True})


async def api_admin_activate(request):
    """Switch a plugin on for a person, a group or a department."""
    user = await access_module._require_admin(request)
    pid = int(request.match_info["id"])
    body = await request.json()
    kind, key, name, detail = access_module._principal(body)
    actor = user.get("email")
    try:
        until = _until(body.get("duration"), body.get("until"))
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)

    def save():
        _ensure()
        row = _db("SELECT Name FROM dbo.VIRAPlugins WHERE PluginId = ?", (pid,), fetch=True)
        if not row:
            raise web.HTTPNotFound()
        _grant(pid, kind, key, name, detail, until, actor)
        access_module._audit(actor, "plugin.activated", f"{row[0]['Name']} -> {kind} {name}" + (f" until {until:%Y-%m-%d}" if until else ""))
        return row[0]["Name"]
    plugin_name = await asyncio.to_thread(save)
    _forget()
    email = detail.split(" · ")[0]
    if kind == "user" and "@" in email:
        access_module._notify(email, f"🧩 The {plugin_name} plugin is now on for you in VIRA" + (f" until {until:%d %b %Y}." if until else "."))
    return web.json_response({"ok": True})


def _grant(pid: int, kind: str, key: str, name: str, detail: str, until, actor: str) -> None:
    """Switch a plugin on for someone (replacing an earlier activation for them), until a date or with no end."""
    _db("DELETE FROM dbo.VIRAPluginAccess WHERE PluginId = ? AND PrincipalType = ? AND PrincipalKey = ?", (pid, kind, key))
    _db("""INSERT INTO dbo.VIRAPluginAccess (PluginId, PrincipalType, PrincipalKey, DisplayName, Detail, ExpiresAt, CreatedBy)
           VALUES (?, ?, ?, ?, ?, ?, ?)""", (pid, kind, key, name, detail, until, actor))


# ---------------------------------------------------------------- requests: people ask for a plugin, administrators decide

async def api_request(request):
    """POST: ask for a plugin (for a day, a week, a month, until a date, or ongoing). DELETE: cancel the request."""
    user = _user(request)
    oid, pid = user["oid"].lower(), int(request.match_info["id"])
    entry = next((p for p in (await state_for(oid))["catalog"] if p["id"] == pid), None)
    if not entry:
        raise web.HTTPNotFound()
    if request.method == "DELETE":
        await asyncio.to_thread(_db, "UPDATE dbo.VIRAPluginRequests SET Status = 'cancelled', DecidedAt = SYSUTCDATETIME() "
                                     "WHERE PluginId = ? AND UserOid = ? AND Status = 'pending'", (pid, oid))
        _forget(oid)
        return web.json_response({"ok": True})
    if entry["status"] == "requested":
        return web.json_response({"error": "You've already asked for this plugin. It's waiting for an administrator."}, status=409)
    if entry["status"] != "requestable":
        return web.json_response({"error": "You already have this plugin."}, status=409)
    body = await request.json()
    duration = body.get("duration") if body.get("duration") in ("day", "week", "month", "custom", "ongoing") else None
    try:
        if not duration:
            raise ValueError("Choose how long you need it.")
        until = _until(duration, body.get("until"))
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    reason = str(body.get("reason") or "").strip()[:1000]
    if len(reason) < 3:
        return web.json_response({"error": "Tell your administrator briefly why you need it."}, status=400)
    name, email = user.get("name") or "", (user.get("email") or "").lower()

    def save():
        _db("""INSERT INTO dbo.VIRAPluginRequests (PluginId, UserOid, UserName, UserEmail, Duration, RequestedUntil, Reason)
               VALUES (?, ?, ?, ?, ?, ?, ?)""", (pid, oid, name, email, duration, until, reason))
        access_module._audit(email, "plugin.requested", f"{entry['name']} {_how_long(duration, until)}")
        return access_module._admin_emails()
    admins = await asyncio.to_thread(save)
    _forget(oid)
    for admin_email in list(admins)[:20]:
        access_module._notify(admin_email, f"🧩 {name or email} asked for the {entry['name']} plugin {_how_long(duration, until)}: "
                                           f"\"{reason[:200]}\". Review it in VIRA: {web_auth.public_url()}/plugins?tab=manage")
    return web.json_response({"ok": True})


async def api_admin_requests(request):
    await access_module._require_admin(request)

    def load():
        _ensure()
        return _db("""SELECT TOP 80 r.*, p.Name, p.Slug, p.Icon, p.Accent, p.Monogram FROM dbo.VIRAPluginRequests r
                      JOIN dbo.VIRAPlugins p ON p.PluginId = r.PluginId
                      WHERE r.Status = 'pending' OR r.DecidedAt > DATEADD(day, -30, SYSUTCDATETIME())
                      ORDER BY CASE WHEN r.Status = 'pending' THEN 0 ELSE 1 END, r.CreatedAt DESC""", fetch=True)
    rows = await asyncio.to_thread(load)
    return web.json_response({"requests": [{
        "id": r["RequestId"], "status": r["Status"], "duration": r["Duration"], "until": _iso(r["RequestedUntil"]), "reason": r["Reason"],
        "granted": _iso(r["GrantedUntil"]), "by": r["DecidedBy"], "decided": _iso(r["DecidedAt"]), "note": r["Note"], "at": _iso(r["CreatedAt"]),
        "user": {"name": r["UserName"], "email": r["UserEmail"]},
        "plugin": {"id": r["PluginId"], "name": r["Name"], "slug": r["Slug"], "icon": r["Icon"] or "sparkles", "accent": r["Accent"] or "#6366f1",
                   "monogram": r["Monogram"] or ""}} for r in rows]})


async def api_admin_decide(request):
    """Approve (optionally for a different length of time) or decline a plugin request."""
    user = await access_module._require_admin(request)
    rid = int(request.match_info["rid"])
    body = await request.json()
    approve = body.get("decision") == "approve"
    note = str(body.get("note") or "").strip()[:1000] or None
    try:
        until = _until(body.get("duration"), body.get("until")) if approve else None
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    actor = user.get("email")

    def decide():
        rows = _db("""SELECT r.*, p.Name, p.Slug FROM dbo.VIRAPluginRequests r JOIN dbo.VIRAPlugins p ON p.PluginId = r.PluginId
                      WHERE r.RequestId = ?""", (rid,), fetch=True)
        if not rows:
            raise web.HTTPNotFound()
        r = rows[0]
        if r["Status"] != "pending":
            raise ValueError("This request has already been decided.")
        if approve:
            _grant(r["PluginId"], "user", r["UserOid"], r["UserName"] or r["UserEmail"] or r["UserOid"], r["UserEmail"] or "", until, actor)
        _db("""UPDATE dbo.VIRAPluginRequests SET Status = ?, GrantedUntil = ?, DecidedBy = ?, DecidedAt = SYSUTCDATETIME(), Note = ?
               WHERE RequestId = ?""", ("approved" if approve else "declined", until, actor, note, rid))
        access_module._audit(actor, "plugin.request." + ("approved" if approve else "declined"), f"{r['Name']} -> {r['UserEmail']}")
        return r
    try:
        r = await asyncio.to_thread(decide)
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=409)
    _forget(r["UserOid"])
    if r["UserEmail"]:
        access_module._notify(r["UserEmail"], (f"🧩 Your request for the {r['Name']} plugin was approved" + (f" until {until:%d %b %Y}." if until else ".")
                                               if approve else f"Your request for the {r['Name']} plugin was declined.")
                              + (f" Note: {note}" if note else "") + (f" {web_auth.public_url()}/plugins?open={r['Slug']}" if approve else ""))
    return web.json_response({"ok": True})


async def api_admin_deactivate(request):
    user = await access_module._require_admin(request)
    aid = int(request.match_info["access"])

    def delete():
        _ensure()
        row = _db("""SELECT a.DisplayName, a.PrincipalType, p.Name FROM dbo.VIRAPluginAccess a
                     JOIN dbo.VIRAPlugins p ON p.PluginId = a.PluginId WHERE a.AccessId = ?""", (aid,), fetch=True)
        _db("DELETE FROM dbo.VIRAPluginAccess WHERE AccessId = ?", (aid,))
        if row:
            access_module._audit(user.get("email"), "plugin.deactivated", f"{row[0]['Name']} -> {row[0]['PrincipalType']} {row[0]['DisplayName']}")
    await asyncio.to_thread(delete)
    _forget()
    return web.json_response({"ok": True})


async def api_admin_discover(request):
    """Connect to an MCP server and list its tools, for the plugin editor."""
    await access_module._require_admin(request)
    body = await request.json()
    try:
        url = _check_url(body.get("url"))
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=400)
    if body.get("signin") == "user":
        import plugin_accounts
        admin = web_auth.session(request) or {}
        rows = await asyncio.to_thread(_db, "SELECT * FROM dbo.VIRAPlugins WHERE PluginId = ?", (int(body.get("plugin_id") or 0),), True)
        if not rows:
            return web.json_response({"error": "Save the plugin first, then sign in to find its tools."}, status=400)
        try:
            access, _ = await plugin_accounts.token(rows[0], (admin.get("oid") or "").lower())
        except plugin_accounts.NeedsAccount:
            return web.json_response({"error": "Sign in to the MCP server first (Sign in and find tools).", "signin": True}, status=400)
        body = {**body, "auth": "bearer", "secret": access, "plugin_id": None}
    auth = body.get("auth") if body.get("auth") in AUTH_TYPES else "none"
    secret = body.get("secret")
    if not secret and body.get("plugin_id"):                # the key already saved for this plugin
        rows = await asyncio.to_thread(_db, "SELECT ConnectorSecret FROM dbo.VIRAPlugins WHERE PluginId = ?", (int(body["plugin_id"]),), True)
        secret = _decrypt((rows[0]["ConnectorSecret"] if rows else "") or "")
    try:
        headers = _auth_headers(auth, str(body.get("auth_header") or "X-API-Key"), secret or "")
        found = await _discover(url, headers)
    except LookupError:
        return web.json_response({"error": "Paste the key or token first."}, status=400)
    except McpError as ex:
        return web.json_response({"error": str(ex)}, status=502)
    except ValueError as ex:
        return web.json_response({"error": str(ex)}, status=502)
    except Exception as ex:
        print(f"[Plugins] MCP discovery at {urlsplit(url).hostname} failed: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "Couldn't reach the MCP server. Check the address and that it speaks MCP over HTTP."}, status=502)
    if not found["tools"]:
        return web.json_response({"error": "The MCP server is reachable but has no tools."}, status=502)
    return web.json_response(found)


async def api_admin_gallery(request):
    """Ready-made MCP plugins administrators can add, with whether each is already in VIRA."""
    await access_module._require_admin(request)

    def load():
        _ensure()
        return {r["Slug"]: r["PluginId"] for r in _db("SELECT Slug, PluginId FROM dbo.VIRAPlugins", fetch=True)}
    have = await asyncio.to_thread(load)
    items = []
    for g in plugin_gallery.GALLERY:
        c = g["template"]["connector"]
        items.append({k: g[k] for k in ("slug", "name", "monogram", "accent", "icon", "category", "summary", "description",
                                        "instructions", "starters")}
                     | {"signin": c["signin"], "auth": c["auth"], "needs_address": PLACEHOLDER in c["url"],
                        "added": g["slug"] in have, "plugin_id": have.get(g["slug"])}
                     | {k: g.get(k) for k in ("catalogue", "route", "priority", "owner", "start_off", "needs_adapter")})
    meta = plugin_gallery.CATALOGUE_META
    return web.json_response({"gallery": items, "catalogue": {"title": meta.get("title"), "version": meta.get("version"),
                                                              "updated_on": meta.get("updated_on"), "count": meta.get("count")}})


DRAFT_PROMPT = """You define plugins for VIRA, a company AI assistant used in the web app and Microsoft Teams.
A plugin teaches VIRA to help with one product or job. The administrator typed: "{name}".
Return only JSON with these keys:
- "name": the product or job name, properly capitalised (max 60 characters)
- "category": one short category, e.g. "Sales & CRM", "Developer", "Design & engineering", "Project management", "ERP & finance", "Customer support", "Productivity", "Knowledge & docs", "Communication", "Data & analytics", "HR", "Marketing & social"
- "summary": one sentence (max 120 characters) saying what VIRA helps with
- "description": two sentences for users
- "instructions": 80 to 160 words telling VIRA how to help: the expertise to use, how to answer (exact steps, menu paths, commands), what to ask the user, and that it must confirm before changing anything
- "starters": 4 short example requests a user might type
- "monogram": 1 to 3 letters for the tile
- "accent": the product's main brand colour as a hex code like "#0a66c2" (a neutral "#6366f1" if unknown)
- "icon": one of {icons}
- "known": true if this is a real, known product, false if you are unsure what it is
Do not include any web addresses or server URLs."""


async def api_admin_draft(request):
    """A plugin drafted by the AI from a name the administrator typed (not saved until they add it)."""
    await access_module._require_admin(request)
    body = await request.json()
    name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:60]
    if len(name) < 2:
        return web.json_response({"error": "Type the name of a product or job."}, status=400)
    import llm
    try:
        text = await llm.call_gemini_chat([{"role": "user", "content": DRAFT_PROMPT.format(name=name.replace('"', "'"), icons=", ".join(ICONS))}],
                                          thinking="low", json_out=True)
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
        d = json.loads(text)
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except Exception as ex:
        print(f"[Plugins] Drafting a plugin for {name!r} failed: {type(ex).__name__}: {ex}")
        return web.json_response({"error": "VIRA couldn't draft this plugin. Try again, or create it yourself with New plugin."}, status=502)
    accent = str(d.get("accent") or "").strip().lower()
    clean = lambda v, n: re.sub(r"https?://\S+", "", str(v or "")).strip()[:n]     # no addresses from the AI
    draft = {"name": clean(d.get("name"), 80) or name, "category": clean(d.get("category"), 60), "summary": clean(d.get("summary"), 300),
             "description": clean(d.get("description"), 2000), "instructions": clean(d.get("instructions"), MAX_INSTRUCTIONS),
             "starters": [clean(x, 200) for x in (d.get("starters") or []) if str(x or "").strip()][:6],
             "monogram": re.sub(r"[^A-Za-z0-9&+]", "", str(d.get("monogram") or name[:2]))[:3],
             "accent": accent if re.match(r"^#[0-9a-f]{6}$", accent) else "#6366f1",
             "icon": d.get("icon") if d.get("icon") in ICONS else "sparkles", "known": d.get("known") is not False}
    if not draft["instructions"]:
        return web.json_response({"error": "VIRA couldn't draft this plugin. Try again, or create it yourself with New plugin."}, status=502)
    return web.json_response({"draft": draft})


def add_routes(app) -> None:
    app.router.add_post(r"/api/web/plugins/{id:\d+}/request", api_request)
    app.router.add_delete(r"/api/web/plugins/{id:\d+}/request", api_request)
    app.router.add_get("/api/admin/plugins/requests", api_admin_requests)
    app.router.add_post(r"/api/admin/plugins/requests/{rid:\d+}", api_admin_decide)
    app.router.add_get("/api/admin/plugins/gallery", api_admin_gallery)
    app.router.add_post("/api/admin/plugins/draft", api_admin_draft)
    import plugin_accounts
    plugin_accounts.add_routes(app)
    app.router.add_post("/api/admin/plugins/mcp/discover", api_admin_discover)
    app.router.add_get("/plugins", page)
    app.router.add_get("/api/web/plugins", api_mine)
    app.router.add_post(r"/api/web/plugins/{id:\d+}/install", api_install)
    app.router.add_delete(r"/api/web/plugins/{id:\d+}/install", api_install)
    app.router.add_get("/api/admin/plugins", api_admin_list)
    app.router.add_post("/api/admin/plugins", api_admin_save)
    app.router.add_put(r"/api/admin/plugins/{id:\d+}", api_admin_save)
    app.router.add_delete(r"/api/admin/plugins/{id:\d+}", api_admin_delete)
    app.router.add_post(r"/api/admin/plugins/{id:\d+}/access", api_admin_activate)
    app.router.add_delete(r"/api/admin/plugins/access/{access:\d+}", api_admin_deactivate)
