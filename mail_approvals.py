"""My Approval from mail: find the mails in a person's mailbox that ask THEM to approve something and are still open.

Moved out of mail_calendar.py (which still re-exports every name, so existing imports keep working):
- keyword pre-filter (_APPROVAL_PATTERNS), notices dropped (_is_notice), service-desk ticket updates dropped;
- one mail per conversation, the newest decides who it is for (_pick_candidates; only copied: dropped);
- the AI keeps the real asks to this person (_classify_approvals), its verdicts cached per mail for a day
  (_classify_cached); without the AI, only direct asks addressed to the person;
- approval mails are filed in the VIRA_Approvals folder, already-decided ones are hidden (_already_decided).
"""
import asyncio
import json
import re
import time

import aiohttp

from bounded_cache import BoundedDict
from clients import get_graph_token
from llm import call_gemini_chat

# Patterns that mark a mail as possibly asking for a decision (subject or preview); the model then keeps only real
# requests to this user. Broad on purpose: a false match costs one line for the model, a miss hides an approval.
_APPROVAL_PATTERNS = [re.compile(p, re.I) for p in (
    r"approv",                                                         # approve, approval, approver, pre-approval
    r"authori[sz]",                                                    # authorise, authorization
    r"sign[\s-]?off|signature (is )?(required|needed)|please (e-?)?sign|docusign|adobe sign|e-?signature",
    r"\b(endorse|endorsement|concur|concurrence|consent|go[\s-]?ahead|green light|your nod)\b",
    r"action (is )?(required|needed|pending)|requires? (your )?action|pending (your )?action|take action",
    r"(awaiting|pending|requires?|needs?|waiting (for|on)|subject to) (for )?(your|you)\b",
    r"(awaiting|pending|waiting for|submitted for|sent for|routed for|ready for|due for|for) "
    r"(your )?(approval|authori[sz]ation|sign[\s-]?off|signature|review|endorsement|decision|clearance|validation|vetting|consideration)",
    r"(kindly|please|pls|plz|could you|can you|would you|request you to|we need you to|you are requested to)"
    r"( please| kindly)? (approve|review|endorse|sign|authori[sz]e|grant|confirm|consider|validate|vet|clear|release|okay|ok)\b",
    r"\b(approve|accept)\s*(/|or|and)\s*(reject|decline|deny)\b",
    r"request (for|to) (approv|authori|release|payment|leave|access|purchase|funds|budget|travel|overtime|vacation)",
    r"\b(leave|purchase|payment|expense|travel|access|budget|fund|requisition|po|invoice|timesheet|overtime|"
    r"change|release|vacation|procurement|reimbursement|advance|imprest|retirement|cash|loan|hire|hiring|recruitment|"
    r"contract|vendor|quotation|rfq|waiver|exception|deviation)s? (request|requisition|form|approval|claim)",
    r"\b(requisition|purchase order|expense (report|claim)|timesheet|change request|\bcab\b|memo for approval)",
    r"\byour (approval|authori[sz]ation|go[\s-]?ahead|consent|endorsement|sign[\s-]?off|decision|confirmation|input|response) "
    r"(is )?(needed|required|requested|awaited|pending)",
    r"\bfor (your )?(approval|authori[sz]ation|sign[\s-]?off|endorsement|concurrence|attention and action|necessary action|kind consideration)\b",
    # requests to give, grant or unlock something, often without the word "approve" ("Grant me access to LinkedIn")
    r"\b(grant|give|provide|allow|enable|assign|add)\b(\s+\w+){0,3}\s+(access|permission|rights?|license|licence)\b",
    r"\b(access|permission|license|licence)\s+(to|for|on)\b",
    r"\b(remove|lift|clear|relax|bypass|disable)\b(\s+\w+){0,3}\s+(restriction|block|blocking|ban|limit|lock)s?\b",
    r"\b(unblock|whitelist|white-list|allowlist|unlock|reactivate|re-enable|restore access)\b",
    r"\b(kindly|please|pls|plz)\s+(assist|help|grant|give|provide|allow|enable|unblock|treat|action|attend)\b",
    r"^\s*(re:\s*|fw:\s*|fwd:\s*)?[\w\s/&-]{0,40}\b(request|access)\b",   # subjects such as "LinkedIn request", "PAD Access"
    r"\b(do|get|set|give|grant|create|open|activate)\s+(me|us|him|her|them|my|our)\b(\s+\w+){0,3}\s+(access|account|permission|license|licence|login)\b",
    r"\b(i|we)\s+(need|want|require|would like|request)\b(\s+\w+){0,4}\s+(access|permission|license|licence|account)\b",
)]


