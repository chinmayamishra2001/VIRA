"""Employee Reimbursement: message wording and the sender.

Messages are written in the same transaction as the change (reimbursement_store) and shown on the page at once. send_waiting()
also sends them by Teams and email through task_notify.deliver, which never writes to group chats or protected executives.
Three retries, then 'failed'. A request to approve or pay is skipped if the claim has moved on. Logs hold ids and error
types only. No AI is used.
"""
import asyncio
import html
import logging

import reimbursement_store as S

logger = logging.getLogger("vira.reimbursement")
RETRY_MINUTES = (1, 5, 30)
STAGE = {"manager": "manager approval", "hr": "HR approval", "finance": "Finance approval", "payment": "payment"}
LIKE = {"to_approve": "approval_request", "to_pay": "approval_request", "rejected": "rejected", "paid": "completed"}   # by Teams and email


def page_url(claim_id=None) -> str:
    import web_auth
    return f"{web_auth.public_url()}/reimbursements" + (f"?id={int(claim_id)}" if claim_id else "")


def still_relevant(kind: str, payload: dict, claim: dict) -> bool:
    return kind not in ("to_approve", "to_pay") or claim["status"] == payload.get("stage", "payment")


def wording(kind: str, claim: dict, payload: dict) -> tuple:
    """(subject, sentence)."""
    key, who, by = claim["key"], claim["owner"]["name"] or "A colleague", payload.get("by") or "The approver"
    stage = STAGE.get(payload.get("stage"), "approval")
    if kind == "to_approve":
        return f"Expense claim {key} needs your approval", f"{who} sent an expense claim that is waiting for {stage}."
    if kind == "to_pay":
        return f"Expense claim {key} is ready to pay", f"{who}'s expense claim is approved. Pay it, then record the payment in VIRA."
    if kind == "approved":
        return f"Expense claim {key}: {stage} given", f"{by} approved your expense claim ({stage})." + (
            f" It now waits for {STAGE[claim['status']]}." if claim["status"] in STAGE else "")
    if kind == "rejected":
        return f"Expense claim {key} was not approved", f"{by} didn't approve your expense claim. You can correct it and send it again."
    if kind == "paid":
        return f"Expense claim {key} is paid", f"Your expense claim was paid on {payload.get('on')} ({payload.get('method')})."
    return f"Expense claim {key} was taken back", f"{who} took back an expense claim that was waiting for you. There is nothing for you to do."


def _plain(value) -> str:
    """For Teams, which reads Markdown: without brackets, a title such as [Open](https://...) can't become a disguised link."""
    return str(value or "").translate({ord("["): "(", ord("]"): ")", ord("<"): "(", ord(">"): ")"})


def build(kind: str, claim: dict, payload: dict) -> dict:
    subject, sentence = wording(kind, claim, payload)
    facts = [("Claim", f"{claim['key']}: {claim['title']}"), ("Amount", f"{claim['currency'] or ''} {claim['total']}".strip()),
             ("From", claim["owner"]["name"] or ""), ("Reason" if kind == "rejected" else "Note", payload.get("reason") or ""),
             ("Payment reference", payload.get("reference") or "")]
    facts = [(k, str(v)) for k, v in facts if v]
    url, esc = page_url(claim["id"]), html.escape
    card = {"type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "body": [{"type": "TextBlock", "text": _plain(subject), "weight": "Bolder", "size": "Medium", "wrap": True},
                     {"type": "TextBlock", "text": _plain(sentence), "wrap": True},
                     {"type": "FactSet", "facts": [{"title": k, "value": _plain(v)} for k, v in facts]}],
            "actions": [{"type": "Action.OpenUrl", "title": "Open the claim", "url": url}]}
    rows = "".join(f'<tr><td style="padding:3px 14px 3px 0;color:#64748b">{esc(k)}</td><td style="padding:3px 0">{esc(v)}</td></tr>' for k, v in facts)
    body = (f'<div style="font:15px Segoe UI,Arial,sans-serif;color:#1f2937"><p>{esc(sentence)}</p><table style="border-collapse:collapse">{rows}</table>'
            f'<p><a href="{esc(url)}">Open the claim in VIRA</a></p></div>')
    return {"subject": subject, "text": _plain(f"{subject}. {sentence}"), "html": body, "card": card}


async def deliver(email: str, kind: str, message: dict) -> tuple:
    import task_notify
    return await task_notify.deliver(email, LIKE.get(kind, kind), message)


async def _send(row: dict, claim: dict) -> None:
    done = lambda status, attempts, error=None, retry=None: asyncio.to_thread(S.finish_message, row["Id"], row["token"], status, attempts, error, retry)
    if not still_relevant(row["Kind"], row["Payload"], claim):
        return await done("skipped", row["Attempts"], "no longer relevant")
    try:
        teams, mail, error = await deliver(row["ToEmail"], row["Kind"], build(row["Kind"], claim, row["Payload"]))
    except Exception as ex:
        teams, mail, error = False, False, type(ex).__name__
    if error == "protected":
        return await done("skipped", row["Attempts"], "protected")
    if teams or mail:
        return await done("sent", row["Attempts"] + 1)
    n = row["Attempts"] + 1
    logger.warning("Reimbursement message %s wasn't sent (try %s): %s", row["Id"], n, str(error or "no channel").split(":")[0])
    await done("waiting" if n <= len(RETRY_MINUTES) else "failed", n, error or "no channel", RETRY_MINUTES[n - 1] if n <= len(RETRY_MINUTES) else None)


async def send_waiting() -> int:
    if not S.settings()["notify"]:
        return 0
    rows = await asyncio.to_thread(S.claim_messages)
    for row, claim in rows:
        await _send(row, claim)
    return len(rows)
