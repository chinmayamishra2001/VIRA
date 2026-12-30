"""Review and sign-off of IDP extractions, from VIRA: the IDP's own workflow, with each person signed in as themselves.

The workflow is the IDP's (Vira IDP web app, POST /api/fabric/extracts/{run_id}/review-sync):
- AI output starts "Pending Review": every row, and the document.
- The owner submits it: "Pending Sign-Off". The IDP emails their assigned approver.
- The assigned approver (or an IDP admin) approves, rejects, or sends it back ("Needs Revision") with notes, and can
  approve or reject single rows with a reason. Rows decide the document's status the way the IDP's page does: every row
  approved -> Approved; any row rejected -> Needs Revision; otherwise In Review.
- Approved documents can't go back for review (the IDP refuses: 409).

Only when IDP_JWT_SECRET is set (idp_auth.py: each person uses the IDP as themselves): with one shared IDP account the IDP couldn't tell people apart, so it
couldn't decide who may sign off. The IDP checks every change itself; the rights below only decide which buttons VIRA
shows, and also stop a row review by someone who isn't an approver (the IDP's server lets an owner send rows).

Used by: the VIRA IDP page (/idp-reviews, routes at the end of this file), the chat (idp_module), and the MCP tools
list_reviews, get_review, get_review_rows, submit_for_signoff, sign_off, review_rows (idp_mcp).
"""
import asyncio
import time
from datetime import datetime, timezone

import idp_auth
import idp_client
from idp_client import IdpError

REGISTRIES = {"maintenance": "Maintenance", "spare_parts": "Spare parts", "troubleshooting": "Troubleshooting"}
SUBMITTABLE = {"Draft", "Pending Review", "In Review", "Needs Revision"}
DECIDABLE = {"Pending Review", "In Review", "Pending Sign-Off", "Needs Revision"}
DONE = {"Approved", "Rejected", "Superseded"}
LOCKED = {"Approved", "Superseded"}         # the IDP refuses changes to a signed-off document
MAX_VALUE = 4000
DECISIONS = {"approve": "Approved", "reject": "Rejected", "revise": "Needs Revision"}
ROW_DECISIONS = {"approve": "Approved", "reject": "Rejected", "reset": "Pending Review"}
MAX_NOTES = 2000
MAX_ROW_DECISIONS = 500
_me = {}                     # person -> (their IDP account {email, role}, until)


def enabled() -> bool:
    return idp_auth.per_person()


def _need():
    if not enabled():
        raise IdpError("Review and sign-off need each person signed in to the IDP as themselves, which isn't switched on yet.", 400)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _email(value) -> str:
    return str(value or "").strip().lower()


async def me(owner: str) -> dict:
    """The person's IDP account: email and role (admin, approver, editor, viewer)."""
    saved = _me.get(owner)
    if saved and saved[1] > time.time():
        return saved[0]
    data = await idp_client.me(owner=owner)
    account = {"email": _email(data.get("email")), "role": str(data.get("role") or "").lower()}
    _me[owner] = (account, time.time() + 300)
    return account


def rights(meta: dict, account: dict, started_here: bool = False) -> dict:
    """What this person may do with this document, by the IDP's rules (fabric_cache.user_can_sign_off_extract)."""
    email, role = account.get("email"), account.get("role")
    status = str(meta.get("document_status") or "Pending Review")
    owner = started_here or bool(email) and email in (_email(meta.get("submitted_by")), _email(meta.get("user_email")))
    approver = _email(meta.get("assigned_approver"))
    sign_off = role == "admin" or (role == "approver" and (owner or (approver and approver == email)))
    return {"owner": owner, "sign_off": sign_off,
            "submit": owner and role != "viewer" and status in SUBMITTABLE,
            "decide": sign_off and status in DECIDABLE,
            "rows": sign_off and status not in DONE,
            "share": owner or role == "admin",
            "edit": role != "viewer" and (owner or sign_off) and status not in LOCKED}


def _counts(result: dict) -> dict:
    out = {}
    for reg in REGISTRIES:
        rows = [r for r in (result.get(reg) or []) if isinstance(r, dict)]
        by = {}
        for r in rows:
            s = str(r.get("status") or "Pending Review")
            by[s] = by.get(s, 0) + 1
        out[reg] = {"total": len(rows), "by_status": by}
    return out


def _started_here(owner, run_id) -> bool:
    import idp_mcp
    try:
        return bool(idp_mcp._record(owner, run_id=run_id))
    except Exception:
        return False