# Notices, not asks: an outcome ("Your leave request has been approved", "PO 4411 rejected by ...", "Approval completed")
# or the user's own request waiting on someone else ("Your request is pending approval from the HOD", "submitted for
# approval to ..."). Dropped before the AI step unless the same mail also asks the user ("awaiting YOUR approval").
_NOTICE = re.compile(
    r"^\s*(re:\s*|fw:\s*|fwd:\s*)*(approved|rejected|declined|cancell?ed|completed|denied)\s*[:\-]|"
    r"\b(has|have) been (fully |finally )?(approved|rejected|declined|denied|cancell?ed|completed|granted|processed)\b|"
    r"\b(was|is now|got) (fully |finally )?(approved|rejected|declined|denied|granted)\b|"
    r"\b(approved|rejected|declined|denied) by\b|\bapproval (is |was |has been )?(completed|granted|declined|rejected|done)\b|"
    r"\b(your|my) (\w+ ){0,3}(request|application|claim|order|requisition|submission|form)( no\.?\s*\S+| #?\d+)? "
    r"(has been |was |is )?(submitted|received|sent|forwarded|routed|logged|pending|awaiting|waiting)\b|"
    r"\b(pending|awaiting|waiting for|sent for|submitted for|forwarded for|routed for) (approval|authori[sz]ation|review|sign[\s-]?off) "
    r"(from|by|with|to) (?!you\b|yourself\b)", re.I)
_ASKS_YOU = re.compile(r"\b(your|you to|you for) (approval|authori[sz]ation|sign[\s-]?off|decision|action|review|go[\s-]?ahead|endorsement)\b|"
                       r"\b(kindly|please|pls|plz|could you|can you|would you)( please| kindly)? (approve|review|endorse|sign|authori[sz]e|grant)\b",
                       re.I)


def _is_notice(text: str) -> bool:
    """True for an outcome notice or the user's own request waiting on someone else (see _NOTICE)."""
    return bool(_NOTICE.search(text or "")) and not _ASKS_YOU.search(text or "")


# Service-desk ticket updates ask an agent to work a ticket, not to approve anything: never listed as approvals.
_TICKET_UPDATE = re.compile(r"requester response received|\bresponse received\b.*\b(sr|inc|ticket)[-\s#]?\d|"
                            r"ticket (has been |was )?(updated|assigned|re-?opened|created|resolved|closed)|"
                            r"new (comment|note|reply) (added )?(on|to) (ticket|sr|inc)|\b(assigned to you)\b.*\b(ticket|sr|inc)\b", re.I)


def _looks_like_approval(text: str) -> bool:
    return any(p.search(text) for p in _APPROVAL_PATTERNS)


def approval_date_window(tool_call: dict, default_days: int = 14, max_days: int = 90):
    """(start, end, label) in UTC for an approvals search: 'start_date'/'end_date' (YYYY-MM-DD) win over 'days'.
    end is None when the window runs up to now."""
    import datetime
    utc = datetime.timezone.utc
    now = datetime.datetime.now(utc)

    def parse(value):
        try:
            return datetime.datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").replace(tzinfo=utc)
        except (TypeError, ValueError):
            return None

    start, end = parse(tool_call.get("start_date")), parse(tool_call.get("end_date"))
    if start or end:
        end = (end or now.replace(hour=0, minute=0, second=0, microsecond=0)) + datetime.timedelta(days=1)  # end day inclusive
        start = start or end - datetime.timedelta(days=default_days)
        if start > end - datetime.timedelta(days=1):
            start, end = end - datetime.timedelta(days=1), start + datetime.timedelta(days=1)
        start = max(start, end - datetime.timedelta(days=max_days))
        label = f"{start:%d %b %Y} to {end - datetime.timedelta(days=1):%d %b %Y}"
        return start, (None if end > now else end), label
    try:
        days = max(1, min(int(tool_call.get("days") or default_days), max_days))
    except (TypeError, ValueError):
        days = default_days
    return now - datetime.timedelta(days=days), None, f"the last {days} day{'s' if days != 1 else ''}"


