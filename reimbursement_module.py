"""Employee Reimbursement: the page (/reimbursements), its API, the receipt reader and the approvers. docs/REIMBURSEMENT.md.

Part of VIRA: the same server, sign-in, database, permissions and messages. VIRA_REIMBURSEMENT=off adds no route and no job.

- Who someone is comes from the sign-in cookie; who may do what is decided in reimbursement_rules on every call, never by
  the page. HR and Finance approvers need a role that includes "reimburse_hr" / "reimburse_finance". Being a VIRA
  administrator isn't enough: has_role() leaves administrator roles out.
- The manager is read from Microsoft Entra ID when a claim is sent. If the directory can't be read, nothing is sent.
- read_loop() reads one receipt at a time in the background: OCR here, then the local Ollama model. message_loop() sends messages.
"""
import asyncio
import io
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

from aiohttp import web

import access_module as A
import reimbursement_ai as AI
import reimbursement_notify as N
import reimbursement_ocr as O
import reimbursement_rules as R
import reimbursement_store as S

logger = logging.getLogger("vira.reimbursement")
MODULE, HR, FINANCE = "reimburse", "reimburse_hr", "reimburse_finance"
MAX_APPROVER_EMAILS = 50
HARD_TO_READ = 80
CURRENCIES = ["NGN", "USD", "EUR", "GBP", "INR", "GHS", "ZAR", "KES", "XOF", "XAF", "AED", "SAR", "QAR", "CHF", "CAD", "CNY", "JPY", "SGD"]
STATUS_TEXT = {"draft": "Draft", "manager": "Waiting for manager", "hr": "Waiting for HR", "finance": "Waiting for Finance",
               "payment": "Ready to pay", "completed": "Paid", "rejected": "Not approved", "cancelled": "Cancelled"}
ERRORS = {
    "not_found": ("Claim not found.", 404),
    "not_editable": ("This claim is already sent, so it can't be changed. Take it back first.", 409),
    "too_many_drafts": (f"You already have {S.MAX_OPEN_DRAFTS} drafts. Send or delete one first.", 409),
    "was_submitted": ("A claim that was sent before can't be deleted. Cancel it instead.", 409),
    "too_many_receipts": (f"A claim can have at most {S.MAX_RECEIPTS} receipts.", 409),
    "same_file": ("This file is already in the claim.", 409),
    "still_reading": ("VIRA is still reading this receipt.", 409),
    "not_allowed": ("You can't do this step.", 403),
    "wrong_status": ("The claim has moved on, so this can't be done any more.", 409),
    "own_claim": ("You can't approve or pay your own claim.", 403),
    "same_approver": ("You already approved an earlier step of this claim, so someone else must take this one.", 403),
}


def enabled() -> bool:
    return S.enabled()


def today() -> date:
    """The latest date it is anywhere now, so nobody's "today" counts as the future."""
    return (datetime.now(timezone.utc) + timedelta(hours=14)).date()


# ---------------------------------------------------------------- HR and Finance approvers

async def roles(oid: str) -> set:
    """The approver modules given to this person, their groups or department by a role that isn't an administrator role."""
    try:
        info = await A.profile(oid)
    except Exception as ex:                                # what was given to the person directly still counts
        logger.warning("Directory profile not available: %s", type(ex).__name__)
        info = {"groups": set(), "department": "", "email": ""}
    rows = await asyncio.to_thread(lambda: (A._ensure_tables(), A._sources_for(oid, info))[1])
    out = set()
    for r in rows:
        given = {p for p in (r["Permissions"] or "").split(",") if p}
        if "admin" not in given:
            out |= given & {HR, FINANCE}
    return out


_approvers = {}