async def _load(owner: str, run_id: str):
    """(full extract, meta, rights): always fresh from the IDP, since someone else may have changed it."""
    _need()
    result = await idp_client.extract(run_id, owner=owner)
    meta = result.get("meta") or {}
    account = await me(owner)
    started = await asyncio.to_thread(_started_here, owner, run_id)
    return result, meta, rights(meta, account, started)


def _readable(name):
    """Names sent by older VIRA versions arrived web-encoded ("2%202.pdf"): show them as typed ("2 2.pdf")."""
    import re
    from urllib.parse import unquote
    return unquote(name) if isinstance(name, str) and re.search(r"%[0-9A-Fa-f]{2}", name) else name


def _doc(run_id, result, meta, can) -> dict:
    doc_md = meta.get("doc_metadata") or {}
    return {"run_id": meta.get("run_id") or run_id, "filename": _readable(meta.get("filename")),
            "title": _readable(doc_md.get("title") if doc_md.get("title") not in (None, "", "NA") else meta.get("filename")),
            "oem": doc_md.get("oem_manufacturer") if doc_md.get("oem_manufacturer") not in (None, "", "NA") else None,
            "status": meta.get("document_status") or "Pending Review", "submitted_by": meta.get("submitted_by"),
            "assigned_approver": meta.get("assigned_approver"), "approved_by": meta.get("approved_by"),
            "approved_at": meta.get("approved_at"), "rejection_notes": meta.get("rejection_notes"),
            "extracted_at": meta.get("extracted_at"), "overall_score": meta.get("overall_score"),
            "registries": _counts(result), "can": can}


# ---------------------------------------------------------------- reading

async def queue(owner: str) -> dict:
    """{"waiting": documents waiting for this person's sign-off, "mine": their own submissions, "me": account}."""
    _need()
    account = await me(owner)
    items = await idp_client.pending_approvals(owner=owner)
    waiting, mine = [], []
    for i in items:
        status = str(i.get("document_status") or "Pending Review")
        if status in DONE and status != "Rejected":
            continue
        entry = {"run_id": i.get("run_id"), "filename": _readable(i.get("filename")), "title": _readable(i.get("doc_title") or i.get("filename")),
                 "oem": i.get("oem_manufacturer"), "status": status, "submitted_by": i.get("submitted_by"),
                 "assigned_approver": i.get("assigned_approver"), "extracted_at": i.get("extracted_at"),
                 "rejection_notes": i.get("rejection_notes"),
                 "rows": int(i.get("maintenance_count") or 0) + int(i.get("spare_parts_count") or 0) + int(i.get("troubleshooting_count") or 0)}
        can = rights(i, account)
        if can["owner"]:
            mine.append(entry)
        elif can["sign_off"] and status in DECIDABLE:
            waiting.append(entry)
    order = {"Pending Sign-Off": 0, "In Review": 1, "Needs Revision": 2, "Pending Review": 3}
    waiting.sort(key=lambda e: (order.get(e["status"], 9), str(e.get("extracted_at") or "")))
    mine.sort(key=lambda e: str(e.get("extracted_at") or ""), reverse=True)
    return {"waiting": waiting, "mine": mine, "me": account}


async def document(owner: str, run_id: str) -> dict:
    result, meta, can = await _load(owner, run_id)
    return _doc(run_id, result, meta, can)


def _is_logbook(rows) -> bool:
    dated = [r for r in rows[:50] if str(r.get("date") or "NA") not in ("NA", "")]
    return bool(rows) and len(dated) * 2 >= min(len(rows), 50)


async def rows(owner: str, run_id: str, registry: str, status: str = None, query: str = None,
               offset: int = 0, limit: int = 50) -> dict:
    if registry not in REGISTRIES:
        raise IdpError(f"registry must be one of: {', '.join(REGISTRIES)}.", 400)
    result, meta, can = await _load(owner, run_id)
    allrows = [r for r in (result.get(registry) or []) if isinstance(r, dict)]
    import idp_module
    cols = idp_module.COLUMNS["logbook" if registry == "maintenance" and _is_logbook(allrows) else registry]
    base = _baseline(result, registry)
    q = (query or "").strip().lower()
    picked = []
    for index, r in enumerate(allrows):
        if status and str(r.get("status") or "Pending Review") != status:
            continue
        if q and q not in " ".join(str(r.get(k) or "") for k, _, _ in cols).lower():
            continue
        picked.append((index, r))
    page = picked[offset:offset + limit]
    return {"run_id": run_id, "registry": registry, "total": len(picked), "offset": offset, "more": offset + limit < len(picked),
            "columns": [{"key": k, "label": label} for k, label, _ in cols], "can": can,
            "rows": [{"index": index, "id": r.get("id"), "status": r.get("status") or "Pending Review",
                      "reviewed_by": r.get("reviewed_by"), "reason": r.get("rejection_reason"), "page": r.get("page"),
                      "confidence": r.get("confidence"),
                      "edited": _edited(r, base, [k for k, _, _ in cols] + ["page"]),
                      "values": {k: (r.get(k) if r.get(k) not in (None, "NA") else "") for k, _, _ in cols}} for index, r in page]}


