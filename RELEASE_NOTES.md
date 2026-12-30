# VIRA — Feature Release Notes

**VIRA** is Bqube Global's internal AI assistant, available in Microsoft Teams and as a web app.

This file is built from the VIRA_Test repository `master` branch. The feature list is the live web-app menu (`templates/webchat.html`); the changelog is the commit history.

- **Branch:** `master` (`f32200b`, 23 December 2026)
- **Document date:** 23 December 2026
- **Platforms:** Microsoft Teams, VIRA Web, VIRA Mobile

---

## 1. Feature catalogue (the VIRA menu)

47 features in 6 groups, exactly as they appear in the web app.

### Enterprise Knowledge Search
- Connectors
- My SharePoint files
- Live dashboards
- Search documents
- List files
- Table from Excel

### Intelligent Document Processing
- Summarise a document
- O&M & logbook extraction
- Compare documents
- Validate a document

### Business Document Services
- Presentation
- Word or PDF document
- Excel workbook
- Chart
- Dashboard
- Translate a file
- Org chart
- Flipbook
- My flipbooks
- File compressor
- VIRA Sign
- LD calculator
- PR projection checks
- Validate PR projections

### Teams & Email Self-service
- Inbox brief
- My Approval
- Recent emails
- Send an email
- Today's meetings
- Schedule a meeting
- Meeting minutes
- Out of office

### IT Services & Asset Management
- My tickets
- Raise a ticket
- Access Request
- Request Power Apps access
- Ticket status
- My assets
- Pending approvals
- Lost or stolen device
- New email account
- Team performance
- Recurring incidents
- Help

### People Search & Automation
- My details
- Find a colleague
- Automations

---

## 2. Web app & platform capabilities

Features that are part of the product rather than single menu items (from the code on `master`):

- **Chat with VIRA** — everyday-language chat with interactive cards; recent chats saved across devices; file attach and drag-and-drop; edit sent messages (with versions) and reply to part of a message.
- **Favorites** — pin features; they follow the user across devices.
- **Plugins** — plugin gallery and Plugins page; per-person Microsoft Entra sign-in; admin activation; pick a plugin with `/` or `@`; Power BI (Fabric IQ) and Microsoft 365 (Work IQ).
- **AI models & router** — answers served through an AI router with model choice and fallback; admins assign categories to models; usage filtered by model.
- **Token allowances** — per-person limits for Internal and External VIRA, refresh periods, top-ups and requests.
- **Internal / External** — full company workspace, or a general-purpose chat with no access to company systems.
- **Languages** — the whole app in 18 languages, replies in the user's language, one-click translation.
- **Voice chat** — speak to VIRA and hear replies.
- **My documents** — every file shared or made by VIRA, with previews; kept 7 days.
- **Settings** — menu layout, colour, light/dark theme, voice replies; saved to the account.
- **Install as an app** — installable on phones, tablets and computers (PWA).
- **Access to features** — roles, requests and manager approval for restricted features.
- **Training guide & guided tour** — built-in help for every feature; new modules appear automatically, marked "New".
- **Security** — every user message and conversation encrypted with AES-128.

---

## 3. Changelog

### 23 December 2026
- **VIRA Sign (new):** send documents for e-signature — several documents per request, a VIRA-written covering message, sign on someone's behalf, replace or remove a signer after sending, a "Signed by me" view, a signing report and dashboard, and modernised emails.
- **Password-protected files** handled everywhere VIRA takes a file.
- **File compressor:** also shrinks GIFs (lossless); clearer reply when a file can't get smaller.
- **Dashboards:** Seepco logo, icons, Title Case, multi-page layouts.
- **Access requests** capture the current location; clearer PR-report filters; Excel pivots; rating fix.