async def approver_emails(module: str) -> list:
    """Who to tell that a claim reached HR or Finance: the people, group members and departments given the role. Best effort,
    kept for 10 minutes; the queue on the page doesn't depend on it."""
    hit = _approvers.get(module)
    if hit and hit[0] > time.time():
        return hit[1]

    def load():
        A._ensure_tables()
        return A._db(f"""SELECT x.PrincipalType, x.PrincipalKey, x.Detail FROM dbo.AccessAssignments x JOIN dbo.AccessRolePermissions p ON p.RoleId = x.RoleId
                         WHERE p.Permission = ? AND {A.ACTIVE} AND NOT EXISTS (SELECT 1 FROM dbo.AccessRolePermissions q
                         WHERE q.RoleId = x.RoleId AND q.Permission = 'admin')
                         UNION SELECT x.PrincipalType, x.PrincipalKey, x.Detail FROM dbo.AccessGrants x WHERE x.ModuleKey = ? AND {A.ACTIVE}""",
                     (module, module), fetch=True)
    emails, complete = [], True
    for r in await asyncio.to_thread(load):
        try:
            if r["PrincipalType"] == "user":
                found = [(r["Detail"] or "").split(" · ")[0]]
                if "@" not in found[0]:
                    found = [((await A.profile(r["PrincipalKey"])) or {}).get("email")]
            else:
                pick = "$select=mail,userPrincipalName,accountEnabled&$top=100"
                path = (f"/groups/{quote(r['PrincipalKey'])}/transitiveMembers/microsoft.graph.user?{pick}" if r["PrincipalType"] == "group" else
                        f"/users?$filter={quote('department eq ' + chr(39) + r['PrincipalKey'].replace(chr(39), chr(39) * 2) + chr(39))}&{pick}")
                found = [u.get("mail") or u.get("userPrincipalName") for u in (await A._graph(path)).get("value", []) if u.get("accountEnabled") is not False]
        except Exception as ex:
            logger.warning("Couldn't list who has %s through a %s: %s", module, r["PrincipalType"], type(ex).__name__)
            complete, found = False, []
        emails += [e.lower() for e in found if e and "@" in e]
    emails = list(dict.fromkeys(emails))[:MAX_APPROVER_EMAILS]
    _approvers[module] = (time.time() + (600 if complete and emails else 30), emails)
    return emails


# ---------------------------------------------------------------- requests

def _j(data, status: int = 200):
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, default=str), headers={"Cache-Control": "no-store"})


def _stop(kind, text: str):
    return kind(text=json.dumps({"error": text}), content_type="application/json")


async def _who(request) -> dict:
    """The signed-in person: 401 without a session, 403 for a cross-site change, 503 when access can't be checked."""
    import web_auth
    import webchat_module
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise _stop(web.HTTPUnauthorized, "Sign in again.")
    if request.method != "GET" and not webchat_module._same_origin(request):
        raise _stop(web.HTTPForbidden, "Refused.")
    oid, email, department = user["oid"].lower(), (user.get("email") or "").lower(), ""
    try:
        given, module = await asyncio.gather(roles(oid), A.can(oid, MODULE))
    except Exception as ex:
        logger.error("Access couldn't be checked: %s", type(ex).__name__)
        raise _stop(web.HTTPServiceUnavailable, "VIRA can't check your access right now. Try again in a minute.")
    try:
        info = (await A.profile(oid)) or {}
        email, department = email or (info.get("email") or "").lower(), info.get("department") or ""
    except Exception:
        pass                                               # already logged in roles()
    return {"oid": oid, "email": email, "name": user.get("name") or email, "department": department, "module": module,
            "hr": HR in given, "finance": FINANCE in given}


def api(handler):
    """handler(request, me) with every expected refusal turned into a message, and anything unexpected into a plain 500."""
    async def run(request):
        try:
            return _j(out) if isinstance(out := await handler(request, await _who(request)), (dict, list)) else out
        except web.HTTPException:
            raise
        except (R.Invalid, O.Unreadable) as ex:
            return _j({"error": str(ex)}, 400)
        except S.Refused as ex:
            text, status = ERRORS.get(ex.code, ("This isn't possible.", 400))
            return _j({"error": text, "code": ex.code}, status)
        except S.Conflict:
            return _j({"error": "Someone else changed this claim. It has been loaded again: check it and try once more.", "code": "conflict"}, 409)
        except Exception as ex:
            logger.exception("Reimbursement request failed: %s", type(ex).__name__)
            return _j({"error": "Something went wrong in VIRA. Nothing was changed. Try again."}, 500)
    return run