def _baseline(result: dict, registry: str) -> dict:
    """The AI's original rows by id (the IDP keeps them as baseline / raw_payload for its Diff View)."""
    for source in (result.get("baseline"), result.get("raw_payload")):
        rows_ = (source or {}).get(registry) if isinstance(source, dict) else None
        if isinstance(rows_, list) and rows_:
            return {str(r.get("id")): r for r in rows_ if isinstance(r, dict) and r.get("id") is not None}
    return {}


def _plain(v) -> str:
    return "" if v in (None, "NA") else str(v).strip()


def _edited(row: dict, base: dict, keys) -> dict:
    """{field: the AI's original value} for fields someone changed."""
    original = base.get(str(row.get("id")))
    if not original:
        return {}
    return {k: _plain(original.get(k)) for k in keys if _plain(row.get(k)) != _plain(original.get(k))}


# ---------------------------------------------------------------- changing

def _forget_cached(run_id):
    import idp_mcp
    idp_mcp._results.pop(run_id, None)


async def _sync(owner, run_id, payload) -> dict:
    answer = await idp_client.review_sync(run_id, payload, owner=owner)
    _forget_cached(run_id)
    return answer


def _history(row, action, comment, email):
    history = row.get("review_history") if isinstance(row.get("review_history"), list) else []
    history.append({"action": action, "comment": comment, "by": email, "at": _now()})
    row["review_history"] = history[-20:]


def _audit(owner, what):
    try:
        import access_module
        email = (_me.get(owner) or ({},))[0].get("email")
        access_module._audit(email or owner, "extract", what[:400])
    except Exception:
        pass


async def submit(owner: str, run_id: str) -> dict:
    result, meta, can = await _load(owner, run_id)
    if not can["owner"]:
        raise IdpError("Only the person who extracted this document can submit it for sign-off.", 403)
    if not can["submit"]:
        raise IdpError(f"This document is {meta.get('document_status') or 'not ready'}: it can't be submitted now.", 409)
    answer = await _sync(owner, run_id, {"document_status": "Pending Sign-Off"})
    await asyncio.to_thread(_audit, owner, f"IDP: submitted {run_id} for sign-off")
    return {"status": "Pending Sign-Off", "notified": bool(answer.get("notification_sent") or answer.get("email_sent")),
            "assigned_approver": meta.get("assigned_approver")}


async def decide(owner: str, run_id: str, decision: str, notes: str = "") -> dict:
    """approve / reject / revise the whole document. Approving also approves every row not rejected (as the IDP page does)."""
    if decision not in DECISIONS:
        raise IdpError("decision must be approve, reject or revise.", 400)
    notes = str(notes or "").strip()[:MAX_NOTES]
    if decision != "approve" and not notes:
        raise IdpError("Say why: notes are needed to reject or send back for revision.", 400)
    result, meta, can = await _load(owner, run_id)
    if not can["sign_off"]:
        raise IdpError("Only the assigned approver or an IDP admin can sign this off.", 403)
    if not can["decide"]:
        raise IdpError(f"This document is already {meta.get('document_status')}.", 409)
    account = await me(owner)
    status = DECISIONS[decision]
    payload = {"document_status": status, "rejection_notes": notes or None}
    if decision == "approve":
        for reg in REGISTRIES:
            rows_ = [dict(r) for r in (result.get(reg) or []) if isinstance(r, dict)]
            for r in rows_:
                if r.get("status") not in ("Rejected", "Needs Revision"):
                    r["status"] = "Approved"
                    r["reviewed_by"] = r.get("reviewed_by") or account["email"]
                    r["reviewed_at"] = r.get("reviewed_at") or _now()
            payload[reg] = rows_
    await _sync(owner, run_id, payload)
    await asyncio.to_thread(_audit, owner, f"IDP: {status} {run_id}" + (f": {notes[:200]}" if notes else ""))
    return {"status": status}


