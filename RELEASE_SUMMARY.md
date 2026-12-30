# VIRA — Release Summary

**As of 23 December 2026 · `master` (`f32200b`)**

VIRA, Bqube Global's internal AI assistant, is in UAT across **Microsoft Teams, web and mobile**, with **47 features** across six areas: knowledge search, document processing, business documents, Teams & email, IT services, and people search & automation.

## New since the last summary (21–23 Dec)
- **VIRA Sign (new):** send documents for e-signature — several documents per request, a VIRA-written covering message, sign on someone's behalf, replace or remove a signer after sending, a "Signed by me" view, a signing report and dashboard, and modernised emails.
- **Password-protected files** now handled everywhere VIRA takes a file.
- **File compressor:** also shrinks GIFs (lossless); clearer reply when a file can't get smaller.
- **Automations:** assign to people, groups or departments; email owners when a flow is paused; email attachments.
- **Dashboards:** Seepco branding, icons, Title Case, multi-page layouts.
- **Access requests** capture the current location; clearer PR-report filters; Excel pivots; rating fix.

## Earlier highlights (this release)
- **AI engine moved to Claude**, served through a multi-provider router with failover and per-person token allowances.
- **VIRA Automations** — build automations from chat and manage Microsoft 365 / Power Automate flows inside VIRA.
- **Live dashboards** connected to their data; dashboards from your own files, published to Power BI.
- **Document services** — create, validate and compare Word, PDF, Excel and PowerPoint; flipbooks; 18-language translation.
- **PR projection checks** — validate finance projections against plain-English rules.
- **Plugins** — gallery with per-person sign-in (Power BI, Microsoft 365).

## Security & platform
- Every message and conversation **encrypted at rest (AES-128)**.
- Webhook/approval endpoints locked down; vulnerable dependencies patched (critical and high security-review findings closed).
- Running on **AWS (CloudFront → ECS Fargate)**; GitHub governance with master locked to owners and merge notifications to Teams.

## Status & next steps
- **In UAT**, moving toward business rollout.
- Open items before production: web security headers, a WAF, horizontal scaling, and validation of Epicor/Darwinbox approval controls.

*Full detail in `RELEASE_NOTES.md`.*
