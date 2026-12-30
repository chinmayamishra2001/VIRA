# VIRA IDP MCP server

VIRA offers the Vira IDP (Intelligent Document Processing) as an **MCP server**. Any app that speaks MCP can use it to
read O&M manuals and logbooks (PDF or Word) and get back maintenance checks, spare parts and troubleshooting rows.
VIRA's own "VIRA IDP" (extraction, review and sign-off) uses the same server.

```
VIRA ───────┐
            ├──►  VIRA IDP MCP server  ──►  Vira IDP
Other app ──┘     POST /mcp/idp
```

## Connecting

| Item | Value |
|---|---|
| Address | `https://<VIRA server>/mcp/idp` |
| Transport | MCP Streamable HTTP, JSON answers, no sessions (protocol `2025-06-18`; `2025-03-26` and `2024-11-05` also accepted) |
| Sign-in | `Authorization: Bearer <IDP_MCP_KEY>`. Ask the VIRA team for the key. Keep it on your server: never in a web page or in git. |
| Who it is for | `X-IDP-User: <the person's Entra object id or email>`. Required for every tool except `list_document_types`. Each person sees only their own extractions. |

Calls from a web page on another site are refused (the `Origin` check). Call the server from your app's server.

## Tools

| Tool | What it does |
|---|---|
| `list_document_types` | The document types: `om_manual` (O&M manual) and `logbook` (dated field history). More will be added. |
| `start_extraction` | Start reading a file: `document_type`, `filename` (.pdf or .docx), and `file_base64` (up to about 30 MB), `upload_key`, or `sharepoint_item_id` (a file from `list_sharepoint_files`). Optional `page_start`, `page_end`, and `model` (from `list_models`; left out, the person's preferred model). Returns `job_id`. |
| `list_models` | The AI models the person's IDP account may extract with, and their preferred one. |
| `list_sharepoint_files` | A folder of the IDP's SharePoint library, limited to the folder an IDP admin gave the person: folders and PDF files. Optional `folder_id`. |
| `create_upload` | For files over about 30 MB (up to 100 MB): returns `upload_url` and `upload_key`. PUT the file to `upload_url`, then call `start_extraction` with `upload_key`. |
| `get_extraction_status` | `job_id` → `status` (queued, running, done, error), `progress` 0 to 1, and a `message`. When done: a `summary` with `run_id` and the row counts. Poll every 5 seconds or so. |
| `get_extraction_rows` | `run_id`, `registry` (`maintenance`, `spare_parts`, `troubleshooting`), `offset`, `limit` (up to 200) → rows, `total`, `more`. |
| `list_extractions` | This person's extractions, newest first. |

Tool errors come back as a normal tool result with `isError: true` and `{"error": "..."}`.

**Timing:** the IDP takes about 6 to 15 seconds a page, and runs one job at a time. It keeps jobs for 6 hours. A file it
has read before comes back at once.

**Review:** the rows are AI output and start as `Pending Review`. An engineer must check them before they are used.

## Example

```bash
curl -s https://<VIRA server>/mcp/idp \
  -H "Authorization: Bearer $IDP_MCP_KEY" -H "X-IDP-User: jane.doe@company.com" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_extraction_status","arguments":{"job_id":"..."}}}'
```

## Settings on the VIRA server (.env)

| Setting | Meaning |
|---|---|
| `IDP_BASE_URL` | The IDP's address. The default is the TEST environment, `https://d1hqo2orpckrfu.cloudfront.net`. |
| `IDP_JWT_SECRET_ARN` | The AWS Secrets Manager secret holding the IDP's `JWT_SECRET` (an address, not the key). On the server Terraform sets it to the IDP's own secret in the same AWS account (TEST `omniparse-idp/app`, PROD `omniparse-idp/app-prod`); the key is never copied into VIRA's secret or any env file. VIRA reads it with its own AWS role in the background at start-up and keeps it in memory only (re-read every 6 hours, or when the IDP refuses a pass); until the key is there, the shared `IDP_TOKEN` is used. With the key: VIRA makes each person's IDP pass itself and nobody connects (see below). |
| `IDP_JWT_SECRET_FIELD` | The field in that secret's JSON (default `JWT_SECRET`, the IDP's own name). |
| `IDP_JWT_SECRET` | The key itself instead of the ARN. Not recommended (it puts the key in a settings file); only with the IDP owner's written agreement. |
| `IDP_JWT_MINUTES` | How long each pass VIRA makes lasts: 15 minutes by default, 5 to 60. |
| `IDP_TOKEN` | Only while `IDP_JWT_SECRET` is empty: one bearer token for the IDP. It is read again on every call, so a new token works without a restart. |
| `IDP_MODEL` | The model the IDP uses. The default is `claude-sonnet-5-5`. |
| `IDP_MCP_KEY` | The key other apps use (at least 32 characters, e.g. `python -c "import secrets; print(secrets.token_urlsafe(32))"`). Leave it empty if only VIRA uses the server. VIRA itself uses an internal key. |

## Who started what

The MCP server records who started each job in `dbo.IdpExtractions`, so each person only sees their own.

**VIRA makes the pass (`IDP_JWT_SECRET` set).** What the IDP website's own sign-in does after Microsoft, done by
VIRA: the person already signed in to VIRA with Microsoft, so VIRA reads their email from Microsoft's directory (`mail`,
else `userPrincipalName`, as the IDP does) and signs a pass with the IDP's key, exactly as the IDP signs its own (HS256,
`typ` access, `iss` vira-idp, `aud` vira-idp-api, `sub` `vira:<object id>`, no role). It lasts 15 minutes, is made only
for the person the request is for, is never stored, and each one is written to the access audit (`idp.pass`). The IDP
still decides: only people on its user list get in, with the role it has for them. Changing `JWT_SECRET` on the IDP
stops every pass at once, VIRA's included. Nothing changes on the IDP. With this on, `X-IDP-User` must be the
person's Entra object id.

## Review and sign-off

With `IDP_JWT_SECRET` set, VIRA also offers the IDP's review workflow (`idp_reviews.py`): the owner submits an
extraction for sign-off (`Pending Sign-Off`, the IDP emails their approver); the assigned approver or an IDP admin
approves, rejects or sends it back with notes, and can approve or reject single rows with a reason. Every row approved
makes the document Approved; a rejected row makes it Needs Revision. The IDP checks every change; VIRA only shows the
buttons that will work, and only lets approvers and admins review rows.

Tools: `list_reviews`, `get_review`, `get_review_rows`, `submit_for_signoff`, `sign_off`, `review_rows`. In VIRA: the
**VIRA IDP** page (`/idp-reviews`, also where **Extract a document** starts an extraction), a **Submit for sign-off** button after an extraction, and in the chat
"show my IDP approvals".

## Code

| File | Role |
|---|---|
| `idp_client.py` | Calls the IDP's REST API |
| `idp_mcp.py` | The MCP server (`/mcp/idp`) |
| `idp_module.py` | VIRA IDP's extraction in the chat: progress, a chat summary and an Excel file |