def _auto_status(result, current) -> str:
    """The document's status after a row review: the IDP page's checkAutoUpdateDocumentStatus."""
    rows_ = [r for reg in REGISTRIES for r in (result.get(reg) or []) if isinstance(r, dict)]
    if not rows_:
        return current
    if all(r.get("status") == "Approved" for r in rows_):
        return "Approved"
    if any(r.get("status") == "Rejected" for r in rows_):
        return "Needs Revision"
    if current == "Needs Revision":
        return current
    if current in ("Approved", "Rejected", "Pending Review", "", None):
        return "In Review"
    return current


async def review_rows(owner: str, run_id: str, registry: str, decisions: list) -> dict:
    """decisions: [{"index", "id", "decision": approve|reject|reset, "reason"}]. A rejected row needs a reason."""
    if registry not in REGISTRIES:
        raise IdpError(f"registry must be one of: {', '.join(REGISTRIES)}.", 400)
    if not isinstance(decisions, list) or not decisions:
        raise IdpError("Give at least one row decision.", 400)
    if len(decisions) > MAX_ROW_DECISIONS:
        raise IdpError(f"At most {MAX_ROW_DECISIONS} rows at a time.", 400)
    result, meta, can = await _load(owner, run_id)
    if not can["sign_off"]:
        raise IdpError("Only the assigned approver or an IDP admin can review rows.", 403)
    if not can["rows"]:
        raise IdpError(f"This document is already {meta.get('document_status')}.", 409)
    account = await me(owner)
    rows_ = [dict(r) for r in (result.get(registry) or []) if isinstance(r, dict)]
    changed = 0
    for d in decisions:
        if not isinstance(d, dict) or d.get("decision") not in ROW_DECISIONS:
            raise IdpError("Each row decision is approve, reject or reset.", 400)
        try:
            index = int(d.get("index"))
        except (TypeError, ValueError):
            raise IdpError("Each row decision needs the row's index.", 400)
        if not 0 <= index < len(rows_) or ("id" in d and d["id"] is not None and rows_[index].get("id") != d["id"]):
            raise IdpError("The document changed since you opened it. Please reload and try again.", 409)
        reason = str(d.get("reason") or "").strip()[:MAX_NOTES]
        if d["decision"] == "reject" and not reason:
            raise IdpError("Say why each rejected row is wrong.", 400)
        r = rows_[index]
        r["status"] = ROW_DECISIONS[d["decision"]]
        r["reviewed_by"], r["reviewed_at"] = account["email"], _now()
        if d["decision"] == "reject":
            r["rejection_reason"] = reason
        else:
            r.pop("rejection_reason", None)
        _history(r, {"approve": "approved", "reject": "rejected", "reset": "reset"}[d["decision"]], reason, account["email"])
        changed += 1
    after = dict(result)
    after[registry] = rows_
    current = str(meta.get("document_status") or "Pending Review")
    status = _auto_status(after, current)
    payload = {"document_status": status, registry: rows_}
    if status == "Needs Revision":
        rejected = [f"{REGISTRIES[registry]} row {i + 1}: {r.get('rejection_reason')}" for i, r in enumerate(rows_)
                    if r.get("status") == "Rejected" and r.get("rejection_reason")]
        payload["rejection_notes"] = "\n".join(rejected)[:MAX_NOTES] or meta.get("rejection_notes")
    await _sync(owner, run_id, payload)
    await asyncio.to_thread(_audit, owner, f"IDP: reviewed {changed} {registry} rows of {run_id} -> {status}")
    return {"changed": changed, "status": status, "registries": _counts(after)}


def _editable(registry: str) -> set:
    import idp_module
    keys = {k for k, _, _ in idp_module.COLUMNS[registry]}
    if registry == "maintenance":
        keys |= {k for k, _, _ in idp_module.COLUMNS["logbook"]}
    return keys | {"page"}