async def _body(request) -> dict:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise R.Invalid("The request couldn't be read.")
    if not isinstance(data, dict):
        raise R.Invalid("The request couldn't be read.")
    return data


def _id(request, name="id") -> int:
    number = int(request.match_info[name])
    if number > 2_147_483_647:
        raise S.Refused("not_found")
    return number


def _version(body: dict) -> int:
    v = body.get("version")
    if not isinstance(v, int) or isinstance(v, bool):
        raise R.Invalid("Load the claim again first.")
    return v


def _may_claim(me: dict) -> None:
    if not me["module"]:
        raise _stop(web.HTTPForbidden, "You don't have access to send expense claims. You can request it on My access.")


# ---------------------------------------------------------------- the page and its API

async def page(request):
    import web_auth
    user = web_auth.session(request)
    if not user or not user.get("oid"):
        raise web_auth.login_redirect(request)
    me = await _who(request)
    if not (me["module"] or me["hr"] or me["finance"] or (await asyncio.to_thread(S.counts, me))["all"]):
        await A.check(me["oid"], MODULE, "web page", "/reimbursements", me["name"])          # logs the refusal
        return A.forbidden_response(MODULE)
    return web.Response(text=A._template("reimbursements.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


async def api_home(request, me):
    conf = S.settings()
    counts, home, bell = await asyncio.gather(asyncio.to_thread(S.counts, me), asyncio.to_thread(S.dashboard, me),
                                              asyncio.to_thread(S.notifications, me["email"]))
    return {"me": {k: me[k] for k in ("oid", "name", "email", "hr", "finance", "module")}, "counts": counts, "dashboard": home, "notifications": bell,
            "options": {"categories": conf["categories"], "currencies": CURRENCIES, "methods": R.PAYMENT_METHODS, "max_mb": conf["max_mb"],
                        "max_receipts": S.MAX_RECEIPTS, "max_items": R.MAX_ITEMS}}


async def api_list(request, me):
    q = request.query
    return await asyncio.to_thread(S.list_claims, me, q.get("view") or "mine", q.get("status"), (q.get("q") or "")[:100],
                                   int(q["page"]) if re.fullmatch(r"\d{1,5}", q.get("page") or "") else 0)


async def _claim(claim_id: int, me: dict, **more) -> dict:
    claim = await asyncio.to_thread(S.detail, claim_id, me)
    if not claim:
        raise S.Refused("not_found")
    return {**claim, **more}


async def api_get(request, me):
    return await _claim(_id(request), me)


async def api_create(request, me):
    _may_claim(me)
    body = await _body(request)
    return await _claim(await asyncio.to_thread(S.create_claim, me, body.get("title"), me["department"]), me)


async def api_update(request, me):
    body = await _body(request)
    await asyncio.to_thread(S.update_claim, _id(request), me, body.get("title"), body.get("notes"))
    return await _claim(_id(request), me)


async def api_delete(request, me):
    await asyncio.to_thread(S.delete_claim, _id(request), me)
    return {"ok": True}


async def api_upload(request, me):
    """Receipts from a multipart form. Files are taken one by one: the answer names each one that was refused and why."""
    _may_claim(me)
    claim_id = _id(request)
    claim = await _claim(claim_id, me)                      # before anything is read into memory
    if not claim["mine"]:
        raise S.Refused("not_found")
    if claim["status"] not in R.EDITABLE:
        raise S.Refused("not_editable")
    if not request.content_type.startswith("multipart/"):
        raise R.Invalid("Choose a file to add.")
    limit, refused, added = S.settings()["max_mb"] * 1024 * 1024, [], 0
    reader = await request.multipart()
    while (part := await reader.next()) is not None:
        if getattr(part, "name", None) != "file" or not part.filename:
            continue
        name = re.sub(r"[\x00-\x1f\x7f]", "", PurePosixPath(unquote(part.filename).replace("\\", "/")).name)[:200] or "receipt"
        data = bytearray()
        while chunk := await part.read_chunk(256 * 1024):
            data += chunk
            if len(data) > limit:
                raise _stop(lambda **k: web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data), **k),
                            f"{name} is larger than {limit // 1024 // 1024} MB.")
        try:
            kind = await asyncio.to_thread(O.kind_of, name, bytes(data))
            await asyncio.to_thread(S.add_receipt, claim_id, me, name, kind, bytes(data))
            added += 1
        except O.Unreadable as ex:
            refused.append(f"{name}: {ex}")
        except S.Refused as ex:
            refused.append(f"{name}: {ERRORS[ex.code][0]}")
            if ex.code != "same_file":
                break
    if not added and not refused:
        raise R.Invalid("Choose a file to add.")
    if added:
        wake()
    return await _claim(claim_id, me, refused=refused)