# a decision written by the user: VIRA's own reply card ("Request approved", "APPROVED") or a reply typed by hand
_DECISION_WORDS = re.compile(r"\b(approved|rejected|declined|not approved|disapproved)\b", re.I)


async def _already_decided(session, headers, user_email: str, conversation_id: str, since: str) -> bool:
    """True when the user has already acted on this approval, judged from the whole mail trail (every folder):
    - a mail from the user in the trail says APPROVED / REJECTED at the top of its text, however
      old it is, so a later "thank you" or reminder from the requester doesn't bring the approval back; or
    - the user sent any mail in the trail after `since` (the newest approval mail)."""
    from mail_calendar import CLARIFY_TITLE
    if not conversation_id:
        return False
    import urllib.parse
    flt = urllib.parse.quote(f"conversationId eq '{conversation_id.replace(chr(39), chr(39) * 2)}'")
    url = (f"https://graph.microsoft.com/v1.0/users/{user_email}/messages"
           f"?$filter={flt}&$select=from,subject,bodyPreview,sentDateTime,isDraft&$top=50")
    try:
        async with session.get(url, headers=headers, timeout=15) as resp:
            if resp.status != 200:
                return False
            trail = (await resp.json()).get("value", [])
    except Exception as e:
        print(f"[Mail Approvals] mail trail check failed: {e}")
        return False
    for m in trail:
        sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "").lower()
        if m.get("isDraft") or sender != user_email:
            continue
        if (m.get("sentDateTime") or "") > since:
            return True         # answered after the newest request mail (a decision, or a question still waiting)
        if CLARIFY_TITLE.lower() in (m.get("bodyPreview") or "")[:300].lower():
            continue            # an older "More information needed" question, now answered by the requester: not a decision
        # only the top of the user's own text (not the subject, copied from the request; not further down, where the
        # quoted request may itself say "approved")
        if _DECISION_WORDS.search((m.get("bodyPreview") or "")[:160]):
            return True
    return False


APPROVALS_FOLDER = "VIRA_Approvals"     # created under the Inbox; approval mails VIRA finds are moved there
_approval_folder_ids = {}                # mailbox -> folder id (None: mailbox can't be changed, see below)
_folder_warned = set()


async def _approvals_folder(session, headers, base: str, user_email: str):
    """Id of Inbox/VIRA_Approvals, created on first use. None when it can't be made: the app registration needs the
    Microsoft Graph application permission Mail.ReadWrite (Mail.Read only lets VIRA read). VIRA then works as before."""
    if user_email in _approval_folder_ids:
        return _approval_folder_ids[user_email]
    import urllib.parse
    folder_id = None
    try:
        flt = urllib.parse.quote(f"displayName eq '{APPROVALS_FOLDER}'")
        async with session.get(f"{base}/mailFolders/inbox/childFolders?$filter={flt}&$select=id", headers=headers, timeout=15) as r:
            if r.status == 200:
                found = (await r.json()).get("value", [])
                folder_id = found[0]["id"] if found else None
        if folder_id is None:
            async with session.post(f"{base}/mailFolders/inbox/childFolders", headers=headers,
                                    json={"displayName": APPROVALS_FOLDER}, timeout=15) as r:
                if r.status in (200, 201):
                    folder_id = (await r.json()).get("id")
                elif r.status == 409:   # made meanwhile by another request
                    async with session.get(f"{base}/mailFolders/inbox/childFolders?$filter={flt}&$select=id",
                                           headers=headers, timeout=15) as r2:
                        found = (await r2.json()).get("value", []) if r2.status == 200 else []
                        folder_id = found[0]["id"] if found else None
                elif user_email not in _folder_warned:
                    _folder_warned.add(user_email)
                    print(f"[Mail Approvals] Can't create the {APPROVALS_FOLDER} folder ({r.status}). Grant the app the Microsoft "
                          f"Graph application permission Mail.ReadWrite to file approval mails. {(await r.text())[:200]}")
    except Exception as e:
        print(f"[Mail Approvals] folder check failed: {e}")
    if folder_id:
        _approval_folder_ids[user_email] = folder_id   # only remember success, so a later permission grant takes effect
    return folder_id