async def edit_rows(owner: str, run_id: str, registry: str, edits: list = None, deletes: list = None) -> dict:
    """Change or delete rows, as on the IDP's page (double-click a cell; the bin). edits: [{"index", "id", "values": {field: text}}],
    deletes: [{"index", "id"}]. As on the IDP: a rejected row an editor fixes goes back to Pending Review, and the document
    goes to In Review (a document sent back stays Needs Revision). Signed-off documents can't change."""
    if registry not in REGISTRIES:
        raise IdpError(f"registry must be one of: {', '.join(REGISTRIES)}.", 400)
    edits, deletes = edits or [], deletes or []
    if not isinstance(edits, list) or not isinstance(deletes, list) or not (edits or deletes):
        raise IdpError("Give at least one change.", 400)
    if len(edits) + len(deletes) > MAX_ROW_DECISIONS:
        raise IdpError(f"At most {MAX_ROW_DECISIONS} rows at a time.", 400)
    result, meta, can = await _load(owner, run_id)
    if not can["edit"]:
        status = meta.get("document_status") or "Pending Review"
        raise IdpError(f"This document is {status}: it can't be changed." if status in LOCKED
                       else "You can't change this document (viewers, and people it isn't shared with, can't).", 403 if status not in LOCKED else 409)
    account = await me(owner)
    rows_ = [dict(r) for r in (result.get(registry) or []) if isinstance(r, dict)]
    allowed = _editable(registry)

    def row_at(d):
        try:
            index = int(d.get("index"))
        except (TypeError, ValueError, AttributeError):
            raise IdpError("Each change needs the row's index.", 400)
        if not 0 <= index < len(rows_) or (d.get("id") is not None and rows_[index].get("id") != d["id"]):
            raise IdpError("The document changed since you opened it. Please reload and try again.", 409)
        return index

    changed = 0
    for e in edits:
        if not isinstance(e, dict) or not isinstance(e.get("values"), dict) or not e["values"]:
            raise IdpError("Each edit needs the values to change.", 400)
        r = rows_[row_at(e)]
        for key, value in e["values"].items():
            if key not in allowed:
                raise IdpError(f"{key!r} can't be edited here.", 400)
            text = str(value if value is not None else "").strip()[:MAX_VALUE]
            if key == "page":
                r[key] = int(text) if text.isdigit() and 0 < int(text) < 100000 else "NA"
            else:
                r[key] = text or "NA"
        if r.get("status") == "Rejected" and not can["sign_off"]:
            r["status"] = "Pending Review"
            _history(r, "revised", "Editor updated record after rejection", account["email"])
        changed += 1
    gone = sorted({row_at(d) for d in deletes if isinstance(d, dict)}, reverse=True)
    if len(gone) != len(deletes):
        raise IdpError("Each delete needs the row's index.", 400)
    for index in gone:
        rows_.pop(index)
    current = str(meta.get("document_status") or "Pending Review")
    status = current if current == "Needs Revision" else "In Review"
    after = dict(result)
    after[registry] = rows_
    await _sync(owner, run_id, {"document_status": status, registry: rows_})
    await asyncio.to_thread(_audit, owner, f"IDP: edited {changed} and deleted {len(gone)} {registry} rows of {run_id}")
    return {"changed": changed, "deleted": len(gone), "status": status, "registries": _counts(after)}


# ---------------------------------------------------------------- the IDP site's other features

def _entry(i: dict) -> dict:
    return {"run_id": i.get("run_id"), "filename": _readable(i.get("filename")),
            "title": _readable(i.get("doc_title") if i.get("doc_title") not in (None, "", "NA") else i.get("filename")),
            "oem": i.get("oem_manufacturer") if i.get("oem_manufacturer") not in (None, "", "NA") else None,
            "status": i.get("document_status") or "Pending Review", "submitted_by": i.get("submitted_by") or i.get("user_email"),
            "assigned_approver": i.get("assigned_approver"), "approved_by": i.get("approved_by"),
            "extracted_at": i.get("extracted_at"), "score": i.get("overall_score"),
            "rows": int(i.get("maintenance_count") or 0) + int(i.get("spare_parts_count") or 0) + int(i.get("troubleshooting_count") or 0)}


async def history(owner: str, everyone: bool = False) -> dict:
    """Every finished extraction (IDP admins may ask for everyone's), and today's runs with failures and timings."""
    _need()
    account = await me(owner)
    everyone = everyone and account.get("role") == "admin"
    done, today = await asyncio.gather(idp_client.extracts(owner=owner, all_users=everyone),
                                       idp_client.runs(owner=owner, day="today"), return_exceptions=True)
    if isinstance(done, Exception):
        raise done
    runs = [] if isinstance(today, Exception) else today
    return {"me": account, "everyone": everyone, "documents": [_entry(i) for i in done if i.get("run_id")],
            "runs": [{"id": r.get("id"), "run_id": r.get("run_id"), "filename": _readable(r.get("filename")),
                      "status": r.get("status"), "error": r.get("error"), "at": r.get("finished_at") or r.get("created_at"),
                      "seconds": round(int(r.get("duration_ms") or 0) / 1000), "model": r.get("gemini_model"),
                      "pages": r.get("pages_processed") or r.get("pages_total"), "score": r.get("overall_score"),
                      "rows": int(r.get("maintenance_count") or 0) + int(r.get("spare_parts_count") or 0) + int(r.get("troubleshooting_count") or 0),
                      "warnings": [str(w)[:200] for w in (r.get("warnings") or [])[:5]]} for r in runs]}