async def api_file(request, me):
    found = await asyncio.to_thread(S.receipt_file, _id(request, "rid"), me)
    if not found:
        raise S.Refused("not_found")
    name, kind, data = found
    if kind not in O.KINDS:                                # only what kind_of() let in is ever shown
        raise S.Refused("not_found")
    headers = {"Content-Disposition": f"{'attachment' if request.query.get('download') == '1' else 'inline'}; filename*=UTF-8''{quote(name)}",
               "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
    if kind.startswith("image/"):                          # the browser's PDF viewer doesn't work in a sandbox
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
    return web.Response(body=data, content_type=kind, headers=headers)


async def api_save_receipt(request, me):
    values, items = S.clean_fields(await _body(request), S.settings()["categories"], today())
    return await _claim(await asyncio.to_thread(S.save_receipt, _id(request, "rid"), me, values, items), me)


async def api_delete_receipt(request, me):
    await asyncio.to_thread(S.delete_receipt, _id(request, "rid"), me)
    return {"ok": True}


async def api_retry(request, me):
    claim_id = await asyncio.to_thread(S.retry_receipt, _id(request, "rid"), me)
    wake()
    return await _claim(claim_id, me)


async def api_submit(request, me):
    import task_hierarchy
    _may_claim(me)
    claim_id, version = _id(request), _version(await _body(request))
    await asyncio.to_thread(S.check_ready, claim_id, me)
    try:
        chain = await task_hierarchy.chain(me["oid"], fresh=True)
    except Exception as ex:
        logger.warning("Reporting line not available: %s", type(ex).__name__)
        chain = None
    kind, manager, skipped = R.route(me["oid"], chain)
    if kind == "error":
        return _j({"error": "VIRA couldn't look up your manager, so the claim wasn't sent. Try again in a few minutes.", "code": "directory"}, 503)
    hr = [] if manager else await _emails(HR)
    await asyncio.to_thread(S.submit, claim_id, me, manager, skipped, version, hr, me["department"])
    return await _claim(claim_id, me, notice=_nobody(HR, hr) if not manager else "")


async def _emails(module: str) -> list:
    try:
        return await approver_emails(module)
    except Exception as ex:
        logger.warning("Couldn't list who has %s: %s", module, type(ex).__name__)
        return []


def _nobody(module: str, emails: list) -> str:
    if emails:
        return ""
    logger.warning("A claim reached a step for which VIRA found nobody with %s", module)
    return f"VIRA found nobody to tell about the next step. Ask an administrator to check who has the {A.label(module)} access."


async def api_decide(request, me):
    claim_id, body = _id(request), await _body(request)
    decision, version = body.get("decision"), _version(body)
    if decision not in ("approve", "reject"):
        raise R.Invalid("Choose approve or reject.")
    claim = await _claim(claim_id, me)
    emails, notice, following = [], "", R.NEXT.get(claim["status"])
    if decision == "approve" and following and claim["can"]["approve"]:
        module = HR if following == R.HR else FINANCE
        emails = await _emails(module)
        notice = _nobody(module, emails)
    await asyncio.to_thread(S.decide, claim_id, me, decision == "approve", body.get("reason"), version, emails)
    return await _claim(claim_id, me, notice=notice)


async def api_pay(request, me):
    claim_id, b = _id(request), await _body(request)
    await asyncio.to_thread(S.pay, claim_id, me, b.get("paid_on"), b.get("method"), b.get("reference"), _version(b), today())
    return await _claim(claim_id, me)


def _take_back(action: str):
    async def handler(request, me):
        await asyncio.to_thread(S.take_back, _id(request), me, action, _version(await _body(request)))
        return await _claim(_id(request), me)
    return handler


async def api_notifications(request, me):
    return await asyncio.to_thread(S.notifications, me["email"])


async def api_read(request, me):
    await asyncio.to_thread(S.mark_read, me["email"])
    return {"ok": True}


# ---------------------------------------------------------------- reports

def _period(query) -> tuple:
    end = R.day(query.get("end"), "end date") or date.today()
    start = R.day(query.get("start"), "start date") or end.replace(month=1, day=1)
    if start > end:
        raise R.Invalid("The start date is after the end date.")
    if (end - start).days > 3 * 366:
        raise R.Invalid("Choose a period of at most three years.")
    return "all" if query.get("scope") == "all" else "mine", start, end


async def api_report(request, me):
    return await asyncio.to_thread(S.report, me, *_period(request.query))


def _xlsx(rep: dict, rows: list) -> bytes:
    """Text is always written as text (write_string), so "=..." on a receipt can never run as a formula."""
    import xlsxwriter
    buf = io.BytesIO()
    wb = xlsxwriter.Workbook(buf, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False})
    bold, money = wb.add_format({"bold": True}), wb.add_format({"num_format": "#,##0.00"})

    def sheet(name, head, data, widths):
        ws = wb.add_worksheet(name)
        for c, h in enumerate(head):
            ws.write_string(0, c, h, bold)
            ws.set_column(c, c, widths[c])
        for n, row in enumerate(data, 1):
            for c, v in enumerate(row):
                if isinstance(v, int):
                    ws.write_number(n, c, v)
                elif v is not None and head[c] in ("Tax", "Total"):
                    ws.write_number(n, c, float(v), money)
                else:
                    ws.write_string(n, c, str(v or ""))
        ws.freeze_panes(1, 0)
    names = {"by_status": "Status", "by_month": "Month", "by_category": "Category", "by_department": "Department"}
    sheet("Summary", ["Group", "Name", "Currency", "Claims", "Total"],
          [[label, STATUS_TEXT.get(r["key"], r["key"]) if group == "by_status" else r["key"] or "Not set", r["currency"], r["claims"], r["total"]]
           for group, label in names.items() for r in rep[group]], [14, 28, 10, 9, 16])
    sheet("Receipts", ["Claim", "Title", "Employee", "Department", "Status", "Sent", "Merchant", "Date", "Invoice number", "Category", "Currency", "Tax",
                       "Total", "Paid on", "Payment reference"],
          [[r["key"], r["title"], r["owner"]["name"], r["department"], STATUS_TEXT.get(r["status"], r["status"]), (r["submitted_at"] or "")[:10],
            r["merchant"], r["date"], r["invoice_no"], r["category"], r["currency"], r["receipt_tax"], r["receipt_total"], r["paid_on"], r["paid_reference"]]
           for r in rows], [10, 32, 24, 20, 20, 12, 28, 12, 18, 16, 10, 12, 14, 12, 22])
    wb.close()
    return buf.getvalue()


