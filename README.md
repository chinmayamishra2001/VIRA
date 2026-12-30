# VIRA

VIRA is a Microsoft Teams IT-support assistant. It answers in chat, creates and manages Freshservice tickets, searches
SharePoint knowledge, works with the user's mailbox and calendar, and runs a set of IT automations (licences, account
creation, LD calculation, presentations, team performance reports).

## How a message is handled

1. `start_server.py` receives the Teams message and passes it to the bot (`bot.py`).
2. `on_message` in `app.py` first lets card buttons and file uploads go to their feature (tables, presentations, LD,
   asset type, account form, feedback, approvals).
3. Otherwise the message, the conversation history and the system prompt (`prompts.py`) go to Claude (`llm.py`, through the AI router).
4. When Claude asks for a tool, `app.py` looks it up in `TOOL_HANDLERS` and calls the handler in that feature's file.
   The handler returns its result, which goes back to Claude for the final reply.
5. Cards collected by the handlers are sent, then the feedback card when the conversation is complete.

Values that the handlers and `on_message` share during one message (the cards to send, the user's email, SharePoint
sources, ...) are kept on a `Turn` object (`turn.py`).

## Daily greeting

Every morning VIRA greets staff and reminds them it is available for IT support (`daily_greeting.py`, started with the
server). It is off until it is turned on in `.env`:

```
DAILY_GREETING_ENABLED=true
DAILY_GREETING_MODE=channel,personal              # either or both
DAILY_GREETING_TIME=08:00
DAILY_GREETING_UTC_OFFSET=1                       # WAT
DAILY_GREETING_DAYS=all                           # or e.g. mon,tue,wed,thu,fri
DAILY_GREETING_SKIP_DATES=2026-12-25,2027-01-01   # public holidays
DAILY_GREETING_CATCHUP_HOURS=4                    # still send if the server starts late
DAILY_GREETING_CHANNEL_ID=19:...@thread.tacv2     # channel for the "channel" mode
```

- **Channel post**: add VIRA to the team, then copy the channel ID from the channel's *Get link to channel*
  (the `19:...@thread.tacv2` part, URL-decoded).
- **Personal messages**: go to every user VIRA has a saved chat with: anyone who has messaged VIRA, or who had
  VIRA installed for them. To reach all staff, add VIRA to *Installed apps* in a Teams admin centre app setup
  policy; each user's chat is saved when the app is installed for them.
- Each user and the channel get at most one greeting a day. Users who already got VIRA's first-message greeting
  that day are skipped. Users can tap **Stop daily greetings** to opt out, and turn greetings back on from the
  confirmation card.
- `python daily_greeting.py --preview` prints both cards to paste into https://adaptivecards.io/designer.

## Code files

### Core

| File | Purpose |
|---|---|
| `app.py` | Teams handlers: welcome, `/help`, `on_message`, `on_invoke`; the `TOOL_HANDLERS` table; connects the feature modules at start-up; starts the server |
| `start_server.py` | aiohttp web server: Teams endpoint (`/api/messages`) and the Freshservice webhook (`/api/notification`) for approvals, account provisioning and licence requests |
| `bot.py` | Teams adapter, token provider and the `AGENT_APP` bot object |
| `config.py` | Settings read from `.env`, logging set-up, database storage object |
| `prompts.py` | VIRA's system prompt (tools and rules) and the Freshservice tower taxonomy |
| `llm.py` | The chat call: the AI router (`ai_router/`, Claude only in `router.toml`), else Claude directly. `call_gemini_chat` keeps its old name so every caller works unchanged |
| `claude_ai.py` | VIRA's own AI requests (documents, PDFs and scans, plans, translations, summaries): Claude through the official `anthropic` SDK, model `VIRA_CLAUDE_MODEL` (default `claude-opus-5-5`), effort `VIRA_CLAUDE_EFFORT` (default `medium`), the key from Configuration > AI models or `ANTHROPIC_API_KEY`, and server-side fallback when a request is declined. `ppt_module._gemini` keeps its old name and calls it. Claude doesn't make pictures, so presentations have no AI-made pictures (`ppt_module.AI_PICTURES`) |
| `clients.py` | Microsoft Graph token, Freshservice API request, name-to-email lookup |
| `turn.py` | `Turn` object shared by `on_message` and the tool handlers |
| `background.py` | Runs slow work after Teams has its answer and posts the result into the same chat |
| `notifications.py` | Proactive Teams messages, active-session storage, notification poller |