async def share(owner: str, run_id: str) -> dict:
    """A read-only link to the document on the IDP's site, valid 24 hours (the IDP's Share button)."""
    result, meta, can = await _load(owner, run_id)
    if not can["share"]:
        raise IdpError("Only the person who extracted this document can share it.", 403)
    link = await idp_client.share(run_id, owner=owner)
    await asyncio.to_thread(_audit, owner, f"IDP: share link for {run_id}")
    return link


async def notifications(owner: str) -> dict:
    _need()
    data = await idp_client.notifications(owner=owner)
    return {"unread": data["unread"],
            "items": [{"id": i.get("id"), "kind": i.get("event_type"), "run_id": i.get("run_id") or None,
                       "title": _readable(i.get("title")), "body": i.get("body"), "from": i.get("actor_email"),
                       "at": i.get("created_at"), "read": bool(i.get("read"))} for i in data["items"]]}


async def notification(owner: str, action: str, notif_id: str = None) -> dict:
    _need()
    if action == "read":
        await idp_client.notification_read(notif_id, owner=owner)
    elif action == "read-all":
        await idp_client.notifications_read_all(owner=owner)
    elif action == "clear":
        await idp_client.notifications_clear(owner=owner)
    else:
        raise IdpError("Unknown action.", 400)
    return await notifications(owner)


def _words(text) -> set:
    import re
    return {w for w in re.findall(r"[a-z0-9][a-z0-9\-./]{1,}", str(text or "").lower()) if len(w) > 2}


def _context(result: dict, question: str) -> str:
    """The document text the assistant answers from: the rows that best match the question, with their pages (as the IDP's page does)."""
    want = _words(question)
    scored, totals = [], []
    for reg, label in REGISTRIES.items():
        allrows = [r for r in (result.get(reg) or []) if isinstance(r, dict)]
        totals.append(f"{label}: {len(allrows)}")
        for r in allrows:
            fields = {k: v for k, v in r.items() if v not in (None, "", "NA") and not isinstance(v, (dict, list))
                      and k not in ("id", "status", "confidence", "reviewed_by", "reviewed_at", "rejection_reason")}
            text = "; ".join(f"{k}: {v}" for k, v in fields.items())
            hits = len(want & _words(text))
            if hits or not want:
                scored.append((hits, f"[{label}{', page ' + str(r.get('page')) if r.get('page') not in (None, 'NA', '') else ''}] {text[:600]}"))
    scored.sort(key=lambda s: -s[0])
    meta = (result.get("meta") or {}).get("doc_metadata") or {}
    head = "; ".join(f"{k}: {v}" for k, v in meta.items() if v not in (None, "", "NA") and not isinstance(v, (dict, list)))
    parts = [f"[Document] {head}"[:1500] if head else "", "[Totals] " + "; ".join(totals)]
    if scored:
        parts.append("[Matching rows]\n" + "\n".join(s for _, s in scored[:25]))
    else:
        parts.append("No rows in this document match the question. Say so clearly.")
    return "\n\n".join(p for p in parts if p)[:12000]


async def ask(owner: str, run_id: str, question: str) -> dict:
    """The IDP's document assistant on one document. Uses the person's daily IDP assistant limit."""
    question = str(question or "").strip()
    if len(question) < 2:
        raise IdpError("Please type a question.", 400)
    result, meta, can = await _load(owner, run_id)
    data = await idp_client.me(owner=owner)
    preferred = data.get("preferred_model")
    allowed = data.get("allowed_models") or []
    answer = await idp_client.ask(question, _context(result, question),
                                  model_id=preferred if not allowed or preferred in allowed else allowed[0], owner=owner)
    return answer


# ---------------------------------------------------------------- extracting from the page: SharePoint, pages, model