async def api_export(request, me):
    scope, start, end = _period(request.query)
    rep, rows = await asyncio.gather(asyncio.to_thread(S.report, me, scope, start, end), asyncio.to_thread(S.export_rows, me, scope, start, end))
    if scope == "all":
        await asyncio.to_thread(A._audit, me["email"], "reimbursement.export", f"{len(rows)} receipts, {start} to {end}")
    return web.Response(body=await asyncio.to_thread(_xlsx, rep, rows),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="expense-claims-{start}-to-{end}.xlsx"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- reading receipts in the background

_wake = None


def wake() -> None:
    """A receipt was just added on this server: read it now."""
    if _wake is not None:
        _wake.set()


async def read_receipt(job: dict) -> None:
    """One receipt, start to end. Whatever happens, it ends ready or failed with a reason the person can act on."""
    rid, token = job["id"], job["token"]
    try:
        try:
            text, confidence = await asyncio.to_thread(O.read, job["data"], job["type"])
        except O.Unreadable as ex:
            await asyncio.to_thread(S.finish_receipt, rid, token, str(ex))
            return
        if not await asyncio.to_thread(S.reading_done, rid, token, text, confidence):
            return                                         # the person filled it in meanwhile, or removed it
        try:
            values, items, notes = await AI.extract(text, S.settings(), today())
        except AI.AIError as ex:
            await asyncio.to_thread(S.finish_receipt, rid, token, str(ex))
            return
        if confidence < HARD_TO_READ:
            notes.insert(0, "This receipt was hard to read. Check every detail.")
        await asyncio.to_thread(S.finish_receipt, rid, token, None, values, items, notes)
    except asyncio.CancelledError:                         # the server is stopping
        await asyncio.to_thread(S.release_receipt, rid, token)
        raise
    except Exception as ex:
        logger.exception("Receipt %s couldn't be read: %s", rid, type(ex).__name__)
        await asyncio.to_thread(S.finish_receipt, rid, token, "Something went wrong while reading this file. Try again, or fill in the details yourself.")


async def read_loop(idle: float = 10) -> None:
    global _wake
    _wake = asyncio.Event()
    pause = idle
    while True:
        try:
            _wake.clear()
            job = await asyncio.to_thread(S.next_receipt)
            pause = idle
            if job:
                if job["id"]:
                    await read_receipt(job)
                continue
        except Exception as ex:                            # usually the database: wait longer each time, up to 5 minutes
            pause = min(300, pause * 2)
            logger.warning("Receipt reader paused for %s seconds: %s", pause, type(ex).__name__)
        try:
            await asyncio.wait_for(_wake.wait(), pause)
        except asyncio.TimeoutError:
            pass


async def message_loop(every: float = 20) -> None:
    while True:
        try:
            await N.send_waiting()
        except Exception as ex:
            logger.warning("Reimbursement messages paused: %s", type(ex).__name__)
        await asyncio.sleep(every)


# ---------------------------------------------------------------- routes

def add_routes(app: web.Application) -> None:
    """Nothing at all while VIRA_REIMBURSEMENT is off."""
    if not enabled():
        return
    base = "/api/web/reimbursements"
    r = app.router
    r.add_get("/reimbursements", page)
    r.add_get(base, api(api_list))
    r.add_post(base, api(api_create))
    r.add_get(base + "/home", api(api_home))
    r.add_get(base + "/report", api(api_report))
    r.add_get(base + "/export", api(api_export))
    r.add_get(base + "/notifications", api(api_notifications))
    r.add_post(base + "/notifications/read", api(api_read))
    r.add_get(base + r"/receipts/{rid:\d+}/file", api(api_file))
    r.add_put(base + r"/receipts/{rid:\d+}", api(api_save_receipt))
    r.add_delete(base + r"/receipts/{rid:\d+}", api(api_delete_receipt))
    r.add_post(base + r"/receipts/{rid:\d+}/retry", api(api_retry))
    r.add_get(base + r"/{id:\d+}", api(api_get))
    r.add_patch(base + r"/{id:\d+}", api(api_update))
    r.add_delete(base + r"/{id:\d+}", api(api_delete))
    r.add_post(base + r"/{id:\d+}/receipts", api(api_upload))
    r.add_post(base + r"/{id:\d+}/submit", api(api_submit))
    r.add_post(base + r"/{id:\d+}/decide", api(api_decide))
    r.add_post(base + r"/{id:\d+}/pay", api(api_pay))
    r.add_post(base + r"/{id:\d+}/withdraw", api(_take_back("withdraw")))
    r.add_post(base + r"/{id:\d+}/cancel", api(_take_back("cancel")))

    async def start(app):
        app["vira_reimbursement_jobs"] = jobs = [asyncio.create_task(message_loop())]
        if os.getenv("REIMBURSEMENT_READER", "").strip().lower() not in ("off", "false", "0", "no"):
            jobs.append(asyncio.create_task(read_loop()))
        else:
            logger.info("REIMBURSEMENT_READER is off: another server reads the receipts.")

    async def stop(app):
        for job in app.get("vira_reimbursement_jobs", []):
            job.cancel()
        await asyncio.gather(*app.get("vira_reimbursement_jobs", []), return_exceptions=True)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