async def _move_to_folder(session, headers, base: str, message: dict, folder_id: str) -> dict:
    """Move one mail into the approvals folder; returns it with its new id and link (Outlook gives moved mail a new id)."""
    try:
        async with session.post(f"{base}/messages/{message['id']}/move", headers=headers,
                                json={"destinationId": folder_id}, timeout=15) as r:
            if r.status in (200, 201):
                moved = await r.json()
                return {**message, "id": moved.get("id") or message["id"], "webLink": moved.get("webLink") or message.get("webLink"),
                        "parentFolderId": folder_id}
            print(f"[Mail Approvals] move failed: {r.status} {(await r.text())[:200]}")
    except Exception as e:
        print(f"[Mail Approvals] move failed: {e}")
    return message


async def _classify_approvals(user_email: str, entries: list, owner_name: str = ""):
    """The model keeps the emails that ask the mailbox owner for a decision or an action they must authorise.
    Returns [{"idx", "what", "requested_by", "due"}], or None when the model can't be used."""
    prompt = (
        f"The mailbox owner is {owner_name + ' ' if owner_name else ''}<{user_email}>. Below are emails from their mailbox.\n"
        "Each email says where the owner is on it (\"owner_is\": in To, or not named because it reached them through a "
        "group, list or Bcc) and who it is addressed to (\"to\"). The owner must be THE person asked to decide:\n"
        "- do NOT pick an email that greets or names someone else as the approver (for example 'Dear Ahmed, kindly "
        "approve' or 'for the attention of the HOD' when that is not the owner), or that asks the people in \"to\" to "
        "approve while the owner is only copied or not named;\n"
        "- an email to a group or list the owner belongs to counts ONLY when it asks every member, or the owner by name "
        "or role, for the decision.\n"
        "Pick ONLY the emails that ask the mailbox owner to approve, reject, authorise, sign off or decide on "
        "something (a request, document, leave, purchase order, requisition, payment, expense, travel, access, change, "
        "timesheet, contract, invoice, hiring, ticket, etc.), including polite or indirect asks such as 'kindly treat', "
        "'for your necessary action' or 'awaiting your go-ahead'.\n"
        "ALSO pick requests sent to the owner to GRANT, GIVE, ENABLE, UNBLOCK or REMOVE A RESTRICTION on something "
        "for the sender or someone else (for example 'Grant me access to LinkedIn', 'Please assist in removing the "
        "security restriction', 'kindly enable my USB', 'add me to the group'): the owner decides whether to allow it, "
        "so these are approval requests even when the word 'approve' is not used.\n"
        "Do NOT pick: notices that something was already approved/rejected/completed, the owner's own requests "
        "waiting on someone else, newsletters, marketing, FYI mails, automatic system notifications, meeting "
        "invitations, or approvals assigned to another person. Also do NOT pick service-desk / helpdesk ticket "
        "updates (for example 'Requester Response Received', 'review and action the requester response', a ticket "
        "assigned, updated or commented on): they ask the owner to work on a ticket, not to approve something.\n"
        "Emails with \"follows_your_decision\": true arrived AFTER the owner already approved or rejected that request. "
        "Pick one of them ONLY if it clearly asks the owner for a NEW or DIFFERENT decision (for example a revised or "
        "resubmitted request that needs approving again). Never pick thanks, acknowledgements, 'noted', status updates, "
        "questions or comments about the decision already made.\n"
        "Reply with JSON only, no prose: {\"items\": [{\"idx\": <int>, \"what\": \"<short: what needs approval>\", "
        "\"requested_by\": \"<name>\", \"due\": \"<deadline if stated, else empty>\"}]}\n\n"
        f"EMAILS:\n{json.dumps(entries, indent=2)}")
    try:
        raw = await call_gemini_chat([{"role": "user", "content": prompt}])
        parsed = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        sent = {e["idx"] for e in entries}                   # positions in the caller's list, not in entries
        return [it for it in parsed.get("items", []) if isinstance(it, dict) and isinstance(it.get("idx"), int)
                and it["idx"] in sent]
    except Exception as e:
        print(f"[Mail Approvals] classification failed, using keyword match: {e}")
        return None