async def options(owner: str) -> dict:
    """What the extract form offers this person: their models, and whether the IDP's SharePoint library is set up."""
    _need()
    account, files = await asyncio.gather(idp_client.me(owner=owner), idp_client.sharepoint_files(owner=owner), return_exceptions=True)
    if isinstance(account, Exception):
        raise account
    allowed = account.get("allowed_models") or []
    preferred = account.get("preferred_model")
    return {"models": allowed, "preferred": preferred if preferred in allowed else (allowed[0] if allowed else None),
            "sharepoint": not isinstance(files, Exception) and files.get("configured", False),
            "types": {k: v["label"] for k, v in idp_client.DOCUMENT_TYPES.items()}}


async def sharepoint(owner: str, folder_id: str = None) -> dict:
    _need()
    data = await idp_client.sharepoint_files(owner=owner, folder_id=folder_id)
    data["files"] = [f for f in data["files"] if str(f.get("name") or "").lower().endswith((".pdf", ".docx"))]
    return data


async def extract(owner: str, body: dict) -> dict:
    """Start extracting a SharePoint file (the IDP fetches it itself). Recorded as VIRA's, like the chat's extractions."""
    import idp_mcp
    item = str(body.get("item_id") or "").strip()
    if not item:
        raise IdpError("Pick a file.", 400)
    args = {"document_type": str(body.get("kind") or ""), "filename": str(body.get("name") or "document.pdf"),
            "sharepoint_item_id": item}
    for k in ("page_start", "page_end"):
        if str(body.get(k) or "").strip():
            args[k] = body.get(k)
    if body.get("model"):
        args["model"] = str(body["model"])[:100]
    job = await idp_mcp.t_start_extraction(args, owner, "vira")
    await asyncio.to_thread(_audit, owner, f"IDP: started {args['filename']} from SharePoint")
    return {k: job.get(k) for k in ("job_id", "status", "message", "position")}


async def job(owner: str, job_id: str) -> dict:
    import idp_mcp
    data = await idp_mcp.t_get_extraction_status({"job_id": job_id}, owner, "vira")
    summary = data.get("summary") or {}
    return {"job_id": job_id, "status": data.get("status"), "progress": data.get("progress"), "message": data.get("message"),
            "error": data.get("error"), "run_id": summary.get("run_id")}


# ---------------------------------------------------------------- the VIRA IDP page (/idp-reviews)

def _fail(ex: Exception):
    from aiohttp import web
    if isinstance(ex, IdpError):
        status = ex.status if isinstance(ex.status, int) and 400 <= ex.status < 600 else 502
        return web.json_response({"error": str(ex)}, status=status)
    print(f"[IDP reviews] {type(ex).__name__}: {ex}")
    return web.json_response({"error": "Something went wrong talking to the IDP. Please try again."}, status=502)


async def _person(request, write=False):
    """(person's object id, None) or (None, error response)."""
    from aiohttp import web
    import access_module as A
    import webchat_module as wc
    user = wc._user(request)
    if write and not wc._same_origin(request):
        return None, web.json_response({"error": "Refused."}, status=403)
    if not await A.can(user["oid"], "extract"):
        return None, web.json_response({"error": "You don't have access to VIRA IDP."}, status=403)
    return user["oid"].lower(), None


async def page(request):
    from aiohttp import web
    import access_module as A
    import web_auth
    user = web_auth.session(request)
    if not user:
        raise web_auth.login_redirect(request)
    if not await A.check((user.get("oid") or "").lower(), "extract", "web page", "/idp-reviews", user.get("name")):
        return A.forbidden_response("extract")
    return web.Response(text=A._template("idp_reviews.html"), content_type="text/html", headers={"Cache-Control": "no-store"})


async def api_queue(request):
    from aiohttp import web
    oid, refused = await _person(request)
    if refused:
        return refused
    if not enabled():
        return web.json_response({"enabled": False})
    try:
        return web.json_response({"enabled": True, **await queue(oid)})
    except Exception as ex:
        return _fail(ex)


async def api_document(request):
    from aiohttp import web
    oid, refused = await _person(request)
    if refused:
        return refused
    try:
        return web.json_response(await document(oid, request.match_info["run_id"]))
    except Exception as ex:
        return _fail(ex)


async def api_rows(request):
    from aiohttp import web
    oid, refused = await _person(request)
    if refused:
        return refused
    q = request.query
    try:
        offset = max(0, min(int(q.get("offset") or 0), 10_000_000))
        limit = max(1, min(int(q.get("limit") or 50), 200))
    except ValueError:
        return web.json_response({"error": "offset and limit are numbers."}, status=400)
    try:
        return web.json_response(await rows(oid, request.match_info["run_id"], q.get("registry") or "maintenance",
                                            status=q.get("status") or None, query=(q.get("q") or "")[:200] or None,
                                            offset=offset, limit=limit))
    except Exception as ex:
        return _fail(ex)