### 21 December 2026
- **VIRA Automations (new):** create automations from chat or the new Automations page; manage Microsoft 365 (Power Automate) flows inside VIRA; assign to people, groups or departments; email owners when a flow is paused; sign-in works from the in-app window; flows listed 50 at a time.
- **File compressor (new):** compress files on demand; large email attachments compressed automatically; "Open in new tab" keeps the menu.
- **Live dashboards (new):** dashboards that stay connected to their data.
- **PR projection checks (new):** validate PR projections against rules written in plain English, checked on save; base-rule edits require admin approval; reads the Finance list without a separate Microsoft sign-in; flags explained in chat.

### 18 December 2026
- **My Approval:** Darwinbox and Epicor approvals are view-only; service-desk ticket updates no longer listed among approvals.

### 17 December 2026
- **AI:** moved VIRA's AI engine from Gemini to Claude.
- **AI router:** agents, models and public model names served through the router; presentations answer through it so another provider responds if one fails.
- **AI models:** admins assign categories to each model; usage filtered by model; used-up allowances keep answering with the cheapest model.
- **Token allowances:** per-person limits for Internal and External VIRA, with refresh periods, top-ups and requests.
- **Web chat:** edit sent messages with version history; reply to part of a message; search box in the `#` modules list; direct file download; progress steps inside the working bubble.
- **Dashboards:** edit in place; Customise card with colour themes; publish to Power BI; export a PDF and a Power BI project in one message.
- **IDP:** O&M and logbook extraction through the VIRA IDP as an MCP server.
- **Security:** require `VIRA_WEBHOOK_KEY` for every `/api/notification` and `/api/approvals` call; dependency upgrades and safe XML parsing for uploaded files; log-folder crash fixed.

### 16 December 2026
- **VIRA Web:** six-group menu, OneDrive storage, progress bubble, document chooser; guided tour; rename and delete chats; automatic favourites; Manual menu with Training guide and tour.
- **VIRA Mobile:** mobile view; AI picker visible on phones.
- **SharePoint:** access through the Connectors page only; company index stays in Teams.
- **Validation:** sturdier PDF and Word reports; preview before download with watermark; files shown as a list.
- **Scanned PDFs:** kept once read; unread pages reported; optional page clean-up.
- **Feedback:** editable ratings; duplicate-submission prevention.

### 15 December 2026
- **SharePoint:** answers in seconds; "Use this" on files; multi-library selection; questions about Word/PDF files in one step; honest failure messages.
- **Compare documents:** reliable file creation; 5-second progress updates; reads Excel exports.
- **Validate a document:** added to web chat; report as PDF, Excel, Word or PowerPoint.
- **AI router integration:** agents, models and public model names.
- **Dashboards:** built from the user's own data; ask questions about a spreadsheet in chat.
- **Excel export:** keeps every row of a table (previously capped at 40).

### 14 December 2026
- **Plugins:** gallery and Plugins page; per-person Entra sign-in; admin activation; `/` or `@` picker; Power BI (Fabric IQ) and Microsoft 365 (Work IQ).
- **SharePoint:** files available in chat after connecting once; searchable dropdown for more than five files.
- **Inbox:** smarter inbox; comparison progress; detailed verified comparison reports.
- **Power Apps access requests.**

### 11 December 2026
- **Security:** every user message and VIRA conversation encrypted with AES-128.
- **My Approval:** Freshservice approvals by email reply; ask the requester for more information; view and download attachments; Cc-only emails excluded.
- **Presentations:** text-and-images as a third style.
- Open any page and change settings from chat; collapsible menu.

---

## 4. DevOps & governance

- Master branch locked to org owners.
- Automatic branch sync on every merge to master.
- Push/merge notifications to a GitHub issue and a Teams group chat.
- Features PDF (`docs/VIRA_Web_App_Features.pdf`) rebuilt automatically on every push.

---

*Generated from the VIRA_Test `master` branch: the menu from `templates/webchat.html`, capabilities from the feature overview source, and the changelog from commits dated 11–23 December 2026.*