### Features

| File | Purpose |
|---|---|
| `tickets.py` | List, view, create, update and reply to tickets; user's assets; asset request type; ticket and asset cards |
| `locations.py` | Offices and buildings, location matching for tickets |
| `approvals.py` | Pending approvals, approve/reject from cards, approval cards and proactive approval messages |
| `accounts.py` | New email ID / user account form, request checks, Entra ID user creation and licence assignment after approval |
| `employees.py` | Employee details and user search (Microsoft Graph), current user's email |
| `mail_calendar.py` | Inbox brief, emails, replies, automatic replies, calendar events and conflicts, meeting minutes (MOM) and transcripts |
| `knowledge.py` | SharePoint knowledge search through Azure AI Search with per-user permission filtering, sources, file listing. Teams only: on VIRA web the AI can't call it unless `WEB_COMPANY_SEARCH=true` |
| `table_search.py` | Rows from SharePoint Excel/CSV files shown as a paged table in chat, with Excel download. Teams only, like `knowledge.py` |
| `ld_module.py` | Liquidated Damages calculator: form, PO PDF reading, calculation, history, audit and Excel export |
| `summary_module.py` | Summarises an uploaded document or answers questions about it, in the same message or as a follow-up within an hour, using only the document's text; asks "Summarise it" or "Calculate LD" when a PDF is uploaded without a message |
| `ppt_wizard.py` | Presentation set-up in the chat, one question at a time with buttons: logo (SEEPCO, none or the user's own), look, text-based, image-based or both (text and images), number of slides, then the content (pasted, files or a first draft); also "use the dark look" / "remove the logo" changes |
| `ppt_edit.py` | Slide-by-slide text editing of the last deck: "Edit slide text" / "edit slide 4" shows the slides' text in a copyable block; the user sends back the corrected slides (or "delete", or a new number to add a slide) and the deck is rebuilt with exactly that text |
| `ppt_design.py` | Draws the slides: four looks (Corporate, Bold dark, Fresh light, Minimal), cover, agenda, cards, columns, picture layouts, charts, KPI cards, flows, tables and a closing slide |
| `ppt_module.py` | Plans and checks PowerPoint presentations (drawn by `ppt_design.py`) from uploaded files, pictures, pasted text or a topic: charts (column, bar, line, area, pie, doughnut, stacked), KPI cards, timelines, process flows, calculated charts, tables and AI images, with every figure checked against the files |
| `app_pages.py` | Chat can do what the menu does: the `open_page` tool opens My Approval, Access Request, SharePoint, My documents, the training guide, Rate VIRA Web, My access and the admin pages (in VIRA Web at once in the in-app window; in Teams as a card with an Open button), and `change_setting` changes theme, colour, language, menu layout, collapses the menu or starts a new chat in VIRA Web |
| `user_memory.py` | Remembers each person across chats: after a pause, Claude turns the 1:1 chat into a short summary and facts (role, devices, open issues, preferences) that go into later chats; the raw transcript is then deleted. Never keeps passwords, codes or account numbers; not used in group chats; notes unused for 6 months expire. People say "what do you remember about me", "forget 2", "forget everything", "remember that ...", "turn memory off" |
| `knowledge_memory.py` | Remembers VIRA's last reply in a 1:1 chat (with the SharePoint passages behind it, only for the person who asked) so "create a PPT/Word/PDF for that" uses exactly that last response |
| `chart_module.py` | Draws a chart (line, bar, column, pie, doughnut, area, stacked) in the chat when asked, from the numbers in the message or VIRA's last reply, with the same fact checks and safe calculator as presentations |
| `dashboard_module.py` | Dashboards from the user's data ("create a dashboard from this file"): Excel, CSV, tables in other files, typed figures, or their own tickets and assets. The AI sees a summary of the columns and proposes the key figures and charts; every choice is checked. Sends an interactive web page and a PDF (Excel on request) The person's own KPIs ("with these KPIs: …", or **Use my own KPIs** on VIRA web) are built exactly, in their order, never topped up with others; any the data can't answer are listed with the reason (`own_kpis`, `missing`). Key figures can also be one total as a percentage of another (`ratio`, e.g. % of budget spent) |
| `dashboard_data.py` | The numbers behind dashboards: works out what each column is, cleans the table, plans by fixed rules when the AI can't, and calculates every figure |
| `dashboard_live.py` | **Open and edit** under a dashboard opens it live (`/dashboard/<key>`, in the chat's window on VIRA web): change the colour theme, the layout (two, three or one chart a row), the pages (add, rename, remove; key figures and filters show on each), the title, each chart (type among those that suit its data, position, width, page, top 5/10/15/20, name, remove), the key figures (name, remove), the filters (add, remove) and add charts, all redrawn in the browser. **Save changes** rebuilds the dashboard from that plan (no AI, `check_plan(fill=False)` so removals stay removed) and posts it in the chat where it was made. Only its maker can open it, while VIRA keeps the dashboard. Soon after a dashboard, everyday words also change it ("use the ocean colours", "swap the doughnut for a bar chart") |
| `live_dashboards.py` | **Live dashboards** (Enterprise Knowledge Search on VIRA web, `/dashboards`): dashboards that stay connected to one data source each. Only the design and where the data is are saved (`dbo.LiveDashboards`, created on first use), never the data. Opening one reads the source again as that person; while it is open the page asks `/api/web/live/<id>/check` every 5 minutes whether the data changed (a cheap stamp) and updates itself; **Refresh** reads it at once; **Download PDF** gives today's figures. Made with **New live dashboard** (source, table, then the person's KPIs or VIRA's choice: the AI designs it once) or **Keep it live** under a chat dashboard made from a SharePoint or OneDrive spreadsheet. Edited on the dashboard and saved without the AI. Charts whose columns disappear from the data are left out with a note. Up to 30 per person, only its maker sees it |
| `live_sources.py` | Where live dashboards read from, each with a cheap change check and a full read: Excel/CSV files in a connected SharePoint library or through the person's Microsoft sign-in (`sharepoint_files.details` / `download`, which recheck access), SharePoint lists (their own Microsoft sign-in, so SharePoint decides what they see; people and lookup columns are left out), database tables or views set up in `LIVE_SQL_SOURCES` (read-only connection, only tables listed by INFORMATION_SCHEMA, checksum stamp), and CSV/Excel files at an https address (never one that resolves inside the network) |
| `dashboard_pbip.py` | A dashboard as Power BI's semantic model (TMDL) and report (PBIR, checked against Microsoft's published schemas, versions Desktop wrote in mid-2025), with the records inside (compressed, loaded by Power Query) and DAX measures for every key figure and chart; filters become dropdown slicers. Used by `powerbi_publish.py`; the same files opened, refreshed and showed every visual in Power BI Desktop 2.161 |
| `powerbi_publish.py` | **Publish to Power BI** under a dashboard: the person connects Power BI once (`/auth/powerbi`, delegated, refresh token kept encrypted as connection `powerbi`), chooses one of the workspaces where they are Admin, Member or Contributor, and VIRA creates (or, the second time, updates) the semantic model and report there with the Fabric item APIs, loads the data (Power BI refresh) and replies with an Open in Power BI link. Needs the delegated Power BI Service permissions Workspace.Read.All, Item.ReadWrite.All and Dataset.ReadWrite.All on VIRA's app registration, with admin consent; publishing also needs a licence that allows it (usually Pro). `POWERBI_PUBLISH=off` hides the button |
| `dashboard_render.py`, `templates/dashboard.html` | Draws dashboards as a PDF and preview picture (sent by default), and as a web page (filters, works offline) or Excel sheets when asked, in one of four colour themes (Corporate, Ocean, Sunset, Forest: orders that pass the colour-blind and lightness checks on light and dark screens); the Power BI report gets the same theme. Every dashboard has the company logo (`DASHBOARD_LOGO`), names in Title Case, an icon on each key figure chosen from what it measures (money, %, people, oil, gas, safety, done/open/on hold...), and pages: with more than 4 charts an Overview and a Details page unless the AI or the person chose others, as tabs on the web page, sheets in the PDF and report pages in Power BI |
| `data_questions.py` | "Show my files" and "open the budget file" (the person's connected SharePoint libraries: they tick one or more, or name them), and questions about a spreadsheet in chat (loaded that way, attached, or behind the last dashboard). The AI turns the question into a query from a summary of the columns; it never sees the rows or writes the figures. Word and PDF files from those libraries are answered from their text, like attached documents |
| `run_log.py` | Keeps what the server prints in `logs/vira.log` too (with the time, 5 MB a file, three older kept), so problems can be looked into afterwards. `LOG_DIR` moves it; `logs/` isn't committed |
| `data_query.py` | Runs those queries on every row, checks them against the data and says which records the answer comes from |
| `connectors.py`, `templates/connectors.html` | **Connectors** page (`/connectors`): a person connects a SharePoint site and library once and sees whether they can read or edit it; from then on they ask for its files in the chat. Optional Microsoft sign-in (needs admin approval) is kept encrypted in `dbo.UserConnections` (key: `CONNECTOR_ENCRYPTION_KEY`, or else derived from the app secret) |
| `sharepoint_library.py` | Connected libraries (`dbo.UserLibraries`): VIRA's app reads, and every library and file is checked against SharePoint's live permissions for that person. Access through SharePoint groups needs `sharepoint_group_sync.py`, except on a team's own site (turn off with `SHAREPOINT_TEAM_SITES=false`). Also finds the sites and libraries a person can choose from |
| `scan_enhance.py` | Scanned pages in a SharePoint PDF that someone asks about: only pages with no text of their own go to the AI, and what it read is kept for a week for the same file (`ppt_module.read_pdf_text`). With `SCAN_ENHANCE=true` (off by default) pages that need it are first turned upright, straightened, evened out, given more contrast or enlarged, in memory only; never forced to black and white, sharpened or de-speckled. The original page is read when the cleaned one reads badly. `devTools/scan_compare.py` measures whether it helps on your own scans |
| `sharepoint_files.py` | Finds a SharePoint file from its name or link in chat and shows a card to choose from unless one name clearly matches: in the person's connected libraries, then the company's search index (`SHAREPOINT_FILES_INDEX`) with the per-person permission filter. Every file read by VIRA's app is audited |
| `translate_module.py` | Translates the last presentation or document into any language on the company template, and routes uploaded files to `translate_layout.py`; numbers, dates and codes must come through unchanged |
| `org_module.py` | Org charts: answers "org structure for <person or department>" from the HR org master Excel on SharePoint (setting `ORG_MASTER_FILE`, shown only to people who can open that file in SharePoint), falling back to the Microsoft 365 directory; also builds an org chart from an uploaded org chart PDF, picture or staff spreadsheet |
| `org_render.py` | Draws org charts in the company organogram template (cards, colours, legend, headcount, sign-off boxes) as PDF, editable PowerPoint, PNG pictures, Word and an interactive HTML page (search, zoom, collapse), and writes the Org Master Excel |
| `translate_layout.py` | Translates an uploaded Word, PowerPoint, Excel or PDF file in place: only the text changes, while layout, fonts, tables and images stay as in the original (scanned PDF pages get the translation placed over the original text) |
| `excel_module.py` | Creates Excel workbooks (styled tables and native Excel charts) from the last presentation, document or answer, typed data or an uploaded file; every figure must come from the data |
| `doc_module.py` | Creates Word and PDF documents from uploaded files, pictures or typed information, with the same charts, calculations and fact checks as presentations; handles changes and Word/PDF conversion |
| `doc_render.py` | Draws the charts and timelines as images and writes the Word (.docx) and PDF files |
| `calculator.py` | Safely runs the short calculation methods used for calculated charts (arithmetic, loops and functions only, with size and time limits) |
| `flipbook_module.py` | Turns an uploaded PDF, Word or PowerPoint file into a page-turning flipbook served at `/flipbook/<id>` ("flipbook" in chat gives an upload link; in Teams the file can also be attached) |
| `compare_module.py` | Document comparison: 2+ attached documents and a request (what changed, which is better, conflicts, against a template, merge). Answers in chat, then offers a card (Word, PDF, PowerPoint, Excel tables, flipbook of the report / of each document / one combined) and makes only what the user ticks, or what their message already asks for. Files go to My documents in the web app, OneDrive card in Teams. Follow-ups for 30 minutes. Max documents per request: admin page, Modules tab (`dbo.AccessModules.MaxFiles`, default 5) |
| `validation_module.py` | Document validation in VIRA web: checks PowerPoint, Word and Excel files (attached ones, and every one VIRA makes) for figures that aren't in the source or don't add up, structure (empty or untitled slides, sections and sheets, leftover placeholder text, formula errors), the company format (`COMPANY_RULES` at the top of the file) and spelling. Shows a card with the slide, section or cell of each problem; never changes or blocks a file. Not used in Teams |
| `doc_summary_module.py` | Summarises attached documents or answers questions about them when a file and a message come together (checks the Documents permission and answers in the web app's chosen language) |
| `feature_registry.py` | Automatic screens: finds modules wired into `app.py` that have no hand-made menu item or guide section, and adds them to the web app menu and the training guide (from the module's own `VIRA_FEATURE` dict, or written by Claude from its docstring, README row and trigger phrases; cached until the file changes). New modules need no new screen |
| `approvals_page.py` | The **My Approval** page (`/approvals`, opened from the menu or by typing "My Approval" in the web app): Outlook or Freshservice, a table of pending approvals (Sender, Subject, Sent on, View) with date filters and search, a View window with Approve / Reject and a comment, and a History tab. Every decision (page or chat card) is logged in `ApprovalDecisionLog` |
| `external_module.py` | "Internal or External" screen after sign-in (`/start`). External (`/external`) is a general-question chat with Claude and no company tools. Administrators set the welcome text, suggested questions, refusal message, blocked **keywords** (anywhere, even inside words) and **reserved words** (whole words only) on `/admin/external`; refused questions are logged. Tables `ExternalChatSettings`, `ExternalChatBlockedWords`, `ExternalChatBlockLog` are created automatically |
| `docs/build_features_pdf.py` | Builds `docs/VIRA_Web_App_Features.pdf` (HTML printed by headless Chrome). New modules from `feature_registry.py` get a "New" section and a menu entry automatically. `--if-changed` rebuilds only when the features changed; the `Features PDF` GitHub Action runs it on every push and commits the PDF |
| `license_provisioning.py` | Power BI Pro and Visio licence requests: pre-check, ticket verification and licence assignment |
| `service_performance.py` | Team status, pending actions, survey concerns and top issues from Freshservice, with the change from the previous period and a "what needs attention" summary |
| `service_drill.py` | Buttons on the Service Performance card: overdue, unassigned and per-issue ticket lists, and the Excel download |
| `csat_export.py` | Reads the scheduled Freshservice CSAT export used by Service Performance |
| `recurring_incidents.py` | Recurring incident analysis for a team (problem candidates) |
| `lost_stolen.py` | Lost or stolen devices: urgent priority and routing to the security team |
| `password_reminder.py` | Microsoft 365 password expiry check and optional daily reminders |
| `daily_greeting.py` | Morning greeting that VIRA is online: one post in a staff channel and/or a personal chat message per user, with an opt-out button |
| `feedback.py` | 1 to 5 rating card after a conversation and the comment form |
| `team_tools.py` | Chat handlers for team performance, recurring incidents, password expiry and the LD form |
| `task_module.py`, `templates/tasks.html` | **VIRA Tasks** (only with `VIRA_TASKS=on`; off by default, and then nothing of it exists: no route, tool, prompt text, menu item, table, loop or message). People create and assign tasks in chat ("assign Tunde to prepare the vendor list by Friday") or on the **Tasks** page (`/tasks`, `/tasks?id=128`): board and list, filters, task panel, approvals, reports and Excel export. Tools `create_task`, `list_tasks`, `update_task`, `delegate_task`, `task_report` (module `tasks`, locked by default; assignees, approvers and watchers can still open their own items). An early check in `on_message` takes clear task wording before the file makers; card buttons use the action `vira_task` |
| `task_rules.py` | VIRA Tasks rules as pure functions: the nine-row approval table (self, protected, not found, directory error, direct manager, senior manager in the chain, no manager, protected manager, everyone else), delegation limits, who may decide, the status changes (completion note needed for done), edit locks after approval, working days and the four escalation stages |
| `task_hierarchy.py` | VIRA Tasks: people and the management chain from Entra ID (`/users/{id}/manager` one level at a time, up to 10, a complete chain or an explicit failure, loops stopped, successful reads cached 10 minutes) |
| `task_store.py` | VIRA Tasks tables (`dbo.VTasks`, `VTaskApprovals`, `VTaskAssignments`, `VTaskChain`, `VTaskWatchers`, `VTaskEvents`, `VTaskOutbox`, `VTaskJobs`; created only when on), one transaction per change, encrypted title/description/notes/comments/reasons, the one visibility function, versioned updates (409 on a stale version), approvals, delegation, reports |
| `task_notify.py` | VIRA Tasks messages: the outbox sender (Teams and email for important kinds, never to a Teams group chat, never to protected executives, 3 retries), the 08:00 digest, idle tasks, approval reminders and escalation, the four due-date escalation stages, the Monday team summary and the overnight chain refresh. Settings: `VIRA_TASKS` (off), `VIRA_TASKS_NOTIFY` (off: messages are kept as `held`, never sent), `VIRA_TASKS_RUNNER` (on, off on `PLAYGROUND` servers) |
| `reimbursement_module.py`, `templates/reimbursements.html` | **Reimbursements** (`/reimbursements`; on unless `VIRA_REIMBURSEMENT=off`). Staff upload receipts, check what VIRA read and send the claim; the manager, HR and Finance approve it and Finance records the payment. The page's API, the background receipt reader, reports and the Excel export. HR and Finance approvers need a role with that module: being an administrator isn't enough. Set-up: [docs/REIMBURSEMENT.md](docs/REIMBURSEMENT.md) |
| `reimbursement_rules.py` | Reimbursements rules as pure functions: every status change and who may make it, who takes the manager step, amounts, dates and sums that don't add up |
| `reimbursement_store.py` | Reimbursements tables (`dbo.ReimbClaims`, `ReimbReceipts`, `ReimbItems`, `ReimbApprovals`, `ReimbEvents`, `ReimbMessages`; created on first use), one transaction per change, encrypted text, the one visibility rule, reports |
| `reimbursement_ocr.py` | Receipt text from PDF, JPG and PNG on this server (RapidOCR), also when sideways, slanted or faint |
| `reimbursement_ai.py` | Receipt text into fields with a local Ollama model (`OLLAMA_BASE_URL`, `OLLAMA_MODEL`); any value that isn't on the receipt is left empty. Try it on a file: `python reimbursement_ai.py receipt.jpg` |
| `reimbursement_notify.py` | Reimbursements messages by Teams and email, through `task_notify.deliver` |

### Storage and logging

| File | Purpose |
|---|---|
| `mssql_storage.py` | SQL Server storage: bot state, active sessions, chat logs and feedback tables |
| `db_logger.py` | Logging handler that writes application logs to SQL Server |

### Scripts

| File | Purpose |
|---|---|
| `setup_and_run.ps1` | Creates the Python environment, installs packages (from `offline_packages` when available) and starts VIRA |
| `run_playground.ps1` | Opens Microsoft 365 Agents Playground against the local VIRA, signing in with the bot credentials from `.env` |
| `send_daily_report.py` | Emails the daily chat-log report as an Excel file |
| `setup_daily_report_task.ps1` | Registers `send_daily_report.py` as a daily Windows scheduled task |
| `setup_search_site.py` | Adds a SharePoint site to the Azure AI Search knowledge index (shows the plan unless `--apply` is given) |
| `sync_sharepoint_groups.ps1` | Reads SharePoint site group members into `sharepoint_group_map.json` for permission filtering |
| `package_teams.py` | Builds the Teams app package (manifest and icons) |

### Data and other files

| Path | Purpose |
|---|---|
| `merged_towers.json` | Freshservice towers, categories and sub-categories used to classify tickets |
| `templates/flipbook_upload.html`, `templates/flipbook_viewer.html` | Flipbook upload page and viewer used by `flipbook_module.py` |
| `teams_package/` | Teams app manifest and icons |
| `offline_packages/` | Python packages for installing without internet access |
| `requirements.txt` | Python dependencies |
| `.gitignore` | Files kept out of the repository, including `.env` |

## Flipbooks

Users type **flipbook** (typos are fine) or ask VIRA in their own words; **my flipbooks** lists, opens and deletes
their own. Files: `flipbook_module.py`, `templates/flipbook_*.html`, `sql/FlipbookJobs_activity_columns.sql`
(run once per database; every upload is logged to `dbo.FlipbookJobs`).

| `.env` setting | Default | Meaning |
|---|---|---|
| `FLIPBOOK_PUBLIC_URL` (or `VIRA_PUBLIC_URL`) | `http://localhost:<PORT>` | Address users open. In Teams it must be https and listed in the manifest's `validDomains`; then upload and viewing open inside Teams |
| `FLIPBOOK_ACCESS` | `org` (`public` when `PLAYGROUND=true`) | Who may open a flipbook: `org` (signed in with a company account), `owner` (only its maker), `public` (anyone with the link) |
| `FLIPBOOK_RETENTION_DAYS` | `7` | Flipbooks are deleted this many days after they were made (checked hourly) |
| `FLIPBOOK_WATERMARK` | `Generated by VIRA` | Text burned into every page (empty = none) |
| `FLIPBOOK_GRAPH_SITE` | not set | SharePoint site, e.g. `contoso.sharepoint.com:/sites/IT`, whose document library Microsoft 365 uses to convert Word/PowerPoint (each file is held for a few seconds, then permanently deleted). Not set: the Office apps on this server convert them |
| `FLIPBOOK_MAX_MB`, `FLIPBOOK_MAX_PAGES`, `FLIPBOOK_DPI` | `50`, `300`, `150` | Upload limits and page image quality |
| `FLIPBOOK_STORAGE` | `./flipbooks` | Where flipbooks are stored |

Browser sign-in (`org`/`owner`) is shared with the web app: see **Sign-in** under **VIRA web app** below. Agents Playground needs `PLAYGROUND=true` when starting VIRA
locally (never on a server Teams can reach).

## VIRA web app

`<public URL>/app` is VIRA in the browser: a chat with a sidebar of module shortcuts. It is a second channel next to
Teams, so every module works there unchanged: browser messages go through the same `on_message`/`on_invoke`, and
VIRA's replies (including later ones from background work) are sent back to this server, saved and streamed to the
page. Files can be attached (or dropped) in the chat; "save to OneDrive" cards become a **Download** button.
VIRA's proactive notifications (ticket updates, approvals) keep going to Teams.
One difference on purpose: on VIRA web, SharePoint is used only through the libraries a person connected on the **Connectors** page. The company-wide index (Azure AI Search: Search documents, List files, Table from Excel) and searches across everything a Microsoft sign-in can see are left out, so the two never give different answers; pasted links work only into connected libraries (`sharepoint_files.company_search`). Teams keeps the company index. `WEB_COMPANY_SEARCH=true` brings it back to the web. The old SharePoint browser (`/sharepoint`) was removed; the address now opens Connectors.

| File | Purpose |
|---|---|
| `webchat_module.py` | The web channel: browser API, connector routes VIRA replies to, uploads/downloads, history |
| `web_auth.py` | Microsoft sign-in for the web app and the flipbook viewer |
| `templates/webchat.html`, `templates/signin.html` | The web app and sign-in pages |
| `documents_module.py`, `templates/documents.html`, `templates/preview.html` | **My documents** (`/documents`): the user's attached files, files VIRA made and flipbooks, kept `WEBCHAT_DOWNLOAD_DAYS` days; **previewer** (`/preview/<id>`): PDF/Word/PowerPoint as page images (converted once and cached), Excel/CSV as tables, images and text as is. Each document links to its OneDrive copy |
| `onedrive_store.py` | Every file attached in VIRA Web or made by VIRA is also saved in the user's **OneDrive > VIRA** (`Uploaded`, `Created by VIRA`; folder name `VIRA_ONEDRIVE_FOLDER`), with the app token (`Sites.FullControl.All`) so nobody signs in again. Saved right after VIRA stores it; failures retried by an hourly sweep; the local copy waits up to 30 days for OneDrive before clean-up. Files opened from SharePoint are not copied |
| `static/js/vira-ui.js`, `i18n_module.py`, `static/i18n/<lang>.json` | **Language** (switch at the top right; English, French, Spanish, Portuguese, Arabic and Urdu (right-to-left), Hausa, Yoruba, Igbo, Hindi, Bengali, Marathi, Telugu, Tamil, Gujarati, Kannada, Malayalam, Punjabi) and the user's **colour** and **theme** on every page. Screen text without a translation is translated once with Claude and saved in `static/i18n/` (commit these files); chats, document names and other personal content (`data-no-i18n`) are never sent |
| Settings | Gear next to the user's name: language, **menu layout** (vertical = default, or horizontal across the top on computers), **colour** (default purple `#5b5bd6`, presets or any colour) and theme; stored per user in `dbo.WebUserPreferences` |
| `static/js/flipbook-convert.js` | **Make flipbook** from any PDF/Word/PowerPoint in My documents, the previewer or chat, with an **optional logo** (also on the flipbook upload page); the logo shows at the top of the viewer |
| Favorites | Starred features (sidebar **Favorites** and home-screen buttons), stored per user in `dbo.WebUserPreferences` (created automatically) |
| `templates/guide.html` | Training guide for users at `/guide` (menu: **Training guide**): getting started, every module with steps, example phrases and limits, FAQ. Update its `GUIDE` list when a module changes |
| `static/vendor/` | Adaptive Cards and markdown-it for the browser (MIT) |
| `static/brand/` | The VIRA character (transparent PNGs cut from the character sheets): `vira-head` (avatar, app icon), `vira-hello` (welcome, sign-in), expressions `vira-<happy/excited/wink/surprised/thinking/sad/laughing>` and poses `vira-pose-<wave/thumbsup/point/present/walk/run/jump/sit>` |
| `sql/WebChatMessages.sql` | Chat history table (also created automatically at start-up) |

**Sign-in:** users sign in with their Microsoft work account. In Entra ID, open VIRA's app registration and add
`<public URL>/auth/callback` under **Authentication > Web > Redirect URIs** (e.g.
`https://viratest.bqubeglobal.com/auth/callback`, and `http://localhost:8082/auth/callback` for local testing).
With `PLAYGROUND=true`, a browser on the same computer also gets **Developer sign-in** (sign in as any directory user
by email) for testing before the redirect URI exists; it is never offered over the network.

**Install on a phone (PWA):** the web app is an installable app. On Android (Chrome/Edge) and desktop, users get an
**Install VIRA app** button in the sidebar (and an install banner on phones); on iPhone/iPad the same button shows the
Safari steps (Share > Add to Home Screen). Installed, VIRA opens full-screen with its own icon, has home-screen
shortcuts (New chat, My tickets, Today's meetings, Create a flipbook) and shows a friendly page when offline.
Installing needs the https address (`VIRA_PUBLIC_URL`); it also works on `http://localhost` for testing.
Files: `static/pwa/` (manifest, service worker `sw.js` served at `/sw.js`, offline page, icons). The service worker
keeps only the app's own files on the device; chats, sign-in and flipbooks always come live from the server.
After changing files the service worker caches, raise `VERSION` in `static/pwa/sw.js` so phones pick them up.

| `.env` setting | Default | Meaning |
|---|---|---|
| `VIRA_PUBLIC_URL` | `FLIPBOOK_PUBLIC_URL`, else `http://localhost:<PORT>` | Address users open |
| `ANTHROPIC_API_KEY` | required | VIRA's AI: Claude, for the chat (AI router) and every AI feature. Or save the key in Configuration > AI models. `GEMINI_API_KEY` is no longer used |
| `VIRA_CLAUDE_MODEL`, `VIRA_CLAUDE_EFFORT` | `claude-opus-5-5`, `medium` | The model and effort for VIRA's own AI requests (documents, scans, translations, summaries); the chat's models are set in `ai_router/router.toml` |
| `LIVE_SQL_SOURCES` | none | Databases live dashboards may read: a JSON list of `{"name", "connection" (ODBC connection string), "schemas" (optional), "people" (optional: emails or "@domain")}`. Use a login that can only read what those people may see: everyone allowed sees whole tables |
| `DASHBOARD_LOGO` | `static/brand/seepco-logo.jpg` | The logo at the top of every dashboard (web page and PDF): a PNG or JPEG under 300 KB, relative to the app folder; `off` for none |
| `DASHBOARD_LOGO_NAME` | `Seepco` | What screen readers say for that logo |
| `VIRA_WEB_NOTICE` | the pilot notice | The words moving across the top of VIRA web (`webchat_module.NOTICE` when not set); `off` removes it |
| `POWERBI_PUBLISH`, `POWERBI_SCOPES` | `on`, the three Power BI permissions | `off` hides Publish to Power BI under dashboards; `POWERBI_SCOPES` overrides the permissions asked for when connecting Power BI |
| `WEB_COMPANY_SEARCH` | `false` | `true` lets VIRA web use the company-wide SharePoint index too (Search documents, List files, Table from Excel); otherwise SharePoint on the web is only the libraries connected on the Connectors page |
| `WEBCHAT_MAX_UPLOAD_MB` | `50` | Largest file users can attach |
| `WEBCHAT_DOWNLOAD_DAYS` | `7` | How long saved files (presentations, exports) can be downloaded |
| `WEBCHAT_STORAGE` | `./webchat_files` | Where attached and saved files are kept |
| `VIRA_SESSION_HOURS` | `8` | How long a sign-in lasts; phone app users may prefer longer (e.g. `168` = a week) |
| `VIRA_WEB_SECRET` | derived from the app secret | Key that signs sign-in cookies (set it to sign everyone out, or when running several servers) |