def _role(m: dict, user_email: str) -> str:
    """Where the user is on a mail: "to", "cc" (in Cc, not in To) or "unlisted" (reached through a group, list or Bcc)."""
    addrs = lambda k: {((r.get("emailAddress") or {}).get("address") or "").lower() for r in m.get(k) or []}
    return "to" if user_email in addrs("toRecipients") else "cc" if user_email in addrs("ccRecipients") else "unlisted"


def _only_copied(m: dict, user_email: str) -> bool:
    """True when the user is in Cc and not in To (mail sent to a group they belong to still counts as theirs)."""
    return _role(m, user_email) == "cc"


def _owner_name(messages: list, user_email: str) -> str:
    """The user's display name as senders address them, read off the mail itself (no extra lookup)."""
    for m in messages:
        for r in (m.get("toRecipients") or []) + (m.get("ccRecipients") or []):
            a = r.get("emailAddress") or {}
            if (a.get("address") or "").lower() == user_email and a.get("name") and "@" not in a["name"]:
                return a["name"]
    return ""


def _pick_candidates(messages: list, user_email: str, asked: dict, decided_conv: dict, decided_subj: dict):
    """Keyword pre-filter, one mail per conversation (the newest), skipping the user's own mail and mail meant for
    someone else. `messages` must be newest first. Returns (candidates, replies, follows):
    replies: message id -> open clarification it answers (always kept); follows: ids that came after a decision.
    The NEWEST mail of a conversation decides who it is for: when that mail only copies the user (the request moved
    on to another approver, or the user was only ever copied), the whole conversation is dropped, older mail
    addressed to the user included."""
    import approvals_page
    candidates, seen_conv, replies, follows = [], set(), {}, set()
    for m in messages:
        sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "").lower()
        if sender == user_email:
            continue
        conv = m.get("conversationId")
        if conv and conv in seen_conv:
            continue
        reply = conv in asked and (m.get("receivedDateTime") or "") > asked[conv]["asked_at"]
        if not reply and _TICKET_UPDATE.search(m.get("subject") or ""):
            continue        # a service-desk ticket update ("Requester Response Received" ...), not an approval
        if not reply and _only_copied(m, user_email):
            if conv:
                seen_conv.add(conv)     # the newest mail of the thread is for someone else: so is the thread
            continue
        text = f"{m.get('subject') or ''} {m.get('bodyPreview') or ''}"
        if not reply and (not _looks_like_approval(text) or _is_notice(text)):
            continue
        seen_conv.add(conv)
        if reply:
            replies[m.get("id")] = asked[conv]
        else:                   # an answer to an approval the user already decided from VIRA (same trail, or RE: subject)
            got, subj = m.get("receivedDateTime") or "", m.get("subject") or ""
            after = decided_conv.get(conv) or (decided_subj.get(approvals_page.subject_key(subj))
                                               if re.match(r"^\s*(re|aw|sv|antw)\s*:", subj, re.I) else None)
            if after and got > after:
                follows.add(m.get("id"))
        candidates.append(m)
    candidates.sort(key=lambda m: m.get("id") not in replies)        # replies first, then newest first
    return candidates, replies, follows


_ROLE_TEXT = {"to": "in To", "cc": "only in Cc", "unlisted": "not named (reached through a group, list or Bcc)"}

# The AI's verdict on each mail, so opening Approvals again doesn't send the same mail to the AI again. Keyed on the
# mail's permanent internetMessageId (its Graph id changes when it is moved to VIRA_Approvals), the person, where they
# are on it and whether it follows their decision; only the verdict is kept (never mail text), in memory, for a day.
_VERDICT_SECONDS = 24 * 3600
_verdicts = BoundedDict(5000)


def _verdict_key(user_email: str, mail: dict, follows: set) -> tuple:
    return (user_email, mail.get("internetMessageId") or mail.get("id"), _role(mail, user_email), mail.get("id") in follows)