async def _body(request):
    try:
        data = await request.json()
    except Exception:
        data = None
    return data if isinstance(data, dict) else {}


async def api_submit(request):
    from aiohttp import web
    oid, refused = await _person(request, write=True)
    if refused:
        return refused
    try:
        return web.json_response(await submit(oid, request.match_info["run_id"]))
    except Exception as ex:
        return _fail(ex)


async def api_decide(request):
    from aiohttp import web
    oid, refused = await _person(request, write=True)
    if refused:
        return refused
    body = await _body(request)
    try:
        return web.json_response(await decide(oid, request.match_info["run_id"], str(body.get("decision") or ""),
                                              str(body.get("notes") or "")))
    except Exception as ex:
        return _fail(ex)


async def api_review_rows(request):
    from aiohttp import web
    oid, refused = await _person(request, write=True)
    if refused:
        return refused
    body = await _body(request)
    try:
        return web.json_response(await review_rows(oid, request.match_info["run_id"], str(body.get("registry") or ""),
                                                   body.get("decisions")))
    except Exception as ex:
        return _fail(ex)


async def _run(request, write, call):
    from aiohttp import web
    oid, refused = await _person(request, write=write)
    if refused:
        return refused
    if not enabled():
        return web.json_response({"error": "VIRA IDP isn't connected to the IDP yet."}, status=400)
    try:
        return web.json_response(await call(oid, await _body(request) if write else {}))
    except Exception as ex:
        return _fail(ex)


async def api_edit_rows(request):
    return await _run(request, True, lambda oid, b: edit_rows(oid, request.match_info["run_id"], str(b.get("registry") or ""),
                                                              b.get("edits"), b.get("deletes")))


async def api_history(request):
    everyone = request.query.get("scope") == "all"
    return await _run(request, False, lambda oid, _: history(oid, everyone))


async def api_share(request):
    return await _run(request, True, lambda oid, _: share(oid, request.match_info["run_id"]))


async def api_ask(request):
    return await _run(request, True, lambda oid, b: ask(oid, request.match_info["run_id"], str(b.get("question") or "")[:2000]))


async def api_notifications(request):
    return await _run(request, False, lambda oid, _: notifications(oid))


async def api_notification(request):
    return await _run(request, True, lambda oid, b: notification(oid, str(b.get("action") or ""), b.get("id")))


async def api_options(request):
    return await _run(request, False, lambda oid, _: options(oid))


async def api_sharepoint(request):
    return await _run(request, False, lambda oid, _: sharepoint(oid, (request.query.get("folder") or "").strip()[:200] or None))


async def api_extract(request):
    return await _run(request, True, lambda oid, b: extract(oid, b))


async def api_job(request):
    return await _run(request, False, lambda oid, _: job(oid, request.match_info["job_id"]))


def add_routes(app) -> None:
    app.router.add_get("/api/web/idp/options", api_options)
    app.router.add_get("/api/web/idp/sharepoint", api_sharepoint)
    app.router.add_post("/api/web/idp/extract", api_extract)
    app.router.add_get("/api/web/idp/jobs/{job_id}", api_job)
    app.router.add_get("/api/web/idp/history", api_history)
    app.router.add_post("/api/web/idp/reviews/{run_id}/edit", api_edit_rows)
    app.router.add_get("/api/web/idp/notifications", api_notifications)
    app.router.add_post("/api/web/idp/notifications", api_notification)
    app.router.add_post("/api/web/idp/reviews/{run_id}/share", api_share)
    app.router.add_post("/api/web/idp/reviews/{run_id}/ask", api_ask)
    app.router.add_get("/idp-reviews", page)
    app.router.add_get("/api/web/idp/reviews", api_queue)
    app.router.add_get("/api/web/idp/reviews/{run_id}", api_document)
    app.router.add_get("/api/web/idp/reviews/{run_id}/rows", api_rows)
    app.router.add_post("/api/web/idp/reviews/{run_id}/submit", api_submit)
    app.router.add_post("/api/web/idp/reviews/{run_id}/decide", api_decide)
    app.router.add_post("/api/web/idp/reviews/{run_id}/rows", api_review_rows)