async def _classify_cached(user_email: str, entries: list, candidates: list, follows: set, owner_name: str = ""):
    """_classify_approvals for the mails not judged in the last day; the rest come from _verdicts. None when the
    model can't be used for the new ones (nothing is cached then)."""
    now, picked, fresh = time.time(), [], []
    for e in entries:
        hit = _verdicts.get(_verdict_key(user_email, candidates[e["idx"]], follows))
        if hit and now - hit[0] < _VERDICT_SECONDS:
            if hit[1]:
                picked.append({**hit[1], "idx": e["idx"]})
        else:
            fresh.append(e)
    if not fresh:
        return picked
    new = await _classify_approvals(user_email, fresh, owner_name)
    if new is None:
        return None
    chosen = {it["idx"]: it for it in new}
    for e in fresh:
        it = chosen.get(e["idx"])
        _verdicts[_verdict_key(user_email, candidates[e["idx"]], follows)] = (
            now, {k: it.get(k, "") for k in ("what", "requested_by", "due")} if it else None)
    return picked + list(chosen.values())


async def handle_list_mail_approvals(turn, tool_call):
    """'My Approval': find mails (read or unread) in the user's Inbox and VIRA_Approvals folder that ask THEM to approve
    something and are still waiting; approval mails found in the Inbox are moved to VIRA_Approvals."""
    from mail_calendar import _LIST_MAX, clean_html
    import datetime
    import urllib.parse
    user_email = (turn.current_user_email or "").strip().lower()
    if not user_email:
        return {"error": "Could not identify your corporate email address to check your mailbox."}
    token = await get_graph_token()
    if not token:
        return {"error": "Failed to authenticate with Microsoft Graph API."}

    start, end, period = approval_date_window(tool_call)
    since = start.strftime('%Y-%m-%dT%H:%M:%SZ')
    # Read and unread mail: opening an approval mail doesn't mean it was decided (replies are checked below).
    flt = f"receivedDateTime ge {since}" + (f" and receivedDateTime lt {end:%Y-%m-%dT%H:%M:%SZ}" if end else "")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    base = f"https://graph.microsoft.com/v1.0/users/{user_email}"

    query = ("/messages?$filter=" + urllib.parse.quote(flt) + "&$orderby=receivedDateTime desc&$top=100"
             "&$select=id,subject,from,toRecipients,ccRecipients,receivedDateTime,bodyPreview,isRead,hasAttachments,"
             "conversationId,webLink,parentFolderId,internetMessageId")
    messages = []
    async with aiohttp.ClientSession() as session:
        # 1. Mail of the period, newest first: the Inbox (up to 300) and the VIRA_Approvals folder (up to 200).
        folder_id = await _approvals_folder(session, headers, base, user_email)
        sources = [("inbox", 300)] + ([(folder_id, 200)] if folder_id else [])
        for source, cap in sources:
            url, got = f"{base}/mailFolders/{source}{query}", 0
            while url and got < cap:
                async with session.get(url, headers=headers, timeout=20) as resp:
                    if resp.status != 200:
                        if source == "inbox":
                            return {"error": f"Failed to read your mailbox: {resp.status}", "details": await resp.text()}
                        break
                    data = await resp.json()
                page = data.get("value", [])
                got += len(page)
                messages.extend(page)
                url = data.get("@odata.nextLink")
        messages.sort(key=lambda m: m.get("receivedDateTime") or "", reverse=True)

        # 2. Keyword pre-filter; one mail per conversation (the newest); skip mail the user sent.
        #    A reply that came after the user asked for more information is always kept (marked, not judged again).
        import approvals_page
        asked = await asyncio.to_thread(approvals_page.open_clarifications, user_email)
        decided_conv, decided_subj = await asyncio.to_thread(approvals_page.decided_threads, user_email)
        candidates, replies, follows = _pick_candidates(messages, user_email, asked, decided_conv, decided_subj)
        candidates = candidates[:60]
        if not candidates:
            return {"status": "Success", "approvals": [], "period": period,
                    "message": f"No emails waiting for your approval in {period}."}

        # 3. The model keeps only mails that ask this user for a decision that is still open.
        entries = [{"idx": i,
                    "from": f"{((c.get('from') or {}).get('emailAddress') or {}).get('name', '')} "
                            f"<{((c.get('from') or {}).get('emailAddress') or {}).get('address', '')}>",
                    "subject": c.get("subject") or "(No Subject)",
                    "received": c.get("receivedDateTime"),
                    "preview": (c.get("bodyPreview") or "")[:400],
                    "owner_is": _ROLE_TEXT[_role(c, user_email)],
                    "to": [((r.get("emailAddress") or {}).get("name") or (r.get("emailAddress") or {}).get("address") or "")
                           for r in (c.get("toRecipients") or [])][:6],
                    **({"follows_your_decision": True} if c.get("id") in follows else {})}
                   for i, c in enumerate(candidates) if c.get("id") not in replies]
        picked = await _classify_cached(user_email, entries, candidates, follows, _owner_name(messages, user_email))
        if picked is None:  # model unavailable: only mail addressed to the user that asks them directly
            picked = [{"idx": i, "what": c.get("subject") or "", "requested_by": "", "due": ""}
                      for i, c in enumerate(candidates)
                      if c.get("id") not in replies and c.get("id") not in follows and _role(c, user_email) == "to"
                      and _ASKS_YOU.search(f"{c.get('subject') or ''} {c.get('bodyPreview') or ''}")]
        picked = [{"idx": i, "what": "Reply to your request for more information", "requested_by": "", "due": ""}
                  for i, c in enumerate(candidates) if c.get("id") in replies] + picked

        # 4. File every approval mail in VIRA_Approvals (answered ones too), then list only the ones still open,
        #    with full bodies for the cards.
        approvals, cards, moved = [], [], 0
        for it in picked:
            c = candidates[it["idx"]]
            if folder_id and c.get("parentFolderId") != folder_id:
                c = await _move_to_folder(session, headers, base, c, folder_id)
                moved += c.get("parentFolderId") == folder_id
            if c.get("id") not in follows and \
                    await _already_decided(session, headers, user_email, c.get("conversationId"), c.get("receivedDateTime") or ""):
                continue        # already approved or rejected in the mail trail: not shown again
            # (a reply after a decision made from VIRA is listed only when the model saw a NEW decision asked for)
            sender = (c.get("from") or {}).get("emailAddress") or {}
            approvals.append({
                "message_id": c.get("id"),
                "subject": c.get("subject") or "(No Subject)",
                "from": f"{sender.get('name', '')} ({sender.get('address', '')})",
                "received": c.get("receivedDateTime"),
                "what_needs_approval": it.get("what") or "",
                "requested_by": it.get("requested_by") or sender.get("name", ""),
                "due": it.get("due") or "",
                "unread": not c.get("isRead", True),
                "link": c.get("webLink", ""),
                "clarification": replies.get(c.get("id")),     # {"question", "asked_at"}: the reply to the user's question
            })
            if len(cards) < _LIST_MAX:
                try:
                    async with session.get(f"{base}/messages/{c['id']}?$select=body", headers=headers, timeout=15) as r:
                        if r.status == 200:
                            c = {**c, "body": (await r.json()).get("body")}
                except Exception as e:
                    print(f"[Mail Approvals] body fetch failed: {e}")
                cards.append(c)

    if len(approvals) == 1 and cards:
        turn.cards_to_send.append(("mail_approvals", cards))           # one: the full email card
    elif approvals:                                                     # more than one: one list card for all of them
        items = []
        for a, c in zip(approvals, cards):
            body = c.get("body") or {}
            items.append({**a, "body": clean_html(body.get("content") or c.get("bodyPreview") or "")[:900]})
        turn.cards_to_send.append(("mail_approvals_list", {"period": period, "total": len(approvals), "items": items}))
    result = {"status": "Success", "period": period, "count": len(approvals), "approvals": approvals}
    if moved:
        result["filed"] = f"{moved} approval email{'s' if moved != 1 else ''} moved to the {APPROVALS_FOLDER} folder in Outlook."
    if not approvals:
        result["message"] = f"No emails waiting for your approval in {period}."
    elif len(approvals) > 1:
        result["note"] = ("All of them are shown in one list card under your reply, with Approve / Reject on each: "
                          "write only a one or two sentence intro, do not list them again.")
    return result
